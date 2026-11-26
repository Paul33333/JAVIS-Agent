"""
Turn records: the process of a conversation's earlier turns, as files the agent
can search.

A follow-up turn's history keeps only the questions and final answers; tool
calls, their outputs and the reasoning are stripped. That is the cross-turn
compression, and like any compression it is lossy, so this is its backup. The
data already exists: `messages.segments` holds every step of a turn, including
rounds a compaction folded away. It only needs a way in.

On a follow-up turn the backend renders them to /tmp/dra_history/turn-<N>.txt.
That is outside /home/user, so they never enter a snapshot; the database stays
the one source. No model call and no new tool: nothing costs a token until the
agent chooses to grep, and sub-agents share the sandbox.
"""

import json
from typing import Any, Dict, List, Optional

from agent import turn_checkpoints
from core.config import config, redact_secrets
from shared.context_compaction import unfold_tool_json

RECORDS_DIR = "/tmp/dra_history"


def record_path(turn: int) -> str:
    return f"{RECORDS_DIR}/turn-{turn}.txt"


def _tool_output(text: str) -> str:
    """One line per output line, so grep returns a hit and not the whole
    output. A long response was cut when it was persisted, which leaves invalid
    JSON: unescape its newlines anyway."""
    unfolded = unfold_tool_json(text)
    if unfolded == text and text.lstrip().startswith("{"):
        return text.replace("\\n", "\n")
    return unfolded


def _segments(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    try:
        segments = json.loads(row.get("segments") or "[]")
    except (TypeError, ValueError):
        return []
    return [s for s in segments if isinstance(s, dict)] if isinstance(segments, list) else []


def _render_segment(seg: Dict[str, Any]) -> Optional[str]:
    kind, content = seg.get("type"), seg.get("content") or ""
    if kind == "think":
        return f"### THINKING\n{content}"
    if kind == "tool_call":
        # The model's own one-line label for the step, when it gave one: the
        # first thing a grep for "what did I do about X" hits.
        desc = seg.get("description")
        head = f"### COMMAND — {desc}" if isinstance(desc, str) and desc.strip() else "### COMMAND"
        return f"{head}\n$ {seg.get('command') or content}"
    if kind == "tool_resp":
        return f"### TOOL OUTPUT\n{_tool_output(seg.get('responseText') or content)}"
    if kind == "steer":
        who = "JAVIS" if seg.get("sender") else "USER"
        return f"### {who} (during the turn)\n{content}"
    if kind == "answer":
        return f"### ANSWER\n{content}"
    return None  # compaction / notice: bookkeeping, every step is here anyway


def _render_turn(number: int, user: Dict[str, Any], replies: List[Dict[str, Any]]) -> str:
    parts = [f"# Turn {number} ({user.get('created_at') or 'unknown time'})",
             f"### USER\n{user.get('content') or ''}"]
    if not replies:
        parts.append("(This turn was cancelled or interrupted: its process was not saved.)")
    for row in replies:
        if turn_checkpoints.is_cut_short(row.get("error")):
            parts.append(f"(This turn did not answer: {row['error']}. What it had done:)")
        elif row.get("error"):
            parts.append(f"(This turn FAILED: {row['error']}. Its workspace files were not kept.)")
        rendered = [t for t in map(_render_segment, _segments(row)) if t]
        if not rendered and row.get("content"):
            rendered = [f"### ANSWER\n{row['content']}"]
        parts.extend(rendered)
    return "\n\n".join(parts) + "\n"


def render_records(rows: List[Dict[str, Any]], max_chars: int) -> Dict[int, str]:
    """{turn number: record text} for a conversation's message rows, oldest
    first. A trailing question with no reply is the turn being started now.
    Past `max_chars` in total, the oldest turns are left out."""
    turns: List[tuple] = []
    for row in rows:
        if row.get("role") == "user":
            turns.append((row, []))
        elif row.get("role") == "assistant" and turns:
            turns[-1][1].append(row)
    if turns and not turns[-1][1]:
        turns.pop()
    out: Dict[int, str] = {}
    used = 0
    for number, (user, replies) in reversed(list(enumerate(turns, start=1))):
        text = redact_secrets(_render_turn(number, user, replies))
        if out and used + len(text) > max_chars:
            break
        out[number] = text[:max_chars]
        used += len(out[number])
    return out


def conversation_records(rows: List[Dict[str, Any]]) -> Dict[str, str]:
    """{sandbox path: text} for this conversation's earlier turns."""
    records = render_records(rows, config.turn_records_max_chars)
    return {record_path(n): text for n, text in records.items()}
