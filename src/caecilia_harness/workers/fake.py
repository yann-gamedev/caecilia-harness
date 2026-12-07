"""Deterministic worker for tests, chaos tests and `caecilia run --worker fake` demos.

It writes fixed files into the worktree; it never calls a model or runs commands.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from caecilia_harness.core.models import (
    Budget,
    ContextPack,
    RunHandle,
    TaskSpec,
    Usage,
    WorkerCapabilities,
    WorkerEvent,
    WorkerReport,
    WorkerResult,
    Workspace,
)
from caecilia_harness.workers.dispatch import dispatch_id_for, result_from_report
from caecilia_harness.workers.errors import UnknownRunHandleError

#: Written when no `files` are given and the task may touch the whole repo: the task
#: instructions (the CLI goal) as a note.
DEFAULT_FILE = "CAECILIA_FAKE.md"
_WHOLE_REPO: tuple[list[str], ...] = (["**"], [])


def _short_id(spec: TaskSpec) -> str:
    """The task's id in its plan (without the `<run_id>-` prefix)."""
    return spec.id.removeprefix(f"{spec.run_id}-")


def default_file(spec: TaskSpec) -> str:
    """Where the fake worker writes when no `files` are given, inside the task's write set.

    Whole-repo tasks keep the M1 file. Otherwise: the first pattern if it is a literal path,
    else `<literal prefix of the first pattern>/caecilia_fake_<plan id>.md`.
    """
    if spec.write_set in _WHOLE_REPO:
        return DEFAULT_FILE
    first = spec.write_set[0]
    if "*" not in first and "?" not in first:
        return first
    prefix: list[str] = []
    for segment in first.split("/"):
        if "*" in segment or "?" in segment:
            break
        prefix.append(segment)
    return "/".join([*prefix, f"caecilia_fake_{_short_id(spec)}.md"])


@dataclass
class _FakeRun:
    task: asyncio.Task[WorkerResult]
    events: list[WorkerEvent] = field(default_factory=list)


class FakeWorker:
    """`core.ports.WorkerAdapter` that writes `files` and reports success.

    `fail_with` makes every task fail with that error; `fail_for` maps a task's plan id (the
    end of its id) to an error, so one task of a multi-task run can fail on its own.
    """

    id: str = "fake"

    def __init__(
        self,
        files: dict[str, str] | None = None,
        delay_s: float = 0.0,
        fail_with: str | None = None,
        spawn_log: Path | None = None,
        fail_for: Mapping[str, str] | None = None,
        delays: Mapping[str, float] | None = None,
        usage: Usage | None = None,
    ) -> None:
        self.files = files
        self.fail_for = dict(fail_for or {})
        self.delay_s = delay_s
        #: Per-task delay by plan id, overriding `delay_s` (parallel and chaos tests).
        self.delays = dict(delays or {})
        #: Reported once per attempt as a durable usage event (run budget tests).
        self.usage = usage
        self.fail_with = fail_with
        self.spawn_log = spawn_log
        #: Every context pack received, in start order (tests inspect handoff notes).
        self.contexts: list[ContextPack] = []
        self._runs: dict[tuple[str, int], _FakeRun] = {}
        self._attempts: dict[str, int] = {}

    def capabilities(self) -> WorkerCapabilities:
        return WorkerCapabilities(
            streams_events=True,
            supports_cancel=True,
            supports_resume=False,
            reports_usage=False,
            edits_files=True,
            needs_network=False,
        )

    async def start(
        self, spec: TaskSpec, ctx: ContextPack, ws: Workspace, budget: Budget
    ) -> RunHandle:
        attempt = self._attempts.get(spec.id, 0) + 1
        self._attempts[spec.id] = attempt
        handle = RunHandle(task_id=spec.id, worker=self.id, attempt=attempt)
        self.contexts.append(ctx)
        if self.spawn_log is not None:
            # One line per start: chaos tests count these to detect duplicate spawns.
            with self.spawn_log.open("a", encoding="utf-8") as fh:
                fh.write(f"{spec.id}:{attempt}\n")
        dispatch_id = self.report_dispatch_id(spec, ctx, attempt)
        run = _FakeRun(task=asyncio.create_task(self._work(spec, Path(ws.path), dispatch_id)))
        self._runs[(handle.task_id, handle.attempt)] = run
        return handle

    def report_dispatch_id(self, spec: TaskSpec, ctx: ContextPack, attempt: int) -> str:
        """The dispatch id put in the final report; tests override it to send a stale one."""
        return dispatch_id_for(spec, ctx, attempt)

    async def _work(self, spec: TaskSpec, worktree: Path, dispatch_id: str) -> WorkerResult:
        if self.files is not None:
            files = self.files
        else:
            files = {default_file(spec): spec.instructions + "\n"}
        for rel, content in files.items():
            target = worktree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        delay = self.delays.get(_short_id(spec), self.delay_s)
        if delay:
            await asyncio.sleep(delay)
        error = self.fail_for.get(_short_id(spec), self.fail_with)
        if error is not None:
            return WorkerResult(task_id=spec.id, success=False, summary="", error=error)
        report = WorkerReport(
            dispatch_id=dispatch_id,
            status="done",
            summary=f"wrote {', '.join(files)}",
            files=list(files),
        )
        return result_from_report(spec.id, report)

    async def events(self, handle: RunHandle) -> AsyncIterator[WorkerEvent]:
        run = self._get(handle)
        yield WorkerEvent(kind="progress", data={"status": "started"})
        result = await self._finish(run, handle)
        if self.usage is not None:
            yield WorkerEvent(kind="usage", data=self.usage.model_dump(), durable=True)
        yield WorkerEvent(
            kind="progress",
            data={"status": "finished", "success": result.success, "error": result.error},
            durable=True,
        )

    async def cancel(self, handle: RunHandle, mode: Literal["soft", "hard"]) -> None:
        self._get(handle).task.cancel()

    async def result(self, handle: RunHandle) -> WorkerResult:
        return await self._finish(self._get(handle), handle)

    async def _finish(self, run: _FakeRun, handle: RunHandle) -> WorkerResult:
        try:
            return await asyncio.shield(run.task)
        except asyncio.CancelledError:
            if not run.task.cancelled():
                raise
            return WorkerResult(
                task_id=handle.task_id, success=False, summary="", error="cancelled"
            )

    def _get(self, handle: RunHandle) -> _FakeRun:
        try:
            return self._runs[(handle.task_id, handle.attempt)]
        except KeyError:
            raise UnknownRunHandleError(handle) from None
