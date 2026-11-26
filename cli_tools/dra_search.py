#!/usr/bin/env python3
"""
dra-search - Web search CLI tool for the sandbox.

Usage:
    dra-search "quantum computing" --time-range week --max-results 5
    dra-search "latest AI news" --output json
    dra-search "LLM agents" --include-domains arxiv.org,openreview.net
    dra-search '"do not finish on model EOS" sglang' --exact-match
    dra-search --help
"""

import argparse
import json
import os
import random
import re
import sys
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

# The key itself was refused (invalid / out of quota). With e2b egress secrets
# the real key is injected outside the sandbox and only the backend can switch
# it — this marker (stderr, stripped before the model sees it) asks for that.
KEY_MARKER = "__DRA_KEY_REJECTED__"
_KEY_ERRORS = ("InvalidAPIKeyError", "UsageLimitExceededError", "ForbiddenError")
_KEY_HINTS = ("invalid api key", "missing or invalid", "usage limit", "exceeds your plan", "unauthorized")


def key_rejected(e):
    msg = str(e).lower()
    return type(e).__name__ in _KEY_ERRORS or any(h in msg for h in _KEY_HINTS)


def report_key_rejected(e):
    print(f"{KEY_MARKER} " + json.dumps({"service": "tavily", "reason": type(e).__name__}), file=sys.stderr)

def get_tavily_keys():
    """Get Tavily API keys from environment."""
    keys_str = os.environ.get("TAVILY_API_KEYS", "")
    if not keys_str:
        print("ERROR: TAVILY_API_KEYS environment variable not set.", file=sys.stderr)
        sys.exit(1)
    return [k.strip() for k in keys_str.split(",") if k.strip()]


def normalize_domain(raw):
    """`https://www.Nature.com/articles` → `nature.com`.

    Tavily matches subdomains (verified live 2026-10-27: `nature.com` returns
    www.nature.com pages) and tolerates a scheme/path, but a bare host keeps the
    filter readable in the output and makes duplicates collapse. A leading
    `www.` / `*.` is dropped for the same reason — the parent domain covers it.
    Returns "" for a token that is not a domain.
    """
    d = raw.strip().lower()
    if not d:
        return ""
    d = (urlparse(d).hostname or "") if "://" in d else d.split("/", 1)[0].split(":", 1)[0]
    for prefix in ("*.", "www."):
        if d.startswith(prefix):
            d = d[len(prefix):]
    d = d.strip(".")
    # a dot, no whitespace or slashes; IDN labels (中文.cn) allowed
    return d if re.fullmatch(r"[^\s./]+(\.[^\s./]+)+", d) else ""


def parse_domains(values, flag):
    """Domains from repeated flags, each comma/space separated, de-duplicated
    in order. Exits 2 on a token that is not a domain — the agent must learn
    its filter was malformed, not get unfiltered results silently."""
    out = []
    for value in values or []:
        for token in re.split(r"[,\s]+", value):
            if not token:
                continue
            d = normalize_domain(token)
            if not d:
                print(f"ERROR: {flag}: {token!r} is not a domain (expected e.g. arxiv.org)",
                      file=sys.stderr)
                sys.exit(2)
            if d not in out:
                out.append(d)
    return out


def format_date(value):
    """Tavily's `published_date` (`Sun, 12 Jul 2026 00:00:00 GMT`) as 2026-07-12.
    It may be missing, which is the point of showing it: --time-range lets
    undated results through, so the model must be able to tell them apart."""
    if not value:
        return "unknown"
    try:
        return parsedate_to_datetime(value).date().isoformat()
    except (TypeError, ValueError):
        return " ".join(str(value).split())


