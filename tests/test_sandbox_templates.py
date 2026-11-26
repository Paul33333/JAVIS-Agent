"""Custom e2b templates: pinned sandbox deps, one-request CLI upload, fallback."""

import importlib.util
import os
import re
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from core import config as cfg
from desktop import desktop_manager
from sandbox import sandbox_manager

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQ = os.path.join(REPO, "cli_tools", "sandbox_requirements.txt")
INSTALL_SH = os.path.join(REPO, "cli_tools", "install.sh")


def _build_script():
    spec = importlib.util.spec_from_file_location(
        "build_sandbox_templates", os.path.join(REPO, "scripts", "build_sandbox_templates.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestPinnedRequirements:
    def test_every_line_is_pinned(self):
        reqs = _build_script().pinned_requirements()
        assert reqs and all(re.fullmatch(r"[A-Za-z0-9_.-]+==[^\s]+", r) for r in reqs)

    def test_shipped_into_the_sandbox(self):
        assert "sandbox_requirements.txt" in sandbox_manager.cli_files_for_sandbox()
        assert os.path.exists(sandbox_manager.cli_tool_path("sandbox_requirements.txt"))

    def test_install_sh_reads_the_file_not_a_hardcoded_list(self):
        sh = open(INSTALL_SH).read()
        assert 'pip install -r "$REQ"' in sh
        assert not re.search(r"pip install (openai|tavily)", sh)


def _install_check(tmp_path, lines):
    """Run install.sh's own "already installed?" snippet against this python."""
    sh = open(INSTALL_SH).read()
    code = re.search(r"<<'PY'\n(.*?)\nPY\n", sh, re.S).group(1)
    req = tmp_path / "req.txt"
    req.write_text("\n".join(lines) + "\n")
    return subprocess.run([sys.executable, "-", str(req)], input=code, text=True).returncode


class TestInstallSkip:
    def test_matching_pins_skip_pip(self, tmp_path):
        from importlib.metadata import version
        assert _install_check(tmp_path, [f"pytest=={version('pytest')}  # comment", "# only a comment"]) == 0

    def test_wrong_version_installs(self, tmp_path):
        assert _install_check(tmp_path, ["pytest==0.0.1"]) == 1

    def test_missing_package_installs(self, tmp_path):
        assert _install_check(tmp_path, ["surely-not-installed-pkg==1.0"]) == 1


class TestUpload:
    def test_one_request_for_all_files(self):
        sbx = MagicMock()
        names = sandbox_manager.cli_files_for_sandbox()
        sandbox_manager._upload_cli_files(sbx, names)
        assert sbx.files.write_files.call_count == 1 and not sbx.files.write.called
        entries = sbx.files.write_files.call_args.args[0]
        assert [e["path"] for e in entries] == [f"/tmp/cli_tools/{n}" for n in names]
        assert all(isinstance(e["data"], bytes) and e["data"] for e in entries)


@pytest.mark.parametrize("module, creator, cls, field", [
    (sandbox_manager, "_create_code_sandbox", "Sandbox", "sandbox_template"),
    (desktop_manager, "_create_desktop_sandbox", "DesktopSandbox", "desktop_template"),
])
class TestTemplateChoice:
    def test_unset_uses_the_default_template(self, monkeypatch, module, creator, cls, field):
        monkeypatch.setattr(module.config, field, "")
        fake = MagicMock()
        monkeypatch.setattr(module, cls, fake)
        getattr(module, creator)(api_key="k")
        fake.create.assert_called_once_with(api_key="k")
        fake.assert_not_called()  # SDK 2.x: the constructor is deprecated (desktop: no display)

    def test_configured_template_is_used(self, monkeypatch, module, creator, cls, field):
        monkeypatch.setattr(module.config, field, "dra-x")
        fake = MagicMock()
        monkeypatch.setattr(module, cls, fake)
        getattr(module, creator)(api_key="k")
        fake.create.assert_called_once_with(template="dra-x", api_key="k")

    def test_unavailable_template_falls_back(self, monkeypatch, module, creator, cls, field):
        monkeypatch.setattr(module.config, field, "dra-gone")
        calls = []

        def fake(**kw):
            calls.append(kw)
            if "template" in kw:
                raise RuntimeError("404: template not found")
            return "sbx"

        monkeypatch.setattr(module, cls, MagicMock(create=fake))
        assert getattr(module, creator)(api_key="k") == "sbx"
        assert calls == [{"template": "dra-gone", "api_key": "k"}, {"api_key": "k"}]


def test_config_reads_env(monkeypatch):
    monkeypatch.setenv("DRA_SANDBOX_TEMPLATE", " dra-sandbox ")
    monkeypatch.setenv("DRA_DESKTOP_TEMPLATE", "dra-desktop")
    c = cfg.AgentConfig()
    assert (c.sandbox_template, c.desktop_template) == ("dra-sandbox", "dra-desktop")
