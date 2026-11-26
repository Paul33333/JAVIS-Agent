"""Tests for workspace snapshots — cross-turn sandbox state inheritance.

Covers: snapshot key rotation/GC accounting, the in-sandbox create/restore
scripts, the directory-level workspace summary for the system prompt,
AgentLoop._finalize_snapshot semantics (success persists, failure clears,
failed turns never snapshot — that preserves the pre-turn snapshot for retry),
and the private-bucket ACL/audit layer.
"""

import json
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.agent_loop import AgentLoop
from agent.prompts import get_system_prompt, summarize_workspace
from sandbox import sandbox_manager as sm_paths
from sandbox.sandbox_manager import (
    _snapshot_create_script,
    _snapshot_restore_script,
    rotate_snapshot_keys,
)
from tests.conftest import _make_mock_msg

# ── Key rotation ─────────────────────────────────────────────────────────

class TestRotateSnapshotKeys:
    def test_first_snapshot(self):
        keys, dropped = rotate_snapshot_keys([], "snapshots/c1/1.zip", keep=2)
        assert keys == ["snapshots/c1/1.zip"]
        assert dropped == []

    def test_rotation_drops_oldest(self):
        keys, dropped = rotate_snapshot_keys(["b", "a"], "c", keep=2)
        assert keys == ["c", "b"]
        assert dropped == ["a"]

    def test_duplicate_key_not_repeated(self):
        keys, dropped = rotate_snapshot_keys(["c", "b"], "c", keep=2)
        assert keys == ["c", "b"]
        assert dropped == []


# ── In-sandbox scripts ───────────────────────────────────────────────────

class TestSnapshotScripts:
    def test_create_script_embeds_config(self):
        s = _snapshot_create_script()
        assert s.startswith("python3 - <<'PYEOF'")
        assert s.rstrip().endswith("PYEOF")
        assert "__EXCL_DIRS__" not in s
        assert "__MAX_BYTES__" not in s
        assert "__LIST_MAX__" not in s
        assert '"node_modules"' in s
        # .git must never be excluded — preserving cloned repos as real repos
        # is the point of snapshotting (the file scan can't do this).
        assert '".git"' not in s
        assert '"temp"' not in s  # temp/ is kept too (cheap, sub-agent outputs)

    def test_restore_script_quotes_url_and_restores_modes(self):
        s = _snapshot_restore_script("https://oss/x.zip?sig=a'b", 300)
        # Single quotes in the presigned URL are neutralized before shell quoting
        assert "'https://oss/x.zip?sig=a%27b'" in s
        # Exec bits are restored explicitly (zipfile.extractall drops them)
        assert "chmod" in s
        assert "--max-time 300" in s

    def test_zips_stay_off_the_tmp_tmpfs(self):
        # e2b's /tmp is a tmpfs of half the RAM (489 MB measured 2026-11-17):
        # a snapshot zip past it died with ENOSPC, so any workspace that
        # compressed to more than ~0.5 GB never snapshotted.
        for path in (sm_paths.SNAPSHOT_ZIP_PATH, sm_paths.RESTORE_ZIP_PATH):
            assert not path.startswith("/tmp/") and not path.startswith("/home/user/")
        create = _snapshot_create_script()
        assert f"ZIP_PATH = '{sm_paths.SNAPSHOT_ZIP_PATH}'" in create
        assert not re.search(r"(?<!/var)/tmp/", create)
        upload = sm_paths._snapshot_upload_command("https://b/k", 60)
        assert f"-T {sm_paths.SNAPSHOT_ZIP_PATH} " in upload
        restore = _snapshot_restore_script("https://oss/x.zip", 60)
        assert f"-o {sm_paths.RESTORE_ZIP_PATH} " in restore
        assert not re.search(r"(?<!/var)/tmp/", restore)

    def test_zips_are_removed_on_failure_too(self):
        # A 2 GB zip left on the sandbox's disk would ride along into later
        # state (and a checkpoint of the sandbox).
        upload = sm_paths._snapshot_upload_command("https://b/k", 60)
        assert upload.endswith(f"; rc=$?; rm -f {sm_paths.SNAPSHOT_ZIP_PATH}; exit $rc")
        restore = _snapshot_restore_script("https://oss/x.zip", 60)
        assert f"trap 'rm -f {sm_paths.RESTORE_ZIP_PATH}' EXIT" in restore


