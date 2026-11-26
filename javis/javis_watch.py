"""
dra-watch — deterministic watches Javis sets for itself (docs/architecture/javis.md, phase 2).

A watch is a URL checked on the host on an interval, with no model call:
- `url` kind: the page or JSON API is fetched, a value is extracted (a JSON
  path, a regex, or the whole page text), and a condition is tested —
  `changed`, `above N`, `below N`, `contains TEXT`;
- `feed` kind: an RSS / Atom feed; new entries are the trigger.

Only when the condition holds does the watch wake Javis: it queues a `watch`
event (javis.enqueue), and the main-line worker turns it into an ordinary
turn in which the agent decides whether the owner should hear about it.

Rules that matter:
- **Edge-triggered.** `above` / `below` / `contains` fire when the condition
  becomes true, not on every check while it stays true; they re-arm when it
  is false again. A condition already true when the watch is created does
  not fire (the add result says so, and the agent tells the owner).
  `changed` fires on every change.
- **The first check is the baseline.** `add` runs it right away, so a
  broken URL or a path that extracts nothing fails at creation, not
  silently later. Feed entries present at creation never fire.
- **Every fetch is SSRF-guarded**, the first request and each redirect hop
  (`routers.files._assert_fetchable`; no private / loopback / link-local
  addresses), size- and time-capped.
- **Failures:** after `javis_watch_max_errors` consecutive failed checks a
  watch pauses and queues a `failed` event, so the agent can tell the owner.
- **Cost guards:** minimum interval, active-watch cap per owner, a
  concurrency cap on checks.

The fetched text is untrusted data: it reaches the model only inside an
event block that says so, and a watch-triggered turn has read-only
connectors (javis.launch_turn).
"""

import asyncio
import hashlib
import html
import json
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

from core.async_utils import wait_event
from core.config import config, logger, redact_secrets
from javis import javis_db

KINDS = ("url", "feed")
OPS = ("changed", "above", "below", "contains")
USER_AGENT = "Mozilla/5.0 (compatible; Javis-watch/1.0)"
VALUE_MAX_CHARS = 2000          # what is stored and shown of one extracted value


class WatchError(ValueError):
    """Bad spec or a failed check. The message is shown to the model."""


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


# ── spec ─────────────────────────────────────────────────────────────────

