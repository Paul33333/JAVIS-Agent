"""A turn's process as stored: `messages.segments` (and `turn_checkpoints`).

The loop builds two fields twice over for the live stream's sake: a tool call's
`content` is its `command`, a tool response's `responseText` is its `content`.
Stored, the second copy is only weight — the main line had 46 MB of segments
after three weeks, half of the tool part duplicates, and `\\uXXXX` escapes made
every Chinese character six bytes. Every reader takes either field
(`command || content`, `responseText || content`), so the copy is dropped when
it is identical, and the JSON is written as UTF-8.

Stdlib only: `core/db.py` runs `compact` over old rows at start.
"""
import json
from typing import Any, List


def compact(segments: List[Any]) -> List[Any]:
    """The segments without their duplicate fields (lossless: a field is
    dropped only when it equals the one every reader falls back to)."""
    out = []
    for seg in segments:
        if isinstance(seg, dict):
            kind = seg.get("type")
            if kind == "tool_call" and "command" in seg and seg.get("content") == seg["command"]:
                seg = {k: v for k, v in seg.items() if k != "content"}
            elif kind == "tool_resp" and "responseText" in seg and seg["responseText"] == seg.get("content"):
                seg = {k: v for k, v in seg.items() if k != "responseText"}
        out.append(seg)
    return out


def dumps(segments: List[Any]) -> str:
    """How segments are written to the database."""
    return json.dumps(compact(segments), ensure_ascii=False)
