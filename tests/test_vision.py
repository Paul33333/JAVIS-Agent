"""Tests for the native vision pipeline.

Covers: magic-byte sniffing + data-URL encoding (vision.py), user-message
attachment in AgentLoop.prepare, the `__DRA_LOOK__` marker pipeline (the CLI
emits, the loop picks up and attaches), and the sub-agent's own copy of it.
"""

import io
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from agent import vision
from agent.agent_loop import AgentLoop
from agent.vision import (
    VisionWindow,
    detect_vision_uploads,
    encode_image_data_url,
    eviction_note,
    make_thumbnail,
    redact_data_urls,
    sniff_image_mime,
)
from core import config as config_mod
from core.config import config
from sandbox import sandbox_manager
from sandbox.sandbox_manager import attach_image

# ── Helpers ────────────────────────────────────────────────────────────────

def _img_bytes(fmt="PNG", size=(64, 64), color=(255, 0, 0)):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


async def _await(value):
    """Wrap a plain value as an awaitable, for patching async helpers."""
    return value


def _sbx():
    sbx = MagicMock()
    sbx.files.write = MagicMock()
    sbx.files.read = MagicMock()
    return sbx


# ── Sniffing ───────────────────────────────────────────────────────────────

class TestSniff:
    def test_known_formats(self):
        assert sniff_image_mime(_img_bytes("PNG")) == "image/png"
        assert sniff_image_mime(_img_bytes("JPEG")) == "image/jpeg"
        assert sniff_image_mime(_img_bytes("BMP")) == "image/bmp"
        assert sniff_image_mime(_img_bytes("GIF")).startswith("image/gif")
        webp = io.BytesIO()
        Image.new("RGB", (16, 16)).save(webp, format="WEBP")
        assert sniff_image_mime(webp.getvalue()) == "image/webp"

    def test_non_image_and_empty(self):
        assert sniff_image_mime(b"#!/bin/bash\necho hi") is None
        assert sniff_image_mime(b"") is None
        # extension lies, magic wins
        assert sniff_image_mime(b"%PDF-1.7 ....") is None


# ── Encoding ───────────────────────────────────────────────────────────────

class TestEncode:
    def test_returns_jpeg_data_url(self):
        url = encode_image_data_url(_img_bytes("PNG"))
        assert url.startswith("data:image/jpeg;base64,")

    def test_downscales_to_max_edge(self):
        raw = _img_bytes("PNG", size=(4000, 3000))
        url = encode_image_data_url(raw)
        import base64
        img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        assert max(img.size) <= vision.config.vision_max_edge

    def test_respects_per_image_cap(self, monkeypatch):
        # A tiny cap forces the quality ladder; result is either small or None.
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 6000)
        url = encode_image_data_url(_img_bytes("PNG", size=(2000, 2000)))
        assert url is None or len(url) <= 6000

    def test_non_image_returns_none(self):
        assert encode_image_data_url(b"definitely not an image") is None

    def test_thumbnail(self):
        thumb = make_thumbnail(_img_bytes(size=(3000, 2000)))
        assert thumb.startswith(b"\xff\xd8\xff")
        img = Image.open(io.BytesIO(thumb))
        assert max(img.size) <= 512


# ── Vision window ──────────────────────────────────────────────────────────

def _part(tag, size=100):
    """An image part whose data URL is exactly `size` chars, unique by tag."""
    head = f"data:image/jpeg;base64,{tag}"
    return {"type": "image_url", "image_url": {"url": head + "A" * (size - len(head))}}


def _tool_msg(*parts):
    return {"role": "tool", "tool_call_id": "t",
            "content": [{"type": "text", "text": "{}"}, *parts]}


def _live_urls(messages):
    return [p["image_url"]["url"][:40] for m in messages
            if isinstance(m.get("content"), list)
            for p in m["content"] if p.get("type") == "image_url"]


def _texts(messages):
    return [p["text"] for m in messages if isinstance(m.get("content"), list)
            for p in m["content"] if p.get("type") == "text"]


