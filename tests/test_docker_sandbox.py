"""The local Docker code-sandbox backend (DRA_SANDBOX_BACKEND=docker).

No Docker engine is needed: `fake_docker` is a stand-in CLI that records its
arguments and runs `exec` commands on this machine, so the argument shapes,
exit codes, env passing and timeouts are exercised for real. Everything that
would touch /home/user or /usr/local is tested against mocks instead.
"""

import asyncio
import json
import os
import stat
import sys
import textwrap
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from e2b import CommandExitException
from fastapi import HTTPException

from agent.agent_loop import AgentLoop
from sandbox import docker_sandbox as ds

FAKE_DOCKER = textwrap.dedent('''\
    #!{python}
    import json, os, sys
    args = sys.argv[1:]
    with open(os.environ["FAKE_DOCKER_LOG"], "a") as fh:
        fh.write(json.dumps(args) + "\\n")
    cmd = args[0]
    # Containers listed in this file are gone until `run` starts them again.
    gone_file = os.environ["FAKE_DOCKER_GONE"]
    gone = set(open(gone_file).read().split()) if os.path.exists(gone_file) else set()
    if cmd == "run":
        if os.environ.get("FAKE_DOCKER_NO_IMAGE"):
            sys.stderr.write("docker: Error response from daemon: No such image: x\\n")
            sys.exit(125)
        name = args[args.index("--name") + 1]
        open(gone_file, "w").write(" ".join(gone - {{name}}))
        print("0123456789ab")
    elif cmd == "inspect":
        if args[-1] in gone or args[-1] == "gone":
            sys.stderr.write("Error: No such object: x\\n")
            sys.exit(1)
        print("true")
    elif cmd == "image":
        sys.exit(1 if os.environ.get("FAKE_DOCKER_NO_IMAGE") else 0)
    elif cmd == "ps":
        print("aaa\\nbbb")
    elif cmd == "rm":
        pass
    elif cmd == "exec":
        rest = args[1:]
        while rest and rest[0].startswith("-"):
            flag = rest.pop(0)
            if flag in ("-w", "-e", "-u"):
                rest.pop(0)
        name, argv = rest[0], rest[1:]
        if name == "gone" or name in gone:
            sys.stderr.write("Error response from daemon: No such container: gone\\n")
            sys.exit(1)
        if argv[:2] == ["setsid", "-w"]:
            argv = argv[2:]
        if argv[0] == "install":   # the mirrors' mount points: not on this host
            sys.exit(0)
        os.execvp(argv[0], argv)
''')


@pytest.fixture
def docker_on(monkeypatch, tmp_path):
    """Docker backend on, workspaces under tmp_path, the fake CLI in place."""
    exe = tmp_path / "bin" / "docker"
    exe.parent.mkdir()
    exe.write_text(FAKE_DOCKER.format(python=sys.executable))
    exe.chmod(0o755)
    log = tmp_path / "docker.log"
    log.write_text("")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("FAKE_DOCKER_GONE", str(tmp_path / "gone.txt"))
    monkeypatch.setattr(ds.config, "sandbox_backend", "docker")
    monkeypatch.setattr(ds.config, "docker_bin", str(exe))
    monkeypatch.setattr(ds.config, "workspace_root", str(tmp_path / "workspaces"))
    monkeypatch.setattr(ds, "_PID_DIR", str(tmp_path / "pids"))

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()]
    return calls


def _ws(conv="conv1"):
    path = ds.workspace_dir(conv)
    os.makedirs(path, exist_ok=True)
    return path


def _write(root, rel, text="x"):
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write(text)
    return full


# ── Workspace directory helpers ──────────────────────────────────────────

class TestWorkspaceHelpers:
    def test_conversation_id_must_be_a_plain_token(self, docker_on):
        assert ds.workspace_dir("3f2a-b_C9").endswith("/workspaces/3f2a-b_C9")
        for bad in (None, "", "..", "a/b", "../x", "a b", "x" * 81, ".hidden"):
            assert ds.workspace_dir(bad) is None

    def test_file_url_round_trip(self):
        url = ds.file_url("conv1", "outputs/报告 final?.md")
        assert url.startswith("/api/workspace-file/conv1?path=outputs%2F")
        assert ds.parse_file_url(url) == ("conv1", "outputs/报告 final?.md")
        for other in ("https://bucket.oss.com/files/a.md", "/api/workspace-file/", "/api/look-image/c/x",
                      "/api/workspace-file/a/b?path=x", None, 3):
            assert ds.parse_file_url(other) is None

    def test_resolve_file_is_confined_to_the_conversation(self, docker_on, tmp_path):
        root = _ws()
        _write(root, "outputs/a.md")
        other = _write(_ws("conv2"), "secret.txt")
        outside = tmp_path / "host-secret"
        outside.write_text("k")
        os.symlink(outside, os.path.join(root, "link-out"))
        os.symlink(other, os.path.join(root, "link-other"))
        os.symlink(os.path.join(root, "outputs", "a.md"), os.path.join(root, "link-in"))

        assert ds.resolve_file("conv1", "outputs/a.md") == os.path.realpath(os.path.join(root, "outputs/a.md"))
        assert ds.resolve_file("conv1", "link-in")  # a link that stays inside is fine
        for bad in ("../conv2/secret.txt", "/etc/passwd", "outputs/../../conv2/secret.txt", "outputs",
                    "link-out", "link-other", "missing.md", "", "a\\b", "./outputs/a.md"):
            assert ds.resolve_file("conv1", bad) is None, bad
        assert ds.resolve_file("../conv1", "outputs/a.md") is None

    def test_manifest_matches_the_snapshot_shape(self, docker_on, monkeypatch):
        monkeypatch.setattr(ds.config, "snapshot_exclude_dirs", ("node_modules", "__pycache__"))
        root = _ws()
        _write(root, "TODO.md", "plan")
        _write(root, "outputs/r.md", "hello")
        _write(root, "repo/.git/HEAD", "ref")
        _write(root, "repo/main.py", "print(1)")
        _write(root, "repo/node_modules/x.js")
        _write(root, "memories/core.md")
        _write(root, ".bashrc")
        os.symlink("/etc/hosts", os.path.join(root, "outputs", "link"))

        m = ds.build_manifest(root, exclude_root_dirs=("memories",))
        assert set(m["files"]) == {"TODO.md", "outputs/r.md", "repo/main.py"}
        assert m["files"]["outputs/r.md"][1] == 5
        assert m["git_repos"] == ["repo"]
        assert m["total_files"] == 4  # .git/HEAD is counted, not listed
        assert m["local"] is True and m["files_truncated"] is False

    def test_manifest_lists_only_the_newest_files(self, docker_on, monkeypatch):
        monkeypatch.setattr(ds.config, "workspace_list_max_files", 2)
        root = _ws()
        for i, name in enumerate(("a.md", "b.md", "c.md")):
            f = _write(root, name)
            os.utime(f, (1000 + i, 1000 + i))
        m = ds.build_manifest(root)
        assert set(m["files"]) == {"b.md", "c.md"}
        assert m["files_truncated"] is True and m["files_total"] == 3
        assert m["files_size"] == 3      # all three, not just the two listed

    def test_remove_workspace_handles_read_only_mirrors(self, docker_on):
        root = _ws()
        f = _write(root, "skills/a/SKILL.md")
        os.chmod(f, stat.S_IRUSR)
        os.chmod(os.path.dirname(f), stat.S_IRUSR | stat.S_IXUSR)
        assert ds.remove_workspace("conv1") is True
        assert not os.path.exists(root)
        assert ds.remove_workspace("conv1") is False
        assert ds.remove_workspace("../..") is False


