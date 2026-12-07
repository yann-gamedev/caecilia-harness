"""Dispatch ids fence attempts; reports reach `worker.result` and `caecilia status` (EXT-04)."""

from __future__ import annotations

import os
from pathlib import Path

from caecilia_harness.bootstrap import get_run_status
from caecilia_harness.core.models import (
    Budget,
    ContextPack,
    TaskSpec,
    WorkerReport,
    WorkerResult,
    Workspace,
)
from caecilia_harness.core.states import TaskState
from caecilia_harness.security.env import agent_env
from caecilia_harness.store.events import SqliteEventStore
from caecilia_harness.workers.dispatch import result_from_report
from caecilia_harness.workers.external.base import ExternalAgentWorker
from caecilia_harness.workers.external.profile import profile_for
from caecilia_harness.workers.fake import FakeWorker
from tests.integration.conftest import git
from tests.integration.test_orchestrator import (  # noqa: F401 - `store` is a fixture
    _create,
    _orchestrator,
    store,
)


def _payloads(store: SqliteEventStore, kind: str) -> list[dict[str, object]]:  # noqa: F811
    return [e.payload for e in store.read_stream("task:t1") if e.type == kind]


class LateReportWorker(FakeWorker):
    """Attempt 1 fails (transient); attempt 2 hands in attempt 1's report, arriving late."""

    async def _work(self, spec: TaskSpec, worktree: Path, dispatch_id: str) -> WorkerResult:
        if len(self.contexts) == 1:
            return WorkerResult(task_id=spec.id, success=False, summary="", error="transient")
        return await super()._work(spec, worktree, dispatch_id)

    def report_dispatch_id(self, spec: TaskSpec, ctx: ContextPack, attempt: int) -> str:
        first = self.contexts[0].dispatch_id
        assert first is not None
        return first


async def test_report_from_an_older_attempt_cannot_finish_the_new_one(
    store: SqliteEventStore,  # noqa: F811
    git_repo: Path,
) -> None:
    head = git(git_repo, "rev-parse", "main")
    worker = LateReportWorker(files={"NOTES.md": "notes\n"})
    orch = _orchestrator(store, git_repo, worker)
    await orch.run(_create(orch, git_repo))

    first, second = (ctx.dispatch_id for ctx in worker.contexts[:2])
    assert first is not None and second is not None and first != second
    assert first.startswith("t1:1:") and second.startswith("t1:2:")
    started = [p["dispatch_id"] for p in _payloads(store, "worker.started")]
    assert started[:2] == [first, second]

    results = _payloads(store, "worker.result")
    assert str(results[1]["error"]).startswith("stale_dispatch")
    assert results[1]["report"] is None
    assert store.get_task("t1").state is not TaskState.DONE
    assert git(git_repo, "rev-parse", "main") == head


async def test_report_is_stored_and_shown_by_status(
    store: SqliteEventStore,  # noqa: F811
    git_repo: Path,
) -> None:
    worker = FakeWorker(files={"NOTES.md": "notes\n"})
    orch = _orchestrator(store, git_repo, worker)
    run_id = _create(orch, git_repo)
    await orch.run(run_id)

    [result] = _payloads(store, "worker.result")
    report = result["report"]
    assert isinstance(report, dict)
    assert report["status"] == "done"
    assert report["dispatch_id"] == worker.contexts[0].dispatch_id
    assert result["warnings"] == []
    status = get_run_status(run_id)
    assert status is not None and status.tasks[0].summary == "wrote NOTES.md"


class WrongFilesWorker(FakeWorker):
    """Reports a file it did not touch and leaves out the one it wrote."""

    async def _work(self, spec: TaskSpec, worktree: Path, dispatch_id: str) -> WorkerResult:
        await super()._work(spec, worktree, dispatch_id)
        report = WorkerReport(
            dispatch_id=dispatch_id, status="done", summary="Done.", files=["OTHER.md"]
        )
        return result_from_report(spec.id, report)


async def test_file_list_differing_from_the_diff_is_a_warning(
    store: SqliteEventStore,  # noqa: F811
    git_repo: Path,
) -> None:
    orch = _orchestrator(store, git_repo, WrongFilesWorker(files={"NOTES.md": "n\n"}))
    await orch.run(_create(orch, git_repo))
    assert store.get_task("t1").state is TaskState.DONE  # the diff decides, not the list
    [result] = _payloads(store, "worker.result")
    assert result["warnings"] == [
        "reported but not changed: OTHER.md",
        "changed but not reported: NOTES.md",
    ]


class FailedReportWorker(FakeWorker):
    async def _work(self, spec: TaskSpec, worktree: Path, dispatch_id: str) -> WorkerResult:
        report = WorkerReport(
            dispatch_id=dispatch_id, status="failed", summary="The API key fixture is missing."
        )
        return result_from_report(spec.id, report)


async def test_status_shows_the_report_of_a_failed_task(
    store: SqliteEventStore,  # noqa: F811
    git_repo: Path,
) -> None:
    orch = _orchestrator(store, git_repo, FailedReportWorker())
    run_id = _create(orch, git_repo)
    await orch.run(run_id)
    status = get_run_status(run_id)
    assert status is not None and status.tasks[0].state == "FAILED"
    summary = status.tasks[0].summary
    assert "worker_reported_failed" in summary
    assert "The API key fixture is missing." in summary


# --- external agent: report missing or stale ------------------------------------------------

SPEC = TaskSpec(id="t1", run_id="r1", title="demo", instructions="demo", write_set=["**"])


async def _agent_result(tmp_path: Path, **env: str) -> WorkerResult:
    profile = profile_for("fake-agent")
    worker = ExternalAgentWorker(profile, env={**agent_env(profile, os.environ), **env})
    ws = Workspace(task_id="t1", path=str(tmp_path), branch="t", base_commit="abc")
    ctx = ContextPack(task=SPEC, dispatch_id="t1:2:5")
    return await worker.result(await worker.start(SPEC, ctx, ws, Budget()))


async def test_agent_report_names_the_dispatch_it_was_given(tmp_path: Path) -> None:
    result = await _agent_result(tmp_path)
    assert result.success, result.error
    assert result.report is not None and result.report.dispatch_id == "t1:2:5"
    assert result.summary == "Wrote FAKE_AGENT.md."


async def test_agent_without_report_fails_with_no_report(tmp_path: Path) -> None:
    result = await _agent_result(tmp_path, FAKE_AGENT_REPORT="none")
    assert not result.success
    assert result.error is not None and result.error.startswith("no_report")
    assert (tmp_path / "FAKE_AGENT.md").is_file()  # the work stays for the harness diff


async def test_agent_with_stale_report_fails(tmp_path: Path) -> None:
    result = await _agent_result(tmp_path, FAKE_AGENT_DISPATCH="t1:1:3")
    assert not result.success
    assert result.error is not None and result.error.startswith("stale_dispatch")
