"""`caecilia run --worker claude-code` end to end with a fake `claude` on PATH (EXT-02).

The fake replays the recorded stream JSON of Claude Code 2.1.337; no test starts the real CLI.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from caecilia_harness import bootstrap
from caecilia_harness.bootstrap import AppError, get_run_status, list_runs, make_worker
from caecilia_harness.interfaces.cli import app
from caecilia_harness.paths import db_path
from caecilia_harness.store.db import open_readonly
from caecilia_harness.store.events import SqliteEventStore
from tests.integration.conftest import git

runner = CliRunner()
FAKE_CLI = Path(__file__).resolve().parents[1] / "fixtures" / "fake_claude_cli.py"
SESSION = "c45e997f-f186-486a-a921-1733b4c2ce9c"  # session id in success.jsonl


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a `claude` that runs the replaying fake first on PATH; returns its trace file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        shim = bin_dir / "claude.cmd"
        shim.write_text(f'@echo off\n"{sys.executable}" "{FAKE_CLI}" %*\n', encoding="utf-8")
    else:
        shim = bin_dir / "claude"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLI}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    trace = tmp_path / "claude-trace.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_TRACE", str(trace))
    return trace


def _calls(trace: Path) -> list[dict[str, list[str] | str]]:
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]


def _config(repo: Path, check: list[str], extra: str = "") -> None:
    check_toml = ", ".join(json.dumps(part) for part in check)  # JSON strings are TOML too
    (repo / ".caecilia.toml").write_text(
        f'worker = "claude-code"\ncheck = [{check_toml}]\n{extra}'
        '[agents.claude-code]\nauth = "subscription"\n',
        encoding="utf-8",
    )
    git(repo, "add", ".caecilia.toml")
    git(repo, "commit", "-qm", "config")


def _task_events(task_id: str) -> list[tuple[str, dict[str, object]]]:
    store = SqliteEventStore(open_readonly(db_path()))
    try:
        return [(e.type, e.payload) for e in store.read_stream(f"task:{task_id}")]
    finally:
        store.close()


def test_claude_code_task_merges_through_the_gate(git_repo: Path, fake_claude: Path) -> None:
    _config(git_repo, [sys.executable, "-c", "print(1)"], "allow_commands = [['uv', 'run']]\n")
    result = runner.invoke(
        app,
        ["run", "tulis notes.txt", "--repo", str(git_repo), "--auto-merge", "--plain"],
    )
    assert result.exit_code == 0, result.output
    assert git(git_repo, "show", "main:notes.txt") == "n"
    status = get_run_status()
    assert status is not None and status.tasks[0].state == "DONE"

    [call] = _calls(fake_claude)
    argv = call["argv"]
    assert isinstance(argv, list)
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--allowedTools") + 1].endswith("Bash(uv run),Bash(uv run *)")
    assert "tulis notes.txt" in str(call["stdin"])

    sessions = [p for t, p in _task_events(status.tasks[0].id) if t == "worker.session"]
    assert sessions == [{"session_id": SESSION, "worker": "claude-code", "attempt": 1}]
    [run] = list_runs()
    options = bootstrap._run_created(run.id)["options"]
    assert options["unsafe_agent_permissions"] is False
    assert options["allow_commands"] == [["uv", "run"]]


def test_rework_after_a_failed_gate_resumes_the_session(
    git_repo: Path, fake_claude: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "gate-ran-once"
    script = (
        "import pathlib,sys; m=pathlib.Path(sys.argv[1]); ok=m.exists(); m.touch(); "
        "print('GATE-SAYS-FIX-IT'); sys.exit(0 if ok else 1)"
    )
    _config(git_repo, [sys.executable, "-c", script, str(marker)])
    result = runner.invoke(
        app,
        ["run", "tulis notes.txt", "--repo", str(git_repo), "--auto-merge", "--plain"],
    )
    assert result.exit_code == 0, result.output
    first, second = _calls(fake_claude)
    assert "--resume" not in first["argv"]
    argv = second["argv"]
    assert isinstance(argv, list) and argv[argv.index("--resume") + 1] == SESSION
    assert "GATE-SAYS-FIX-IT" in str(second["stdin"])
    assert "Continue the same task" in str(second["stdin"])


def test_unsafe_agent_permissions_is_explicit_and_recorded(
    git_repo: Path, fake_claude: Path
) -> None:
    _config(git_repo, [sys.executable, "-c", "print(1)"])
    result = runner.invoke(
        app,
        [
            "run",
            "tulis notes.txt",
            "--repo",
            str(git_repo),
            "--auto-merge",
            "--plain",
            "--unsafe-agent-permissions",
        ],
    )
    assert result.exit_code == 0, result.output
    [call] = _calls(fake_claude)
    assert "--dangerously-skip-permissions" in call["argv"]
    [run] = list_runs()
    assert bootstrap._run_created(run.id)["options"]["unsafe_agent_permissions"] is True


def test_not_logged_in_fails_with_login_instructions(
    git_repo: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "not_logged_in")
    _config(git_repo, [sys.executable, "-c", "print(1)"])
    result = runner.invoke(app, ["run", "demo", "--repo", str(git_repo), "--plain"])
    assert result.exit_code == 1, result.output
    status = get_run_status()
    assert status is not None and status.tasks[0].state == "FAILED"
    results = [p for t, p in _task_events(status.tasks[0].id) if t == "worker.result"]
    assert len(results) == 1  # no automatic retry
    error = str(results[0]["error"])
    assert error.startswith("agent_auth:") and "/login" in error


def test_bad_allow_commands_fail_before_the_run(git_repo: Path, fake_claude: Path) -> None:
    with pytest.raises(AppError, match="allow_commands"):
        make_worker("claude-code", allow_commands=[["rm", "-rf *"]])