# ── DockerSandbox against the fake CLI ───────────────────────────────────

class TestDockerSandbox:
    def test_create_mounts_the_workspace_and_hides_env_values(self, docker_on, monkeypatch):
        monkeypatch.setattr(ds.config, "docker_memory", "4g")
        root = os.path.join(ds.config.workspace_root, "conv1")
        sbx = ds.DockerSandbox.create(root, {"TAVILY_API_KEYS": "tvly-secret"}, 99)
        run = docker_on()[0]
        assert sbx.sandbox_id.startswith("dra-") and os.path.isdir(root)
        assert run[:5] == ["run", "-d", "--rm", "--init", "--pull=never"]
        assert f"{root}:/home/user" in run and run[-3:] == [ds.config.docker_image, "sleep", "99"]
        assert run[run.index("--memory") + 1] == "4g" and "--cpus" not in run
        assert run[run.index("--pids-limit") + 1] == "4096"
        # Names only on the command line (visible in `ps`); values via the env.
        assert "TAVILY_API_KEYS" in run and not any("tvly-secret" in a for a in run)
        # The read-only mirrors are the container's own tmpfs (executable:
        # skills carry scripts), handed to the sandbox user.
        tmpfs = [run[i + 1] for i, a in enumerate(run) if a == "--tmpfs"]
        assert tmpfs == [f"/home/user/{d}:exec,mode=0755" for d in ("project", "memories", "skills")]
        own = docker_on()[1]
        assert own[:4] == ["exec", "-u", "root", sbx.sandbox_id]
        # Read-only until a mirror goes in: an empty writable `memories/`
        # would swallow the agent's writes.
        assert own[4:] == ["install", "-d", "-o", "user", "-g", "user", "-m", "0555",
                           "/home/user/project", "/home/user/memories", "/home/user/skills"]

    def test_pids_limit_is_configurable(self, monkeypatch):
        from core import config as cfg
        monkeypatch.setenv("DRA_DOCKER_PIDS_LIMIT", "0")
        assert cfg.AgentConfig().docker_pids_limit == ""
        monkeypatch.setenv("DRA_DOCKER_PIDS_LIMIT", "512")
        assert cfg.AgentConfig().docker_pids_limit == "512"

    def test_proxy_turn_reaches_the_host_and_trusts_the_ca(self, docker_on):
        root = os.path.join(ds.config.workspace_root, "conv1")
        with patch.object(ds.DockerSandbox, "_trust_ca") as trust:
            ds.DockerSandbox.create(root, {}, 10, proxy_ca=b"PEM")
        run = docker_on()[0]
        assert run[run.index("--add-host") + 1] == "host.docker.internal:host-gateway"
        trust.assert_called_once_with(b"PEM")
        # A CA that cannot be installed must not leave a container behind.
        with patch.object(ds.DockerSandbox, "_trust_ca", side_effect=ds.DockerError("x")), \
             pytest.raises(ds.DockerError):
            ds.DockerSandbox.create(root, {}, 10, proxy_ca=b"PEM")
        assert docker_on()[-1][:2] == ["rm", "-f"]

    def test_missing_image_says_how_to_build_it(self, docker_on, monkeypatch):
        monkeypatch.setenv("FAKE_DOCKER_NO_IMAGE", "1")
        with pytest.raises(ds.DockerError, match="build_docker_sandbox.sh"):
            ds.DockerSandbox.create(os.path.join(ds.config.workspace_root, "c"), {}, 10)
        assert ds.image_available() is False

    def test_missing_cli_is_a_clear_error(self, docker_on, monkeypatch):
        monkeypatch.setattr(ds.config, "docker_bin", "/nonexistent/docker")
        with pytest.raises(ds.DockerError, match="needs a Docker engine"):
            ds.DockerSandbox.create(os.path.join(ds.config.workspace_root, "c"), {}, 10)
        assert ds.sweep_stale() == 0

    def test_run_returns_output_and_passes_env(self, docker_on, tmp_path):
        sbx = ds.DockerSandbox("dra-x", str(tmp_path))
        r = sbx.commands.run('echo "out $MY_VAR"; echo err >&2', envs={"MY_VAR": "v1"}, cwd=str(tmp_path))
        assert (r.exit_code, r.stdout, r.stderr) == (0, "out v1\n", "err\n")
        call = docker_on()[-1]
        assert call[:3] == ["exec", "-w", str(tmp_path)] and call[3:5] == ["-e", "MY_VAR"]
        assert "v1" not in call and call[-1].startswith("echo")

    def test_non_zero_exit_raises_e2bs_exception(self, docker_on, tmp_path):
        sbx = ds.DockerSandbox("dra-x", str(tmp_path))
        with pytest.raises(CommandExitException) as ei:
            sbx.commands.run("echo partial; exit 7")
        assert ei.value.exit_code == 7 and ei.value.stdout == "partial\n"

    def test_dead_container_is_an_engine_error_not_an_exit_code(self, docker_on, tmp_path):
        with pytest.raises(ds.DockerError, match="No such container"):
            ds.DockerSandbox("gone", str(tmp_path)).commands.run("true")

    def test_timeout_raises_and_kills(self, docker_on, tmp_path):
        sbx = ds.DockerSandbox("dra-x", str(tmp_path))
        sbx._kill_session = MagicMock()
        with pytest.raises(TimeoutError, match="timeout"):
            sbx.commands.run("sleep 30", timeout=0.5)
        sbx._kill_session.assert_called_once()

    def test_background_handle_streams_and_can_be_killed(self, docker_on, tmp_path):
        sbx = ds.DockerSandbox("dra-x", str(tmp_path))
        chunks = []
        h = sbx.commands.run("echo a; echo b", background=True, timeout=0)
        assert h.wait(on_stdout=chunks.append).stdout == "a\nb\n" and "".join(chunks) == "a\nb\n"

        sbx._kill_session = MagicMock()
        h2 = sbx.commands.run("sleep 30", background=True, timeout=0)
        h2.kill()
        with pytest.raises(CommandExitException) as ei:
            h2.wait()
        assert ei.value.error == "killed"
        sbx._kill_session.assert_called_once()

    def test_multibyte_output_survives_chunk_boundaries(self, docker_on, tmp_path):
        """A 64 KiB read ends inside a 3-byte character; decoding each chunk
        on its own turned those into U+FFFD (background sub-agent reports,
        the bridge watcher's lines)."""
        sbx = ds.DockerSandbox("dra-x", str(tmp_path))
        cmd = f"{sys.executable} -c \"import sys; sys.stdout.write('\\u4e2d' * 100000)\""
        chunks = []
        r = sbx.commands.run(cmd, background=True, timeout=0).wait(on_stdout=chunks.append)
        assert r.stdout == "\u4e2d" * 100000 and "".join(chunks) == r.stdout

    def test_long_command_goes_in_on_stdin(self, docker_on, tmp_path):
        """One argument holds 128 KiB at most on Linux (in the container too)."""
        sbx = ds.DockerSandbox("dra-x", str(tmp_path))
        body = "y" * 200_000
        r = sbx.commands.run(f"cat > {tmp_path}/big.txt <<'EOF_X'\n{body}\nEOF_X\nwc -c < {tmp_path}/big.txt; cat")
        assert r.stdout.strip() == "200001"       # ran whole; its own stdin is empty
        call = docker_on()[-1]
        assert "-i" in call and all(len(a) < 1000 for a in call)

    def test_files_round_trip(self, docker_on, tmp_path):
        sbx = ds.DockerSandbox("dra-x", str(tmp_path))
        target = str(tmp_path / "deep" / "dir" / "f.txt")
        sbx.files.write(target, "héllo")
        assert sbx.files.read(target) == "héllo"
        assert sbx.files.read(target, format="bytes") == "héllo".encode()
        src = tmp_path / "src.bin"
        src.write_bytes(b"\x00\x01")
        with open(src, "rb") as fh:
            sbx.files.write_files([{"path": str(tmp_path / "b.bin"), "data": fh.read()}])
        with open(src, "rb") as fh:
            sbx.files.write(str(tmp_path / "c.bin"), fh)  # a file object streams in
        assert (tmp_path / "b.bin").read_bytes() == (tmp_path / "c.bin").read_bytes() == b"\x00\x01"
        sbx.files.remove(target)
        with pytest.raises(FileNotFoundError):
            sbx.files.read(target)

    def test_kill_and_sweep(self, docker_on, tmp_path):
        assert ds.DockerSandbox("dra-x", str(tmp_path)).kill() is True
        assert ds.sweep_stale() == 2
        calls = docker_on()
        assert calls[0] == ["rm", "-f", "dra-x"]
        assert calls[1][:3] == ["ps", "-aq", "--filter"] and calls[1][3].startswith("label=dra.owner=")
        assert calls[2] == ["rm", "-f", "aaa", "bbb"]