class TestVisionWindow:
    def _fill(self, w, messages, n, size=100, start=0):
        parts = []
        for i in range(start, start + n):
            p = _part(f"p{i}", size)
            ok, ev = w.admit(p, f"img{i}.png", messages)
            assert ok
            messages.append(_tool_msg(p))
            parts.append(p)
        return parts

    def test_never_runs_dry_on_a_long_turn(self, monkeypatch):
        """The old per-turn budget counted down for good: past the cap every
        later dra-look came back "budget exhausted". The window keeps
        admitting — the oldest looks make room."""
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 100)
        w = VisionWindow(total_bytes=1000, max_images=20, low_ratio=0.6)
        msgs = []
        self._fill(w, msgs, 50)
        assert w.bytes <= 1000 and w.count <= 20
        assert _live_urls(msgs)[-1].startswith("data:image/jpeg;base64,p49")

    def test_batch_eviction_down_to_low_watermark(self, monkeypatch):
        """Crossing the cap evicts a BATCH to the low watermark, not one
        image per look: each eviction rewrites an early message and breaks
        the gateway's prefix cache from there on."""
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 100)
        w = VisionWindow(total_bytes=1000, max_images=20, low_ratio=0.6)
        msgs = []
        self._fill(w, msgs, 10)                       # exactly full
        assert w.count == 10
        p = _part("new")
        ok, evicted = w.admit(p, "new.png", msgs)
        assert ok
        # rolling ≤ 600 after admitting → 5 old evicted + the new one = 6
        assert evicted == ["img0.png", "img1.png", "img2.png", "img3.png", "img4.png"]
        assert w.count == 6 and w.bytes == 600
        # the next few looks fit without touching old messages again
        msgs.append(_tool_msg(p))
        for i in range(4):
            ok, ev = w.admit(_part(f"q{i}"), f"q{i}.png", msgs)
            assert ok and ev == []

    def test_count_cap_also_triggers(self):
        w = VisionWindow(total_bytes=10**9, max_images=5, low_ratio=0.6)
        msgs = []
        self._fill(w, msgs, 5)
        ok, ev = w.admit(_part("x"), "x.png", msgs)
        assert ok and len(ev) == 3 and w.count == 3   # low = int(5*0.6) = 3

    def test_evicted_image_becomes_a_stub_naming_the_file(self, monkeypatch):
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 100)
        w = VisionWindow(total_bytes=300, max_images=20, low_ratio=0.5)
        msgs = []
        self._fill(w, msgs, 3)
        w.admit(_part("z"), "z.png", msgs)
        stubs = [t for t in _texts(msgs) if "removed from context" in t]
        assert stubs and "img0.png" in stubs[0] and "dra-look img0.png" in stubs[0]
        # tool_call alignment intact: the message is still a tool message
        assert all(m["role"] == "tool" for m in msgs)

    def test_same_file_supersedes_older_copy_immediately(self):
        w = VisionWindow(total_bytes=10**9, max_images=20)
        msgs = []
        p1 = _part("v1")
        w.admit(p1, "chart.png", msgs)
        msgs.append(_tool_msg(p1))
        ok, ev = w.admit(_part("v2"), "chart.png", msgs)
        assert ok and ev == []                 # not a budget eviction
        assert w.count == 1
        assert any("superseded by a newer look" in t for t in _texts(msgs))

    def test_identical_content_supersedes_even_under_another_name(self):
        w = VisionWindow(total_bytes=10**9, max_images=20)
        msgs = []
        p1 = _part("same")
        w.admit(p1, "a.png", msgs)
        msgs.append(_tool_msg(p1))
        w.admit(_part("same"), "b.png", msgs)
        assert w.count == 1

    def test_uploads_are_pinned_and_never_evicted(self, monkeypatch):
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 100)
        w = VisionWindow(total_bytes=1000, max_images=20)
        up = _part("upload")
        assert w.pin(up)
        msgs = [{"role": "user", "content": [{"type": "text", "text": "q"}, up]}]
        self._fill(w, msgs, 40)
        assert msgs[0]["content"][1] is up
        assert w.is_live(up)

    def test_uploads_leave_room_for_dra_look(self, monkeypatch):
        """Pinned uploads are capped at the room minus one max-size image
        (and one slot) — a big upload batch must not lock dra-look out."""
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 300)
        w = VisionWindow(total_bytes=1000, max_images=4)
        pinned = sum(w.pin(_part(f"u{i}", 300)) for i in range(5))
        assert pinned == 2                      # 600 ≤ 700; a third would be 900
        assert not w.can_pin() or w.pinned_bytes + 300 > w.pin_max_bytes
        ok, _ = w.admit(_part("look", 300), "look.png", [])
        assert ok
        w2 = VisionWindow(total_bytes=10**9, max_images=3)
        assert sum(w2.pin(_part(f"u{i}")) for i in range(5)) == 2   # one slot reserved

    def test_too_large_is_refused_without_evicting(self):
        w = VisionWindow(total_bytes=500, max_images=20)
        msgs = []
        self._fill(w, msgs, 3)
        ok, ev = w.admit(_part("huge", 600), "huge.png", msgs)
        assert not ok and ev == [] and w.count == 3

    def test_pending_parts_evicted_in_the_same_batch(self, monkeypatch):
        """A multi-look command can evict its own earlier (not yet placed)
        images — callers filter their pending list with is_live."""
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 100)
        w = VisionWindow(total_bytes=300, max_images=20, low_ratio=0.5)
        pending = []
        for i in range(4):
            p = _part(f"m{i}")
            assert w.admit(p, f"m{i}.png", [])[0]
            pending.append(p)
        live = [p for p in pending if w.is_live(p)]
        assert live and live[-1] is pending[-1] and len(live) < 4

    def test_resync_forgets_images_compaction_removed(self):
        w = VisionWindow(total_bytes=10**9, max_images=20)
        msgs = []
        self._fill(w, msgs, 5)
        del msgs[:3]                             # compaction folded 3 rounds
        w.resync(msgs)
        assert w.count == 2

    def test_eviction_note_lists_files(self):
        note = eviction_note(["a.png", "b.png", "a.png"])
        assert "3 older image(s)" in note and "a.png, b.png" in note
        assert "dra-look" in note


# ── Redaction ──────────────────────────────────────────────────────────────

class TestRedaction:
    def test_redact_nested(self):
        obj = {"messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "keep"},
                {"type": "image_url",
                 "image_url": {"url": "data:image/jpeg;base64," + "A" * 500}},
            ]},
        ]}
        out = redact_data_urls(obj)
        url = out["messages"][0]["content"][1]["image_url"]["url"]
        assert not url.startswith("data:image")
        assert "data-url omitted" in url
        assert out["messages"][0]["content"][0]["text"] == "keep"

    def test_detect_vision_uploads(self, tmp_path):
        (tmp_path / "ab12cd34_photo.png").write_bytes(_img_bytes())
        (tmp_path / "ab12cd34_notes.txt").write_text("hello")
        found = detect_vision_uploads(
            ["ab12cd34_photo.png", "ab12cd34_notes.txt", "missing.png"],
            str(tmp_path))
        assert found == ["ab12cd34_photo.png"]


# ── AgentLoop: user-message attachment ─────────────────────────────────────

def _patch_ctx(loop):
    loop.ctx.ensure_sandbox = AsyncMock()
    loop.ctx.initialize_workspace = AsyncMock()
    loop.ctx.restore_prior_files = AsyncMock()
    loop.ctx.restore_snapshot = AsyncMock(return_value=True)
    loop.ctx.cleanup = AsyncMock()


HISTORY = [{"role": "system", "content": "sys"}]