_EVERY_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|sec|m|min|h|hr|d|day)s?\s*$", re.I)
_UNIT = {"s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "hr": 3600, "d": 86400, "day": 86400}


def parse_every(raw: Optional[str]) -> int:
    if not raw:
        return config.javis_watch_default_interval_seconds
    m = _EVERY_RE.match(str(raw))
    if not m:
        raise WatchError(f"cannot read --every {raw!r}; use e.g. 15m, 1h, 1d")
    seconds = int(float(m.group(1)) * _UNIT[m.group(2).lower()])
    floor = config.javis_watch_min_interval_seconds
    if seconds < floor:
        raise WatchError(f"--every must be at least {floor // 60} minutes (every check is a fetch)")
    if seconds > 7 * 86400:
        raise WatchError("--every must be at most 7 days")
    return seconds


def normalize_spec(m: Dict[str, Any]) -> Dict[str, Any]:
    """The marker's fields → a validated spec (no network)."""
    kind = m.get("kind")
    if kind not in KINDS:
        raise WatchError("give --url URL or --feed URL")
    url = str(m.get("url") or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WatchError(f"not an http(s) URL: {url!r}")
    extract: Dict[str, str] = {}
    if m.get("json") is not None:
        extract = {"json": str(m["json"]).strip()}
    elif m.get("regex") is not None:
        try:
            re.compile(str(m["regex"]))
        except re.error as e:
            raise WatchError(f"bad --regex: {e}")
        extract = {"regex": str(m["regex"])}
    op = m.get("op") or "changed"
    if op not in OPS:
        raise WatchError(f"unknown condition {op!r}")
    condition: Dict[str, Any] = {"op": op}
    if op in ("above", "below"):
        try:
            condition["value"] = float(str(m.get("value")).replace(",", ""))
        except (TypeError, ValueError):
            raise WatchError(f"--{op} needs a number")
    elif op == "contains":
        text = str(m.get("value") or "")
        if not text.strip():
            raise WatchError("--contains needs some text")
        condition["value"] = text
    if kind == "feed":
        if extract or op != "changed":
            raise WatchError("a --feed watch fires on new entries; it takes no --json / --regex / condition")
        condition = {"op": "new_items"}
    return {"kind": kind, "url": url, "extract": extract, "condition": condition,
            "interval_seconds": parse_every(m.get("every")), "once": bool(m.get("once")),
            "note": redact_secrets(str(m.get("note") or "").strip())}


def describe_condition(spec: Dict[str, Any]) -> str:
    c = spec.get("condition") or {}
    op = c.get("op")
    what = ("JSON " + spec["extract"]["json"] if spec.get("extract", {}).get("json")
            else "regex " + spec["extract"]["regex"] if spec.get("extract", {}).get("regex")
            else "the page text")
    if op == "new_items":
        return "new feed entries"
    if op == "changed":
        return f"{what} changes"
    if op == "contains":
        return f"{what} starts to contain {c.get('value')!r}"
    return f"{what} goes {op} {_fmt_num(c.get('value'))}"


def _fmt_num(x: Any) -> str:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return str(x)
    return f"{f:,.0f}" if f.is_integer() else f"{f:,.6g}"


# ── fetch ────────────────────────────────────────────────────────────────

def _guard(url: str) -> None:
    from fastapi import HTTPException

    from routers.files import _assert_fetchable
    try:
        _assert_fetchable(url)
    except HTTPException as e:
        raise WatchError(f"refused to fetch {url}: {e.detail}")


async def fetch(url: str, transport: Optional[httpx.AsyncBaseTransport] = None) -> Tuple[str, bytes]:
    """(content type, body). Redirects are followed by hand, each hop guarded."""
    kw: Dict[str, Any] = {"timeout": config.javis_watch_timeout_seconds, "follow_redirects": False,
                          "headers": {"User-Agent": USER_AGENT, "Accept": "*/*"}}
    if transport is not None:
        kw["transport"] = transport
    async with httpx.AsyncClient(**kw) as client:
        for _ in range(4):
            if transport is None:
                await asyncio.to_thread(_guard, url)
            try:
                async with client.stream("GET", url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                        url = urljoin(url, resp.headers["location"])
                        continue
                    if resp.status_code >= 400:
                        raise WatchError(f"HTTP {resp.status_code} from {urlsplit(url).hostname}")
                    body = b""
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > config.javis_watch_fetch_max_bytes:
                            raise WatchError(f"response larger than {config.javis_watch_fetch_max_bytes} bytes")
                    return resp.headers.get("content-type", ""), body
            except httpx.HTTPError as e:
                raise WatchError(f"network error: {type(e).__name__}")
        raise WatchError("too many redirects")


# ── extract ──────────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"[^.\[\]]+|\[(\d+)\]")


def json_path(data: Any, path: str) -> Any:
    """`a.b[0].c` (an optional leading `$.`)."""
    path = path.strip()
    if path.startswith("$"):
        path = path[1:].lstrip(".")
    cur = data
    for m in _TOKEN_RE.finditer(path):
        if m.group(1) is not None:
            idx = int(m.group(1))
            if not isinstance(cur, list) or idx >= len(cur):
                raise WatchError(f"JSON path {path!r}: no element [{idx}]")
            cur = cur[idx]
        else:
            key = m.group(0)
            if isinstance(cur, list) and key.isdigit() and int(key) < len(cur):
                cur = cur[int(key)]
            elif isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                have = list(cur)[:12] if isinstance(cur, dict) else type(cur).__name__
                raise WatchError(f"JSON path {path!r}: no key {key!r} (have {have})")
    return cur


def page_text(body: bytes) -> str:
    text = body.decode("utf-8", "replace")
    text = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return " ".join(html.unescape(text).split())


def _value_text(v: Any) -> str:
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, sort_keys=True)
    return str(v)


def extract_value(spec: Dict[str, Any], ctype: str, body: bytes) -> str:
    ex = spec.get("extract") or {}
    if "json" in ex:
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            raise WatchError(f"not JSON (content type {ctype or 'unknown'}) — drop --json or use the API URL")
        return _value_text(json_path(data, ex["json"]))[:VALUE_MAX_CHARS]
    text = page_text(body) if "html" in ctype or body.lstrip()[:1] == b"<" else body.decode("utf-8", "replace")
    if "regex" in ex:
        m = re.search(ex["regex"], text)
        if not m:
            raise WatchError(f"--regex matched nothing in the page ({len(text)} chars of text)")
        return (m.group(1) if m.groups() else m.group(0))[:VALUE_MAX_CHARS]
    return text


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(body: bytes) -> List[Dict[str, str]]:
    """RSS 2.0 / RSS 1.0 / Atom entries: [{id, title, link}], newest first as
    the feed lists them."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise WatchError(f"not an RSS/Atom feed: {e}")
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        fields: Dict[str, str] = {}
        for ch in el:
            name = _local(ch.tag)
            if name == "link":
                href = ch.get("href")
                if href and (ch.get("rel") in (None, "alternate")):
                    fields.setdefault("link", href)
                elif (ch.text or "").strip():
                    fields.setdefault("link", ch.text.strip())
            elif name in ("guid", "id"):
                fields.setdefault("id", (ch.text or "").strip())
            elif name == "title":
                fields.setdefault("title", " ".join((ch.text or "").split()))
            elif name in ("pubdate", "updated", "published", "date"):
                fields.setdefault("date", (ch.text or "").strip())
        fields["id"] = fields.get("id") or fields.get("link") or fields.get("title") or ""
        if fields["id"]:
            items.append({k: fields.get(k, "") for k in ("id", "title", "link", "date")})
    if not items and _local(root.tag) not in ("rss", "feed", "rdf"):
        raise WatchError("no RSS/Atom entries found")
    return items


# ── conditions ───────────────────────────────────────────────────────────

def _number(value: str) -> float:
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        m = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(value))
        if not m:
            raise WatchError(f"the extracted value is not a number: {str(value)[:80]!r}")
        return float(m.group(0).replace(",", ""))


def _holds(cond: Dict[str, Any], value: str) -> bool:
    op = cond["op"]
    if op == "above":
        return _number(value) > cond["value"]
    if op == "below":
        return _number(value) < cond["value"]
    if op == "contains":
        return str(cond["value"]).lower() in str(value).lower()
    raise WatchError(f"no truth value for {op}")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def evaluate(spec: Dict[str, Any], state: Dict[str, Any], ctype: str, body: bytes
             ) -> Tuple[bool, Dict[str, Any], Dict[str, Any]]:
    """(fired, new state, detail for the event). An empty `state` = the
    baseline check: it never fires."""
    op = spec["condition"]["op"]
    baseline = not state
    if op == "new_items":
        items = parse_feed(body)
        seen = state.get("seen") or []
        seen_set = set(seen)
        new = [i for i in items if i["id"] not in seen_set]
        merged = ([i["id"] for i in new] + seen)[:500]
        detail = {"new_items": new[:config.javis_watch_feed_items_max], "new_count": len(new),
                  "value": f"{len(items)} entries"}
        return (bool(new) and not baseline), {"seen": merged}, detail
    value = extract_value(spec, ctype, body)
    shown = value if len(value) <= 300 else value[:300] + "…"
    if op == "changed":
        digest = _digest(value)
        fired = not baseline and digest != state.get("digest")
        detail = {"value": shown, "previous": state.get("shown")}
        return fired, {"digest": digest, "shown": shown}, detail
    now_true = _holds(spec["condition"], value)
    was_true = state.get("true")
    fired = (not baseline) and now_true and not was_true
    detail = {"value": shown, "previous": state.get("shown"), "holds_now": now_true}
    return fired, {"true": now_true, "shown": shown}, detail


# ── checks ───────────────────────────────────────────────────────────────

async def check_once(spec: Dict[str, Any], state: Dict[str, Any],
                     transport: Optional[httpx.AsyncBaseTransport] = None
                     ) -> Tuple[bool, Dict[str, Any], Dict[str, Any]]:
    ctype, body = await fetch(spec["url"], transport)
    return evaluate(spec, state, ctype, body)


async def run_check(w: Dict[str, Any], transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
    """One scheduled check of a stored watch: book it, fire it, pause it."""
    from javis import javis
    now = _now()
    try:
        fired, state, detail = await check_once(w, w.get("state") or {}, transport)
    except WatchError as e:
        errors = int(w.get("errors") or 0) + 1
        paused = errors >= config.javis_watch_max_errors
        await javis_db.update_watch(
            w["id"], errors=errors, last_error=str(e)[:300], last_checked_at=_iso(now),
            status="paused" if paused else "active",
            next_check_at=_iso(now + timedelta(seconds=w["interval_seconds"])))
        if paused:
            await javis.enqueue(w["owner"], "watch", "failed", {
                "watch_id": w["id"], "note": w["note"], "url": w["url"], "error": str(e)[:300],
                "errors": errors}, dedup_key=f"watch:{w['id']}:failed:{errors}")
            logger.info(f"Javis watch {w['id']} paused after {errors} failures: {e}")
        return
    fields: Dict[str, Any] = {"state": state, "errors": 0, "last_error": None, "last_checked_at": _iso(now),
                              "last_value": str(detail.get("value") or "")[:300],
                              "next_check_at": _iso(now + timedelta(seconds=w["interval_seconds"]))}
    if fired:
        triggers = int(w.get("triggers") or 0) + 1
        fields.update(triggers=triggers, last_triggered_at=_iso(now))
        if w.get("once"):
            fields["status"] = "done"
        await javis_db.update_watch(w["id"], **fields)
        await javis.enqueue(w["owner"], "watch", "trigger", {
            "watch_id": w["id"], "note": w["note"], "url": w["url"],
            "condition": describe_condition(w), "once": bool(w.get("once")), **detail,
        }, dedup_key=f"watch:{w['id']}:{triggers}")
        logger.info(f"Javis watch {w['id']} fired ({describe_condition(w)})")
    else:
        await javis_db.update_watch(w["id"], **fields)


# ── dra-watch (host side) ────────────────────────────────────────────────

def _summary(w: Dict[str, Any]) -> str:
    every = w["interval_seconds"]
    every_s = f"{every // 3600}h" if every % 3600 == 0 else f"{every // 60}m"
    extra = f" · last value {w['last_value']!r}" if w.get("last_value") else ""
    err = f" · last error: {w['last_error']}" if w.get("last_error") else ""
    once = " · once" if w.get("once") else ""
    return (f"- {w['id']} · {w['kind']} {w['url']} · fires when {describe_condition(w)} · every {every_s}"
            f"{once}{extra}{err}\n    note: {w['note'][:160]}")


async def tool(owner: str, m: Dict[str, Any], transport: Optional[httpx.AsyncBaseTransport] = None
               ) -> Tuple[int, str]:
    action = m.get("action")
    if action == "list":
        rows = await javis_db.list_watches(owner)
        if not rows:
            return 0, "No active watches."
        return 0, "Active watches:\n" + "\n".join(_summary(w) for w in rows)
    if action == "cancel":
        wid = str(m.get("id") or "")
        w = await javis_db.get_watch(wid)
        if not w or w["owner"] != owner:
            return 2, f"no watch {wid!r} (dra-watch list shows them)"
        await javis_db.delete_watch(wid)
        return 0, f"Watch {wid} removed."
    if action not in ("add", "test"):
        return 2, f"unknown action {action!r}"
    try:
        spec = normalize_spec(m)
    except WatchError as e:
        return 2, str(e)
    if action == "add":
        if not spec["note"]:
            return 2, "the watch needs a note: what to do when it fires"
        if len(await javis_db.list_watches(owner)) >= config.javis_watch_max_active:
            return 2, f"already {config.javis_watch_max_active} active watches; cancel some first"
    try:
        _fired, state, detail = await check_once(spec, {}, transport)
    except WatchError as e:
        return 2, f"[check failed] {e}"
    now_line = _now_line(spec, detail)
    if action == "test":
        return 0, f"Test fetch OK. {now_line}\nNothing was saved; run the same command with `add` to keep it."
    wid = uuid.uuid4().hex[:10]
    await javis_db.add_watch({**spec, "id": wid, "owner": owner, "state": state,
                              "last_checked_at": _iso(_now()), "last_value": str(detail.get("value") or "")[:300],
                              "next_check_at": _iso(_now() + timedelta(seconds=spec["interval_seconds"]))})
    w = await javis_db.get_watch(wid)
    already = ""
    if detail.get("holds_now"):
        already = ("\nNote: the condition is ALREADY true now, and a watch fires only when it becomes true — "
                   "tell the owner the current value instead of waiting for a trigger.")
    return 0, f"Watch {wid} set: fires when {describe_condition(w)}. {now_line}{already}"


def _now_line(spec: Dict[str, Any], detail: Dict[str, Any]) -> str:
    if spec["condition"]["op"] == "new_items":
        items = detail.get("new_items") or []
        sample = "; ".join(i.get("title") or i["id"] for i in items[:3])
        return f"The feed has {detail.get('value')}; newest: {sample or '(none)'}. Only entries after now will fire."
    holds = detail.get("holds_now")
    return (f"Current value: {detail.get('value')!r}"
            + (f" (condition true now: {'yes' if holds else 'no'})" if holds is not None else "") + ".")


# ── the runner ───────────────────────────────────────────────────────────

# ── the owner's controls (the Javis 后台 page, routers/javis.py) ────────

def view(w: Dict[str, Any]) -> Dict[str, Any]:
    """A watch as the web UI shows it (no checker state)."""
    return {k: w.get(k) for k in ("id", "kind", "url", "note", "status", "once", "interval_seconds",
                                  "last_value", "last_checked_at", "next_check_at", "last_error", "errors",
                                  "triggers", "last_triggered_at", "created_at")} | {
        "condition": describe_condition(w)}


async def owner_action(owner: str, watch_id: str, action: str) -> Tuple[bool, str]:
    """pause / resume / delete, by the owner. Javis sees the result in its
    next turn context (the active-watch list), so nothing else is told."""
    w = await javis_db.get_watch(watch_id)
    if not w or w["owner"] != owner:
        return False, "not found"
    if action == "delete":
        await javis_db.delete_watch(watch_id)
        return True, "deleted"
    if action == "pause":
        if w["status"] != "active":
            return False, f"it is {w['status']}"
        await javis_db.update_watch(watch_id, status="paused")
        return True, "paused"
    if action == "resume":
        if w["status"] == "active":
            return False, "it is active"
        if len(await javis_db.list_watches(owner)) >= config.javis_watch_max_active:
            return False, f"already {config.javis_watch_max_active} active watches"
        # Checked right away; a `once` watch that already fired is re-armed.
        await javis_db.update_watch(watch_id, status="active", errors=0, last_error=None,
                                    next_check_at=_iso(_now()))
        return True, "resumed"
    return False, f"unknown action {action!r}"


class WatchRunner:
    def __init__(self, tick_seconds: int = 30):
        self._tick = tick_seconds
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._sem = asyncio.Semaphore(config.javis_watch_concurrency)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._main())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def wake(self) -> None:
        self._wake.set()

    async def tick(self) -> int:
        due = await javis_db.due_watches(_iso(_now()))

        async def one(w):
            async with self._sem:
                try:
                    await run_check(w)
                except Exception as e:
                    logger.error(f"Javis watch {w['id']} check crashed: {e}")
        await asyncio.gather(*(one(w) for w in due))
        return len(due)

    async def _main(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Javis watch tick failed: {e}")
            nxt = await javis_db.next_watch_due()
            wait = float(self._tick)
            if nxt:
                try:
                    wait = max(1.0, min(wait, (datetime.fromisoformat(nxt) - _now()).total_seconds() + 0.5))
                except ValueError:
                    pass
            await wait_event(self._wake, wait)
