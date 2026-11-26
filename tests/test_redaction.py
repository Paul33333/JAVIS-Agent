"""Tests for secret redaction — SecretRedactor variants + the three wiring
points (execute_bash_async, the deliverable uploader's file scrub, _read_todo_raw).
"""

import base64
from dataclasses import dataclass
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.config import REDACTED_MARKER, WITHHELD_MARKER, SecretRedactor

KEY = "sk-0123456789abcdef0123456789abcdef"
KEY2 = "tvly-abcdefghijklmnop"


@pytest.fixture
def redactor():
    return SecretRedactor([KEY, KEY2])


# ── Text redaction: literal + one-step encodings ─────────────────────────

class TestRedactText:
    def test_raw_value_replaced(self, redactor):
        out = redactor.redact(f"DRA_SUBAGENT_API_KEY={KEY}\n")
        assert KEY not in out
        assert REDACTED_MARKER in out

    def test_multiple_occurrences_and_secrets(self, redactor):
        out = redactor.redact(f"{KEY} and {KEY2} and {KEY} again")
        assert KEY not in out and KEY2 not in out
        assert out.count(REDACTED_MARKER) == 3

    def test_echo_base64_trailing_newline(self, redactor):
        # `echo $KEY | base64` encodes the trailing newline echo appends
        encoded = base64.b64encode((KEY + "\n").encode()).decode()
        out = redactor.redact(f"result: {encoded}")
        assert encoded not in out
        assert REDACTED_MARKER in out

    def test_printf_base64_bare(self, redactor):
        encoded = base64.b64encode(KEY.encode()).decode()
        out = redactor.redact(f"result: {encoded}")
        assert encoded not in out
        assert REDACTED_MARKER in out

    def test_hex_lower_and_upper(self, redactor):
        hexed = KEY.encode().hex()
        for variant in (hexed, hexed.upper()):
            out = redactor.redact(f"dump: {variant} end")
            assert variant not in out
            assert REDACTED_MARKER in out

    def test_wrapped_base64_withholds_whole_field(self, redactor):
        # GNU base64 wraps at 76 cols — the variant is split across lines,
        # plain replace can't fire, so the whole field must be withheld.
        encoded = base64.b64encode((KEY + "\n").encode()).decode()
        wrapped = encoded[:20] + "\n" + encoded[20:]
        assert redactor.redact(f"result: {wrapped}") == WITHHELD_MARKER

    def test_wrapped_hex_withholds_whole_field(self, redactor):
        # xxd -p wraps at 60 cols
        hexed = KEY.encode().hex()
        wrapped = hexed[:60] + "\n" + hexed[60:]
        assert redactor.redact(f"{wrapped}") == WITHHELD_MARKER

    def test_raw_key_split_by_fold_withholds(self, redactor):
        # `fold -w10` splits the literal key across lines
        folded = KEY[:10] + "\n" + KEY[10:20] + "\n" + KEY[20:]
        assert redactor.redact(folded) == WITHHELD_MARKER

    def test_short_secret_not_registered(self):
        r = SecretRedactor(["short", ""])
        text = "output mentioning short things"
        assert r.redact(text) == text

    def test_no_secrets_passthrough(self):
        r = SecretRedactor([])
        assert r.redact("anything") == "anything"
        assert r.redact("") == ""

    def test_clean_text_unchanged(self, redactor):
        text = "ordinary tool output, no credentials here"
        assert redactor.redact(text) == text

    def test_comma_joined_tavily_expansion(self):
        k1, k2 = "tvly-key-one-123456", "tvly-key-two-654321"
        joined = f"{k1},{k2}"
        # production registers individual keys AND the joined string
        r = SecretRedactor([k1, k2, joined])
        out = r.redact(f"TAVILY_API_KEYS={joined}")
        assert k1 not in out and k2 not in out
        # base64 of the joined form differs from the individual keys' —
        # must be caught via the joined value's own variants
        encoded = base64.b64encode((joined + "\n").encode()).decode()
        out2 = r.redact(encoded)
        assert encoded not in out2


# ── File-bytes redaction ──────────────────────────────────────────────────

class TestRedactBytes:
    def test_utf8_file(self, redactor):
        out = redactor.redact_bytes(f"# report\nkey: {KEY}\n".encode())
        assert KEY.encode() not in out
        assert REDACTED_MARKER.encode() in out

    def test_gbk_file_ascii_key_caught(self, redactor):
        # byte-level replace is encoding-agnostic for ASCII secrets
        content = f"中文报告 {KEY} 结束".encode("gbk")
        out = redactor.redact_bytes(content)
        assert KEY.encode() not in out
        assert REDACTED_MARKER.encode() in out

    def test_binary_without_key_passthrough(self, redactor):
        content = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
        assert redactor.redact_bytes(content) == content

    def test_binary_containing_key_bytes(self, redactor):
        content = b"\x00\xff" + KEY.encode() + b"\xfe\x00"
        out = redactor.redact_bytes(content)
        assert KEY.encode() not in out

    def test_wrapped_base64_in_file_withheld(self, redactor):
        encoded = base64.b64encode((KEY + "\n").encode()).decode()
        content = (encoded[:30] + "\n" + encoded[30:]).encode()
        assert redactor.redact_bytes(content) == WITHHELD_MARKER.encode()

    def test_empty_passthrough(self, redactor):
        assert redactor.redact_bytes(b"") == b""


