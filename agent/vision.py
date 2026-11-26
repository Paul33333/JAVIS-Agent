"""
DeepResearchAgent — shared vision helpers (image sniffing, data-URL encoding,
rolling in-context image window, log sanitization).

Every model in config.MODEL_SPECS is natively vision-capable:

  * `deepseek-flash` (DeepSeek-V4.1-Flash), DeepSeek's only image-capable
    model (https://api-docs.deepseek.com/zh-cn/guides/vision). Per those docs
    the API accepts base64 `image_url` data URLs, allows 32 MiB per image /
    48 MiB per request body / 64 MiB of images / 600 images, and bills each
    image at most 1024 tokens (V4.1 Flash raised this from the exp model's 384).
  * any OpenAI-compatible endpoint the `openai` profile names: it must take
    image_url data URLs together with tool calls and streaming, in tool
    messages too (Qwen3.8 behind vLLM does, probed 2026-09).

Our own budget is much tighter than the API's, on purpose: every model round
re-sends the whole message list, so a base64 image costs its bytes (and its
uncached tokens) once per round for as long as it stays. VisionWindow bounds
what is in context at once, evicting the oldest looks to make room; the byte
budget is per deployment profile (config.PROFILES).
"""

import base64
import hashlib
import io
import re
from typing import Any, List, Optional, Tuple

from core.config import config, logger

# Magic-byte table (checked against the first bytes of every candidate).
_MAGIC: List[tuple] = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
]


def sniff_image_mime(raw: bytes) -> Optional[str]:
    """Identify a real image by magic bytes — never trust the extension."""
    if not raw:
        return None
    for magic, mime in _MAGIC:
        if raw.startswith(magic):
            return mime
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _pixels_ok(img) -> bool:
    """Header-only size gate (Image.open is lazy — nothing is decoded yet).

    The byte caps bound the compressed file, not what it decodes to: a tiny
    PNG can declare ~170M pixels, which Pillow merely warns about and then
    happily decodes to >1 GB (x2 for the RGBA→RGB flatten). On the single
    uvicorn worker that is an OOM for every in-flight run, not just this one.
    """
    w, h = img.size
    if w * h > config.vision_max_pixels:
        logger.warning(f"Image rejected: {w}x{h} exceeds {config.vision_max_pixels} pixels")
        return False
    return True