def search(query, time_range=None, max_results=10, search_depth="advanced", output_format="text",
           include_domains=None, exclude_domains=None, exact_match=False):
    """Execute web search via Tavily API."""
    try:
        from tavily import TavilyClient
    except ImportError:
        print("ERROR: tavily-python not installed. Run: pip install tavily-python", file=sys.stderr)
        sys.exit(1)

    keys = get_tavily_keys()
    client = TavilyClient(random.choice(keys))

    kwargs = {
        "query": query,
        "max_results": max_results,
        "search_depth": search_depth,
        "include_published_date": True,
    }
    if exact_match:
        kwargs["exact_match"] = True
    if time_range and time_range in ("day", "week", "month", "year"):
        kwargs["time_range"] = time_range
    if include_domains:
        kwargs["include_domains"] = include_domains
    if exclude_domains:
        kwargs["exclude_domains"] = exclude_domains

    try:
        results_dict = client.search(**kwargs)
        results = results_dict.get("results", [])
    except Exception as e:
        print(f"ERROR: Search failed: {e}", file=sys.stderr)
        if key_rejected(e):
            report_key_rejected(e)
        sys.exit(1)

    if output_format == "json":
        json.dump(results, sys.stdout, indent=2, ensure_ascii=False)
        print()
    else:
        # Say which filter shaped the results: an empty or one-sided result set
        # is otherwise indistinguishable from "the web has nothing on this".
        if include_domains:
            print(f"Domain filter: only {', '.join(include_domains)}")
        if exclude_domains:
            print(f"Domain filter: excluding {', '.join(exclude_domains)}")
        if exact_match:
            print("Exact match: only results containing the quoted phrases")
        if not results:
            if exact_match:
                print("No results contain these exact phrases — shorten a phrase "
                      "or drop --exact-match.")
            elif include_domains:
                print("No results found within these domains — broaden the query, "
                      "add domains, or drop --include-domains.")
            else:
                print("No results found.")
            return
        if include_domains or exclude_domains or exact_match:
            print()
        for i, r in enumerate(results, 1):
            title = r.get("title", "Untitled")
            url = r.get("url", "")
            content = r.get("content", "")
            score = r.get("score", "")
            print(f"--- Result {i} ---")
            print(f"Title: {title}")
            print(f"URL:   {url}")
            # The date stays on this line: the frontend's and the share page's
            # source parsers skip it, while a new line would lose the snippet.
            print(f"Score: {score or '-'} | Date (est.): {format_date(r.get('published_date'))}")
            if content:
                print(f"Content: {content[:5000]}")
            print()


def main():
    parser = argparse.ArgumentParser(
        prog="dra-search",
        description="Search the web using Tavily API.",
        epilog="Examples:\n"
               "  dra-search \"quantum computing\"\n"
               "  dra-search \"AI news\" --time-range week --max-results 5\n"
               "  dra-search \"topic\" --output json\n"
               "  dra-search \"LLM agents\" --include-domains arxiv.org,openreview.net\n"
               "  dra-search \"EV subsidies\" --exclude-domains zhihu.com --exclude-domains baidu.com\n"
               "  dra-search '\"do not finish on model EOS\" sglang' --exact-match\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("query", help="Search query string")
    parser.add_argument("--time-range", choices=["day", "week", "month", "year"],
                        default=None, help="Time range filter")
    parser.add_argument("--max-results", type=int, default=10, help="Maximum results (default: 10)")
    parser.add_argument("--search-depth", choices=["basic", "advanced"],
                        default="advanced", help="Search depth (default: advanced)")
    parser.add_argument("--output", choices=["text", "json"], default="text",
                        help="Output format (default: text)")
    parser.add_argument("--include-domains", action="append", metavar="DOMAINS",
                        help="Only return results from these domains (comma-separated, repeatable; "
                             "subdomains included), e.g. arxiv.org,nature.com")
    parser.add_argument("--exclude-domains", action="append", metavar="DOMAINS",
                        help="Never return results from these domains (comma-separated, repeatable)")
    parser.add_argument("--exact-match", action="store_true",
                        help="Only return results containing the \"quoted phrases\" in the query. For a specific "
                             "title, commit message or quotation; it changes most of the results")

    args = parser.parse_args()
    if args.exact_match and not re.search(r'"[^"]+"', args.query):
        print('ERROR: --exact-match needs a "quoted phrase" in the query, '
              "e.g. '\"exact words\" other terms'", file=sys.stderr)
        sys.exit(2)
    include = parse_domains(args.include_domains, "--include-domains")
    exclude = parse_domains(args.exclude_domains, "--exclude-domains")
    both = [d for d in include if d in exclude]
    if both:
        print(f"ERROR: {', '.join(both)} is both included and excluded", file=sys.stderr)
        sys.exit(2)
    search(args.query, args.time_range, args.max_results, args.search_depth, args.output,
           include_domains=include, exclude_domains=exclude, exact_match=args.exact_match)


if __name__ == "__main__":
    main()