class TestUploadAttach:
    def _loop(self, tmp_path, monkeypatch, file_name):
        monkeypatch.setattr(vision.config, "upload_file_path", str(tmp_path) + os.sep)
        loop = AgentLoop("看看这张图", HISTORY, file_name=file_name)
        _patch_ctx(loop)
        return loop

    @pytest.mark.asyncio
    async def test_image_becomes_content_parts(self, tmp_path, monkeypatch):
        (tmp_path / "aa11bb22_chart.png").write_bytes(_img_bytes())
        monkeypatch.setattr("agent.agent_loop.config.upload_file_path", str(tmp_path) + os.sep)
        loop = self._loop(tmp_path, monkeypatch, ["aa11bb22_chart.png"])
        monkeypatch.setattr("agent.agent_loop._cloud_enabled", lambda: False)
        await loop.prepare()
        content = loop.messages[-1]["content"]
        assert isinstance(content, list)
        assert content[0] == {"type": "text", "text": "看看这张图"}
        assert content[1]["type"] == "image_url"
        assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        assert loop.vision.count == 1

    @pytest.mark.asyncio
    async def test_non_image_stays_plain_string(self, tmp_path, monkeypatch):
        (tmp_path / "aa11bb22_data.csv").write_text("a,b\n1,2\n")
        monkeypatch.setattr("agent.agent_loop.config.upload_file_path", str(tmp_path) + os.sep)
        loop = self._loop(tmp_path, monkeypatch, ["aa11bb22_data.csv"])
        monkeypatch.setattr("agent.agent_loop._cloud_enabled", lambda: False)
        await loop.prepare()
        assert loop.messages[-1]["content"] == "看看这张图"
        assert loop.vision.count == 0

    @pytest.mark.asyncio
    async def test_oversized_image_named_in_text_note(self, tmp_path, monkeypatch):
        (tmp_path / "aa11bb22_big.png").write_bytes(_img_bytes(size=(500, 500)))
        monkeypatch.setattr("agent.agent_loop.config.upload_file_path", str(tmp_path) + os.sep)
        loop = self._loop(tmp_path, monkeypatch, ["aa11bb22_big.png"])
        # Pretend the decode cap is tiny → encode skipped, model must be told.
        monkeypatch.setattr(loop, "_encode_upload_for_vision", lambda p: (True, None))
        monkeypatch.setattr("agent.agent_loop._cloud_enabled", lambda: False)
        await loop.prepare()
        content = loop.messages[-1]["content"]
        assert isinstance(content, list) and len(content) == 1
        assert "视觉输入未附加" in content[0]["text"]
        assert "big.png" in content[0]["text"]

    def test_tool_message_content_folds_and_clears(self, tmp_path, monkeypatch):
        """The image rides the tool message its dra-look produced — one message,
        aligned with its tool_call, no synthetic user turn. Live-probe verified
        (2026-09-09): a tool message carrying an image is accepted and read;
        only an `assistant`-role image is a 400."""
        monkeypatch.setattr("agent.agent_loop.config.upload_file_path", str(tmp_path) + os.sep)
        loop = AgentLoop("q", HISTORY)
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}}
        loop._pending_attach_images = [part]
        content = loop._tool_message_content('{"exit_code": 0}')
        assert isinstance(content, list)
        assert content[0] == {"type": "text", "text": '{"exit_code": 0}'}
        assert content[1] is part
        # consumed — the next tool message is a plain string again
        assert loop._tool_message_content("x") == "x"


# ── dra-look: the marker pipeline ──────────────────────────────────────────

def _stat_ok(size, kind="regular file"):
    def fake(sbx, path, envs=None):
        return f"{size}|{kind}"
    return fake


class TestLookMarkers:
    """The CLI is a real command now, so no shell form can be 'unsupported' —
    what has to hold is that markers survive the output plumbing and never
    reach the model."""

    def test_extract_strips_and_returns_payloads_in_order(self):
        from agent.markers import extract_look_markers
        text = ('[image attached: /home/user/a.png]\n'
                '__DRA_LOOK__ {"path": "/home/user/a.png"}\n'
                'noise\n'
                '__DRA_LOOK__ {"path": "/home/user/b.png"}')
        clean, found = extract_look_markers(text)
        assert [m["path"] for m in found] == ["/home/user/a.png", "/home/user/b.png"]
        assert "__DRA_LOOK__" not in clean
        assert "noise" in clean and "[image attached" in clean

    def test_no_marker_is_untouched(self):
        from agent.markers import extract_look_markers
        assert extract_look_markers("plain output") == ("plain output", [])

    def test_malformed_payload_ignored(self):
        from agent.markers import extract_look_markers
        clean, found = extract_look_markers("__DRA_LOOK__ {broken\n")
        assert found == [] and "__DRA_LOOK__" in clean

    def test_usage_and_look_markers_coexist(self):
        from agent.markers import extract_look_markers, extract_usage_markers
        text = ('__DRA_USAGE__ {"total_tokens": 5}\n'
                '__DRA_LOOK__ {"path": "/home/user/a.png"}\n')
        clean, usage = extract_usage_markers(text)
        clean, looks = extract_look_markers(clean)
        assert usage[0]["total_tokens"] == 5
        assert looks[0]["path"] == "/home/user/a.png"
        assert clean == ""


class TestAttachImage:
    @pytest.mark.asyncio
    async def test_traversal_rejected(self):
        for bad in ("/etc/passwd", "../../etc/passwd"):
            part, err = await attach_image(_sbx(), bad)
            assert part is None and "inside /home/user" in err

    @pytest.mark.asyncio
    async def test_missing_file(self, monkeypatch):
        monkeypatch.setattr(sandbox_manager, "_raw_stat",
                            lambda sbx, p, envs=None: _await(""))
        part, err = await attach_image(_sbx(), "nope.png")
        assert part is None and "not a readable file" in err

    @pytest.mark.asyncio
    async def test_non_image_rejected(self, monkeypatch):
        monkeypatch.setattr(sandbox_manager, "_raw_stat",
                            lambda sbx, p, envs=None: _await("20|regular file"))
        sbx = _sbx()
        sbx.files.read = MagicMock(return_value=b"not an image at all")
        part, err = await attach_image(sbx, "fake.png")
        assert part is None and "not a recognized image" in err

    @pytest.mark.asyncio
    async def test_too_large_is_told_to_downscale(self, monkeypatch):
        big = sandbox_manager.config.vision_decode_max_bytes + 1
        monkeypatch.setattr(sandbox_manager, "_raw_stat",
                            lambda sbx, p, envs=None: _await(f"{big}|regular file"))
        part, err = await attach_image(_sbx(), "big.png")
        assert part is None and "too large" in err

    @pytest.mark.asyncio
    async def test_success_returns_image_part(self, monkeypatch):
        raw = _img_bytes()
        monkeypatch.setattr(sandbox_manager, "_raw_stat",
                            lambda sbx, p, envs=None: _await(f"{len(raw)}|regular file"))
        sbx = _sbx()
        sbx.files.read = MagicMock(return_value=raw)
        part, err = await attach_image(sbx, "research/chart.png")
        assert err is None
        assert part["image_url"]["url"].startswith("data:image/jpeg;base64,")

    @pytest.mark.asyncio
    async def test_stat_does_not_go_through_execute_bash_async(self, monkeypatch):
        """The stat must not drag in the workspace scan + OSS upload pass —
        that used to cost two full tree scans per image looked at."""
        called = []
        monkeypatch.setattr(sandbox_manager, "execute_bash_async",
                            lambda *a, **k: called.append(1))
        monkeypatch.setattr(sandbox_manager, "_raw_stat",
                            lambda sbx, p, envs=None: _await(""))
        await attach_image(_sbx(), "x.png")
        assert called == []