# ── Wiring: sandbox_manager + agent_loop integration ─────────────────────

@dataclass
class _CmdResult:
    """asdict()-compatible stand-in for e2b's command result."""
    stdout: str
    stderr: str
    exit_code: int
    error: Optional[str] = None


class TestWiring:
    def test_every_injected_secret_is_registered(self):
        """Drift guard: each secret value in sandbox_envs must be redacted
        by config.redact_secrets — keeps _sandbox_secret_values() in sync
        with SharedSandboxContext.sandbox_envs."""
        from core import config as cfg
        from sandbox import sandbox_manager as sm
        envs = sm.SharedSandboxContext().sandbox_envs
        for env_name in ("TAVILY_API_KEYS", "DRA_SUBAGENT_API_KEY"):
            value = envs[env_name]
            assert value, f"{env_name} empty in test env — fixture broken"
            out = cfg.redact_secrets(f"leak: {value} end")
            assert value not in out, f"{env_name} value not redacted"

    @pytest.mark.asyncio
    async def test_execute_bash_redacts_stdout_and_stderr(self, mock_sandbox):
        from core import config as cfg_mod
        from sandbox import sandbox_manager as sm
        # values injected by the mock_env fixture (conftest) — the active
        # profile's sub-agent key is the one registered as a secret
        subagent_key = cfg_mod.config.models_key[cfg_mod.config.subagent_model_name]
        tavily_key = "tvly-test-key"
        mock_sandbox.commands.run.return_value = _CmdResult(
            stdout=f"the key is {subagent_key}",
            stderr=f"warn: {tavily_key}",
            exit_code=0,
        )
        result = await sm.execute_bash_async(mock_sandbox, "echo $DRA_SUBAGENT_API_KEY")
        assert subagent_key not in result["stdout"]
        assert REDACTED_MARKER in result["stdout"]
        assert tavily_key not in result["stderr"]
        assert result["exit_code"] == 0

    def test_redact_file_content_size_cap(self, monkeypatch):
        from sandbox import sandbox_manager as sm
        r = SecretRedactor([KEY])
        monkeypatch.setattr(sm, "redact_secret_bytes", r.redact_bytes)
        monkeypatch.setattr(sm, "_REDACT_FILE_MAX_BYTES", 64)
        small = f"k={KEY}".encode()
        assert KEY.encode() not in sm._redact_file_content(small)
        oversized = KEY.encode() + b"x" * 100
        # documented boundary: oversized files skip scanning
        assert sm._redact_file_content(oversized) == oversized

    @pytest.mark.asyncio
    async def test_read_todo_redacts_before_truncation(self, monkeypatch, mock_sandbox):
        """A key straddling the 8000-char cut must not leak its prefix —
        redaction has to run before truncation."""
        from agent import agent_loop as al
        r = SecretRedactor([KEY])
        monkeypatch.setattr(al, "redact_secrets", r.redact)

        loop = al.AgentLoop.__new__(al.AgentLoop)
        loop.ctx = MagicMock()
        loop.ctx.ensure_sandbox = AsyncMock(return_value=mock_sandbox)

        run_result = MagicMock()
        run_result.stdout = "x" * 7990 + KEY + "tail"
        mock_sandbox.commands.run.return_value = run_result

        out = await loop._read_todo_raw()
        assert out is not None
        assert len(out) <= 8000
        assert KEY not in out
        assert KEY[:8] not in out  # no prefix survives at the cut


class TestStream:
    """redact_stream: big files, scrubbed as they are copied (javis_handover)."""

    def test_any_chunking_equals_the_whole(self):
        import base64
        import random
        r = SecretRedactor([KEY, KEY + "-longer-tail-value", "another-secret-value-000"])
        body = (b"head " + KEY.encode() + b" mid " + (KEY + "-longer-tail-value").encode() + b"\x00\xff"
                + base64.b64encode(KEY.encode()) + b" " + KEY.encode().hex().encode() + KEY.encode()[:-1] + b" end")
        want = r.redact_bytes(body)
        assert KEY.encode() not in want
        rnd = random.Random(1)
        for _ in range(300):
            parts, i = [], 0
            while i < len(body):
                n = rnd.choice([0, 1, 3, 17, 64, 400])
                parts.append(body[i:i + n])
                i += n
            assert b"".join(r.redact_stream(parts)) == want
        assert b"".join(r.redact_stream([])) == b""
        assert b"".join(SecretRedactor([]).redact_stream([b"a", b"b"])) == b"ab"
