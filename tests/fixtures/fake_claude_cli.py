"""A stand-in for the `claude` CLI that replays recorded stream-JSON output (EXT-02 tests).

It never contacts a model: it prints one of the recordings in
`tests/fixtures/agents/claude_code/<version>/`, with `<WORKTREE>` replaced by its working
directory, and performs the recording's `Write` tool calls there so the harness has a real diff.

Environment variables:

- `FAKE_CLAUDE_MODE`: `success` (default), `not_logged_in`, `usage_limit`, `resume_not_found`,
  `hang` (prints the init line, then waits), `crash` (exits 3 without a result), `garbage`
  (prints a line that is not JSON).
- `FAKE_CLAUDE_TRACE`: file that gets one JSON line per call with `argv` and `stdin`.
- `FAKE_CLAUDE_GONE`: comma-separated ids answered like an unknown `--resume`.
- `FAKE_CLAUDE_STREAM_VERSION`: version reported in the init line (default: the recording's).
- `FAKE_CLAUDE_ECHO`: text added as one more assistant message (used for redaction tests).
- `FAKE_CLAUDE_REPORT=none`: keep the recorded final message without a structured report.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

VERSION = "2.1.337"
FIXTURES = Path(__file__).resolve().parent / "agents" / "claude_code" / VERSION
EXIT_CODES = {"success": 0, "not_logged_in": 1, "usage_limit": 1, "resume_not_found": 1}


def emit(payload: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def localize(value: object, cwd: str) -> object:
    if isinstance(value, str):
        return value.replace("<WORKTREE>", cwd)
    if isinstance(value, list):
        return [localize(item, cwd) for item in value]
    if isinstance(value, dict):
        return {key: localize(item, cwd) for key, item in value.items()}
    return value


def apply_writes(event: dict[str, object]) -> None:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            data = block.get("input")
            if block.get("name") == "Write" and isinstance(data, dict):
                target = Path(str(data["file_path"]))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(data["content"]), encoding="utf-8", newline="\n")


def with_report(text: str, prompt: str) -> str:
    """The recorded final message plus a report for the dispatch named on stdin (EXT-04)."""
    if os.environ.get("FAKE_CLAUDE_REPORT") == "none":
        return text
    match = re.search(r"^dispatch_id: (\S+)$", prompt, re.MULTILINE)
    payload = {
        "dispatch_id": match.group(1) if match else "",
        "status": "done",
        "summary": "Created notes.txt. Ran git status and git log.",
        "files": ["notes.txt"],
        "question": None,
        "notes_for_next": None,
    }
    return f"{text}\n\n```json\n{json.dumps(payload)}\n```"


def replay(name: str, cwd: str, prompt: str = "") -> None:
    stream_version = os.environ.get("FAKE_CLAUDE_STREAM_VERSION")
    echo = os.environ.get("FAKE_CLAUDE_ECHO")
    for line in (FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
        event = localize(json.loads(line), cwd)
        assert isinstance(event, dict)
        if event.get("subtype") == "init" and stream_version:
            event["claude_code_version"] = stream_version
        if event.get("type") == "result" and echo:
            emit(
                {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": echo}]},
                    "session_id": event.get("session_id"),
                }
            )
        if event.get("type") == "result" and not event.get("is_error"):
            event["result"] = with_report(str(event.get("result") or ""), prompt)
        apply_writes(event)
        emit(event)


def main(argv: list[str]) -> int:
    if "--version" in argv or "-v" in argv:
        print(f"{VERSION} (Claude Code)")
        return 0
    prompt = sys.stdin.read()
    trace = os.environ.get("FAKE_CLAUDE_TRACE")
    if trace:
        with open(trace, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"argv": argv, "stdin": prompt}) + "\n")
    mode = os.environ.get("FAKE_CLAUDE_MODE", "success")
    unknown = {s for s in os.environ.get("FAKE_CLAUDE_GONE", "").split(",") if s}
    if "--resume" in argv and argv[argv.index("--resume") + 1] in unknown:
        mode = "resume_not_found"
    cwd = str(Path.cwd())
    if mode == "hang":
        emit({"type": "system", "subtype": "init", "session_id": "hang-session"})
        while True:
            time.sleep(0.2)
    if mode == "crash":
        emit({"type": "system", "subtype": "init", "session_id": "crash-session"})
        print("fatal: fake claude crashed on purpose", file=sys.stderr)
        return 3
    if mode == "garbage":
        print("this is not stream json")
        return 0
    replay(mode, cwd, prompt)
    return EXIT_CODES[mode]


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