def encode_image_data_url(raw: bytes, max_edge: Optional[int] = None,
                          b64_cap: Optional[int] = None,
                          never_shrink: bool = False) -> Optional[str]:
    """Decode bytes, normalize, downscale and return a base64 JPEG data URL
    that respects the byte cap (default config.vision_image_b64_max_bytes),
    or None when the image cannot be made to fit (caller tells the model
    instead of failing).

    Quality ladder instead of one-shot: most photos pass on the first rung;
    pathologically detailed ones step down edge+quality before giving up.

    The computer-use loop passes a much smaller cap (screenshots ride EVERY
    CU round) WITH `never_shrink=True`: a desktop screenshot is the coordinate
    canvas the model reads click positions off, so its geometry must stay 1:1
    with the screen. Only the JPEG quality is stepped down; the b64 cap
    becomes a soft target (if even the lowest quality is over, the image is
    returned anyway — the request-body limit is the real hard bound, and a
    full-res screenshot is tens of KB, not MB).
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:  # Pillow missing (test env / fresh checkout) — degrade
        logger.warning("Pillow not installed — vision input disabled")
        return None

    max_edge = max_edge or config.vision_max_edge
    quality = config.vision_jpeg_quality
    cap = b64_cap or config.vision_image_b64_max_bytes
    try:
        img = Image.open(io.BytesIO(raw))
        if not _pixels_ok(img):
            return None
        if img.format == "JPEG" and not never_shrink:
            # Decode straight at (roughly) the target size — JPEG supports
            # scaled decoding, so a 50 MP photo never materializes in full.
            # (never_shrink must decode full-size: the geometry IS the data.)
            img.draft("RGB", (max_edge, max_edge))
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            img = bg
        else:
            img = img.convert("RGB")
        if never_shrink:
            best = None
            for q in (quality, quality - 15, quality - 30, quality - 45):
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=max(30, q), optimize=True)
                best = base64.b64encode(buf.getvalue()).decode()
                if len(best) <= cap:
                    break
            return f"data:image/jpeg;base64,{best}"
        for scale, q in ((1.0, quality), (1.0, quality - 15),
                         (0.75, quality - 15), (0.55, quality - 25)):
            edge = max(256, int(max_edge * scale))
            w, h = img.size
            if max(w, h) > edge:
                ratio = edge / max(w, h)
                img_r = img.resize((max(1, int(w * ratio)), max(1, int(h * ratio))),
                                   Image.LANCZOS)
            else:
                img_r = img
            buf = io.BytesIO()
            img_r.save(buf, format="JPEG", quality=max(35, q), optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode()
            if len(b64) <= cap:
                return f"data:image/jpeg;base64,{b64}"
        return None
    except Exception as e:
        logger.warning(f"Image encode failed: {e}")
        return None


def make_thumbnail(raw: bytes, max_edge: int = 512, quality: int = 70) -> Optional[bytes]:
    """Small JPEG thumbnail for UI chips / share pages (never sent to the
    model). Returns None when the bytes are not a decodable image."""
    try:
        from PIL import Image, ImageOps
        img = Image.open(io.BytesIO(raw))
        if not _pixels_ok(img):
            return None
        img = ImageOps.exif_transpose(img)
        img.thumbnail((max_edge, max_edge), Image.LANCZOS)
        img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue()
    except Exception:
        return None


def image_part(data_url: str) -> dict:
    """OpenAI-compatible image content part."""
    return {"type": "image_url", "image_url": {"url": data_url}}


def _part_url(part: dict) -> str:
    return ((part or {}).get("image_url") or {}).get("url") or ""


class _Entry:
    __slots__ = ("part", "label", "key", "size")

    def __init__(self, part: dict, label: Optional[str], key: str, size: int):
        self.part, self.label, self.key, self.size = part, label, key, size


class VisionWindow:
    """The images one agent loop carries in its message list — a rolling
    window, not a per-turn allowance.

    Every model round re-sends the whole list, so what must be bounded is
    what is in context AT ONCE — DeepSeek's own limits are far above ours;
    the caps are our cost/latency knobs (image tokens never hit the prompt
    cache, and every held image is re-uploaded every round). The old
    per-turn budget only counted down: an image looked at in round 3 kept
    its share for the rest of the turn, and with a 1M window compaction —
    the only refund — almost never fires, so a look-heavy task lost
    `dra-look` for good mid-turn. Now:

      * pinned  — this turn's user-uploaded images. Part of the question,
        never evicted. Capped at the room minus one max-size image (and one
        slot), so uploads can never lock dra-look out.
      * rolling — dra-look images (plus a sub-agent's desktop screenshots),
        FIFO. A new image that would cross the caps evicts the oldest down
        to the LOW watermark (`vision_window_low_ratio` of the rolling room)
        in one batch: an evicted image's message is rewritten, so the
        (cacheable) text after it misses the prompt cache once — one batch
        every few looks beats a near-full re-prefill on every look. Looking at the
        same file (or identical content) again supersedes the older copy at
        once — it is stale by definition.

    An evicted image becomes a text stub naming its path, so the model knows
    what left and can `dra-look` it again — the file is still in the sandbox
    (compress the context, never the world).

    Parts are tracked by identity: `admit`/`pin` take the exact dict that is
    (or will be) placed in the message list.
    """

    def __init__(self, total_bytes: Optional[int] = None,
                 max_images: Optional[int] = None,
                 low_ratio: Optional[float] = None):
        self.max_bytes = config.vision_image_total_b64_max_bytes if total_bytes is None else total_bytes
        self.max_images = config.vision_max_images_per_turn if max_images is None else max_images
        self.low_ratio = config.vision_window_low_ratio if low_ratio is None else low_ratio
        self._pinned: List[Tuple[dict, int]] = []
        self._rolling: List[_Entry] = []

    # ── accounting ──
    @property
    def pinned_bytes(self) -> int:
        return sum(s for _, s in self._pinned)

    @property
    def rolling_bytes(self) -> int:
        return sum(e.size for e in self._rolling)

    @property
    def bytes(self) -> int:
        return self.pinned_bytes + self.rolling_bytes

    @property
    def count(self) -> int:
        return len(self._pinned) + len(self._rolling)

    @property
    def pin_max_bytes(self) -> int:
        """Room for pinned (uploaded) images: everything but one max-size
        image, which stays reserved for dra-look."""
        return max(0, self.max_bytes - min(config.vision_image_b64_max_bytes, self.max_bytes))

    def is_live(self, part: dict) -> bool:
        return (any(p is part for p, _ in self._pinned)
                or any(e.part is part for e in self._rolling))

    # ── pinned ──
    def can_pin(self) -> bool:
        return (len(self._pinned) < self.max_images - 1
                and self.pinned_bytes < self.pin_max_bytes)

    def pin(self, part: dict) -> bool:
        size = len(_part_url(part))
        if (len(self._pinned) + 1 > self.max_images - 1
                or self.pinned_bytes + size > self.pin_max_bytes):
            return False
        self._pinned.append((part, size))
        return True

    # ── rolling ──
    def admit(self, part: dict, label: Optional[str] = None,
              messages: Optional[list] = None) -> Tuple[bool, List[str]]:
        """Add a rolling image, evicting older ones (in `messages`, in place)
        when it would not fit. Returns (attached, evicted labels). Evicted
        parts not yet placed in `messages` (pending in the caller) are simply
        dropped — the caller filters its pending list with `is_live`."""
        url = _part_url(part)
        size = len(url)
        room_b = self.max_bytes - self.pinned_bytes
        room_n = self.max_images - len(self._pinned)
        if size > room_b or room_n < 1:
            return False, []
        key = hashlib.sha1(url.encode()).hexdigest()
        for e in [e for e in self._rolling
                  if e.key == key or (label and e.label == label)]:
            self._drop(e, messages, superseded=True)
        evicted: List[str] = []
        if self.rolling_bytes + size > room_b or len(self._rolling) + 1 > room_n:
            low_b = int(room_b * self.low_ratio)
            low_n = max(1, int(room_n * self.low_ratio))
            while self._rolling and (self.rolling_bytes + size > low_b
                                     or len(self._rolling) + 1 > low_n):
                e = self._rolling[0]
                self._drop(e, messages)
                evicted.append(e.label or "image")
        self._rolling.append(_Entry(part, label, key, size))
        return True, evicted

    def _drop(self, e: _Entry, messages: Optional[list], superseded: bool = False) -> None:
        self._rolling.remove(e)
        if superseded:
            stub = (f"[older view of {e.label} removed — superseded by a newer look]"
                    if e.label else "[duplicate image removed — superseded by a newer copy]")
        else:
            stub = (f"[image removed from context to make room for newer ones: {e.label}"
                    f" — `dra-look {e.label}` again if you need to see it]"
                    if e.label else "[older image removed from context to make room for newer ones]")
        for m in messages or ():
            # the non-streaming loop keeps SDK message objects in the list
            content = m.get("content") if isinstance(m, dict) else None
            if not isinstance(content, list):
                continue
            for i, p in enumerate(content):
                if p is e.part:
                    content[i] = {"type": "text", "text": stub}
                    return

    def resync(self, messages: list) -> None:
        """Forget images that left the message list some other way (context
        compaction folds whole rounds, microcompact strips old images) — they
        no longer cost anything. Call only when nothing is pending."""
        present = set()
        for m in messages:
            content = m.get("content") if isinstance(m, dict) else None
            if isinstance(content, list):
                present.update(id(p) for p in content
                               if isinstance(p, dict) and p.get("type") == "image_url")
        self._pinned = [(p, s) for p, s in self._pinned if id(p) in present]
        self._rolling = [e for e in self._rolling if id(e.part) in present]


def eviction_note(labels: List[str]) -> str:
    """Tool-result disclosure for a batch eviction: the model must not keep
    referring to images it can no longer see."""
    names = list(dict.fromkeys(labels))
    shown = ", ".join(names[:8]) + (f" (+{len(names) - 8} more)" if len(names) > 8 else "")
    return (f"[visual context: {len(labels)} older image(s) removed to make room — {shown}."
            " Re-run dra-look on a file if you need to see it again]")


# Shown in the user text when an uploaded image could not be attached.
VISION_SKIP_NOTE = ("[视觉输入未附加: {name} — 文件过大或上传图片超出视觉预算"
                    " (每轮请求会重发全部图片，上传图片合计上限约 {budget} MB)。"
                    "文件已在 upload/ 中，可用 dra-look 查看]")


_DATA_URL_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+")


def _shrink_data_url(m) -> str:
    return f"<data-url omitted: {len(m.group(0))} chars>"


def redact_data_urls(obj: Any) -> Any:
    """Recursively replace base64 image data URLs with length-preserving
    placeholders — for JSON log dumps (data/turn_logs / sandbox sub-agent logs), so
    a few MB of base64 per image don't get re-written into the log every round."""
    if isinstance(obj, str):
        return _DATA_URL_RE.sub(_shrink_data_url, obj)
    if isinstance(obj, list):
        return [redact_data_urls(v) for v in obj]
    if isinstance(obj, dict):
        return {k: redact_data_urls(v) for k, v in obj.items()}
    return obj


def detect_vision_uploads(safe_prefixed_names, upload_dir: str) -> List[str]:
    """Which of this turn's uploads are real images (host-disk magic sniff).
    Returns the prefixed names; the caller strips the prefix for display.
    Reads only the first 16 bytes — cheap enough to run inline in the
    endpoint (a few small reads of local files)."""
    out = []
    for name in safe_prefixed_names or []:
        try:
            with open(f"{upload_dir.rstrip('/')}/{name}", "rb") as fh:
                head = fh.read(16)
            if sniff_image_mime(head):
                out.append(name)
        except OSError:
            pass
    return out