# ── SharedSandboxContext on the docker backend ───────────────────────────

def _mock_docker_sbx(workspace):
    sbx = ds.DockerSandbox("dra-test", workspace)
    sbx.commands = MagicMock()
    sbx.commands.run.return_value = MagicMock(exit_code=0, stdout="", stderr="")
    sbx.files = MagicMock()
    sbx.kill = MagicMock(return_value=True)
    return sbx


class TestContext:
    @pytest.mark.asyncio
    async def test_ensure_sandbox_uses_docker_and_never_e2b(self, docker_on):
        from sandbox import sandbox_manager as sm
        ctx = sm.SharedSandboxContext()
        ctx.conversation_id = "conv1"
        seen = {}

        def create(workspace, envs, timeout, proxy_ca=None):
            seen.update(workspace=workspace, envs=envs, proxy_ca=proxy_ca)
            return _mock_docker_sbx(workspace)

        # A docker deployment has no e2b keys at all (this raised IndexError once).
        with patch.object(ds.DockerSandbox, "create", side_effect=create), \
             patch.object(sm.config, "e2b_api_keys", []), \
             patch.object(sm, "_create_code_sandbox", side_effect=AssertionError("e2b used")), \
             patch.object(sm.sandbox_secrets, "ensure_secrets", side_effect=AssertionError("e2b secrets")), \
             patch.object(sm.egress_proxy, "register", side_effect=AssertionError("proxy used")):
            sbx = await ctx.ensure_sandbox()
            assert await ctx.ensure_sandbox() is sbx
        assert seen["workspace"] == ds.workspace_dir("conv1")
        # Our own keys ride the env, as in e2b's fail-open path; no rules → no proxy.
        assert seen["envs"]["TAVILY_API_KEYS"] and "TZ" in seen["envs"]
        assert seen["proxy_ca"] is None and "HTTPS_PROXY" not in seen["envs"]
        assert sm.get_sandbox_by_id("dra-test") is sbx
        await ctx.cleanup()
        sbx.kill.assert_called_once()
        assert sm.get_sandbox_by_id("dra-test") is None

    @pytest.mark.asyncio
    async def test_credentials_go_through_the_local_proxy_not_the_container(self, docker_on):
        from sandbox import sandbox_manager as sm
        ctx = sm.SharedSandboxContext()
        ctx.conversation_id = "conv1"
        ctx.extra_network_rules = {"api.x.com": [{"transform": {"headers": {"Authorization": "Bearer SECRET-V"}}}]}
        seen = {}

        def create(workspace, envs, timeout, proxy_ca=None):
            seen.update(envs=envs, proxy_ca=proxy_ca)
            return _mock_docker_sbx(workspace)

        with patch.object(ds.DockerSandbox, "create", side_effect=create), \
             patch.object(sm.egress_proxy, "register",
                          return_value=("tok", {"HTTPS_PROXY": "http://dra:tok@host.docker.internal:1"})) as reg, \
             patch.object(sm.egress_proxy, "ca_cert_pem", return_value=b"PEM"), \
             patch.object(sm.egress_proxy, "unregister") as unreg:
            await ctx.ensure_sandbox()
            # The proxy holds the turn's own dict, so a refreshed header is live.
            assert reg.call_args.args[0] is ctx.extra_network_rules
            assert seen["proxy_ca"] == b"PEM" and seen["envs"]["HTTPS_PROXY"].startswith("http://dra:tok@")
            assert seen["envs"]["REQUESTS_CA_BUNDLE"] == seen["envs"]["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"
            assert not any("SECRET-V" in str(v) for v in seen["envs"].values())
            assert await ctx.set_network_header("api.x.com", "Authorization", "Bearer NEW-V") is True
            await ctx.cleanup()
            unreg.assert_called_once_with("tok")

    @pytest.mark.asyncio
    async def test_a_broken_proxy_does_not_stop_the_turn(self, docker_on):
        from sandbox import sandbox_manager as sm
        ctx = sm.SharedSandboxContext()
        ctx.conversation_id = "conv1"
        ctx.extra_network_rules = {"api.x.com": [{"transform": {"headers": {"Authorization": "Bearer v"}}}]}
        seen = {}

        def create(workspace, envs, timeout, proxy_ca=None):
            seen.update(envs=envs, proxy_ca=proxy_ca)
            return _mock_docker_sbx(workspace)

        with patch.object(ds.DockerSandbox, "create", side_effect=create), \
             patch.object(sm.egress_proxy, "register", side_effect=OSError("no port")):
            await ctx.ensure_sandbox()
        assert seen["proxy_ca"] is None and "HTTPS_PROXY" not in seen["envs"]
        await ctx.cleanup()

    @pytest.mark.asyncio
    async def test_no_conversation_gets_a_throwaway_directory(self, docker_on):
        from sandbox import sandbox_manager as sm
        ctx = sm.SharedSandboxContext()

        def create(workspace, envs, timeout, proxy_ca=None):
            os.makedirs(workspace)
            return _mock_docker_sbx(workspace)

        with patch.object(ds.DockerSandbox, "create", side_effect=create):
            sbx = await ctx.ensure_sandbox()
        assert "/_adhoc/" in sbx.workspace and os.path.isdir(sbx.workspace)
        await ctx.cleanup()
        assert not os.path.exists(sbx.workspace)

    @pytest.mark.asyncio
    async def test_todo_of_an_earlier_turn_is_kept(self, docker_on):
        from sandbox import sandbox_manager as sm
        root = _ws()
        for existing in (False, True):
            if existing:
                _write(root, "TODO.md", "earlier plan")
            ctx = sm.SharedSandboxContext()
            ctx.sbx = sbx = _mock_docker_sbx(root)
            ctx.install_cli_tools = AsyncMock()
            await ctx.initialize_workspace("task")
            wrote = [c.args[0] for c in sbx.files.write.call_args_list]
            assert wrote == ([] if existing else ["/home/user/TODO.md"])

    @pytest.mark.asyncio
    async def test_restore_is_a_no_op(self, docker_on):
        from sandbox import sandbox_manager as sm
        ctx = sm.SharedSandboxContext()
        ctx.sbx = sbx = _mock_docker_sbx(_ws())
        assert await ctx.restore_snapshot("local/conv1/1.zip") is True
        await ctx.restore_prior_files({"outputs/a.md": "https://oss/a.md"}, "conv1")
        sbx.commands.run.assert_not_called()

    @pytest.mark.asyncio
    async def test_snapshot_is_the_directory_listing(self, docker_on):
        from sandbox import sandbox_manager as sm
        root = _ws()
        _write(root, "outputs/r.md")
        _write(root, "skills/s/SKILL.md")
        ctx = sm.SharedSandboxContext()
        ctx.sbx = sbx = _mock_docker_sbx(root)
        ctx.excluded_root_dirs = {"skills"}
        with patch.object(sm, "sign_snapshot_url", side_effect=AssertionError("OSS used")):
            manifest = await ctx.snapshot_workspace("local/conv1/1.zip")
        assert list(manifest["files"]) == ["outputs/r.md"]
        sbx.commands.run.assert_not_called()

    @pytest.mark.asyncio
    async def test_deliverables_are_this_turns_outputs_served_from_disk(self, docker_on):
        from sandbox import sandbox_manager as sm
        root = _ws()
        _write(root, "outputs/old.md", "from an earlier turn")
        _write(root, "outputs/edited.md", "v1")
        ctx = sm.SharedSandboxContext()
        ctx.conversation_id = "conv1"
        ctx.sbx = _mock_docker_sbx(root)
        with patch.object(sm, "file2cloud_async", side_effect=AssertionError("OSS used")):
            await ctx.start_deliverable_uploads()
            assert ctx.uploader is None
            _write(root, "outputs/new.md", "new")
            _write(root, "outputs/edited.md", "v2 is longer")
            _write(root, "research/notes.md", "not a deliverable")
            urls, final = await ctx.finish_deliverable_uploads(5)
        assert urls == {"outputs/new.md": ds.file_url("conv1", "outputs/new.md"),
                        "outputs/edited.md": ds.file_url("conv1", "outputs/edited.md")}
        assert "research/notes.md" in final and "outputs/old.md" in final

    @pytest.mark.asyncio
    async def test_cleanup_leaves_no_mirror_behind(self, docker_on):
        """The mirrors were the container's tmpfs: nothing to delete in the
        workspace, only the empty mount points docker made there — and a
        non-empty one is the workspace's own folder, hidden for the turn."""
        from sandbox import sandbox_manager as sm
        root = _ws()
        os.makedirs(os.path.join(root, "memories"))
        os.makedirs(os.path.join(root, "project"))
        _write(root, "skills/mine.md", "the user's own")
        ctx = sm.SharedSandboxContext()
        ctx.sbx = sbx = _mock_docker_sbx(root)
        ctx.sandbox_id = sbx.sandbox_id
        ctx.excluded_root_dirs = {"memories", "skills"}
        await ctx.cleanup()
        sbx.commands.run.assert_not_called()
        sbx.kill.assert_called_once()
        assert sorted(os.listdir(root)) == ["skills"]

    @pytest.mark.asyncio
    async def test_mirrors_are_emptied_in_place_and_replayed_after_a_revival(self, docker_on):
        from sandbox import sandbox_manager as sm
        ctx = sm.SharedSandboxContext()
        ctx.sbx = sbx = _mock_docker_sbx(_ws())
        sbx.commands.run.return_value = MagicMock(exit_code=0, stdout="MEMORY_MIRROR:ok SKILLS_MIRROR:1", stderr="")
        assert await ctx.install_memory_mirror(b"zip") is True
        assert await ctx.install_skills_mirror(b"zip") is True
        for call in sbx.commands.run.call_args_list:
            cmd = call.args[0]
            # A mount point can be neither moved aside nor removed.
            assert "-mindepth 1 -delete" in cmd and " mv " not in cmd and "rm -rf memories" not in cmd
        assert await ctx.install_mcp_config(b"{}") is True
        assert await ctx.write_memory_file("user", "a.md", "new", b"zip") is True
        assert list(sbx._provision) == ["memory", "skills", "mcp", "memory:user/a.md"]
        sbx.commands.run.reset_mock()
        sbx.files.write.reset_mock()
        for fn in sbx._provision.values():
            fn(sbx)
        assert sbx.commands.run.call_count == 3 and sbx.files.write.call_count == 4

    @pytest.mark.asyncio
    async def test_e2b_mirrors_keep_their_own_reset(self):
        from sandbox import sandbox_manager as sm
        assert "mv memories" in sm._mirror_reset(MagicMock(), "memories", "mv memories x")
        assert "find" not in sm._mirror_reset(MagicMock(), "memories", "mv memories x")

    @pytest.mark.asyncio
    async def test_scan_walks_the_host_directory(self, docker_on):
        from sandbox import sandbox_manager as sm
        root = _ws()
        _write(root, "outputs/a.md", "hello")
        _write(root, ".git/HEAD")
        sbx = _mock_docker_sbx(root)
        files = await sm.scan_files(sbx)
        assert list(files) == ["outputs/a.md"] and files["outputs/a.md"][1] == 5

    @pytest.mark.asyncio
    async def test_local_keys_never_reach_oss(self, docker_on):
        from sandbox import sandbox_manager as sm
        with patch.object(sm, "_cloud_enabled", return_value=True), \
             patch.object(sm, "_delete_object", side_effect=AssertionError("OSS used")):
            assert await sm.delete_snapshot_object("local/conv1/1.zip") is True


# ── Turn end ─────────────────────────────────────────────────────────────

class TestTurnEnd:
    @pytest.mark.asyncio
    async def test_listing_is_recorded_and_no_snapshot_runs(self, docker_on, sample_history):
        cb = AsyncMock()
        loop = AgentLoop("q", sample_history, conversation_id="conv1", snapshot_cb=cb)
        assert loop.ctx.conversation_id == "conv1"
        root = _ws()
        _write(root, "outputs/r.md")
        loop.ctx.sbx = _mock_docker_sbx(root)
        with patch("agent.agent_loop._cloud_enabled", return_value=True):
            assert loop._saves_workspace() is False
            await loop._finalize_snapshot()
        cb.assert_not_awaited()
        await loop._record_local_workspace()
        key, manifest = cb.await_args.args
        assert ds.is_local_key(key) and key.startswith("local/conv1/")
        assert list(manifest["files"]) == ["outputs/r.md"]

    @pytest.mark.asyncio
    async def test_nothing_is_recorded_on_e2b(self, sample_history):
        cb = AsyncMock()
        loop = AgentLoop("q", sample_history, conversation_id="conv1", snapshot_cb=cb)
        loop.ctx.sbx = MagicMock()
        await loop._record_local_workspace()
        cb.assert_not_awaited()


class TestRestoreState:
    CONV_LOCAL = {"snapshot_keys": '["local/c/2.zip"]', "snapshot_manifest": '{"files": {"a": [1, 2]}}'}
    CONV_OSS = {"snapshot_keys": '["snapshots/c/2.zip"]', "snapshot_manifest": '{"files": {"a": [1, 2]}}'}

    def test_local_workspace_is_used_only_by_the_docker_backend(self, docker_on):
        from routers import research
        key, manifest, overlay = research._snapshot_restore_state(self.CONV_LOCAL)
        assert key == "local/c/2.zip" and manifest["files"] and overlay is None
        # An OSS snapshot of the e2b days is not in the directory.
        with patch.object(research, "_cloud_enabled", return_value=True):
            assert research._snapshot_restore_state(self.CONV_OSS) == (None, None, None)

    @pytest.mark.asyncio
    async def test_docker_turn_starts_from_the_directory_as_it_is(self, docker_on):
        """Not from the stored listing: a stopped turn stores none (a stopped
        FIRST turn not even a key), and files may be put there by hand."""
        from routers import research
        conv = {"id": "conv1", "snapshot_keys": "[]", "snapshot_manifest": "{}"}
        assert await research._restore_state(conv) == (None, None, None)   # no directory yet
        root = _ws()
        _write(root, "data/by_hand.csv")
        _write(root, ".local/lib/pkg.py")       # the home's clutter
        _write(root, "skills/x/SKILL.md")       # a mirror a killed backend left
        key, manifest, overlay = await research._restore_state(conv)
        assert ds.is_local_key(key) and overlay is None
        assert list(manifest["files"]) == ["data/by_hand.csv"]
        stored = {**conv, "snapshot_keys": '["local/conv1/2.zip"]', "snapshot_manifest": '{"files": {"old": [1, 2]}}'}
        key, manifest, _ = await research._restore_state(stored)
        assert key == "local/conv1/2.zip" and list(manifest["files"]) == ["data/by_hand.csv"]

    @pytest.mark.asyncio
    async def test_a_turn_holds_the_workspace_from_start_to_cleanup(self, docker_on, monkeypatch):
        """Stop → resend: the stopped run still unwinds (its cleanup removes
        the mirror directories) while the conversation is already free."""
        from routers import research
        from sandbox import workspace_saves
        gate, seen = asyncio.Event(), []

        async def fake_stream_qa(**_kw):
            seen.append(workspace_saves.is_pending("conv1"))
            try:
                await gate.wait()
            finally:
                await asyncio.sleep(0)          # the cleanup
                seen.append(workspace_saves.is_pending("conv1"))
            yield "data: x\n\n"

        monkeypatch.setattr(research, "stream_qa", fake_stream_qa)

        async def drain():
            async for _ in research._stream_with_persistence(
                    user_question="q", history=[], conversation_id="conv1"):
                pass

        task = asyncio.create_task(drain())
        await asyncio.sleep(0.05)
        assert seen == [True]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert seen == [True, True] and not workspace_saves.is_pending("conv1")

    @pytest.mark.asyncio
    async def test_the_panel_lists_the_directory_not_the_stored_listing(self, docker_on, monkeypatch):
        """A stopped or killed turn stores no listing; GET lists the disk."""
        from routers import conversations
        conv = {"id": "conv1", "user_id": "u1", "snapshot_keys": "[]",
                "snapshot_manifest": '{"files": {"stale.md": [1, 2]}}'}
        monkeypatch.setattr(conversations, "get_conversation", AsyncMock(return_value=conv))
        monkeypatch.setattr(conversations, "get_messages", AsyncMock(return_value=[]))
        # No directory yet (a conversation of the e2b days): the stored one stays.
        out = await conversations.get_conversation_endpoint("conv1", current=("u1", "n"))
        assert out["conversation"]["snapshot_manifest"] == conv["snapshot_manifest"]
        root = _ws()
        _write(root, "outputs/half.md")
        os.makedirs(os.path.join(root, "memories"))       # a mount point left behind
        out = await conversations.get_conversation_endpoint("conv1", current=("u1", "n"))
        assert list(json.loads(out["conversation"]["snapshot_manifest"])["files"]) == ["outputs/half.md"]
        os.remove(os.path.join(root, "outputs/half.md"))
        out = await conversations.get_conversation_endpoint("conv1", current=("u1", "n"))
        assert json.loads(out["conversation"]["snapshot_manifest"]) == {}

    def test_e2b_backend_ignores_local_keys(self):
        from routers import research
        with patch.object(research, "_cloud_enabled", return_value=True):
            assert research._snapshot_restore_state(self.CONV_LOCAL) == (None, None, None)
            assert research._snapshot_restore_state(self.CONV_OSS)[0] == "snapshots/c/2.zip"


# ── Serving files from the directory ─────────────────────────────────────

class TestFileEndpoints:
    @pytest.mark.asyncio
    async def test_workspace_file_is_read_from_disk_redacted(self, docker_on, monkeypatch):
        from routers import files
        root = _ws()
        _write(root, "outputs/r.md", "key=tvly-test-key-001 ok")
        monkeypatch.setattr(files, "_owned_conversation", AsyncMock(return_value={"id": "conv1"}))
        monkeypatch.setattr(files, "redact_secret_bytes", lambda b: b.replace(b"tvly-test-key-001", b"[R]"))
        resp = await files.workspace_file("conv1", path="outputs/r.md", download=False, current=("u1", "n"))
        assert resp.body == b"key=[R] ok"
        with pytest.raises(HTTPException) as ei:
            await files.workspace_file("conv1", path="outputs/nope.md", download=False, current=("u1", "n"))
        assert ei.value.status_code == 404

    @pytest.mark.asyncio
    async def test_ownership_is_checked_before_the_disk(self, docker_on, monkeypatch):
        from routers import files
        _write(_ws(), "outputs/r.md")
        monkeypatch.setattr(files, "get_conversation", AsyncMock(return_value={"id": "conv1", "user_id": "other"}))
        with pytest.raises(HTTPException) as ei:
            await files.workspace_file("conv1", path="outputs/r.md", download=False, current=("u1", "n"))
        assert ei.value.status_code == 404

    @pytest.mark.asyncio
    async def test_file_over_the_scrub_cap_is_streamed_from_disk(self, docker_on, monkeypatch):
        """It is already on this machine: no size limit, no copy in memory."""
        from fastapi.responses import FileResponse

        from routers import files
        _write(_ws(), "outputs/big.bin", "x" * 50)
        monkeypatch.setattr(files, "_REDACT_FILE_MAX_BYTES", 10)
        monkeypatch.setattr(files.config, "workspace_file_max_bytes", 10)
        monkeypatch.setattr(files, "_owned_conversation", AsyncMock(return_value={"id": "conv1"}))
        full = files._read_local_file("conv1", "outputs/big.bin")
        assert full == os.path.realpath(os.path.join(_ws(), "outputs/big.bin"))
        resp = await files.workspace_file("conv1", path="outputs/big.bin", download=True, current=("u1", "n"))
        assert isinstance(resp, FileResponse) and resp.path == full
        assert "attachment" in resp.headers["content-disposition"]

    def test_archive_skips_caches_and_links(self, docker_on, tmp_path, monkeypatch):
        from routers import files
        monkeypatch.setattr(files.config, "snapshot_exclude_dirs", ("node_modules",))
        root = _ws()
        script = _write(root, "run.sh", "#!/bin/sh")
        os.chmod(script, 0o755)
        _write(root, "outputs/r.md", "hello")
        _write(root, "node_modules/x.js")
        _write(root, "memories/old-mirror.md")      # a mirror name: never content
        _write(root, "src/memories/kept.md")        # deeper down it is
        os.symlink("/etc/hosts", os.path.join(root, "hosts"))
        os.symlink("/etc", os.path.join(root, "etc-dir"))
        dst = str(tmp_path / "ws.zip")
        files._build_local_archive(root, dst)
        with zipfile.ZipFile(dst) as zf:
            assert sorted(zf.namelist()) == ["outputs/r.md", "run.sh", "src/memories/kept.md"]
            assert (zf.getinfo("run.sh").external_attr >> 16) & 0o111  # exec bit kept
        monkeypatch.setattr(files.config, "workspace_archive_max_bytes", 3)
        with pytest.raises(HTTPException) as ei:
            files._build_local_archive(root, dst)
        assert ei.value.status_code == 413

    @pytest.mark.asyncio
    async def test_download_all_reads_local_deliverables(self, docker_on, monkeypatch):
        from routers import files
        _write(_ws(), "outputs/r.md", "hello")
        monkeypatch.setattr(files, "_owned_conversation", AsyncMock(return_value={"id": "conv1"}))
        monkeypatch.setattr(files, "_assert_fetchable", MagicMock(side_effect=AssertionError("fetched")))
        req = files.DownloadAllRequest(files={"r.md": ds.file_url("conv1", "outputs/r.md")})
        resp = await files.download_all(req, current=("u1", "n"))
        with open(resp.path, "rb") as fh:
            body = fh.read()
        os.remove(resp.path)
        import io
        with zipfile.ZipFile(io.BytesIO(body)) as zf:
            assert zf.read("r.md") == b"hello"

    @staticmethod
    def _req(origin=None, peer="127.0.0.1"):
        req = MagicMock()
        req.headers = {"origin": origin} if origin else {}
        req.client = MagicMock(host=peer)
        return req

    @pytest.mark.asyncio
    async def test_workspace_open_shows_the_owned_directory(self, docker_on, monkeypatch):
        from routers import files
        root = _ws()
        _write(root, "outputs/r.md", "hello")
        monkeypatch.setattr(files, "_owned_conversation", AsyncMock(return_value={"id": "conv1"}))
        monkeypatch.setattr(files, "adopt_cloud_workspace", AsyncMock())
        monkeypatch.setattr(ds, "folder_opener", lambda: "finder")
        run = MagicMock()
        monkeypatch.setattr(ds.subprocess, "run", run)
        out = await files.workspace_open("conv1", self._req("http://localhost:7860"), current=("u1", "n"))
        assert out == {"ok": True}
        # One argv item, the server-derived directory, no shell.
        assert run.call_args.args[0] == ["open", root]
        assert "shell" not in run.call_args.kwargs

    @pytest.mark.asyncio
    async def test_workspace_open_refuses_a_page_on_another_machine(self, docker_on, monkeypatch):
        from routers import files
        _ws()
        monkeypatch.setattr(files, "_owned_conversation", AsyncMock(return_value={"id": "conv1"}))
        monkeypatch.setattr(ds, "folder_opener", lambda: "finder")
        run = MagicMock()
        monkeypatch.setattr(ds.subprocess, "run", run)
        for req in (self._req("http://192.168.1.20:7860"),    # a phone on the LAN, via the dev proxy
                    self._req(None, peer="192.168.1.20")):     # a non-browser client elsewhere
            with pytest.raises(HTTPException) as ei:
                await files.workspace_open("conv1", req, current=("u1", "n"))
            assert ei.value.status_code == 403
        assert files._from_this_machine(self._req("http://[::1]:7860"))
        assert files._from_this_machine(self._req(None, peer="127.0.0.1"))
        run.assert_not_called()

    @pytest.mark.asyncio
    async def test_workspace_open_needs_docker_an_opener_and_ownership(self, docker_on, monkeypatch):
        from routers import files
        _ws()
        monkeypatch.setattr(ds, "folder_opener", lambda: None)            # headless host
        with pytest.raises(HTTPException) as ei:
            await files.workspace_open("conv1", self._req("http://localhost"), current=("u1", "n"))
        assert ei.value.status_code == 404
        monkeypatch.setattr(ds, "folder_opener", lambda: "finder")
        monkeypatch.setattr(files, "_owned_conversation",
                            AsyncMock(side_effect=HTTPException(status_code=404)))
        with pytest.raises(HTTPException) as ei:
            await files.workspace_open("conv1", self._req("http://localhost"), current=("u2", "n"))
        assert ei.value.status_code == 404
        monkeypatch.setattr(ds.config, "sandbox_backend", "e2b")
        with pytest.raises(HTTPException) as ei:
            await files.workspace_open("conv1", self._req("http://localhost"), current=("u1", "n"))
        assert ei.value.status_code == 404

    def test_folder_opener_by_platform(self, monkeypatch):
        monkeypatch.setattr(ds.sys, "platform", "darwin")
        assert ds.folder_opener() == "finder"
        monkeypatch.setattr(ds.sys, "platform", "linux")
        monkeypatch.setattr(ds.shutil, "which", lambda name: "/usr/bin/xdg-open")
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        assert ds.folder_opener() is None                   # a headless server
        monkeypatch.setenv("DISPLAY", ":0")
        assert ds.folder_opener() == "files"

    def test_project_copy_reads_the_local_output(self, docker_on):
        from routers import projects
        _write(_ws(), "outputs/r.md", "hello")
        url = ds.file_url("conv1", "outputs/r.md")
        assert projects._output_size(url) == 5
        assert projects._read_output_bytes(url, 100) == b"hello"
        with pytest.raises(projects._OutputTooLarge):
            projects._read_output_bytes(url, 2)
        with pytest.raises(FileNotFoundError):
            projects._read_output_bytes(ds.file_url("conv1", "../conv2/x"), 100)


# ── Config ───────────────────────────────────────────────────────────────

class TestConfig:
    def test_backend_defaults_to_e2b_and_rejects_typos(self, monkeypatch):
        from core import config as cfg
        monkeypatch.delenv("DRA_SANDBOX_BACKEND", raising=False)
        assert cfg.AgentConfig().sandbox_backend == "e2b"
        monkeypatch.setenv("DRA_SANDBOX_BACKEND", "Docker")
        assert cfg.AgentConfig().sandbox_backend == "docker"
        monkeypatch.setenv("DRA_SANDBOX_BACKEND", "podman")
        with pytest.raises(ValueError):
            cfg.AgentConfig()
        # conftest reloads config in its teardown, before monkeypatch undoes this.
        monkeypatch.setenv("DRA_SANDBOX_BACKEND", "e2b")

    def test_computer_use_needs_e2b_keys_on_docker(self, monkeypatch):
        from core import config as cfg
        monkeypatch.setenv("DRA_SANDBOX_BACKEND", "docker")
        assert cfg.AgentConfig().computer_use_enabled is True  # conftest supplies e2b keys
        monkeypatch.setenv("e2b_api_keys", "")
        assert cfg.AgentConfig().computer_use_enabled is False
        monkeypatch.setenv("DRA_SANDBOX_BACKEND", "e2b")
        assert cfg.AgentConfig().computer_use_enabled is True


# ── A container that is gone comes back on the same workspace ────────────

def _gone(*names):
    with open(os.environ["FAKE_DOCKER_GONE"], "w") as fh:
        fh.write(" ".join(names))


class TestRevival:
    def _sbx(self, tmp_path):
        sbx = ds.DockerSandbox.create(str(tmp_path / "ws"), {"K": "v"}, 60)
        replayed = []
        sbx.on_revive("cli", lambda s: replayed.append("cli"))
        sbx.on_revive("mcp", lambda s: replayed.append("mcp"))
        return sbx, replayed

    def test_a_command_refused_because_the_container_is_gone_runs_after_a_revival(self, docker_on, tmp_path):
        """Docker restarted, OOM, or the container's `sleep` ran out mid-turn:
        the command never started, so it runs once more — in the same
        container name every holder of the object knows."""
        sbx, replayed = self._sbx(tmp_path)
        first_run = docker_on()[0]
        _gone(sbx.sandbox_id)
        r = sbx.commands.run("echo hi")
        assert (r.stdout, r.stderr) == ("hi\n", "")
        assert replayed == ["cli", "mcp"]
        runs = [c for c in docker_on() if c[0] == "run"]
        assert len(runs) == 2 and runs[1] == first_run          # same name, mounts, env names
        # What was lost is told once, and only to whoever asks for it.
        assert sbx.take_note().startswith("[sandbox] The container had stopped")
        assert sbx.take_note() is None

    @pytest.mark.asyncio
    async def test_the_model_hears_of_a_revival_not_an_internal_command(self, docker_on, tmp_path):
        """Measured live: the bridge watcher revived the container first and
        an internal command took the note; the model never saw it."""
        from sandbox import sandbox_manager as sm
        sbx, _ = self._sbx(tmp_path)
        _gone(sbx.sandbox_id)
        sbx.commands.run("true")                    # an internal command revives it
        with patch.object(sm, "scan_files", AsyncMock(return_value={})):
            r = await sm.execute_bash_async(sbx, "exit 3")
            assert r["exit_code"] == 3 and r["stderr"].startswith("[sandbox] The container had stopped")
            assert (await sm.execute_bash_async(sbx, "echo ok"))["stderr"] == ""

    def test_a_command_killed_with_its_container_says_so(self, docker_on, tmp_path):
        sbx, _ = self._sbx(tmp_path)
        sbx._alive = lambda: False   # the container went with the command
        with pytest.raises(CommandExitException) as ei:
            sbx.commands._run_once("exit 137", None, None, None, None, None, None, 10)
        assert ei.value.exit_code == 137 and ei.value.stderr.startswith("[sandbox] The container stopped while")
        assert sbx._suspect

    def test_a_background_command_marks_it_and_the_next_command_revives(self, docker_on, tmp_path):
        sbx, replayed = self._sbx(tmp_path)
        _gone(sbx.sandbox_id)
        h = sbx.commands.run("echo bg", background=True, timeout=0)
        with pytest.raises(ds.DockerError, match="No such container"):
            h.wait()
        assert sbx._suspect and replayed == []
        assert sbx.commands.run("echo fg").stdout == "fg\n" and replayed == ["cli", "mcp"]

    def test_files_come_back_too(self, docker_on, tmp_path):
        sbx, replayed = self._sbx(tmp_path)
        _gone(sbx.sandbox_id)
        target = str(tmp_path / "f.txt")
        sbx.files.write(target, "x")
        assert open(target).read() == "x" and replayed == ["cli", "mcp"]

    def test_a_killed_sandbox_stays_dead(self, docker_on, tmp_path):
        sbx, replayed = self._sbx(tmp_path)
        sbx.kill()
        _gone(sbx.sandbox_id)
        with pytest.raises(ds.DockerError):
            sbx.commands.run("true")
        assert replayed == [] and sum(c[0] == "run" for c in docker_on()) == 1

    def test_a_running_container_is_not_restarted(self, docker_on, tmp_path):
        """Another thread already brought it back (or it never left)."""
        sbx, replayed = self._sbx(tmp_path)
        sbx._revive(sbx._generation)
        assert replayed == [] and sum(c[0] == "run" for c in docker_on()) == 1


# ── The home's clutter and an e2b conversation's snapshot ────────────────

class TestLocalWorkspace:
    def test_scan_leaves_the_homes_clutter_out(self, docker_on):
        root = _ws()
        _write(root, "outputs/a.md")
        _write(root, ".local/lib/python3.12/site-packages/pkg/__init__.py")
        _write(root, ".npm/_cacache/x")
        _write(root, "repo/.github/workflows/ci.yml")   # deeper dot dirs are content
        assert sorted(ds.scan(root)) == ["outputs/a.md", "repo/.github/workflows/ci.yml"]

    def test_empty_mount_points_are_not_content(self, docker_on):
        root = _ws()
        assert ds.has_content(root) is False
        os.makedirs(os.path.join(root, "skills"))
        assert ds.has_content(root) is False
        _write(root, "TODO.md")
        assert ds.has_content(root) is True

    @staticmethod
    def _snapshot(path):
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("TODO.md", "plan")
            info = zipfile.ZipInfo("tools/run.sh")
            info.external_attr = 0o755 << 16
            zf.writestr(info, "#!/bin/sh")
            zf.writestr("repo/.git/HEAD", "ref")
            zf.writestr("../escape.txt", "no")
            zf.writestr("/abs.txt", "no")
        return path

    @pytest.mark.asyncio
    async def test_an_e2b_conversation_gets_its_snapshot_unpacked_once(self, docker_on, tmp_path, monkeypatch):
        from sandbox import sandbox_manager as sm
        snap = self._snapshot(tmp_path / "snap.zip")
        fetched = []

        def download(key, dst):
            fetched.append(key)
            with open(snap, "rb") as src, open(dst, "wb") as out:
                out.write(src.read())
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(sm, "download_snapshot_to_file", download)
        conv = {"id": "conv1", "snapshot_keys": '["snapshots/conv1/2.zip", "snapshots/conv1/1.zip"]'}
        assert await sm.adopt_cloud_workspace(conv) is True
        root = ds.workspace_dir("conv1")
        assert sorted(ds.scan(root)) == ["TODO.md", "tools/run.sh"]
        assert os.access(os.path.join(root, "tools/run.sh"), os.X_OK)
        assert os.path.isfile(os.path.join(root, "repo/.git/HEAD"))
        assert not os.path.exists(os.path.join(ds.config.workspace_root, "escape.txt"))
        assert fetched == ["snapshots/conv1/2.zip"]
        # Once: the directory is the workspace from now on.
        assert await sm.adopt_cloud_workspace(conv) is False and len(fetched) == 1
        # Nothing of the import is left in the throwaway area.
        assert os.listdir(os.path.join(ds.config.workspace_root, ds.ADHOC_DIR, ds._owner_label())) == []

    @pytest.mark.asyncio
    async def test_no_import_when_there_is_nothing_to_import(self, docker_on, monkeypatch):
        from sandbox import sandbox_manager as sm
        monkeypatch.setattr(sm, "download_snapshot_to_file", MagicMock(side_effect=AssertionError("fetched")))
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        # Its newest key is local: a docker turn already ran here.
        assert await sm.adopt_cloud_workspace(
            {"id": "conv1", "snapshot_keys": '["local/conv1/3.zip", "snapshots/conv1/1.zip"]'}) is False
        assert await sm.adopt_cloud_workspace({"id": "conv1", "snapshot_keys": "[]"}) is False
        _write(_ws(), "mine.txt")   # the directory already has content
        assert await sm.adopt_cloud_workspace(
            {"id": "conv1", "snapshot_keys": '["snapshots/conv1/1.zip"]'}) is False
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: False)
        assert await sm.adopt_cloud_workspace(
            {"id": "conv2", "snapshot_keys": '["snapshots/conv2/1.zip"]'}) is False

    @pytest.mark.asyncio
    async def test_a_failed_download_leaves_no_half_workspace(self, docker_on, monkeypatch):
        from sandbox import sandbox_manager as sm
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(sm, "download_snapshot_to_file", MagicMock(side_effect=OSError("link down")))
        assert await sm.adopt_cloud_workspace(
            {"id": "conv1", "snapshot_keys": '["snapshots/conv1/1.zip"]'}) is False
        assert not os.path.exists(ds.workspace_dir("conv1"))

    @pytest.mark.asyncio
    async def test_turn_start_imports_before_listing(self, docker_on, monkeypatch):
        from routers import research
        conv = {"id": "conv1", "snapshot_keys": '["snapshots/conv1/1.zip"]', "snapshot_manifest": "{}"}

        async def adopt(c):
            _write(_ws(c["id"]), "outputs/from-e2b.md")
            return True
        monkeypatch.setattr(research, "adopt_cloud_workspace", adopt)
        key, manifest, _ = await research._restore_state(conv)
        assert ds.is_local_key(key) and list(manifest["files"]) == ["outputs/from-e2b.md"]
