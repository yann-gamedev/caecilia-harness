"""Claude Code adapter against recorded stream-JSON output (EXT-02, ADR-0018).

Every recording under `tests/fixtures/agents/claude_code/<version>/` came from a real
`claude -p --output-format stream-json` run (redacted), except `usage_limit.jsonl`, which is
built by hand (see the README next to it). No test here starts the real CLI.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from caecilia_harness.core.models import (
    Budget,
    ContextPack,
    TaskSpec,
    WorkerEvent,
    WorkerResult,
    Workspace,
)
from caecilia_harness.security.env import agent_env
from caecilia_harness.workers.external.base import AgentOutputError, ParsedLine
from caecilia_harness.workers.external.claude_code import (
    FILE_TOOLS,
    RECORDED_VERSIONS,
    ClaudeCodeArgsError,
    ClaudeCodeWorker,
    ClaudeStreamParser,
    bash_rules,
    build_argv,
)
from caecilia_harness.workers.external.profile import AGENT_PROFILES, profile_for

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
RECORDINGS = FIXTURES / "agents" / "claude_code"
FAKE_CLI = FIXTURES / "fake_claude_cli.py"
VERSION = "2.1.337"
SESSION = "c45e997f-f186-486a-a921-1733b4c2ce9c"  # session id in success.jsonl
SPEC = TaskSpec(
    id="t1",
    run_id="r1",
    title="write notes",
    instructions="UNIQUE-INSTRUCTIONS-MARKER: create notes.txt",
    acceptance=["notes.txt exists"],
    write_set=["notes.txt"],
)
SKIP_FLAGS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions")
VENDOR_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")


def _recording(name: str) -> list[str]:
    return (RECORDINGS / VERSION / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()


def _parse(
    name: str, parser: ClaudeStreamParser | None = None
) -> tuple[ClaudeStreamParser, list[ParsedLine]]:
    parser = parser or ClaudeStreamParser()
    parsed = [p for p in (parser(line) for line in _recording(name)) if p is not None]
    return parser, parsed


def _events(parsed: list[ParsedLine]) -> list[WorkerEvent]:
    return [e for p in parsed for e in (p.event, *p.events) if e is not None]


# --- argv ---------------------------------------------------------------------------------


def test_default_argv_is_headless_and_never_skips_permissions() -> None:
    argv = build_argv(profile_for("claude-code"))
    assert argv[:5] == ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    assert not set(argv) & set(SKIP_FLAGS)
    assert "bypassPermissions" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert "--restricted" in argv and "--strict-mcp-config" in argv
    # No shell at all without allow_commands.
    assert argv[argv.index("--tools") + 1] == ",".join(FILE_TOOLS)
    assert "Bash" not in argv[argv.index("--allowedTools") + 1]
    assert "--resume" not in argv and "--model" not in argv


def test_allow_commands_become_bash_rules_only() -> None:
    argv = build_argv(
        profile_for("claude-code"), allow_commands=[["uv", "run", "pytest"], ["git", "status"]]
    )
    assert argv[argv.index("--tools") + 1] == ",".join([*FILE_TOOLS, "Bash"])
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert allowed == [
        *FILE_TOOLS,
        "Bash(uv run pytest)",
        "Bash(uv run pytest *)",
        "Bash(git status)",
        "Bash(git status *)",
    ]


@pytest.mark.parametrize(
    "prefix", [["rm", "-rf *"], ["git", "a,b"], ["echo", "(x)"], ["sh", "-c", "'x'"], ["a", ""]]
)
def test_allow_commands_that_would_widen_a_rule_are_refused(prefix: list[str]) -> None:
    with pytest.raises(ClaudeCodeArgsError, match="allow_commands"):
        bash_rules([prefix])


def test_model_resume_and_extra_args() -> None:
    profile = profile_for("claude-code", model="sonnet", extra_args=("--effort", "high"))
    argv = build_argv(profile, resume="abc")
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--resume") + 1] == "abc"
    assert argv[-2:] == ["--effort", "high"]


@pytest.mark.parametrize(
    "flag",
    [
        "--dangerously-skip-permissions",
        "--permission-mode=bypassPermissions",
        "--allowedTools",
        "--settings",
        "--output-format",
    ],
)
def test_extra_args_cannot_change_protocol_or_permissions(flag: str) -> None:
    profile = replace(profile_for("claude-code"), extra_args=(flag,))
    with pytest.raises(ClaudeCodeArgsError, match="extra_args"):
        build_argv(profile)


def test_unsafe_permissions_only_when_asked() -> None:
    argv = build_argv(profile_for("claude-code"), unsafe_permissions=True)
    assert "--dangerously-skip-permissions" in argv
    assert "--restricted" not in argv  # it refuses bypassPermissions


# --- env ----------------------------------------------------------------------------------


def test_subscription_env_has_no_vendor_api_key() -> None:
    parent = {"PATH": "x", **{name: "sk-ant-parent" for name in VENDOR_KEYS}}
    env = agent_env(profile_for("claude-code", auth="subscription"), parent)
    assert not set(env) & set(VENDOR_KEYS)
    assert env["PATH"] == "x"


def test_api_key_env_has_exactly_the_anthropic_variable() -> None:
    parent = {"PATH": "x", **{name: "from-shell" for name in VENDOR_KEYS}}
    env = agent_env(profile_for("claude-code", auth="api-key"), parent, "sk-ant-from-keyring")
    assert [name for name in env if name in VENDOR_KEYS] == ["ANTHROPIC_API_KEY"]
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-from-keyring"


# --- parser on recordings -----------------------------------------------------------------


def test_success_recording_maps_to_events_usage_and_session() -> None:
    parser, parsed = _parse("success")
    events = _events(parsed)
    assert parser.session_id == SESSION
    assert parser.version == VERSION

    started = events[0]
    assert started.kind == "progress" and started.durable
    assert started.data["session_id"] == SESSION
    assert "warning" not in started.data

    calls = [e.data for e in events if e.kind == "tool_call"]
    assert [c["name"] for c in calls] == ["Write", "Bash", "Bash", "Bash"]
    assert set(calls[0]["input"]) == {"file_path"}  # file contents are not kept in events
    assert calls[1]["input"]["command"] == "git status"
    results = [e.data for e in events if e.kind == "tool_result"]
    assert [r["name"] for r in results] == ["Write", "Bash", "Bash", "Bash"]
    assert results[-1]["ok"] is False  # the denied shell write
    denied = [e.data for e in events if e.data.get("status") == "permission_denied"]
    assert denied == [{"status": "permission_denied", "tool": "Bash", "reason": "mode"}]
    texts = [e.data["text"] for e in events if e.kind == "log"]
    assert texts and all(len(text) <= 200 for text in texts)

    [usage] = [e for e in events if e.kind == "usage"]
    assert usage.durable
    assert usage.data == {"input_tokens": 10 + 2114 + 42506, "output_tokens": 1035}
    report = parsed[-1].report
    assert report is not None and report.ok and report.error is None
    assert report.summary.startswith("Three of the four steps ran")
    assert report.usage is not None and report.usage.cost_usd == pytest.approx(0.00136636)


def test_not_logged_in_maps_to_agent_auth() -> None:
    _, parsed = _parse("not_logged_in")
    report = parsed[-1].report
    assert report is not None and not report.ok
    assert report.error is not None and report.error.startswith("agent_auth:")
    assert "/login" in report.error and "claude auth login" in report.error


def test_usage_limit_maps_to_agent_quota() -> None:
    _, parsed = _parse("usage_limit")
    assert any(e.data.get("status") == "rate_limited" for e in _events(parsed))
    report = parsed[-1].report
    assert report is not None and not report.ok
    assert report.error is not None and report.error.startswith("agent_quota:")
    assert not report.error.startswith("transient")  # never retried automatically


def test_unknown_resume_target_is_flagged() -> None:
    parser, parsed = _parse("resume_not_found")
    report = parsed[-1].report
    assert parser.resume_not_found
    assert report is not None and report.error is not None
    assert report.error.startswith("agent_resume_failed:")


def test_unknown_event_types_are_ignored() -> None:
    parser = ClaudeStreamParser()
    assert parser(json.dumps({"type": "something_new", "x": 1})) is None
    assert parser(json.dumps({"type": "system", "subtype": "brand_new"})) is None
    assert parser("") is None


@pytest.mark.parametrize(
    "line",
    [
        "not json at all",
        json.dumps(["a"]),
        json.dumps({"no": "type"}),
        json.dumps({"type": "result", "result": "x"}),
        json.dumps({"type": "system", "subtype": "init"}),
    ],
)
def test_unreadable_output_fails_with_the_version(line: str) -> None:
    parser = ClaudeStreamParser(version="9.9.9")
    with pytest.raises(AgentOutputError, match=r"format output Claude Code versi 9.9.9 belum"):
        parser(line)


def test_unrecorded_version_warns_once_per_worker() -> None:
    worker = _worker({})
    init = json.loads(_recording("success")[0])
    init["claude_code_version"] = "9.0.0"
    first = worker.new_parser()(json.dumps(init))
    second = worker.new_parser()(json.dumps(init))
    assert first is not None and first.event is not None
    assert "9.0.0" in first.event.data["warning"]
    assert second is not None and second.event is not None
    assert "warning" not in second.event.data


def test_profile_records_the_verified_version() -> None:
    assert AGENT_PROFILES["claude-code"].verified_version in RECORDED_VERSIONS


# --- worker with the replaying fake CLI ---------------------------------------------------


def _worker(env: dict[str, str]) -> ClaudeCodeWorker:
    profile = replace(profile_for("claude-code"), binary=sys.executable)
    full = {**agent_env(profile, os.environ), **env}
    return ClaudeCodeWorker(profile, env=full, leading_args=(str(FAKE_CLI),), grace_s=0.5)


async def _run(
    worker: ClaudeCodeWorker, tmp_path: Path, ctx: ContextPack | None = None
) -> tuple[list[WorkerEvent], WorkerResult]:
    ws = Workspace(task_id="t1", path=str(tmp_path), branch="task", base_commit="abc")
    handle = await worker.start(SPEC, ctx or ContextPack(task=SPEC), ws, Budget())
    events = [event async for event in worker.events(handle)]
    return events, await asyncio.wait_for(worker.result(handle), 30)


def _trace(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    trace = tmp_path.parent / f"{tmp_path.name}-trace.jsonl"
    return trace, {"FAKE_CLAUDE_TRACE": str(trace)}


def _calls(trace: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]


async def test_prompt_goes_through_stdin_and_files_land_in_the_worktree(tmp_path: Path) -> None:
    trace, env = _trace(tmp_path)
    events, result = await _run(_worker(env), tmp_path)
    assert result.success, result.error
    assert result.usage is not None and result.usage.output_tokens == 1035
    assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "n\n"
    [call] = _calls(trace)
    argv = call["argv"]
    assert isinstance(argv, list)
    assert "UNIQUE-INSTRUCTIONS-MARKER" in str(call["stdin"])
    assert not any("UNIQUE-INSTRUCTIONS-MARKER" in arg for arg in argv)
    assert not set(argv) & set(SKIP_FLAGS)
    assert any(e.data.get("session_id") == SESSION and e.durable for e in events)


async def test_not_logged_in_is_reported_not_the_exit_code(tmp_path: Path) -> None:
    _, result = await _run(_worker({"FAKE_CLAUDE_MODE": "not_logged_in"}), tmp_path)
    assert not result.success
    assert result.error is not None and result.error.startswith("agent_auth:")


async def test_usage_limit_is_agent_quota(tmp_path: Path) -> None:
    _, result = await _run(_worker({"FAKE_CLAUDE_MODE": "usage_limit"}), tmp_path)
    assert result.error is not None and result.error.startswith("agent_quota:")


async def test_unreadable_output_fails_the_task(tmp_path: Path) -> None:
    _, result = await _run(_worker({"FAKE_CLAUDE_MODE": "garbage"}), tmp_path)
    assert not result.success
    assert result.error is not None
    assert "format output Claude Code versi" in result.error


async def test_resume_sends_only_the_rework_summary(tmp_path: Path) -> None:
    trace, env = _trace(tmp_path)
    ctx = ContextPack(
        task=SPEC, handoff_notes=["gate failed: notes.txt is empty"], resume_session="s-1"
    )
    _, result = await _run(_worker(env), tmp_path, ctx)
    assert result.success, result.error
    [call] = _calls(trace)
    argv = call["argv"]
    assert isinstance(argv, list) and argv[argv.index("--resume") + 1] == "s-1"
    stdin = str(call["stdin"])
    assert "gate failed: notes.txt is empty" in stdin
    assert "UNIQUE-INSTRUCTIONS-MARKER" not in stdin  # the old context is not sent again
    # A resumed session is still a new attempt: it gets the new dispatch id and report format.
    assert "dispatch_id: t1:1:0" in stdin
    assert "How to finish:" in stdin


async def test_failed_resume_starts_a_new_session(tmp_path: Path) -> None:
    trace, env = _trace(tmp_path)
    worker = _worker({**env, "FAKE_CLAUDE_GONE": "gone"})
    ctx = ContextPack(task=SPEC, handoff_notes=["rework note"], resume_session="gone")
    events, result = await _run(worker, tmp_path, ctx)
    assert result.success, result.error
    first, second = _calls(trace)
    assert "--resume" in first["argv"]  # type: ignore[operator]
    assert "--resume" not in second["argv"]  # type: ignore[operator]
    assert "UNIQUE-INSTRUCTIONS-MARKER" in str(second["stdin"])
    assert "rework note" in str(second["stdin"])
    assert any(e.data.get("status") == "resume_failed" for e in events)
    # The dead session is not offered again on the next attempt.
    _, again = await _run(worker, tmp_path, ctx)
    assert again.success
    assert "--resume" not in _calls(trace)[-1]["argv"]  # type: ignore[operator]


async def test_echoed_key_is_redacted(tmp_path: Path) -> None:
    canary = "sk-ant-api03-CANARY-EXT-02-abcdefgh"
    events, result = await _run(_worker({"FAKE_CLAUDE_ECHO": canary}), tmp_path)
    assert result.success
    assert canary not in json.dumps([e.data for e in events])
