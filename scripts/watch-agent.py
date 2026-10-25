#!/usr/bin/env python3
"""Follow a subagent's transcript as it is written.

omp keeps one JSONL per subagent under
~/.omp/agent/sessions/<project>/<session>/<AgentName>.jsonl and appends to it
live, so `history://<name>` (which only the agent's own tools resolve) has a
plain-file equivalent anyone can read.

    scripts/watch-agent.py                 # list the agents of the newest session
    scripts/watch-agent.py SlotApi         # replay it, then follow
    scripts/watch-agent.py SlotApi --tail 20   # just the last 20 events, no follow

One line per event: assistant prose in full, tool calls as name + the argument
that identifies them, tool results trimmed to their first line. That is enough
to see where an agent is without drowning in the file reads.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path.home() / ".omp" / "agent" / "sessions"
# A tool's most identifying argument, in the order worth printing.
KEYS = ("path", "command", "pattern", "input", "content", "i", "task")


def newest_session() -> Path:
    projects = [p for p in ROOT.iterdir() if p.is_dir()] if ROOT.is_dir() else []
    sessions = [d for p in projects for d in p.iterdir() if d.is_dir()]
    if not sessions:
        sys.exit(f"no sessions under {ROOT}")
    return max(sessions, key=lambda d: d.stat().st_mtime)


def describe(msg: dict) -> list[str]:
    role = msg.get("role", "?")
    content = msg.get("content")
    if not isinstance(content, list):
        return [f"{role}: {content}"] if content else []
    out = []
    for c in content:
        kind = c.get("type")
        if kind == "text" and c.get("text", "").strip():
            out.append("\n" + c["text"].rstrip())
        elif kind == "tool_use":
            arg = next((str(c["input"][k]) for k in KEYS
                        if isinstance(c.get("input"), dict) and k in c["input"]), "")
            out.append(f"  -> {c.get('name')} {arg.splitlines()[0][:120] if arg else ''}")
        elif kind == "tool_result":
            body = c.get("content")
            if isinstance(body, list):
                body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
            first = str(body or "").strip().splitlines()
            out.append(f"     {first[0][:120]}" if first else "     (empty)")
    return out


def emit(line: str) -> None:
    try:
        row = json.loads(line)
    except ValueError:
        return
    if row.get("type") != "message":
        return
    for text in describe(row.get("message") or {}):
        print(text, flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("agent", nargs="?", help="subagent name, e.g. SlotApi")
    ap.add_argument("--session", type=Path, help="session dir (default: newest)")
    ap.add_argument("--tail", type=int, metavar="N", help="last N events, then exit")
    args = ap.parse_args()

    session = args.session or newest_session()
    if not args.agent:
        print(f"{session}\n")
        for f in sorted(session.glob("*.jsonl"), key=lambda f: -f.stat().st_mtime):
            age = time.time() - f.stat().st_mtime
            print(f"  {f.stem:<24} {f.stat().st_size / 1024:7.0f} KB  "
                  f"last write {age:.0f}s ago")
        return

    path = session / f"{args.agent}.jsonl"
    if not path.exists():
        sys.exit(f"{path} does not exist; run without an argument to list")

    lines = path.read_text(errors="replace").splitlines()
    if args.tail:
        for line in lines[-args.tail:]:
            emit(line)
        return
    for line in lines:
        emit(line)

    with path.open(errors="replace") as f:
        f.seek(0, 2)
        print("\n--- following; Ctrl-C to stop ---", flush=True)
        while True:
            where = f.tell()
            line = f.readline()
            if not line:
                time.sleep(0.5)
                f.seek(where)
                continue
            emit(line)


if __name__ == "__main__":
    main()
