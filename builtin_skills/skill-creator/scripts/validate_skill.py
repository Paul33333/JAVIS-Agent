#!/usr/bin/env python3
"""Check a skill draft before the user saves it — the same rules the app
applies on 保存为技能, plus a few quality warnings.

    python3 validate_skill.py outputs/skills/<name>

Exit 0 and `OK` when it would be accepted; errors (exit 1) and warnings
otherwise. Standard library only.
"""

import os
import re
import sys

NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_FILES, MAX_BYTES, MAX_DESC = 100, 5 * 1024 * 1024, 1024
IGNORED = {"__pycache__", ".DS_Store", ".git"}


def frontmatter(text):
    m = re.match(r"\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.S)
    if not m:
        return None, text
    head, body = m.group(1), text[m.end():]
    try:
        import yaml
        meta = yaml.safe_load(head)
        return (meta if isinstance(meta, dict) else {}), body
    except ImportError:
        pass
    except Exception as e:
        return {"__error__": str(e).splitlines()[0]}, body
    meta, lines = {}, head.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"([A-Za-z_][\w-]*):\s*(.*)$", line)
        if not m:
            continue
        value = m.group(2).strip()
        if value in (">", "|", ">-", "|-"):
            block = []
            for nxt in lines[i + 1:]:
                if nxt and not nxt[0].isspace():
                    break
                block.append(nxt.strip())
            value = " ".join(x for x in block if x)
        meta[m.group(1)] = value.strip("'\"")
    return meta, body


def main():
    if len(sys.argv) != 2:
        print(__doc__.strip().splitlines()[2].strip())
        return 2
    root = sys.argv[1].rstrip("/")
    errors, warnings = [], []
    if not os.path.isdir(root):
        print(f"ERROR: {root} is not a directory")
        return 1

    files, total = [], 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED]
        for fn in filenames:
            if fn in IGNORED:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if os.path.islink(full):
                errors.append(f"symlinks are not allowed: {rel}")
                continue
            files.append(rel)
            total += os.path.getsize(full)
    if len(files) > MAX_FILES:
        errors.append(f"too many files: {len(files)} (max {MAX_FILES})")
    if total > MAX_BYTES:
        errors.append(f"too large: {total} bytes (max {MAX_BYTES})")

    md_path = os.path.join(root, "SKILL.md")
    if not os.path.isfile(md_path):
        errors.append("SKILL.md is missing")
    else:
        try:
            with open(md_path, encoding="utf-8") as fh:
                text = fh.read()
        except UnicodeDecodeError:
            text = None
            errors.append("SKILL.md must be UTF-8")
        if text is not None:
            meta, body = frontmatter(text)
            if meta is None:
                errors.append("SKILL.md must start with a --- YAML frontmatter --- block")
            elif "__error__" in meta:
                errors.append(f"frontmatter is not valid YAML: {meta['__error__']}")
            else:
                name = meta.get("name")
                desc = " ".join(str(meta.get("description") or "").split())
                if not isinstance(name, str) or not NAME_RE.fullmatch(name) or len(name) > 64:
                    errors.append(f"name {name!r}: lowercase letters, digits and single hyphens, max 64")
                elif name != os.path.basename(root):
                    warnings.append(f"name {name!r} differs from the folder name {os.path.basename(root)!r}")
                if not desc:
                    errors.append("description is empty — it is how the agent decides when to use the skill")
                elif len(desc) > MAX_DESC:
                    errors.append(f"description is {len(desc)} characters (max {MAX_DESC})")
                elif len(desc) < 15:
                    warnings.append("description is very short — say what it does AND when to use it")
                n_lines = body.count("\n")
                if n_lines > 500:
                    warnings.append(f"SKILL.md body is {n_lines} lines — move long material to references/")
                # Paths the body points at must exist in the draft.
                for ref in sorted(set(re.findall(r"skills/[a-z0-9-]+/((?:scripts|references|assets)/[^\s`'\")]+)", body))):
                    if ref.rstrip(".,;:") not in files:
                        warnings.append(f"SKILL.md mentions {ref} but the draft has no such file")
    req = os.path.join(root, "requirements.txt")
    if os.path.isfile(req):
        preinstalled = {"numpy", "pandas", "matplotlib", "scipy", "requests", "pillow", "openpyxl"}
        with open(req, encoding="utf-8", errors="replace") as fh:
            listed = {re.split(r"[<>=!~\[ ;]", ln.strip(), maxsplit=1)[0].lower() for ln in fh
                      if ln.strip() and not ln.lstrip().startswith("#")}
        for pkg in sorted(listed & preinstalled):
            warnings.append(f"requirements.txt lists {pkg}, which the sandbox already has — drop it "
                            "(every turn using the skill would reinstall it)")
    secrets = re.compile(r"(sk-[A-Za-z0-9]{20,}|tvly-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")
    for rel in files:
        try:
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                if secrets.search(fh.read()):
                    errors.append(f"{rel} looks like it contains a credential — remove it")
        except (UnicodeDecodeError, OSError):
            pass

    for w in warnings:
        print(f"WARNING: {w}")
    for e in errors:
        print(f"ERROR: {e}")
    if errors:
        return 1
    print(f"OK — {len(files)} file(s), {total} bytes: {', '.join(sorted(files))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
