"""No invisible characters in source files. Bidi controls (U+202A–202E,
U+2066–2069) can make code read differently from how it runs ("Trojan
Source"), zero-width ones hide text; a BOM inside a string literal is
invisible too. Write them as \\uXXXX escapes instead."""

import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
HIDDEN = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069]")
SUFFIXES = {".py", ".ts", ".tsx", ".js", ".mjs", ".sh", ".md", ".html", ".css", ".json", ".txt", ".yml", ".yaml"}


def test_no_invisible_characters_in_sources():
    tracked = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT,
                             capture_output=True, text=True).stdout.split()
    bad = []
    for rel in tracked:
        p = ROOT / rel
        if p.suffix not in SUFFIXES or not p.is_file() or "node_modules" in p.parts:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for m in HIDDEN.finditer(text.lstrip("\ufeff")):
            bad.append(f"{rel}: U+{ord(m.group()):04X}")
    assert not bad, "invisible characters (use \\uXXXX escapes):\n" + "\n".join(bad[:20])