class TestLoopPicksUpMarkers:
    def _loop(self, monkeypatch, stdout="", stderr=""):
        from agent import agent_loop as al

        async def fake_bash(sbx, cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 0, "stdout": stdout, "stderr": stderr}

        monkeypatch.setattr(al, "dispatch_bash", fake_bash)
        loop = AgentLoop("q", HISTORY)
        loop.ctx = MagicMock()
        loop.ctx.ensure_sandbox = AsyncMock()
        loop.ctx.sandbox_envs = {}
        return loop

    @pytest.mark.asyncio
    async def test_composed_command_attaches_and_hides_marker(self, monkeypatch):
        """`cd research && dra-look linechart.png` — the exact shape that used
        to burn a tool call on the old grammar."""
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}}
        monkeypatch.setattr("agent.agent_loop.attach_image",
                            AsyncMock(return_value=(part, None)))
        loop = self._loop(monkeypatch,
                          stdout="[image attached: /home/user/research/linechart.png]",
                          stderr='__DRA_LOOK__ {"path": "/home/user/research/linechart.png"}')
        resp = json.loads(await loop.execute_tool("cd research && dra-look linechart.png"))
        assert loop._pending_attach_images == [part]
        assert "__DRA_LOOK__" not in resp["stderr"] and "__DRA_LOOK__" not in resp["stdout"]
        assert "[image attached:" in resp["stdout"]   # the human-readable line stays

    @pytest.mark.asyncio
    async def test_marker_on_stdout_via_redirect(self, monkeypatch):
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}}
        monkeypatch.setattr("agent.agent_loop.attach_image",
                            AsyncMock(return_value=(part, None)))
        loop = self._loop(monkeypatch,
                          stdout='__DRA_LOOK__ {"path": "/home/user/a.png"}')
        await loop.execute_tool("dra-look a.png 2>&1")
        assert len(loop._pending_attach_images) == 1

    @pytest.mark.asyncio
    async def test_marker_survives_stderr_truncation(self, monkeypatch):
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}}
        monkeypatch.setattr("agent.agent_loop.attach_image",
                            AsyncMock(return_value=(part, None)))
        noise = "x" * (config.tool_stderr_max_length + 500)
        loop = self._loop(monkeypatch,
                          stderr=noise + '\n__DRA_LOOK__ {"path": "/home/user/a.png"}')
        resp = json.loads(await loop.execute_tool("dra-look a.png"))
        assert len(loop._pending_attach_images) == 1
        assert "...[truncated]" in resp["stderr"]

    @pytest.mark.asyncio
    async def test_multiple_images_in_one_round_and_dedup(self, monkeypatch):
        attach = AsyncMock(side_effect=lambda sbx, path, envs=None: (_part(path), None))
        monkeypatch.setattr("agent.agent_loop.attach_image", attach)
        loop = self._loop(monkeypatch, stderr=(
            '__DRA_LOOK__ {"path": "/home/user/a.png"}\n'
            '__DRA_LOOK__ {"path": "/home/user/b.png"}\n'
            '__DRA_LOOK__ {"path": "/home/user/a.png"}'))   # same image twice
        await loop.execute_tool("dra-look a.png b.png; dra-look a.png")
        assert len(loop._pending_attach_images) == 2
        assert [c.args[1] for c in attach.await_args_list] == \
            ["/home/user/a.png", "/home/user/b.png"]

    @pytest.mark.asyncio
    async def test_attach_failure_is_reported_to_the_model(self, monkeypatch):
        monkeypatch.setattr("agent.agent_loop.attach_image",
                            AsyncMock(return_value=(None, "/home/user/a.png: not a readable file")))
        loop = self._loop(monkeypatch, stderr='__DRA_LOOK__ {"path": "/home/user/a.png"}')
        resp = json.loads(await loop.execute_tool("dra-look a.png"))
        assert loop._pending_attach_images == []
        assert "not a readable file" in resp["stderr"]

    @pytest.mark.asyncio
    async def test_too_large_image_is_reported(self, monkeypatch):
        monkeypatch.setattr("agent.agent_loop.attach_image",
                            AsyncMock(return_value=(_part("big", 200), None)))
        loop = self._loop(monkeypatch, stderr='__DRA_LOOK__ {"path": "/home/user/big.png"}')
        loop.vision = VisionWindow(total_bytes=150, max_images=20)
        resp = json.loads(await loop.execute_tool("dra-look big.png"))
        assert loop._pending_attach_images == []
        assert "too large for the visual context" in resp["stderr"]

    @pytest.mark.asyncio
    async def test_long_turn_evicts_oldest_look_and_discloses(self, monkeypatch):
        """Production 2026-09-10: 20 images in, then five refused looks at the
        very crops the agent made to read details. Now the oldest looks make
        room (stubbed in place) and the tool result says which."""
        from agent import agent_loop as al
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 100)
        monkeypatch.setattr("agent.agent_loop.attach_image", AsyncMock(
            side_effect=lambda sbx, path, envs=None: (_part(path.rsplit("/", 1)[-1]), None)))
        loop = self._loop(monkeypatch)
        loop.vision = VisionWindow(total_bytes=300, max_images=20, low_ratio=0.5)
        resps = []
        for i in range(4):
            async def fake_bash(sbx, cmd, timeout=600, envs=None, _i=i, **kw):
                return {"exit_code": 0, "stdout": "",
                        "stderr": f'__DRA_LOOK__ {{"path": "/home/user/crops/c{_i}.png"}}'}
            monkeypatch.setattr(al, "dispatch_bash", fake_bash)
            resps.append(json.loads(await loop.execute_tool(f"dra-look crops/c{i}.png")))
            loop.messages.append({"role": "tool", "tool_call_id": str(i),
                                  "content": loop._tool_message_content("{}")})
        assert "visual context" not in resps[2]["stderr"]
        assert "crops/c0.png" in resps[3]["stderr"]
        assert "removed to make room" in resps[3]["stderr"]
        assert _live_urls(loop.messages)[-1].startswith("data:image/jpeg;base64,c3.png")
        # the stub names the workspace-relative path dra-look accepts
        assert any("dra-look crops/c0.png" in t for t in _texts(loop.messages))
        assert all("not attached" not in r["stderr"] for r in resps)

    @pytest.mark.asyncio
    async def test_compaction_resync_refunds_the_window(self, monkeypatch):
        loop = self._loop(monkeypatch)
        p = _part("old")
        loop.vision.admit(p, "old.png", loop.messages)
        loop.messages.append(_tool_msg(p))
        assert loop.vision.count == 1
        loop.messages.pop()                     # folded into a compaction note
        loop._recount_images()
        assert loop.vision.count == 0


