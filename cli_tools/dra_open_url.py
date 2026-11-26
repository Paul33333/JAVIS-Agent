#!/usr/bin/env python3
"""
dra-open-url - Extract content from a URL using Tavily API.

Usage:
    dra-open-url "https://example.com/article"
    dra-open-url "https://arxiv.org/abs/..." --max-chars 50000 --output json
    dra-open-url --help
"""

import argparse
import hashlib
import json
import os
import random
import sys

# A page longer than --max-chars is cut, and its full text saved here so the
# model reads the rest from the file instead of fetching the page again. Same
# directory as the harness's own spills (config.tool_output_spill_dir, drift-
# guarded by a test): under temp/, so in snapshots but never a result card.
SPILL_DIR = "/home/user/temp/tool_outputs"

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
    keys_str = os.environ.get("TAVILY_API_KEYS", "")
    if not keys_str:
        print("ERROR: TAVILY_API_KEYS environment variable not set.", file=sys.stderr)
        sys.exit(1)
    return [k.strip() for k in keys_str.split(",") if k.strip()]


def save_full_text(url, text):
    """Save a page's full text and return its path, or None if the write failed.
    Named after the URL, so fetching a page again replaces its file instead of
    adding one to every later snapshot."""
    digest = hashlib.sha256(url.encode("utf-8", "replace")).hexdigest()[:12]
    path = os.path.join(SPILL_DIR, f"open-url-{digest}.txt")
    try:
        os.makedirs(SPILL_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
    except OSError:
        return None
    return path


def apply_max_chars(result, url, max_chars):
    """Cut `raw_content` to `max_chars`, recording in `result` what was cut."""
    text = result["raw_content"]
    truncated = len(text) > max_chars
    result["truncated"] = truncated
    result["total_chars"] = len(text)
    result["full_text_path"] = save_full_text(url, text) if truncated else None
    if truncated:
        result["raw_content"] = text[:max_chars]


def truncation_note(result):
    note = (f"...[truncated] showing the first {len(result['raw_content']):,} "
            f"of {result['total_chars']:,} chars.")
    path = result["full_text_path"]
    if path:
        return (f"{note} The full text is saved in {path}; read the part you need "
                "from that file (sed -n / grep) instead of fetching the page again.")
    return f"{note} Run again with a larger --max-chars to read more."


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return number


def extract_url(url, max_chars=25000, extract_depth="advanced", output_format="text", retries=2):
    try:
        from tavily import TavilyClient
    except ImportError:
        print("ERROR: tavily-python not installed. Run: pip install tavily-python", file=sys.stderr)
        sys.exit(1)

    keys = get_tavily_keys()
    client = TavilyClient(random.choice(keys))

    results = []
    for attempt in range(retries + 1):
        try:
            results_dict = client.extract(urls=[url], extract_depth=extract_depth)
            results = results_dict.get("results", [])
            if results:
                if results[0].get("raw_content"):
                    apply_max_chars(results[0], url, max_chars)
                break
        except Exception as e:
            if key_rejected(e):  # retrying cannot help — the key itself was refused
                print(f"ERROR: URL extraction failed: {e}", file=sys.stderr)
                report_key_rejected(e)
                sys.exit(1)
            if attempt == retries:
                print(f"ERROR: URL extraction failed after {retries + 1} attempts: {e}", file=sys.stderr)
                sys.exit(1)

    if output_format == "json":
        json.dump(results, sys.stdout, indent=2, ensure_ascii=False)
        print()
    else:
        if not results:
            print("No content extracted.")
            return
        r = results[0]
        print(f"URL: {r.get('url', url)}")
        print("---")
        content = r.get("raw_content", "") or r.get("content", "")
        print(content)
        if r.get("truncated"):
            print()
            print(truncation_note(r))


def main():
    parser = argparse.ArgumentParser(
        prog="dra-open-url",
        description="Extract content from a URL using Tavily API.",
        epilog="Examples:\n"
               "  dra-open-url \"https://example.com/article\"\n"
               "  dra-open-url \"https://arxiv.org/abs/...\" --max-chars 50000\n"
               "  dra-open-url \"https://example.com\" --output json\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("url", help="URL to extract content from")
    parser.add_argument("--max-chars", type=positive_int, default=25000,
                        help="Max characters to print (default: 25000). A longer page is cut and "
                             "its full text saved to a file, named in a note at the end of the output")
    parser.add_argument("--extract-depth", choices=["basic", "advanced"],
                        default="advanced", help="Extraction depth (default: advanced)")
    parser.add_argument("--output", choices=["text", "json"], default="text",
                        help="Output format (default: text)")
    parser.add_argument("--retries", type=int, default=2, help="Retry count on empty result (default: 2)")

    args = parser.parse_args()
    extract_url(args.url, args.max_chars, args.extract_depth, args.output, args.retries)


if __name__ == "__main__":
    main()