class TestSnapshotScriptExecution:
    """Execute the actual in-sandbox scripts locally against a temp workspace —
    string assertions can't prove the Python inside the heredoc runs."""

    @staticmethod
    def _heredoc_body(script: str) -> str:
        return script.split("<<'PYEOF'", 1)[1].rsplit("PYEOF", 1)[0]

    def test_create_caps_the_listing_to_the_newest(self, tmp_path, monkeypatch):
        """`workspace_list_max_files` reaches the in-sandbox script: the
        manifest lists the newest files, the zip and total_files keep all."""
        import os
        import subprocess
        import sys
        import zipfile

        from core.config import config as cfg

        monkeypatch.setattr(cfg, "workspace_list_max_files", 2)
        ws = tmp_path / "ws"
        ws.mkdir()
        for i, name in enumerate(("a.md", "b.md", "c.md")):
            (ws / name).write_text(name)
            os.utime(ws / name, (1_700_000_000 + i, 1_700_000_000 + i))
        zip_path = tmp_path / "snap.zip"
        body = self._heredoc_body(_snapshot_create_script())
        body = body.replace("'/home/user'", repr(str(ws)))
        body = body.replace(repr(sm_paths.SNAPSHOT_ZIP_PATH), repr(str(zip_path)))
        create_py = tmp_path / "create.py"
        create_py.write_text(body)
        out = subprocess.run([sys.executable, str(create_py)], capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        line = next(l for l in out.stdout.splitlines() if l.startswith("SNAPSHOT_MANIFEST_JSON:"))
        manifest = json.loads(line[len("SNAPSHOT_MANIFEST_JSON:"):])
        assert set(manifest["files"]) == {"b.md", "c.md"}
        assert manifest["files_truncated"] is True and manifest["files_total"] == 3
        assert manifest["files_size"] == 12      # all three "x.md" bodies
        assert len(zipfile.ZipFile(zip_path).namelist()) == 3

    def test_create_and_restore_round_trip(self, tmp_path):
        import os
        import subprocess
        import sys
        import zipfile

        ws = tmp_path / "ws"
        (ws / "outputs").mkdir(parents=True)
        (ws / "outputs" / "report.md").write_text("hello")
        run_sh = ws / "outputs" / "run.sh"
        run_sh.write_text("#!/bin/sh\n")
        os.chmod(run_sh, 0o755)
        (ws / "temp").mkdir()
        (ws / "temp" / "scratch.txt").write_text("tmp")
        (ws / "repo" / ".git").mkdir(parents=True)
        (ws / "repo" / ".git" / "HEAD").write_text("ref: refs/heads/main")
        (ws / "repo" / "main.py").write_text("print(1)")
        (ws / "node_modules").mkdir()
        (ws / "node_modules" / "big.js").write_text("x" * 100)
        (ws / "empty_dir").mkdir()

        zip_path = tmp_path / "snap.zip"
        body = self._heredoc_body(_snapshot_create_script())
        body = body.replace("'/home/user'", repr(str(ws)))
        body = body.replace(repr(sm_paths.SNAPSHOT_ZIP_PATH), repr(str(zip_path)))
        create_py = tmp_path / "create.py"
        create_py.write_text(body)

        out = subprocess.run([sys.executable, str(create_py)],
                             capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        lines = [l for l in out.stdout.splitlines()
                 if l.startswith("SNAPSHOT_MANIFEST_JSON:")]
        assert len(lines) == 1, out.stdout
        manifest = json.loads(lines[0][len("SNAPSHOT_MANIFEST_JSON:"):])

        names = set(zipfile.ZipFile(zip_path).namelist())
        assert "outputs/report.md" in names
        assert "temp/scratch.txt" in names            # temp/ kept
        assert "repo/.git/HEAD" in names              # .git zipped…
        assert "node_modules/big.js" not in names     # …caches excluded
        assert "empty_dir/" in names                  # empty dirs survive

        assert "repo/.git/HEAD" not in manifest["files"]  # …but kept out of manifest
        assert "repo/main.py" in manifest["files"]
        assert manifest["git_repos"] == ["repo"]
        mtime, size = manifest["files"]["outputs/report.md"]
        assert size == 5

        # Restore into a fresh dir and verify content + exec bit
        restore_dir = tmp_path / "restored"
        restore_dir.mkdir()
        rbody = self._heredoc_body(_snapshot_restore_script("https://x/y.zip", 60))
        rbody = rbody.replace(repr(sm_paths.RESTORE_ZIP_PATH), repr(str(zip_path)))
        restore_py = tmp_path / "restore.py"
        restore_py.write_text(rbody)

        rout = subprocess.run([sys.executable, str(restore_py)],
                              capture_output=True, text=True, cwd=restore_dir)
        assert rout.returncode == 0, rout.stderr
        assert "RESTORED:" in rout.stdout
        assert (restore_dir / "outputs" / "report.md").read_text() == "hello"
        assert (restore_dir / "repo" / ".git" / "HEAD").exists()
        assert (restore_dir / "empty_dir").is_dir()
        assert os.stat(restore_dir / "outputs" / "run.sh").st_mode & 0o777 == 0o755


# ── Workspace summary (system prompt) ────────────────────────────────────

class TestSummarizeWorkspace:
    def test_small_set_full_list(self):
        m = {"files": {"outputs/a.md": [1.0, 10], "TODO.md": [2.0, 5]}}
        s = summarize_workspace(m)
        assert "- `outputs/a.md`" in s
        assert "- `TODO.md`" in s

    def test_large_set_collapses_dirs(self):
        files = {f"research/f{i}.md": [float(i), 100] for i in range(40)}
        files["TODO.md"] = [1.0, 10]
        files["outputs/report.md"] = [50.0, 500]
        m = {"files": files, "total_files": 42, "total_size": 4200}
        s = summarize_workspace(m)
        assert "42 files" in s
        assert "research/ — 40 files" in s
        # Newest files are the examples; oldest are not listed
        assert "f39.md" in s
        assert "f0.md" not in s
        # outputs/ and TODO.md always listed in full
        assert "outputs/ — 1: report.md" in s
        assert "TODO.md" in s

    def test_git_repo_tagged(self):
        files = {f"vllm/src/f{i}.py": [float(i), 100] for i in range(20)}
        m = {"files": files, "git_repos": ["vllm"], "total_files": 20}
        s = summarize_workspace(m)
        assert "vllm/ — 20 files · git repo" in s

    def test_git_repo_without_manifest_files_still_listed(self):
        files = {f"research/f{i}.md": [float(i), 1] for i in range(20)}
        m = {"files": files, "git_repos": ["somerepo"], "total_files": 20}
        s = summarize_workspace(m)
        assert "somerepo/ — git repo" in s

    def test_legacy_prior_files_without_metadata(self):
        files = {f"data/f{i}.csv": None for i in range(30)}
        m = {"files": files, "total_files": 30}
        s = summarize_workspace(m)
        assert "data/ — 30 files" in s


class TestSystemPromptWithManifest:
    def test_manifest_section(self):
        m = {"files": {f"research/f{i}.md": [float(i), 1] for i in range(30)},
             "total_files": 30}
        prompt = get_system_prompt(workspace_manifest=m)
        assert "Workspace State (restored from prior turns)" in prompt
        assert "30 files" in prompt
        assert "About Prior Conversation History" in prompt

    def test_empty_manifest_adds_no_section(self):
        prompt = get_system_prompt(workspace_manifest={"files": {}})
        assert "Workspace State" not in prompt


# ── AgentLoop snapshot semantics ─────────────────────────────────────────

def _patch_ctx(loop):
    loop.ctx.ensure_sandbox = AsyncMock()
    loop.ctx.initialize_workspace = AsyncMock()
    loop.ctx.restore_prior_files = AsyncMock()
    loop.ctx.restore_snapshot = AsyncMock(return_value=True)
    loop.ctx.cleanup = AsyncMock()
    loop.ctx._sandbox_envs = {}


def _nonstream_answer(mock_client, text):
    msg = _make_mock_msg(role="assistant", content=text)
    resp = MagicMock()
    choice = MagicMock()
    choice.message = msg
    resp.choices = [choice]
    mock_client.chat.completions.create = AsyncMock(return_value=resp)


class TestFinalizeSnapshot:
    @pytest.mark.asyncio
    async def test_success_calls_cb_with_key_and_manifest(self, sample_history):
        cb = AsyncMock()
        loop = AgentLoop("q", sample_history, conversation_id="conv1", snapshot_cb=cb)
        loop.ctx.sbx = MagicMock()
        loop.ctx.snapshot_workspace = AsyncMock(
            return_value={"files": {}, "total_files": 0})
        with patch("agent.agent_loop._cloud_enabled", return_value=True):
            await loop._finalize_snapshot()
        key, manifest = cb.await_args.args
        # The sandbox is kept alive for the whole upload budget first.
        loop.ctx.sbx.set_timeout.assert_called_once()
        assert key.startswith("snapshots/conv1/")
        assert key.endswith(".zip")
        assert manifest["total_files"] == 0

    @pytest.mark.asyncio
    async def test_failure_records_the_turn_as_unsaved(self, sample_history):
        """A failed re-snapshot keeps the older snapshot as the restore point
        and records this turn's files as an overlay (never clears/deletes —
        on 2026-11-07 that lost a whole workspace to one timed-out upload)."""
        cb = AsyncMock()
        loop = AgentLoop("q", sample_history, conversation_id="conv1", snapshot_cb=cb)
        loop.ctx.sbx = MagicMock()
        loop.ctx.snapshot_workspace = AsyncMock(return_value=None)
        loop.files_url = {"outputs/r.md": "https://oss/r.md", "upload/a.pdf": "oss-private://u/a"}
        loop._workspace_files = {"outputs/r.md": [5.0, 7], "TODO.md": [1.0, 1]}
        with patch("agent.agent_loop._cloud_enabled", return_value=True):
            await loop._finalize_snapshot()
        cb.assert_awaited_once_with(None, None, overlay={
            "outputs/r.md": {"url": "https://oss/r.md", "meta": [5.0, 7]},
            "upload/a.pdf": {"url": "oss-private://u/a", "meta": None},
        })

    @pytest.mark.asyncio
    async def test_no_sandbox_no_snapshot(self, sample_history):
        cb = AsyncMock()
        loop = AgentLoop("q", sample_history, conversation_id="conv1", snapshot_cb=cb)
        loop.ctx.snapshot_workspace = AsyncMock()
        with patch("agent.agent_loop._cloud_enabled", return_value=True):
            await loop._finalize_snapshot()
        loop.ctx.snapshot_workspace.assert_not_awaited()
        cb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_conversation_id_no_snapshot(self, sample_history):
        loop = AgentLoop("q", sample_history)
        loop.ctx.snapshot_workspace = AsyncMock()
        with patch("agent.agent_loop._cloud_enabled", return_value=True):
            await loop._finalize_snapshot()
        loop.ctx.snapshot_workspace.assert_not_awaited()


class TestRunSnapshotWiring:
    @pytest.mark.asyncio
    async def test_nonstream_snapshots_on_success(self, mock_sandbox_class,
                                                   mock_async_openai, sample_history):
        _nonstream_answer(mock_async_openai, "Done.")
        loop = AgentLoop("q", sample_history, conversation_id="conv1")
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop._finalize_snapshot = AsyncMock()

        await loop.run_nonstream()
        loop._finalize_snapshot.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_nonstream_no_snapshot_on_model_error(self, mock_sandbox_class,
                                                         mock_async_openai, sample_history):
        """Failed turns keep the pre-turn snapshot intact — that is what a
        retry of the same question must restore."""
        mock_async_openai.chat.completions.create = AsyncMock(
            side_effect=RuntimeError("model down"))
        loop = AgentLoop("q", sample_history, conversation_id="conv1")
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop._finalize_snapshot = AsyncMock()

        await loop.run_nonstream()
        loop._finalize_snapshot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_prepare_snapshot_restore_with_fallback(self, mock_sandbox_class,
                                                           sample_history):
        """Snapshot restore is preferred; on failure fall back to per-file."""
        loop = AgentLoop("q", sample_history,
                         prior_files={"outputs/a.md": "https://oss/a.md"},
                         restore_snapshot_key="snapshots/c1/1.zip")
        _patch_ctx(loop)

        await loop.prepare()
        loop.ctx.restore_snapshot.assert_awaited_once_with("snapshots/c1/1.zip")
        loop.ctx.restore_prior_files.assert_not_awaited()

        # Now the failure path
        loop2 = AgentLoop("q", sample_history,
                          prior_files={"outputs/a.md": "https://oss/a.md"},
                          restore_snapshot_key="snapshots/c1/1.zip")
        _patch_ctx(loop2)
        loop2.ctx.restore_snapshot = AsyncMock(return_value=False)

        await loop2.prepare()
        loop2.ctx.restore_prior_files.assert_awaited_once()


# ── Snapshot object ACL + private-bucket routing ─────────────────────────
#
# The fallback bucket's ACL is public-read: a snapshot object is then only as
# safe as its explicit private ACL. _set_object_private must verify-after-set
# (a no-op set would leave the full workspace anonymously downloadable), and
# the startup audit must re-privatize stragglers and delete only provably-ours
# orphans.

from sandbox import sandbox_manager as sm


class _FakeAcl:
    def __init__(self, acl):
        self.acl = acl


class _FakeObj:
    def __init__(self, key, size=1, last_modified=1_000_000):
        self.key = key
        self.size = size
        self.last_modified = last_modified


class _FakeBucket:
    """objects: {key: (acl, size)}; keys in `stuck` ignore put_object_acl."""

    def __init__(self, objects, stuck=()):
        self.objects = dict(objects)
        self.stuck = set(stuck)
        self.deleted = []

    def put_object_acl(self, key, acl):
        if key not in self.stuck:
            self.objects[key] = (acl, self.objects[key][1])

    def get_object_acl(self, key):
        return _FakeAcl(self.objects.get(key, ("default", 1))[0])

    def delete_object(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)


def _fake_iterator(bucket, prefix=""):
    for key, (acl, size) in list(bucket.objects.items()):
        if key.startswith(prefix):
            yield _FakeObj(key, size)


class TestSetObjectPrivate:
    def test_happy_path(self, monkeypatch):
        b = _FakeBucket({"snapshots/c/1.zip": ("default", 10)})
        monkeypatch.setattr(sm, "_snapshot_bucket", lambda: b)
        sm._set_object_private("snapshots/c/1.zip")
        assert b.get_object_acl("snapshots/c/1.zip").acl == "private"

    def test_noop_set_raises_so_caller_deletes(self, monkeypatch):
        """If the private set doesn't stick, the object must not survive —
        the caller's fail-closed path deletes it."""
        b = _FakeBucket({"snapshots/c/1.zip": ("default", 10)}, stuck={"snapshots/c/1.zip"})
        monkeypatch.setattr(sm, "_snapshot_bucket", lambda: b)
        with pytest.raises(PermissionError):
            sm._set_object_private("snapshots/c/1.zip")


class TestSnapshotAudit:
    OLD = 1_000_000          # last_modified far before the audit started
    NOW = 2_000_000

    @pytest.mark.asyncio
    async def test_reprivates_and_deletes_only_our_orphans(self, monkeypatch):
        b = _FakeBucket({
            "snapshots/a/ok.zip": ("private", 1),      # referenced, private → untouched
            "snapshots/b/pub.zip": ("default", 1),     # referenced, public  → re-privatized
            "snapshots/a/rotated.zip": ("private", 1), # our conv, unreferenced → deleted
            "desktop-snapshots/gone/x.zip": ("default", 1),  # deleted conv, in GC queue → deleted
            "snapshots/other/live.zip": ("default", 1),  # unknown conv (other deployment) → kept, privatized
            "snapshots/g/stuck.zip": ("default", 1),   # referenced, set no-ops → left, logged
            "files/e/f.zip": ("default", 1),           # outside scan prefixes
        }, stuck={"snapshots/g/stuck.zip"})
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(sm, "_snapshot_bucket", lambda: b)
        monkeypatch.setattr(sm.oss2, "ObjectIterator", _fake_iterator)
        monkeypatch.setattr(sm.time, "time", lambda: self.NOW)

        state = {
            "referenced": {"snapshots/a/ok.zip", "snapshots/b/pub.zip", "snapshots/g/stuck.zip"},
            "conversations": {"a", "b", "g"},
            "pending": {"desktop-snapshots/gone/x.zip"},
        }
        deleted = await sm.audit_snapshot_storage(state)

        assert b.get_object_acl("snapshots/b/pub.zip").acl == "private"
        assert b.get_object_acl("snapshots/g/stuck.zip").acl == "default"  # still broken, but loudly logged
        assert set(deleted) == {"snapshots/a/rotated.zip", "desktop-snapshots/gone/x.zip"}
        # "not in MY db" is not ownership — a shared bucket's other tenant
        # keeps its snapshots (but they still must not be public)
        assert "snapshots/other/live.zip" in b.objects
        assert b.get_object_acl("snapshots/other/live.zip").acl == "private"
        assert "snapshots/a/ok.zip" not in b.deleted
        assert "files/e/f.zip" in b.objects  # audit never touches non-snapshot prefixes

    @pytest.mark.asyncio
    async def test_young_orphan_survives(self, monkeypatch):
        """The audit runs in the background while turns run: a snapshot
        uploaded after the DB was read is unreferenced for a moment."""
        b = _FakeBucket({"snapshots/a/new.zip": ("private", 1)})
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(sm, "_snapshot_bucket", lambda: b)
        monkeypatch.setattr(sm.time, "time", lambda: self.NOW)

        def young_iter(bucket, prefix=""):
            for o in _fake_iterator(bucket, prefix):
                o.last_modified = self.NOW - 5
                yield o

        monkeypatch.setattr(sm.oss2, "ObjectIterator", young_iter)
        deleted = await sm.audit_snapshot_storage(
            {"referenced": set(), "conversations": {"a"}, "pending": set()})
        assert deleted == []
        assert "snapshots/a/new.zip" in b.objects

    @pytest.mark.asyncio
    async def test_failed_gc_is_queued_for_the_audit(self, monkeypatch, tmp_path):
        from core import db as db_mod
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "t.db"))
        await db_mod.init_db()
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)

        def fail(key):
            raise RuntimeError("oss down")

        monkeypatch.setattr(sm, "_delete_object", fail)
        assert await sm.delete_snapshot_object("snapshots/z/1.zip") is False
        state = await db_mod.snapshot_audit_state()
        assert "snapshots/z/1.zip" in state["pending"]
        await db_mod.remove_pending_snapshot_gc(["snapshots/z/1.zip"])
        assert (await db_mod.snapshot_audit_state())["pending"] == set()

    @pytest.mark.asyncio
    async def test_skipped_when_cloud_disabled(self, monkeypatch):
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: False)
        called = []

        def boom(*a):
            called.append(1)
            return (0, [], 0)

        monkeypatch.setattr(sm, "_audit_snapshot_storage_blocking", boom)
        assert await sm.audit_snapshot_storage({}) == []
        assert called == []