# ── Sub-agent CLI: its own in-sandbox dra-look ─────────────────────────────

@pytest.fixture(scope="module")
def sub_cli():
    """The sub-agent CLI is a standalone script that runs inside the sandbox —
    import it by path, the way the sandbox would run it."""
    import importlib.util
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location(
        "dra_subagent_cli", os.path.join(root, "cli_tools", "dra_subagent.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestSubagentVision:
    def test_attach_image_local_success(self, sub_cli, tmp_path, monkeypatch):
        # Paths from a marker resolve under the sandbox workspace root; point it
        # at tmp_path so the test exercises the real path logic.
        monkeypatch.setattr(sub_cli, "WORKSPACE_ROOT", str(tmp_path))
        (tmp_path / "chart.png").write_bytes(_img_bytes())
        part, err = sub_cli.attach_image_local("chart.png")
        assert err is None
        assert part["image_url"]["url"].startswith("data:image/")

    def test_attach_image_local_rejects_traversal_and_non_images(self, sub_cli, tmp_path,
                                                                 monkeypatch):
        monkeypatch.setattr(sub_cli, "WORKSPACE_ROOT", str(tmp_path))
        for bad in ("/etc/passwd", "../outside.png"):
            part, err = sub_cli.attach_image_local(bad)
            assert part is None and "must be inside" in err
        (tmp_path / "notes.txt").write_text("hello")
        part, err = sub_cli.attach_image_local("notes.txt")
        assert part is None and "not a recognized image" in err

    def test_look_markers_are_consumed_not_bubbled(self, sub_cli, monkeypatch):
        """A sub-agent's images stay in its own context: the marker is stripped
        from the output the parent will read, unlike usage which is re-reported."""
        class _R:
            returncode = 0
            stdout = "[image attached: /home/user/a.png]"
            stderr = '__DRA_LOOK__ {"path": "/home/user/a.png"}\nreal stderr'

        monkeypatch.setattr(sub_cli, "_run_shell", lambda *a, **kw: _R())
        res = sub_cli.execute_bash_local("dra-look a.png")
        assert [m["path"] for m in res["_looks"]] == ["/home/user/a.png"]
        assert "__DRA_LOOK__" not in res["stderr"]
        assert "real stderr" in res["stderr"]

    def test_missing_pillow_still_encodes_small_images(self, sub_cli, monkeypatch):
        """Pillow is installed in the sandbox, but dra-look must not hard-depend
        on it: without it, images that already fit the cap go through as-is."""
        real_import = __import__

        def no_pil(name, *a, **kw):
            if name.startswith("PIL"):
                raise ImportError("no PIL")
            return real_import(name, *a, **kw)

        monkeypatch.setattr("builtins.__import__", no_pil)
        url = sub_cli._encode_image_data_url(_img_bytes())
        assert url.startswith("data:image/png;base64,")


# ── Image-token accounting ─────────────────────────────────────────────────

def _acc():
    return {"prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "cached_tokens": 0, "image_tokens": 0}


class TestImageTokens:
    def test_details_shape_folds_image_and_cached(self):
        from agent.markers import fold_usage
        acc = _acc()
        fold_usage(acc, {"prompt_tokens": 400, "completion_tokens": 13,
                         "total_tokens": 413,
                         "prompt_tokens_details": {"cached_tokens": 128,
                                                   "image_tokens": 384}})
        assert acc["image_tokens"] == 384 and acc["cached_tokens"] == 128

    def test_multi_round_accumulates(self):
        from agent.markers import fold_usage
        acc = _acc()
        usage = {"prompt_tokens": 400, "completion_tokens": 10, "total_tokens": 410,
                 "prompt_tokens_details": {"cached_tokens": 0, "image_tokens": 384}}
        fold_usage(acc, usage)
        fold_usage(acc, usage)  # same image re-sent next round
        assert acc["image_tokens"] == 768

    def test_bubbling_subagent_accumulator(self):
        from agent.markers import fold_usage
        acc = _acc()
        fold_usage(acc, {"prompt_tokens": 100, "completion_tokens": 5,
                         "total_tokens": 105, "cached_tokens": 0,
                         "image_tokens": 200})  # sub-agent's resolved total
        assert acc["image_tokens"] == 200

    def test_missing_image_field_is_zero(self):
        """DeepSeek does not break image tokens out today — the counter simply
        stays 0 and the UI omits it."""
        from agent.markers import fold_usage
        acc = _acc()
        fold_usage(acc, {"prompt_tokens": 10, "completion_tokens": 1,
                         "total_tokens": 11, "prompt_tokens_details": None})
        assert acc["image_tokens"] == 0

    def test_gateway_shape_folds_image_and_cached(self):
        from agent.agent_loop import fold_usage
        acc = {"prompt_tokens": 0, "completion_tokens": 0,
               "total_tokens": 0, "cached_tokens": 0, "image_tokens": 0}
        fold_usage(acc, {"prompt_tokens": 400, "completion_tokens": 13,
                         "total_tokens": 413,
                         "prompt_tokens_details": {"cached_tokens": 128,
                                                   "image_tokens": 384}})
        assert acc["image_tokens"] == 384 and acc["cached_tokens"] == 128


# ── Sub-agent CLI: token reporting back to the host ────────────────────────

class TestSubagentUsageMarkers:
    def test_extract_and_strip(self, sub_cli):
        payload = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6,
                   "cached_tokens": 2, "image_tokens": 0}
        text = f"noise\n__DRA_USAGE__ {json.dumps(payload)}\nmore noise"
        clean, found = sub_cli._extract_usage_markers(text)
        assert found == [payload]
        assert "__DRA_USAGE__" not in clean
        assert "noise" in clean and "more noise" in clean

    def test_no_marker_is_untouched(self, sub_cli):
        clean, found = sub_cli._extract_usage_markers("just stderr")
        assert (clean, found) == ("just stderr", [])

    def test_execute_bash_local_extracts_before_truncation(self, sub_cli, monkeypatch, tmp_path):
        """A nested sub-agent's marker must survive the 5000-char stderr trim."""
        monkeypatch.setattr(sub_cli, "SPILL_DIR", str(tmp_path))
        payload = {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10,
                   "cached_tokens": 0, "image_tokens": 0}

        class _R:
            returncode = 0
            stdout = "out"
            stderr = "~" * 6000 + f"\n__DRA_USAGE__ {json.dumps(payload)}\n"

        monkeypatch.setattr(sub_cli, "_run_shell", lambda *a, **kw: _R())
        res = sub_cli.execute_bash_local("dra-subagent child --task x")
        assert res["_usage"] == [payload]
        assert "...[truncated]" in res["stderr"]
        assert res["stderr"].count("~") <= sub_cli.STDERR_MAX
        assert "__DRA_USAGE__" not in res["stderr"]
        # the whole (marker-free) stream was saved and is named in the note
        spilled = list(tmp_path.iterdir())
        assert len(spilled) == 1 and str(spilled[0]) in res["stderr"]
        assert spilled[0].read_text().count("~") == 6000
        assert "__DRA_USAGE__" not in spilled[0].read_text()

    def test_fold_matches_the_host_accumulator(self, sub_cli):
        from agent.markers import fold_usage
        usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5,
                 "prompt_cache_hit_tokens": 1,
                 "prompt_tokens_details": {"image_tokens": 384}}
        host, sub = _acc(), sub_cli._new_usage_acc()
        fold_usage(host, usage)
        sub_cli._fold_usage(sub, usage)
        assert host == sub


# ── Cached-token spellings (regression) ────────────────────────────────────

class TestCachedTokenSpellings:
    """DeepSeek reports its own `prompt_cache_hit_tokens` AND the OpenAI-style
    `prompt_tokens_details.cached_tokens` in the same payload. They name one
    quantity — summing them double-counted every turn (observed in the wild:
    673K cached against a 362K total, which is impossible since cached is a
    subset of prompt)."""

    def test_both_spellings_count_once(self):
        from agent.markers import fold_usage
        acc = _acc()
        fold_usage(acc, {"prompt_tokens": 347187, "completion_tokens": 15410,
                         "total_tokens": 362597,
                         "prompt_cache_hit_tokens": 336640,
                         "prompt_cache_miss_tokens": 10547,
                         "prompt_tokens_details": {"cached_tokens": 336640}})
        assert acc["cached_tokens"] == 336640
        assert acc["cached_tokens"] <= acc["prompt_tokens"] <= acc["total_tokens"]

    def test_either_spelling_alone_still_counts(self):
        from agent.markers import fold_usage
        a, b = _acc(), _acc()
        fold_usage(a, {"prompt_tokens": 100, "total_tokens": 100,
                       "prompt_cache_hit_tokens": 64})
        fold_usage(b, {"prompt_tokens": 100, "total_tokens": 100,
                       "prompt_tokens_details": {"cached_tokens": 64}})
        assert a["cached_tokens"] == b["cached_tokens"] == 64

    def test_rounds_still_accumulate(self):
        """Deduplication is *within* a payload — across rounds they still sum."""
        from agent.markers import fold_usage
        acc = _acc()
        usage = {"prompt_tokens": 100, "total_tokens": 100,
                 "prompt_cache_hit_tokens": 64,
                 "prompt_tokens_details": {"cached_tokens": 64}}
        fold_usage(acc, usage)
        fold_usage(acc, usage)
        assert acc["cached_tokens"] == 128

    def test_image_tokens_deduplicated_the_same_way(self):
        from agent.markers import fold_usage
        acc = _acc()
        fold_usage(acc, {"prompt_tokens": 10, "total_tokens": 10,
                         "image_tokens": 384,
                         "prompt_tokens_details": {"image_tokens": 384}})
        assert acc["image_tokens"] == 384

    def test_subagent_cli_agrees(self, sub_cli):
        from agent.markers import fold_usage
        usage = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105,
                 "prompt_cache_hit_tokens": 64,
                 "prompt_tokens_details": {"cached_tokens": 64, "image_tokens": 384},
                 "image_tokens": 384}
        host, sub = _acc(), sub_cli._new_usage_acc()
        fold_usage(host, usage)
        sub_cli._fold_usage(sub, usage)
        assert host == sub
        assert host["cached_tokens"] == 64 and host["image_tokens"] == 384


