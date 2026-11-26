#!/usr/bin/env python3
"""Markdown research report -> one self-contained HTML file.

    python3 build_report.py research/report.md outputs/report.html [--title T] [--author A] [--date D]

- The first `# heading` is the title; `<!-- subtitle: ... -->` an optional subtitle.
- `[n]` citations become superscript links to item n of the 参考来源 / References list.
- Local images are embedded as data URIs (paths relative to the Markdown file),
  so the HTML keeps working when it is sent on, opened offline or printed.
"""

import argparse
import base64
import datetime
import html
import mimetypes
import os
import re
import subprocess
import sys

try:
    import markdown
except ImportError:  # not in every sandbox image — install on first use
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "markdown"], check=True)
    import markdown

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "..", "assets", "template.html")
REF_HEADINGS = re.compile(r"参考(来源|文献|资料)|引用|References|Sources|Bibliography", re.I)
MAX_IMAGE_BYTES = 8 * 1024 * 1024


def split_title(text):
    title = subtitle = ""
    m = re.search(r"<!--\s*subtitle:\s*(.*?)\s*-->", text)
    if m:
        subtitle = m.group(1)
        text = text[:m.start()] + text[m.end():]
    m = re.search(r"^#\s+(.+?)\s*#*\s*$", text, re.M)
    if m:
        title = m.group(1)
        text = text[:m.start()] + text[m.end():]
    return title, subtitle, text


def embed_images(body, base_dir, warnings):
    def repl(m):
        src = html.unescape(m.group(2))
        if re.match(r"(https?:|data:|//)", src):
            return m.group(0)
        path = src if os.path.isabs(src) else os.path.normpath(os.path.join(base_dir, src))
        if not os.path.isfile(path):
            warnings.append(f"image not found: {src} (looked at {path})")
            return m.group(0)
        if os.path.getsize(path) > MAX_IMAGE_BYTES:
            warnings.append(f"image too large to embed (>8 MB), kept as a link: {src}")
            return m.group(0)
        mime = mimetypes.guess_type(path)[0] or "image/png"
        with open(path, "rb") as fh:
            data = base64.b64encode(fh.read()).decode("ascii")
        return f'{m.group(1)}data:{mime};base64,{data}{m.group(3)}'
    return re.sub(r'(<img\b[^>]*?\bsrc=")([^"]+)(")', repl, body)


def link_citations(body):
    """[n] outside code / pre / links -> superscript link to #ref-n."""
    out, skip = [], 0
    for part in re.split(r"(<[^>]+>)", body):
        if part.startswith("<"):
            tag = re.match(r"</?\s*(\w+)", part)
            name = tag.group(1).lower() if tag else ""
            if name in ("code", "pre", "a"):
                skip += -1 if part.startswith("</") else 1
                skip = max(skip, 0)
            out.append(part)
        elif skip:
            out.append(part)
        else:
            out.append(re.sub(r"\[(\d{1,3}(?:\s*[,，、-]\s*\d{1,3})*)\](?![(:])", _cite, part))
    return "".join(out)


def _cite(m):
    ref = m.group(1)
    nums = re.findall(r"\d+", ref)
    if "-" in ref:  # a range [2-4] stays one mark, linked to its first source
        return f'<sup class="cite"><a href="#ref-{nums[0]}">[{ref}]</a></sup>'
    return "".join(f'<sup class="cite"><a href="#ref-{n}">[{n}]</a></sup>' for n in nums)


def anchor_references(body):
    """Give the items of the list after the references heading ids ref-1..n."""
    m = None
    for h in re.finditer(r"<h2[^>]*>(.*?)</h2>", body, re.S):
        if REF_HEADINGS.search(re.sub(r"<[^>]+>", "", h.group(1))):
            m = h
    if not m:
        return body
    rest = body[m.end():]
    lm = re.search(r"<(ol|ul)>(.*?)</\1>", rest, re.S)
    if not lm:
        return body
    counter = iter(range(1, 10_000))
    items = re.sub(r"<li>", lambda _: f'<li id="ref-{next(counter)}">', lm.group(2))
    rest = rest[:lm.start()] + f'<{lm.group(1)} class="refs">{items}</{lm.group(1)}>' + rest[lm.end():]
    return body[:m.end()] + rest


def toc_html(tokens):
    if not tokens:
        return ""
    def walk(items, depth):
        lis = []
        for t in items:
            kids = walk(t.get("children") or [], depth + 1) if depth < 2 else ""
            lis.append(f'<li><a href="#{t["id"]}">{t["name"]}</a>{kids}</li>')
        return f"<ol>{''.join(lis)}</ol>" if lis else ""
    # the h1 was removed, so top-level tokens are the h2s
    flat = []
    for t in tokens:
        flat.extend(t.get("children") or []) if t.get("level") == 1 else flat.append(t)
    return walk(flat, 1)


def count_words(text):
    text = re.sub(r"<[^>]+>", " ", text)
    cjk = len(re.findall(r"[一-鿿]", text))
    latin = len(re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*", text))
    return cjk + latin


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source", help="Markdown file")
    ap.add_argument("output", help="HTML file to write (usually under outputs/)")
    ap.add_argument("--title")
    ap.add_argument("--subtitle")
    ap.add_argument("--author", default="")
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    args = ap.parse_args()

    with open(args.source, encoding="utf-8") as fh:
        text = fh.read()
    title, subtitle, text = split_title(text)
    title = args.title or title or os.path.splitext(os.path.basename(args.source))[0]
    subtitle = args.subtitle or subtitle

    md = markdown.Markdown(extensions=["tables", "fenced_code", "sane_lists", "toc", "attr_list"],
                           extension_configs={"toc": {"toc_depth": "2-3"}})
    body = md.convert(text)
    warnings = []
    body = embed_images(body, os.path.dirname(os.path.abspath(args.source)), warnings)
    body = anchor_references(link_citations(body))
    body = re.sub(r"<table>", '<div class="table-wrap"><table>', body).replace("</table>", "</table></div>")

    with open(TEMPLATE, encoding="utf-8") as fh:
        page = fh.read()
    meta = " · ".join(html.escape(x) for x in (args.author, args.date) if x)
    page = (page.replace("{{title}}", html.escape(title))
                .replace("{{subtitle}}", f'<p class="subtitle">{html.escape(subtitle)}</p>' if subtitle else "")
                .replace("{{meta}}", meta)
                .replace("{{toc}}", toc_html(getattr(md, "toc_tokens", [])))
                .replace("{{body}}", body))
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(page)
    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    print(f"wrote {args.output} — {count_words(body)} 字, {len(page) // 1024} KB")


if __name__ == "__main__":
    main()