class TestSnapshotBucketRouting:
    def test_uses_dedicated_bucket_when_configured(self, monkeypatch):
        monkeypatch.setattr(sm.config, "snapshot_bucket_name", "bkt-private")
        assert sm._snapshot_bucket().bucket_name == "bkt-private"

    def test_falls_back_to_main_bucket_when_empty(self, monkeypatch):
        monkeypatch.setattr(sm.config, "snapshot_bucket_name", "")
        assert sm._snapshot_bucket().bucket_name == sm.config.bucket_name

    def test_artifact_bucket_untouched(self, monkeypatch):
        """files/ uploads must keep using the artifacts bucket — only the
        snapshot path routes to the dedicated private bucket."""
        monkeypatch.setattr(sm.config, "snapshot_bucket_name", "bkt-private")
        assert sm._oss_bucket().bucket_name == sm.config.bucket_name


class TestDesktopSnapshotKeys:
    """The desktop machine's browser session is snapshotted independently of
    the code workspace (separate machines, separate key lists)."""

    @pytest.mark.asyncio
    async def test_round_trip_and_reference_union(self, monkeypatch, tmp_path):
        from core import db as db_mod
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "t.db"))
        await db_mod.init_db()
        conv = await db_mod.create_conversation(user_id=None)

        assert await db_mod.get_desktop_snapshot_keys(conv["id"]) == []
        await db_mod.update_conversation_desktop_snapshot(
            conv["id"], json.dumps(["desktop-snapshots/x/1.zip"]))
        assert await db_mod.get_desktop_snapshot_keys(conv["id"]) == \
            ["desktop-snapshots/x/1.zip"]

        await db_mod.update_conversation_snapshot(
            conv["id"], json.dumps(["snapshots/x/9.zip"]), "{}")
        refs = await db_mod.all_referenced_snapshot_keys()
        # The audit's "not an orphan" set spans BOTH columns.
        assert {"desktop-snapshots/x/1.zip", "snapshots/x/9.zip"} <= refs

    @pytest.mark.asyncio
    async def test_deleted_conversation_drops_its_keys(self, monkeypatch, tmp_path):
        from core import db as db_mod
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "t.db"))
        await db_mod.init_db()
        conv = await db_mod.create_conversation(user_id=None)
        await db_mod.update_conversation_desktop_snapshot(
            conv["id"], json.dumps(["desktop-snapshots/x/1.zip"]))
        await db_mod.delete_conversation(conv["id"])
        assert await db_mod.all_referenced_snapshot_keys() == set()