# ── The run loop actually attaches it (regression for the delivery shape) ──

class TestLoopAttachesImageToToolMessage:
    @pytest.mark.asyncio
    async def test_nonstream_tool_message_carries_the_image(self, monkeypatch):
        """End-to-end through run_nonstream: the dra-look image must land in the
        tool message for that tool_call — not in a separate user turn, and not
        dropped. Guards the message shape both loops build."""
        from tests.conftest import _make_mock_msg
        part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}}

        async def fake_bash(sbx, cmd, timeout=600, envs=None, **kw):
            # What the real dra-look CLI leaves behind in the sandbox output.
            return {"exit_code": 0,
                    "stdout": "[image attached: /home/user/outputs/chart.png]",
                    "stderr": '__DRA_LOOK__ {"path": "/home/user/outputs/chart.png"}'}

        monkeypatch.setattr("agent.agent_loop.dispatch_bash", fake_bash)
        monkeypatch.setattr("agent.agent_loop.attach_image", AsyncMock(return_value=(part, None)))

        calls = []

        async def create(**kw):
            calls.append(kw)
            resp, choice = MagicMock(), MagicMock()
            resp.usage = None
            if len(calls) == 1:
                tc = MagicMock()
                tc.id, tc.type = "call_1", "function"
                tc.function.name = "execute_bash"
                tc.function.arguments = json.dumps({"command": "dra-look outputs/chart.png"})
                choice.message = _make_mock_msg("assistant", content=None, tool_calls=[tc])
            else:
                choice.message = _make_mock_msg("assistant", content="It is a red chart.")
            resp.choices = [choice]
            return resp

        loop = AgentLoop("看看这张图", HISTORY, model_name=config.model_name)
        loop.aclient = MagicMock()
        loop.aclient.with_options.return_value = loop.aclient
        loop.aclient.chat.completions.create = create
        loop.ctx = MagicMock()          # sandbox_envs is a read-only property
        loop.ctx.ensure_sandbox = AsyncMock()
        loop.ctx.initialize_workspace = AsyncMock()
        loop.ctx.sandbox_envs = {}
        loop.ctx.__aenter__ = AsyncMock(return_value=loop.ctx)
        loop.ctx.__aexit__ = AsyncMock(return_value=False)
        loop.ctx.start_deliverable_uploads = AsyncMock()
        loop.ctx.finish_deliverable_uploads = AsyncMock(return_value=({}, {}))
        loop._finalize_snapshot = AsyncMock()
        loop._prime_todo_baseline = AsyncMock()
        loop._read_todo_if_changed = AsyncMock(return_value=None)
        monkeypatch.setattr("agent.agent_loop.log_call", lambda *a, **k: None)

        await loop.run_nonstream()

        tool_msgs = [m for m in loop.messages
                     if isinstance(m, dict) and m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        content = tool_msgs[0]["content"]
        assert isinstance(content, list), "image must ride the tool message"
        assert content[1] is part
        assert json.loads(content[0]["text"])["exit_code"] == 0
        # …and no synthetic user turn was injected after the tool call
        roles = [m.get("role") for m in loop.messages if isinstance(m, dict)]
        assert roles.count("user") == 1


# ── Budget caps (drift guard) ──────────────────────────────────────────────

class TestVisionCaps:
    def test_count_cap_binds_before_the_byte_budget(self):
        """deepseek profile: 20 images × the per-image cap fit inside the byte
        budget, so `vision_max_images_per_turn` is the knob that actually binds
        and the byte budget only catches pathological cases. Under any profile one
        image always fits."""
        ds = config_mod.PROFILES["deepseek"].vision_total_b64_max_bytes
        assert config.vision_max_images_per_turn * config.vision_image_b64_max_bytes <= ds
        for profile in config_mod.PROFILES.values():
            assert config.vision_image_b64_max_bytes <= profile.vision_total_b64_max_bytes

    def test_within_deepseek_request_limits(self):
        """DeepSeek caps a request at 48 MiB / 600 images / 4096 px per edge once
        15+ images ride along (documented, and probed live at 20 images / 25 MB)."""
        assert config.vision_image_total_b64_max_bytes < 48 * 1024 * 1024
        assert config.vision_max_images_per_turn <= 600
        assert config.vision_max_edge <= 4096

    def test_subagent_cli_caps_match_config(self, sub_cli):
        """The sandbox CLI cannot import config, so it carries its own copies —
        they must not drift, or sub-agents would silently use a different budget."""
        assert sub_cli.VISION_MAX_IMAGES == config.vision_max_images_per_turn
        # per profile: the CLI's default is the deepseek profile's, and the host
        # hands it the active one (sandbox_manager → DRA_SUBAGENT_VISION_TOTAL_B64_MAX)
        assert sub_cli.VISION_TOTAL_B64_MAX == config_mod.PROFILES["deepseek"].vision_total_b64_max_bytes
        from sandbox import sandbox_manager
        envs = sandbox_manager.SharedSandboxContext().sandbox_envs
        assert envs["DRA_SUBAGENT_VISION_TOTAL_B64_MAX"] == str(config.vision_image_total_b64_max_bytes)
        assert sub_cli.VISION_DECODE_MAX_BYTES == config.vision_decode_max_bytes
        assert sub_cli.VISION_MAX_EDGE == config.vision_max_edge
        assert sub_cli.VISION_IMAGE_B64_MAX == config.vision_image_b64_max_bytes
        assert sub_cli.VISION_MAX_PIXELS == config.vision_max_pixels
        assert sub_cli.VISION_WINDOW_LOW_RATIO == config.vision_window_low_ratio

    def test_subagent_window_behaves_like_the_host_window(self, sub_cli, monkeypatch):
        """The CLI's _VisionWindow is a hand-kept copy of vision.VisionWindow:
        one scenario (pin, supersede, batch eviction, refusal, resync) must
        produce identical results in both."""
        monkeypatch.setattr(vision.config, "vision_image_b64_max_bytes", 100)
        monkeypatch.setattr(sub_cli, "VISION_IMAGE_B64_MAX", 100)

        def run(cls):
            w = cls(total_bytes=1000, max_images=8, low_ratio=0.6)
            msgs, trace = [], []
            up = _part("upload")
            trace.append(w.pin(up))
            msgs.append({"role": "user", "content": [{"type": "text", "text": "q"}, up]})
            for i in range(12):
                p = _part(f"x{i % 9}")            # x0..x2 come back → supersede
                ok, ev = w.admit(p, f"f{i % 10}.png", msgs)
                msgs.append(_tool_msg(p))
                trace.append((ok, ev, w.count, w.bytes))
            trace.append(w.admit(_part("huge", 2000), "huge.png", msgs))
            del msgs[1:4]
            w.resync(msgs)
            trace.append((w.count, w.bytes, _texts(msgs)))
            return trace

        assert run(VisionWindow) == run(sub_cli._VisionWindow)


# ── Decompression bombs ────────────────────────────────────────────────────

def _bomb_png(w=15000, h=10000):
    """~150M pixels declared in a PNG of a few hundred KB (mode '1' keeps the
    test's own allocation at ~19 MB)."""
    from PIL import Image
    img = Image.new("1", (w, h))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


class TestDecompressionBomb:
    def test_host_encoders_reject_by_header_without_decoding(self):
        import resource

        from agent.vision import encode_image_data_url, make_thumbnail
        raw = _bomb_png()
        assert len(raw) < 5 * 1024 * 1024  # the byte cap never saw it coming
        peak_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        assert encode_image_data_url(raw) is None
        assert make_thumbnail(raw) is None
        grown = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - peak_before
        # ru_maxrss is bytes on macOS, KiB on Linux — either way far below the
        # ~450 MB+ a full RGB decode of 150M pixels would need.
        assert grown < 200 * 1024 * 1024

    def test_normal_images_still_encode(self):
        from PIL import Image

        from agent.vision import encode_image_data_url
        buf = io.BytesIO()
        Image.new("RGB", (2000, 1500), (200, 30, 30)).save(buf, format="JPEG")
        assert encode_image_data_url(buf.getvalue()).startswith("data:image/jpeg;base64,")

    def test_subagent_encoder_rejects_too(self, sub_cli):
        assert sub_cli._encode_image_data_url(_bomb_png()) is None


# ── Sub-agent time budget ──────────────────────────────────────────────────

class TestSubagentTimeBudget:
    def test_timeout_is_clamped_to_the_max(self, sub_cli, monkeypatch):
        monkeypatch.delenv("DRA_DEADLINE", raising=False)
        now = 1_000_000.0
        assert sub_cli._compute_deadline(3600, now=now) == now + sub_cli.MAX_TIMEOUT
        assert sub_cli._compute_deadline(60, now=now) == now + 60

    def test_nested_subagent_inherits_the_parent_deadline(self, sub_cli, monkeypatch):
        now = 1_000_000.0
        monkeypatch.setenv("DRA_DEADLINE", str(now + 500))
        # A child asking for the full 2100s must stop before its parent does.
        assert sub_cli._compute_deadline(2100, now=now) == now + 500 - sub_cli.NESTED_DEADLINE_MARGIN

    def test_command_timeout_never_runs_past_the_deadline(self, sub_cli):
        import time as _t
        deadline = _t.time() + 100
        assert sub_cli._get_command_timeout("python3 x.py", deadline) <= 100 - sub_cli.COMMAND_DEADLINE_MARGIN
        assert sub_cli._get_command_timeout("dra-subagent a --task b", deadline) <= 100
        assert sub_cli._get_command_timeout("ls") == 600  # no deadline → legacy default

    def test_timeout_kills_the_whole_process_group(self, sub_cli, tmp_path, monkeypatch):
        import subprocess as _sp
        import time as _t
        marker = tmp_path / "grandchild.pid"
        monkeypatch.setattr(sub_cli, "_run_shell", sub_cli._run_shell)  # real one
        # cwd is /home/user in the sandbox — point it somewhere that exists here.
        real_popen = _sp.Popen
        monkeypatch.setattr(sub_cli.subprocess, "Popen",
                            lambda *a, **kw: real_popen(*a, **{**kw, "cwd": str(tmp_path)}))
        res = sub_cli.execute_bash_local(f"sleep 60 & echo $! > {marker}; wait", timeout=1)
        assert res["exit_code"] == -1 and "TIMEOUT" in res["stderr"]
        pid = int(marker.read_text().strip())
        _t.sleep(0.2)
        # The backgrounded grandchild must be gone, not orphaned
        alive = _sp.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
        assert alive == "" or alive.startswith("Z")

    def test_time_out_still_produces_a_summary(self, sub_cli, monkeypatch):
        import time as _t

        import openai

        calls = []

        class _Msg:
            def __init__(self, content, tool_calls=None):
                self.role, self.content, self.tool_calls = "assistant", content, tool_calls

        class _TC:
            id = "t1"

            class function:
                name = "execute_bash"
                arguments = json.dumps({"command": "echo hi"})

        class _Resp:
            def __init__(self, msg):
                self.choices = [type("C", (), {"message": msg})()]
                self.usage = None

        class _Completions:
            def create(self, **kw):
                calls.append(kw)
                if "tools" in kw:
                    return _Resp(_Msg(None, [_TC()]))
                return _Resp(_Msg("Findings so far: X."))

        class _Client:
            def __init__(self, **kw):
                self.chat = type("Ch", (), {"completions": _Completions()})()

        monkeypatch.setattr(openai, "OpenAI", _Client)
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
        # setenv (not delenv) so monkeypatch restores it: run_subagent exports
        # DRA_DEADLINE for its children and would leak it into later tests.
        monkeypatch.setenv("DRA_DEADLINE", "")
        monkeypatch.setattr(sub_cli, "_allocate_work_dir", lambda name: "/tmp/w")
        monkeypatch.setattr(sub_cli, "_read_todo", lambda: "")
        monkeypatch.setattr(sub_cli, "_save_subagent_log", lambda **kw: None)

        def slow_bash(cmd, timeout=600):
            _t.sleep(0.05)
            return {"exit_code": 0, "stdout": "hi", "stderr": ""}
        monkeypatch.setattr(sub_cli, "execute_bash_local", slow_bash)
        monkeypatch.setattr(sub_cli, "COMMAND_DEADLINE_MARGIN", 0)

        result = sub_cli.run_subagent("tester", "task", overall_timeout=1)
        # Regression: a timeout used to return only "Sub-agent timed out after Ns"
        assert "Findings so far: X." in result["result"]
        assert "time budget" in result["result"]
        assert "tools" not in calls[-1]  # the closing call was the summary

    def test_subagent_window_evicts_instead_of_running_dry(self, sub_cli, monkeypatch):
        """Same rolling window in the sandbox loop: a look-heavy sub-agent keeps
        seeing new images, the oldest are stubbed, and it is told which."""
        import openai

        calls = []

        class _Msg:
            def __init__(self, content, tool_calls=None):
                self.role, self.content, self.tool_calls = "assistant", content, tool_calls

        def _tc(i):
            return type("TC", (), {"id": f"t{i}", "function": type("F", (), {
                "name": "execute_bash",
                "arguments": json.dumps({"command": f"dra-look p{i}.png"})})})()

        class _Resp:
            def __init__(self, msg):
                self.choices = [type("C", (), {"message": msg})()]
                self.usage = None

        class _Completions:
            def create(self, **kw):
                calls.append(kw)
                n = len(calls)
                if n <= 5:
                    return _Resp(_Msg(None, [_tc(n - 1)]))
                return _Resp(_Msg("done"))

        class _Client:
            def __init__(self, **kw):
                self.chat = type("Ch", (), {"completions": _Completions()})()

        monkeypatch.setattr(openai, "OpenAI", _Client)
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
        monkeypatch.setenv("DRA_DEADLINE", "")
        monkeypatch.setattr(sub_cli, "_allocate_work_dir", lambda name: "/tmp/w")
        monkeypatch.setattr(sub_cli, "_read_todo", lambda: "")
        monkeypatch.setattr(sub_cli, "_save_subagent_log", lambda **kw: None)
        monkeypatch.setattr(sub_cli, "VISION_IMAGE_B64_MAX", 100)
        monkeypatch.setattr(sub_cli, "VISION_TOTAL_B64_MAX", 300)
        monkeypatch.setattr(sub_cli, "VISION_WINDOW_LOW_RATIO", 0.5)

        def bash(cmd, timeout=600):
            name = cmd.split()[-1]
            return {"exit_code": 0, "stdout": "", "stderr": "",
                    "_looks": [{"path": f"/home/user/{name}"}]}
        monkeypatch.setattr(sub_cli, "execute_bash_local", bash)
        monkeypatch.setattr(sub_cli, "attach_image_local",
                            lambda path: (_part(path.rsplit("/", 1)[-1]), None))

        result = sub_cli.run_subagent("reader", "read pages", overall_timeout=60)
        assert result["result"] == "done"
        msgs = calls[-1]["messages"]
        tool_msgs = [m for m in msgs if m.get("role") == "tool"]
        assert tool_msgs[-1]["content"][1]["image_url"]["url"].startswith(
            "data:image/jpeg;base64,p4.png")
        assert len(_live_urls(msgs)) <= 3
        assert any("dra-look p0.png" in t for t in _texts(msgs))
        all_text = json.dumps([m.get("content") for m in msgs], ensure_ascii=False)
        assert "removed to make room" in all_text
        assert "budget exhausted" not in all_text and "already carrying" not in all_text
