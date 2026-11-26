"""dra-open-url — the in-sandbox Tavily extract CLI: --max-chars must never cut
a page silently, and the full text it cut stays readable from a file."""

import importlib.util
import json
import os
import sys
import types

import pytest

from core import config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://example.com/long-article"


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """The CLI imported by path (it runs standalone in the sandbox), with a
    fake `tavily` module whose extract returns `mod.page`."""
    class FakeClient:
        def __init__(self, key):
            self.key = key

        def extract(self, urls, extract_depth):
            return {"results": [{"url": urls[0], "raw_content": mod.page}]}

    monkeypatch.setitem(sys.modules, "tavily", types.SimpleNamespace(TavilyClient=FakeClient))
    monkeypatch.setenv("TAVILY_API_KEYS", "tvly-test")
    spec = importlib.util.spec_from_file_location(
        "dra_open_url_cli", os.path.join(ROOT, "cli_tools", "dra_open_url.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.SPILL_DIR = str(tmp_path / "spill")
    mod.page = "short page"
    return mod


def _run(cli, monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["dra-open-url", *argv])
    cli.main()


def test_spill_dir_matches_the_harness():
    spec = importlib.util.spec_from_file_location(
        "dra_open_url_guard", os.path.join(ROOT, "cli_tools", "dra_open_url.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SPILL_DIR == f"/home/user/{config.config.tool_output_spill_dir}"


class TestTextOutput:
    def test_page_within_the_cap_is_printed_whole_with_no_note(self, cli, monkeypatch, capsys):
        _run(cli, monkeypatch, URL)
        out = capsys.readouterr().out
        assert "short page" in out
        assert "[truncated]" not in out
        assert not os.path.exists(cli.SPILL_DIR)

    def test_page_exactly_at_the_cap_is_not_truncated(self, cli, monkeypatch, capsys):
        cli.page = "x" * 10
        _run(cli, monkeypatch, URL, "--max-chars", "10")
        assert "[truncated]" not in capsys.readouterr().out

    def test_long_page_is_cut_with_a_note_naming_the_full_text(self, cli, monkeypatch, capsys):
        cli.page = "a" * 10 + "b" * 2000
        _run(cli, monkeypatch, URL, "--max-chars", "10")
        out = capsys.readouterr().out
        assert "a" * 10 in out and "b" not in out.split("...[truncated]")[0].split("---")[1]
        assert "showing the first 10 of 2,010 chars" in out
        name = os.listdir(cli.SPILL_DIR)[0]
        path = os.path.join(cli.SPILL_DIR, name)
        assert path in out
        with open(path, encoding="utf-8") as fh:
            assert fh.read() == cli.page

    def test_note_comes_after_the_content(self, cli, monkeypatch, capsys):
        cli.page = "x" * 100
        _run(cli, monkeypatch, URL, "--max-chars", "10")
        out = capsys.readouterr().out
        assert out.index("x" * 10) < out.index("...[truncated]")

    def test_failed_write_still_reports_the_cut(self, cli, monkeypatch, capsys, tmp_path):
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        cli.SPILL_DIR = str(blocker)
        cli.page = "x" * 100
        _run(cli, monkeypatch, URL, "--max-chars", "10")
        out = capsys.readouterr().out
        assert "showing the first 10 of 100 chars" in out
        assert "--max-chars" in out and "saved in" not in out


class TestFullTextFile:
    def test_fetching_the_same_url_again_replaces_its_file(self, cli, monkeypatch, capsys):
        cli.page = "old " * 100
        _run(cli, monkeypatch, URL, "--max-chars", "10")
        cli.page = "new " * 100
        _run(cli, monkeypatch, URL, "--max-chars", "10")
        capsys.readouterr()
        files = os.listdir(cli.SPILL_DIR)
        assert len(files) == 1
        with open(os.path.join(cli.SPILL_DIR, files[0]), encoding="utf-8") as fh:
            assert fh.read() == cli.page

    def test_different_urls_get_different_files(self, cli, monkeypatch, capsys):
        cli.page = "x" * 100
        _run(cli, monkeypatch, URL, "--max-chars", "10")
        _run(cli, monkeypatch, URL + "/2", "--max-chars", "10")
        capsys.readouterr()
        assert len(os.listdir(cli.SPILL_DIR)) == 2


class TestJsonOutput:
    def test_short_page_reports_not_truncated(self, cli, monkeypatch, capsys):
        _run(cli, monkeypatch, URL, "--output", "json")
        r = json.loads(capsys.readouterr().out)[0]
        assert r["raw_content"] == "short page"
        assert r["truncated"] is False
        assert r["total_chars"] == len("short page")
        assert r["full_text_path"] is None

    def test_long_page_reports_the_cut_and_the_file(self, cli, monkeypatch, capsys):
        cli.page = "x" * 100
        _run(cli, monkeypatch, URL, "--output", "json", "--max-chars", "10")
        r = json.loads(capsys.readouterr().out)[0]
        assert r["raw_content"] == "x" * 10
        assert r["truncated"] is True
        assert r["total_chars"] == 100
        with open(r["full_text_path"], encoding="utf-8") as fh:
            assert fh.read() == cli.page


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_max_chars_must_be_a_positive_integer(cli, monkeypatch, capsys, value):
    with pytest.raises(SystemExit) as exc:
        _run(cli, monkeypatch, URL, f"--max-chars={value}")
    assert exc.value.code == 2
    assert "--max-chars" in capsys.readouterr().err
