#!/usr/bin/env python3
"""
dra-look - SEE an image file inside the sandbox.

This is a normal sandbox command, so the shell does the composing and every
Unix form works for free:

    dra-look outputs/chart.png
    cd research && dra-look linechart.png
    dra-look "my chart.png" other.png
    dra-look outputs/*.png
    for f in charts/*.png; do dra-look "$f"; done
    python3 plot.py && dra-look out.png

What this process cannot do is put an image into a model's context — only the
loop that owns the message list can. So it validates the file and reports the
resolved path on stderr:

    __DRA_LOOK__ {"path": "/home/user/outputs/chart.png"}

Whoever launched the command (the backend for the main agent, dra-subagent's
own loop for sub-agents) picks that marker up, reads and encodes the image,
attaches it to its next model round, and strips the line before the model sees
the output. The marker is untrusted there and re-validated.

Exit code: 0 when every path was accepted, 1 when any was rejected.
"""

import argparse
import json
import os
import sys

# Mirrors config.vision_* on the host; overridable for tests / other roots.
ROOT = os.environ.get("DRA_LOOK_ROOT", "/home/user")
MAX_BYTES = int(os.environ.get("DRA_LOOK_MAX_BYTES", str(32 * 1024 * 1024)))

MARKER = "__DRA_LOOK__"

_MAGIC = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
]


def sniff(head: bytes):
    """Identify a real image by magic bytes — the extension is never trusted."""
    for magic, mime in _MAGIC:
        if head.startswith(magic):
            return mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def look(path: str) -> bool:
    """Validate one image and emit its marker. Returns True when accepted."""
    # Resolved against the CURRENT directory — this is what makes
    # `cd charts && dra-look a.png` work without anyone parsing the shell.
    target = os.path.realpath(os.path.abspath(path))
    root = os.path.realpath(ROOT).rstrip("/")
    if not (target == root or target.startswith(root + "/")):
        print(f"dra-look: {path}: outside {root}/", file=sys.stderr)
        return False
    if not os.path.isfile(target):
        print(f"dra-look: {path}: no such file", file=sys.stderr)
        return False
    size = os.path.getsize(target)
    if size > MAX_BYTES:
        print(f"dra-look: {path}: {size} bytes is too large to attach — downscale or "
              f"crop it first (e.g. with Python/Pillow) and look at the result",
              file=sys.stderr)
        return False
    try:
        with open(target, "rb") as fh:
            head = fh.read(16)
    except OSError as e:
        print(f"dra-look: {path}: {e}", file=sys.stderr)
        return False
    if not sniff(head):
        print(f"dra-look: {path}: not a recognized image (png/jpeg/webp/gif/bmp)",
              file=sys.stderr)
        return False
    print(f"[image attached: {target}]")
    print(f"{MARKER} {json.dumps({'path': target}, ensure_ascii=False)}", file=sys.stderr)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="dra-look",
        description="See an image file with your own vision (png/jpeg/webp/gif/bmp).",
        epilog="Paths may be relative to the current directory. Multiple paths are allowed.",
    )
    parser.add_argument("paths", nargs="+", metavar="PATH", help="Image file(s) to look at")
    args = parser.parse_args()
    return 0 if all([look(p) for p in args.paths]) else 1


if __name__ == "__main__":
    sys.exit(main())
