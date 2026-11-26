"""dra-search — the in-sandbox Tavily CLI: argument handling and the domain
filters (--include-domains / --exclude-domains)."""

import importlib.util
import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def cli(monkeypatch):
    """The CLI imported by path (it runs standalone in the sandbox), with a
    fake `tavily` module that records every search call."""
    calls = []
    results = {"results": []}

    class FakeClient:
        def __init__(self, key):
            self.key = key

        def search(self, **kwargs):
            calls.append(kwargs)
            return results

    monkeypatch.setitem(sys.modules, "tavily", types.SimpleNamespace(TavilyClient=FakeClient))
    monkeypatch.setenv("TAVILY_API_KEYS", "tvly-test")
    spec = importlib.util.spec_from_file_location(
        "dra_search_cli", os.path.join(ROOT, "cli_tools", "dra_search.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.calls, mod.results = calls, results
    return mod


def _run(cli, monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["dra-search", *argv])
    cli.main()


class TestNormalizeDomain:
    @pytest.mark.parametrize("raw,want", [
        ("arxiv.org", "arxiv.org"),
        ("  ArXiv.ORG ", "arxiv.org"),
        ("https://www.nature.com/articles/x", "nature.com"),
        ("www.gov.cn", "gov.cn"),
        ("*.example.com", "example.com"),
        ("example.com:443/path", "example.com"),
        ("example.com.", "example.com"),
        ("中文.cn", "中文.cn"),
    ])
    def test_normalizes(self, cli, raw, want):
        assert cli.normalize_domain(raw) == want

    @pytest.mark.parametrize("raw", ["", "localhost", "not", "https://", ".", "a b.com"])
    def test_rejects_non_domains(self, cli, raw):
        assert cli.normalize_domain(raw) == ""


class TestDomainFilters:
    def test_no_filter_sends_none(self, cli, monkeypatch):
        _run(cli, monkeypatch, "q")
        assert "include_domains" not in cli.calls[0] and "exclude_domains" not in cli.calls[0]

    def test_comma_space_and_repeat_merge_in_order_without_duplicates(self, cli, monkeypatch):
        _run(cli, monkeypatch, "q",
             "--include-domains", "arxiv.org, nature.com",
             "--include-domains", "https://www.arxiv.org/abs openreview.net",
             "--exclude-domains", "zhihu.com")
        call = cli.calls[0]
        assert call["include_domains"] == ["arxiv.org", "nature.com", "openreview.net"]
        assert call["exclude_domains"] == ["zhihu.com"]

    def test_malformed_domain_exits_2_without_searching(self, cli, monkeypatch, capsys):
        with pytest.raises(SystemExit) as e:
            _run(cli, monkeypatch, "q", "--include-domains", "arxiv.org,localhost")
        assert e.value.code == 2
        assert "'localhost' is not a domain" in capsys.readouterr().err
        assert cli.calls == []  # never silently search unfiltered

    def test_same_domain_in_both_exits_2(self, cli, monkeypatch, capsys):
        with pytest.raises(SystemExit) as e:
            _run(cli, monkeypatch, "q", "--include-domains", "arxiv.org",
                 "--exclude-domains", "www.arxiv.org")
        assert e.value.code == 2
        assert "both included and excluded" in capsys.readouterr().err
        assert cli.calls == []

    def test_text_output_names_the_filter(self, cli, monkeypatch, capsys):
        cli.results["results"] = [{"title": "T", "url": "https://arxiv.org/abs/1", "content": "c"}]
        _run(cli, monkeypatch, "q", "--include-domains", "arxiv.org", "--exclude-domains", "x.com")
        out = capsys.readouterr().out
        assert out.startswith("Domain filter: only arxiv.org\nDomain filter: excluding x.com\n\n")
        # the frontend's source parser keys on these lines — unchanged
        assert "Title: T\nURL:   https://arxiv.org/abs/1\n" in out

    def test_empty_filtered_result_says_why(self, cli, monkeypatch, capsys):
        _run(cli, monkeypatch, "q", "--include-domains", "no-such.org")
        out = capsys.readouterr().out
        assert "No results found within these domains" in out
        _run(cli, monkeypatch, "q")
        assert capsys.readouterr().out.strip() == "No results found."

    def test_json_output_shape_is_unchanged(self, cli, monkeypatch, capsys):
        """--output json stays the bare result list (a documented shape the
        agent pipes into python) — the filter line is text-only."""
        import json
        cli.results["results"] = [{"title": "T", "url": "u"}]
        _run(cli, monkeypatch, "q", "--include-domains", "arxiv.org", "--output", "json")
        assert json.loads(capsys.readouterr().out) == [{"title": "T", "url": "u"}]


class TestDates:
    @pytest.mark.parametrize("raw,want", [
        ("Sun, 12 Jul 2026 00:00:00 GMT", "2026-07-12"),
        ("Thu, 05 Nov 2026 23:59:59 GMT", "2026-11-05"),
        (None, "unknown"),
        ("", "unknown"),
        ("2026-07-12", "2026-07-12"),       # not the usual format: shown as is
        ("next\nweek", "next week"),        # must stay on one line
    ])
    def test_format_date(self, cli, raw, want):
        assert cli.format_date(raw) == want

    def test_every_search_asks_for_dates(self, cli, monkeypatch):
        _run(cli, monkeypatch, "q")
        assert cli.calls[0]["include_published_date"] is True

    def test_text_output_shows_a_date_or_unknown(self, cli, monkeypatch, capsys):
        cli.results["results"] = [
            {"title": "A", "url": "https://a.com", "score": 0.9,
             "published_date": "Sun, 12 Jul 2026 00:00:00 GMT", "content": "c"},
            {"title": "B", "url": "https://b.com", "score": 0.8, "content": "c"},
            {"title": "C", "url": "https://c.com", "content": "c"},
        ]
        _run(cli, monkeypatch, "q")
        out = capsys.readouterr().out
        assert "Score: 0.9 | Date (est.): 2026-07-12\nContent: c" in out
        assert "Score: 0.8 | Date (est.): unknown\n" in out
        assert "Score: - | Date (est.): unknown\n" in out

    def test_json_output_keeps_the_field(self, cli, monkeypatch, capsys):
        import json
        cli.results["results"] = [{"title": "T", "url": "u", "published_date": None}]
        _run(cli, monkeypatch, "q", "--output", "json")
        assert json.loads(capsys.readouterr().out)[0]["published_date"] is None


class TestExactMatch:
    QUERY = '"exact words" other terms'

    def test_off_by_default(self, cli, monkeypatch):
        _run(cli, monkeypatch, self.QUERY)
        assert "exact_match" not in cli.calls[0]

    def test_on_is_sent_with_the_query_unchanged(self, cli, monkeypatch):
        _run(cli, monkeypatch, self.QUERY, "--exact-match")
        assert cli.calls[0]["exact_match"] is True
        assert cli.calls[0]["query"] == self.QUERY

    @pytest.mark.parametrize("query", ["no quotes", 'one " quote', '""'])
    def test_query_without_a_quoted_phrase_exits_2_without_searching(
            self, cli, monkeypatch, capsys, query):
        with pytest.raises(SystemExit) as e:
            _run(cli, monkeypatch, query, "--exact-match")
        assert e.value.code == 2
        assert "--exact-match needs a" in capsys.readouterr().err
        assert cli.calls == []

    def test_text_output_names_the_filter(self, cli, monkeypatch, capsys):
        cli.results["results"] = [{"title": "T", "url": "https://a.com", "content": "c"}]
        _run(cli, monkeypatch, self.QUERY, "--exact-match")
        assert capsys.readouterr().out.startswith(
            "Exact match: only results containing the quoted phrases\n\n--- Result 1 ---\n")

    def test_empty_result_says_why(self, cli, monkeypatch, capsys):
        _run(cli, monkeypatch, self.QUERY, "--exact-match", "--include-domains", "a.org")
        out = capsys.readouterr().out
        assert "No results contain these exact phrases" in out
        assert "within these domains" not in out


def test_prompts_teach_the_filters():
    from agent.prompts import get_system_prompt
    prompt = get_system_prompt()
    sub = open(os.path.join(ROOT, "cli_tools", "dra_subagent.py"), encoding="utf-8").read()
    for text in (prompt, sub):
        assert "--include-domains" in text
        assert "--exact-match" in text
        assert "Date (est.)" in text
