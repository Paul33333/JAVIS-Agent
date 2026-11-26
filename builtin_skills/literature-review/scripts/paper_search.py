#!/usr/bin/env python3
"""Search scholarly papers on arXiv and Crossref (no API key needed).

    python3 paper_search.py "retrieval augmented generation evaluation" --max 15 --since 2023
    python3 paper_search.py "固态电池 电解质" --source crossref --output json > data/papers.json

Prints one entry per paper: title, authors, year, venue, link (DOI / arXiv),
citation count (Crossref) and the start of the abstract. Results from the
two sources are merged and de-duplicated by DOI / normalized title.
"""

import argparse
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UA = "DeepResearchAgent-literature-review/1.0 (mailto:research-agent@example.com)"
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


def _get(url, timeout=30, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            if i == tries - 1:
                raise
            print(f"  retry after error: {e}", file=sys.stderr)
            time.sleep(2 * (i + 1))


def _clean(text):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return " ".join(text.split())


def search_arxiv(query, n, since):
    terms = " AND ".join(f"all:{w}" for w in re.findall(r"[\w\-]+", query)) or f"all:{query}"
    url = "http://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": terms, "start": 0, "max_results": n * 2 if since else n,
         "sortBy": "relevance"})
    root = ET.fromstring(_get(url))
    out = []
    for e in root.findall("a:entry", ATOM):
        year = int((e.findtext("a:published", "", ATOM) or "0")[:4] or 0)
        if since and year < since:
            continue
        abs_url = e.findtext("a:id", "", ATOM)
        doi = e.findtext("arxiv:doi", "", ATOM)
        out.append({
            "title": _clean(e.findtext("a:title", "", ATOM)),
            "authors": [_clean(a.findtext("a:name", "", ATOM)) for a in e.findall("a:author", ATOM)],
            "year": year or None,
            "venue": _clean(e.findtext("arxiv:journal_ref", "", ATOM)) or "arXiv",
            "url": abs_url.replace("http://", "https://"),
            "doi": doi or None,
            "citations": None,
            "abstract": _clean(e.findtext("a:summary", "", ATOM)),
            "source": "arxiv",
        })
    return out[:n]


def search_crossref(query, n, since):
    params = {"query.bibliographic": query, "rows": n,
              "select": "DOI,title,author,issued,container-title,is-referenced-by-count,abstract,URL,type"}
    if since:
        params["filter"] = f"from-pub-date:{since}"
    data = json.loads(_get("https://api.crossref.org/works?" + urllib.parse.urlencode(params)))
    out = []
    for it in data.get("message", {}).get("items", []):
        if it.get("type") not in (None, "journal-article", "proceedings-article", "posted-content",
                                  "book-chapter", "report"):
            continue
        parts = (it.get("issued") or {}).get("date-parts") or [[None]]
        authors = [" ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", "")
                   for a in it.get("author") or []]
        out.append({
            "title": _clean((it.get("title") or [""])[0]),
            "authors": [a for a in authors if a],
            "year": parts[0][0] if parts and parts[0] else None,
            "venue": _clean((it.get("container-title") or [""])[0]),
            "url": f"https://doi.org/{it['DOI']}" if it.get("DOI") else it.get("URL"),
            "doi": it.get("DOI"),
            "citations": it.get("is-referenced-by-count"),
            "abstract": _clean(it.get("abstract")),
            "source": "crossref",
        })
    return out


def _key(p):
    if p.get("doi"):
        return p["doi"].lower()
    return re.sub(r"\W+", "", p["title"].lower())[:80]


def merge(lists):
    seen, out = {}, []
    for lst in lists:
        for p in lst:
            k = _key(p)
            if not p["title"] or k in seen:
                if k in seen and p.get("citations") is not None and seen[k].get("citations") is None:
                    seen[k]["citations"] = p["citations"]
                continue
            seen[k] = p
            out.append(p)
    return out


def fmt_authors(authors):
    if not authors:
        return "（作者不详）"
    return ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")


def main():
    ap = argparse.ArgumentParser(description="Search arXiv + Crossref for papers")
    ap.add_argument("query")
    ap.add_argument("--source", choices=["all", "arxiv", "crossref"], default="all")
    ap.add_argument("--max", type=int, default=10, help="results per source (default 10, max 50)")
    ap.add_argument("--since", type=int, help="only papers published in or after this year")
    ap.add_argument("--output", choices=["text", "json"], default="text")
    ap.add_argument("--abstract-chars", type=int, default=400)
    args = ap.parse_args()
    n = max(1, min(args.max, 50))

    results, errors = [], []
    for name, fn in (("arxiv", search_arxiv), ("crossref", search_crossref)):
        if args.source in ("all", name):
            try:
                results.append(fn(args.query, n, args.since))
            except Exception as e:
                errors.append(f"{name}: {e}")
    papers = merge(results)
    for err in errors:
        print(f"WARNING: search failed — {err}", file=sys.stderr)

    if args.output == "json":
        json.dump(papers, sys.stdout, ensure_ascii=False, indent=2)
        print()
        return
    if not papers:
        print("No papers found. Try broader / English keywords, another --source, or drop --since.")
        return
    for i, p in enumerate(papers, 1):
        cites = f" · 被引 {p['citations']}" if p.get("citations") is not None else ""
        print(f"[{i}] {p['title']}")
        print(f"    {fmt_authors(p['authors'])} · {p.get('year') or '?'} · {p.get('venue') or '?'}{cites}")
        print(f"    {p.get('url') or ''}")
        if p.get("abstract") and args.abstract_chars:
            a = p["abstract"]
            print(f"    {a[:args.abstract_chars]}{'…' if len(a) > args.abstract_chars else ''}")
        print()


if __name__ == "__main__":
    main()
