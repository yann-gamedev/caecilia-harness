"""Wire concrete adapters into an `Orchestrator`, and the application functions on top of it.

The only module (besides tests) allowed to import every package. Interfaces (CLI now, TUI/GUI
later) call functions here instead of assembling components themselves (ADR-0012).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from caecilia_harness import artifacts
from caecilia_harness.core.graph import GraphNode, topological_order
from caecilia_harness.core.models import (
    Action,
    Event,
    GateReport,
    GraphOp,
    TaskDraft,
    Usage,
    Workspace,
)
from caecilia_harness.core.orchestrator import Orchestrator
from caecilia_harness.core.ports import ModelProvider, UserPrompter, WorkerAdapter
from caecilia_harness.core.prompting import SerializedPrompter
from caecilia_harness.gate.simple import SimpleGate
from caecilia_harness.paths import db_path, harness_home
from caecilia_harness.planning.plan import (
    Plan,
    dump_plan,
    load_plan,
    load_task_file,
    parse_plan,
    plan_id,
    plan_to_specs,
    run_budget,
    single_task_plan,
)
from caecilia_harness.planning.planner import Planner, PlanResult
from caecilia_harness.planning.repo_summary import summarize_repo
from caecilia_harness.project_config import AGENT_NAMES, AgentConfig, WorkerName
from caecilia_harness.providers.deepseek import DeepSeekProvider
from caecilia_harness.providers.limited import LimitedProvider
from caecilia_harness.security.approval import ApprovalPolicy, Approver, ExecRequest
from caecilia_harness.security.env import AGENT_PROVIDERS, agent_env
from caecilia_harness.security.keys import get_api_key
from caecilia_harness.store.db import open_db, open_readonly
from caecilia_harness.store.events import SqliteEventStore
from caecilia_harness.store.lock import WriterLock
from caecilia_harness.store.projections import project_runs_and_tasks
from caecilia_harness.workers.external.base import ExternalAgentWorker
from caecilia_harness.workers.external.claude_code import ClaudeCodeArgsError, ClaudeCodeWorker
from caecilia_harness.workers.external.profile import detect_agent, profile_for
from caecilia_harness.workers.fake import FakeWorker
from caecilia_harness.workers.native.worker import NativeWorker
from caecilia_harness.workspace.exec_runner import ExecRunner
from caecilia_harness.workspace.git import GitError, run_git
from caecilia_harness.workspace.git_worktree import GitWorktreeBackend
from caecilia_harness.workspace.sandbox import detect_sandbox

WorkerKind = WorkerName
WORKER_KINDS: tuple[str, ...] = ("fake", "native", *AGENT_NAMES)
#: Decision D2 (docs/decisions-open.md): the first provider for the native worker.
NATIVE_PROVIDER = "deepseek"


class AppError(Exception):
    """A user-facing problem with the request (bad repo, unknown run, ...)."""


def artifact_info(digest: str) -> tuple[str, int]:
    """Path and size of a stored artifact, for the `artifacts` table."""
    path = artifacts.artifact_path(digest)
    return str(path), path.stat().st_size


def exec_approver(orchestrator: Orchestrator) -> Approver:
    """Adapt the orchestrator's recorded approval flow to the exec runner's `Approver`."""

    async def approve(req: ExecRequest) -> bool:
        action = Action(
            kind="exec",
            task_id=req.task_id or None,
            detail={"argv": list(req.argv), "cwd": str(req.cwd)},
        )
        return await orchestrator.approve(action)

    return approve


def _fake_worker() -> FakeWorker:
    """The demo/test worker. Chaos suite only: environment variables shape it, because the
    chaos tests drive real `caecilia` processes and cannot pass objects in.

    - CAECILIA_FAKE_SPAWN_LOG=<file>: one line per worker start (counts duplicate spawns)
    - CAECILIA_FAKE_DELAYS=a=0.2,b=3,*=1: seconds of work per plan id (`*` = any other task)
    - CAECILIA_FAKE_USAGE=<input>,<output>: tokens reported by every attempt (run budgets)
    """
    spawn_log = os.environ.get("CAECILIA_FAKE_SPAWN_LOG")
    delays: dict[str, float] = {}
    for item in filter(None, os.environ.get("CAECILIA_FAKE_DELAYS", "").split(",")):
        name, _, seconds = item.partition("=")
        delays[name.strip()] = float(seconds)
    usage = None
    if os.environ.get("CAECILIA_FAKE_USAGE"):
        tokens_in, _, tokens_out = os.environ["CAECILIA_FAKE_USAGE"].partition(",")
        usage = Usage(input_tokens=int(tokens_in), output_tokens=int(tokens_out))
    return FakeWorker(
        spawn_log=Path(spawn_log) if spawn_log else None,
        delay_s=delays.pop("*", 0.0),
        delays=delays,
        usage=usage,
    )


def make_provider(api_key: str) -> ModelProvider:
    """Build the model provider for the native worker (decision D2: DeepSeek).

    A separate function so tests can substitute a provider with a recorded transport.
    """
    return DeepSeekProvider(api_key)


def _native_worker(
    model: str | None,
    unsafe_no_sandbox: bool,
    orchestrator_ref: list[Orchestrator],
    provider_slots: asyncio.Semaphore,
    exec_slots: asyncio.Semaphore,
) -> NativeWorker:
    if not model:
        raise AppError("--model wajib diisi untuk --worker native (nama model di provider)")
    provider = LimitedProvider(make_provider(get_api_key(NATIVE_PROVIDER)), provider_slots)
    sandbox = detect_sandbox()

    async def approve(req: ExecRequest) -> bool:
        # Late-bound: the orchestrator is created after its workers.
        return await exec_approver(orchestrator_ref[0])(req)

    def runner_for(ws: Workspace) -> ExecRunner:
        return ExecRunner(
            Path(ws.path),
            ApprovalPolicy(),  # ADR-0008: every command is asked about by default
            approve,
            sandbox,
            unsafe_no_sandbox=unsafe_no_sandbox,
            task_id=ws.task_id,
            slots=exec_slots,
        )

    return NativeWorker(provider, model, runner_for)


#: Agents with a working adapter; the rest arrive with prompt 38.
_ADAPTERS = ("fake-agent", "claude-code")


def _external_worker(
    name: str,
    agent: AgentConfig | None,
    model: str | None,
    allow_commands: Sequence[Sequence[str]] = (),
    unsafe_agent_permissions: bool = False,
) -> ExternalAgentWorker:
    """Build the worker for one agent profile, with its config overrides (EXT-01, EXT-02).

    Fails before any lock or DB is touched when the program is missing, too old, or needs an
    API key that is not stored (like the native worker's missing-key check).
    `allow_commands` become the agent's shell permissions; `unsafe_agent_permissions` lets
    Claude Code skip every permission check (only when given explicitly for this run).
    """
    if name not in _ADAPTERS:
        raise AppError(f"adapter {name} belum tersedia; gunakan claude-code atau fake-agent")
    config = agent or AgentConfig()
    profile = profile_for(
        name,
        auth=config.auth,
        model=config.model or model,
        extra_args=tuple(config.extra_args),
    )
    detection = detect_agent(profile)
    if not detection.found:
        raise AppError(
            f"{name}: program {profile.binary!r} tidak ditemukan di PATH "
            f"(pasang agent resminya; terms: {profile.terms_url or '-'})"
        )
    if detection.version is None:
        raise AppError(
            f"{name}: {profile.binary} ada di {detection.path} tetapi versinya tidak terbaca "
            f"(butuh >= {profile.min_version})"
        )
    if not detection.compatible:
        raise AppError(
            f"{name}: versi {detection.version} terlalu lama (butuh >= {profile.min_version})"
        )
    key: str | None = None
    if profile.auth == "api-key":
        provider = AGENT_PROVIDERS.get(name)
        if provider is None:
            raise AppError(f"{name}: tidak mendukung auth = api-key")
        key = get_api_key(provider)
    env = agent_env(profile, os.environ, key)
    secrets = (key,) if key else ()
    if name == "claude-code":
        assert detection.path is not None  # noqa: S101 - found above
        try:
            # Start the exact program `detect_agent` checked (claude.exe / claude.cmd on Windows).
            return ClaudeCodeWorker(
                replace(profile, binary=detection.path),
                env=env,
                allow_commands=allow_commands,
                unsafe_permissions=unsafe_agent_permissions,
                secrets=secrets,
            )
        except ClaudeCodeArgsError as exc:
            raise AppError(f"{name}: {exc}") from exc
    return ExternalAgentWorker(profile, env=env, secrets=secrets)


def make_worker(
    kind: str,
    *,
    agents: Mapping[str, AgentConfig] | None = None,
    model: str | None = None,
    unsafe_no_sandbox: bool = False,
    orchestrator_ref: list[Orchestrator] | None = None,
    provider_slots: asyncio.Semaphore | None = None,
    exec_slots: asyncio.Semaphore | None = None,
    allow_commands: Sequence[Sequence[str]] = (),
    unsafe_agent_permissions: bool = False,
) -> WorkerAdapter:
    """Build the `WorkerAdapter` for `kind` (`fake`, `native`, or an external agent)."""
    if kind == "fake":
        return _fake_worker()
    if kind == "native":
        return _native_worker(
            model,
            unsafe_no_sandbox,
            orchestrator_ref if orchestrator_ref is not None else [],
            provider_slots if provider_slots is not None else asyncio.Semaphore(2),
            exec_slots if exec_slots is not None else asyncio.Semaphore(2),
        )
    if kind in AGENT_NAMES:
        return _external_worker(
            kind,
            (agents or {}).get(kind),
            model,
            allow_commands,
            unsafe_agent_permissions,
        )
    raise AppError(f"worker tidak dikenal: {kind!r} (tersedia: {', '.join(WORKER_KINDS)})")


def _assemble(
    repo_path: Path,
    worker_kinds: Collection[str],
    check_command: list[str],
    prompter: UserPrompter,
    auto_merge: bool,
    model: str | None = None,
    unsafe_no_sandbox: bool = False,
    provider_slots: int = 2,
    exec_slots: int = 2,
    agents: Mapping[str, AgentConfig] | None = None,
    allow_commands: Sequence[Sequence[str]] = (),
    unsafe_agent_permissions: bool = False,
) -> tuple[Orchestrator, SqliteEventStore]:
    """Build every worker the run's tasks refer to, then lock, open the DB and wire it up."""
    for name, limit in (("provider_slots", provider_slots), ("exec_slots", exec_slots)):
        if type(limit) is not int or limit < 1:
            raise AppError(f"{name} wajib bilangan bulat minimal 1")
    unknown = sorted(set(worker_kinds) - set(WORKER_KINDS))
    if unknown:
        raise AppError(
            f"worker tidak dikenal: {', '.join(unknown)} (tersedia: {', '.join(WORKER_KINDS)})"
        )
    orchestrator_ref: list[Orchestrator] = []
    provider_sem = asyncio.Semaphore(provider_slots)
    exec_sem = asyncio.Semaphore(exec_slots)
    workers: dict[str, WorkerAdapter] = {"fake": _fake_worker()}
    for kind in sorted(set(worker_kinds) - {"fake"}):
        # Fails here, before any lock or DB is touched, if a key, model or binary is missing.
        workers[kind] = make_worker(
            kind,
            agents=agents,
            model=model,
            unsafe_no_sandbox=unsafe_no_sandbox,
            orchestrator_ref=orchestrator_ref,
            provider_slots=provider_sem,
            exec_slots=exec_sem,
            allow_commands=allow_commands,
            unsafe_agent_permissions=unsafe_agent_permissions,
        )
    lock = WriterLock(harness_home() / "harness.lock")
    lock.acquire()
    try:
        conn = open_db(db_path())
    except BaseException:
        lock.release()
        raise
    try:
        store = SqliteEventStore(conn, projectors=[project_runs_and_tasks])
        # Parallel tasks may ask at the same time: questions go to the person one by one.
        questions = SerializedPrompter(prompter)
        gate = SimpleGate(
            repo_path, check_command, confirm=questions.confirm_merge, auto_merge=auto_merge
        )
        orchestrator = Orchestrator(
            store,
            GitWorktreeBackend(repo_path),
            gate,
            workers,
            questions,
            artifact_info=artifact_info,
            closers=[conn.close, lock.release],
        )
    except BaseException:
        conn.close()
        lock.release()
        raise
    orchestrator_ref.append(orchestrator)
    return orchestrator, store


def build_orchestrator(
    repo_path: Path,
    worker_kind: WorkerKind,
    check_command: list[str],
    prompter: UserPrompter,
    auto_merge: bool = False,
    unsafe_no_sandbox: bool = False,
    model: str | None = None,
    provider_slots: int = 2,
    exec_slots: int = 2,
    agents: Mapping[str, AgentConfig] | None = None,
) -> Orchestrator:
    """Assemble store, workspace backend, gate and worker. Call `close()` on the result.

    Takes the single-writer lock first: a second orchestrator fails with `WriterLockedError`.
    `worker_kind="native"` needs `model` and a stored API key (`MissingApiKeyError` otherwise);
    an external agent needs its program on PATH and, with `auth = "api-key"`, its key.
    `unsafe_no_sandbox` only affects the native worker's exec runner.
    """
    return _assemble(
        repo_path,
        {worker_kind},
        check_command,
        prompter,
        auto_merge,
        model,
        unsafe_no_sandbox,
        provider_slots=provider_slots,
        exec_slots=exec_slots,
        agents=agents,
    )[0]


# --- application functions (shared by the CLI now and TUI/GUI later, ADR-0012) ---------------


@dataclass
class PreparedRun:
    """A run ready to execute in this process. Always `close()` it (releases the writer lock)."""

    orchestrator: Orchestrator
    run_id: str
    _store: SqliteEventStore
    _seen_seq: int = 0

    async def execute(self) -> str:
        """Drive the run; returns "done", "needs_human", "failed" or "cancelled"."""
        return await self.orchestrator.run(self.run_id)

    def new_events(self) -> list[Event]:
        """Events appended since the previous call, in global order (for live output)."""
        events = self._store.read_all(after_seq=self._seen_seq)
        if events:
            self._seen_seq = events[-1].seq
        return events

    def close(self) -> None:
        self.orchestrator.close()


@dataclass(frozen=True)
class RunSummary:
    id: str
    goal: str
    status: str
    created_at: datetime


@dataclass(frozen=True)
class TaskStatus:
    id: str
    state: str
    attempts: int
    worker: str
    summary: str
    plan_id: str = ""
    #: Blockers as plan ids (without the run prefix).
    blocked_by: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RunStatus:
    run: RunSummary
    tasks: list[TaskStatus] = field(default_factory=list)


def _check_dir(path: Path) -> None:
    if not path.is_dir():
        raise AppError(f"folder repo tidak ditemukan: {path}")


def _resolved(path: str) -> Path:
    return Path(path).resolve()


async def _repo_root(repo_path: Path) -> Path:
    _check_dir(repo_path)
    try:
        top = await run_git(["rev-parse", "--show-toplevel"], repo_path)
    except GitError as exc:
        raise AppError(f"bukan repo Git: {repo_path}") from exc
    return _resolved(top.text)


async def _target_and_base(repo: Path, target: str | None) -> tuple[str, str]:
    if target is None:
        head = await run_git(["symbolic-ref", "-q", "--short", "HEAD"], repo, check=False)
        if head.returncode != 0 or not head.text:
            raise AppError("HEAD repo sedang detached; sebutkan branch target dengan --target")
        target = head.text
    try:
        base = await run_git(["rev-parse", "--verify", f"refs/heads/{target}"], repo)
    except GitError as exc:
        raise AppError(f"branch target tidak ada: {target}") from exc
    return target, base.text


async def _prepare(
    plan: Plan,
    repo_path: Path,
    check_command: list[str],
    prompter: UserPrompter,
    worker_kind: WorkerKind,
    target: str | None,
    auto_merge: bool,
    unsafe_no_sandbox: bool,
    model: str | None,
    max_parallel: int | None,
    provider_slots: int,
    exec_slots: int,
    agents: Mapping[str, AgentConfig] | None = None,
    allow_commands: Sequence[Sequence[str]] = (),
    unsafe_agent_permissions: bool = False,
) -> PreparedRun:
    if max_parallel is not None:
        if max_parallel < 1:
            raise AppError("max_parallel wajib minimal 1")
        plan = Plan.model_validate(plan.model_dump() | {"max_parallel": max_parallel})
    if not check_command:
        raise AppError("check command tidak boleh kosong")
    repo = await _repo_root(repo_path)
    # The CLI's --target wins over the plan's target.
    target, base = await _target_and_base(repo, target or plan.target)
    run_id = uuid.uuid4().hex[:10]
    specs = plan_to_specs(plan, run_id, default_worker=worker_kind)
    worker_kinds = sorted({spec.worker for spec in specs})
    orchestrator, store = _assemble(
        repo,
        worker_kinds,
        check_command,
        prompter,
        auto_merge,
        model,
        unsafe_no_sandbox,
        provider_slots=provider_slots,
        exec_slots=exec_slots,
        agents=agents,
        allow_commands=allow_commands,
        unsafe_agent_permissions=unsafe_agent_permissions,
    )
    try:
        await orchestrator.recover()
        options: dict[str, Any] = {
            "check_command": list(check_command),
            "worker_kind": worker_kind,
            "worker_kinds": worker_kinds,
            "auto_merge": auto_merge,
            "unsafe_no_sandbox": unsafe_no_sandbox,
            "model": model,
            "max_parallel": plan.max_parallel,
            "provider_slots": provider_slots,
            "exec_slots": exec_slots,
            "agents": {name: cfg.model_dump() for name, cfg in (agents or {}).items()},
            "allow_commands": [list(prefix) for prefix in allow_commands],
            # EXT-02: an agent run without its permission checks is always on record.
            "unsafe_agent_permissions": unsafe_agent_permissions,
        }
        orchestrator.create_run(
            plan.goal,
            str(repo),
            base,
            specs,
            target,
            options,
            max_parallel=plan.max_parallel,
            budget=run_budget(plan),
        )
    except BaseException:
        orchestrator.close()
        raise
    return PreparedRun(orchestrator, run_id, store)


async def prepare_run(
    goal: str,
    repo_path: Path,
    check_command: list[str],
    prompter: UserPrompter,
    worker_kind: WorkerKind = "native",
    target: str | None = None,
    auto_merge: bool = False,
    unsafe_no_sandbox: bool = False,
    idempotent: bool = True,
    model: str | None = None,
    max_parallel: int | None = None,
    provider_slots: int = 2,
    exec_slots: int = 2,
    agents: Mapping[str, AgentConfig] | None = None,
    allow_commands: Sequence[Sequence[str]] = (),
    unsafe_agent_permissions: bool = False,
) -> PreparedRun:
    """Create a run with one task for `goal` (a one-task plan, see `single_task_plan`).

    `idempotent=False` marks the task as unsafe to re-run automatically after a crash.
    Anything a crashed run left behind is recovered first.
    """
    if not goal.strip():
        raise AppError("goal tidak boleh kosong")
    plan = single_task_plan(goal, idempotent=idempotent)
    return await _prepare(
        plan,
        repo_path,
        check_command,
        prompter,
        worker_kind,
        target,
        auto_merge,
        unsafe_no_sandbox,
        model,
        max_parallel,
        provider_slots,
        exec_slots,
        agents,
        allow_commands,
        unsafe_agent_permissions,
    )


async def prepare_run_from_plan(
    plan_path: Path,
    repo_path: Path,
    check_command: list[str],
    prompter: UserPrompter,
    worker_kind: WorkerKind = "native",
    target: str | None = None,
    auto_merge: bool = False,
    unsafe_no_sandbox: bool = False,
    model: str | None = None,
    max_parallel: int | None = None,
    provider_slots: int = 2,
    exec_slots: int = 2,
    agents: Mapping[str, AgentConfig] | None = None,
    allow_commands: Sequence[Sequence[str]] = (),
    unsafe_agent_permissions: bool = False,
) -> PreparedRun:
    """Create a run from a `plan.toml` (`PlanError` lists every problem in it).

    `worker_kind` is the default for tasks that do not name a worker; `target` overrides the
    plan's target. Every worker the tasks refer to is built (e.g. fake and native together).
    """
    return await prepare_plan_run(
        load_plan(plan_path),
        repo_path,
        check_command,
        prompter,
        worker_kind,
        target,
        auto_merge,
        unsafe_no_sandbox,
        model,
        max_parallel,
        provider_slots,
        exec_slots,
        agents,
        allow_commands,
        unsafe_agent_permissions,
    )


async def prepare_plan_run(
    plan: Plan,
    repo_path: Path,
    check_command: list[str],
    prompter: UserPrompter,
    worker_kind: WorkerKind = "native",
    target: str | None = None,
    auto_merge: bool = False,
    unsafe_no_sandbox: bool = False,
    model: str | None = None,
    max_parallel: int | None = None,
    provider_slots: int = 2,
    exec_slots: int = 2,
    agents: Mapping[str, AgentConfig] | None = None,
    allow_commands: Sequence[Sequence[str]] = (),
    unsafe_agent_permissions: bool = False,
) -> PreparedRun:
    """Create a run from a `Plan` already in memory (the interactive session's proposed plan)."""
    return await _prepare(
        plan,
        repo_path,
        check_command,
        prompter,
        worker_kind,
        target,
        auto_merge,
        unsafe_no_sandbox,
        model,
        max_parallel,
        provider_slots,
        exec_slots,
        agents,
        allow_commands,
        unsafe_agent_permissions,
    )


def _exists(path: Path) -> bool:
    return path.exists()


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


async def plan_goal(
    goal: str,
    repo_path: Path,
    model: str,
    out_path: Path,
    max_tasks: int = 8,
    force: bool = False,
) -> PlanResult:
    """Ask the model to plan `goal` and write the plan to `out_path` for the person to review.

    Never starts a run, never takes the writer lock and never touches the database (ADR-0013).
    The provider is built like the native worker's (decision D2, API key from `security.keys`).
    """
    if not goal.strip():
        raise AppError("goal tidak boleh kosong")
    if not model:
        raise AppError("--model wajib diisi (nama model di provider)")
    # Checked before calling the model, so a refusal costs nothing.
    if _exists(out_path) and not force:
        raise AppError(f"file sudah ada: {out_path} (pakai --force untuk menimpa)")
    result = await propose_plan(goal, repo_path, model, max_tasks=max_tasks)
    text = dump_plan(result.plan)
    parse_plan(text, str(out_path))  # what is written must load back (and pass `plan validate`)
    _write_text(out_path, text)
    return result


async def propose_plan(goal: str, repo_path: Path, model: str, max_tasks: int = 8) -> PlanResult:
    """Ask the model to plan `goal`; nothing is written, locked or run (ADR-0013)."""
    if not goal.strip():
        raise AppError("goal tidak boleh kosong")
    if not model:
        raise AppError("--model wajib diisi (nama model di provider)")
    repo = await _repo_root(repo_path)
    provider = LimitedProvider(make_provider(get_api_key(NATIVE_PROVIDER)), asyncio.Semaphore(1))
    summary = await summarize_repo(repo)
    return await Planner(provider, model, max_tasks=max_tasks).propose(goal, summary)


@dataclass(frozen=True)
class TaskOutcome:
    plan_id: str
    state: str
    attempts: int
    #: Commit the task was merged as, if it was merged.
    merged_commit: str | None = None


@dataclass(frozen=True)
class RunReport:
    """What a finished (or stopped) run did, for summaries and `caecilia -p` JSON."""

    run_id: str
    goal: str
    status: str
    tasks: list[TaskOutcome]
    input_tokens: int
    output_tokens: int
    #: argv of every exec request that was refused.
    refused_commands: list[list[str]]


def run_report(run_id: str) -> RunReport:
    """Per-task state and merge commit, token totals and refused commands of a run."""
    status = get_run_status(run_id)
    if status is None:  # pragma: no cover - get_run_status raises for an unknown id
        raise AppError(f"run tidak ditemukan: {run_id}")
    store = _readonly_store()
    if store is None:  # pragma: no cover - get_run_status just read it
        raise AppError(f"run tidak ditemukan: {run_id}")
    tokens_in = tokens_out = 0
    refused: list[list[str]] = []
    outcomes: list[TaskOutcome] = []
    try:
        for task in status.tasks:
            merged: str | None = None
            requested: dict[str, list[str]] = {}
            events = store.read_stream(f"task:{task.id}") + store.read_stream(f"approval:{task.id}")
            for event in events:
                p = event.payload
                if event.type == "usage.recorded":
                    tokens_in += int(p.get("input_tokens", 0))
                    tokens_out += int(p.get("output_tokens", 0))
                elif event.type == "gate.passed":
                    report = p.get("report") or {}
                    merged = report.get("merged_commit") or p.get("merged_commit") or merged
                elif event.type == "approval.requested":
                    detail = (p.get("action") or {}).get("detail") or {}
                    requested[event.event_id] = [str(arg) for arg in detail.get("argv") or []]
                elif event.type == "approval.decided" and not p.get("allowed"):
                    refused.append(requested.get(event.causation_id or "", []))
            outcomes.append(TaskOutcome(task.plan_id, task.state, task.attempts, merged))
    finally:
        store.close()
    return RunReport(
        run_id=run_id,
        goal=status.run.goal,
        status=status.run.status,
        tasks=outcomes,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        refused_commands=refused,
    )


async def resume_run(
    prompter: UserPrompter,
    run_id: str | None = None,
    unsafe_no_sandbox: bool = False,
    repo: Path | None = None,
) -> PreparedRun:
    """Rebuild the orchestrator of an unfinished run and recover.

    Default: the latest unfinished run (of `repo`, if given).
    """
    if run_id is None:
        candidates = list_runs(limit=1000, repo=repo)
        unfinished = [run for run in candidates if run.status == "running"]
        if not unfinished:
            raise AppError("tidak ada run yang belum selesai")
        run_id = unfinished[0].id
    created = _run_created(run_id)
    options = created.get("options") or {}
    agents = {
        name: AgentConfig.model_validate(config)
        for name, config in (options.get("agents") or {}).items()
    }
    orchestrator, store = _assemble(
        Path(created["repo_path"]),
        options.get("worker_kinds") or [options.get("worker_kind", "fake")],
        list(options.get("check_command") or []),
        prompter,
        bool(options.get("auto_merge", False)),
        options.get("model"),
        unsafe_no_sandbox or bool(options.get("unsafe_no_sandbox", False)),
        provider_slots=options.get("provider_slots", 2),
        exec_slots=options.get("exec_slots", 2),
        agents=agents,
        allow_commands=[list(prefix) for prefix in options.get("allow_commands") or []],
        unsafe_agent_permissions=bool(options.get("unsafe_agent_permissions", False)),
    )
    try:
        await orchestrator.recover()
    except BaseException:
        orchestrator.close()
        raise
    return PreparedRun(orchestrator, run_id, store)


def _readonly_store() -> SqliteEventStore | None:
    """Readers never take the writer lock, so `caecilia status` works during a run."""
    if not db_path().exists():
        return None
    return SqliteEventStore(open_readonly(db_path()))


def _run_created(run_id: str) -> dict[str, Any]:
    store = _readonly_store()
    if store is not None:
        try:
            for event in store.read_stream(f"run:{run_id}"):
                if event.type == "run.created":
                    return event.payload
        finally:
            store.close()
    raise AppError(f"run tidak ditemukan: {run_id}")


def _same_path(a: str | Path, b: str | Path) -> bool:
    """Path equality as the OS sees it (Windows paths are case-insensitive)."""
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def list_runs(limit: int = 20, repo: Path | None = None) -> list[RunSummary]:
    """Most recent runs first; only those of `repo` if given (the global command's default)."""
    store = _readonly_store()
    if store is None:
        return []
    try:
        rows = store.connection.execute(
            "SELECT id, goal, status, created_at, repo_path FROM runs "
            "ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
    finally:
        store.close()
    if repo is not None:
        rows = [row for row in rows if _same_path(row["repo_path"], repo)]
    return [
        RunSummary(
            id=row["id"],
            goal=row["goal"],
            status=row["status"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )
        for row in rows[:limit]
    ]


@dataclass(frozen=True)
class GraphTaskView:
    plan_id: str
    state: str
    blocked_by: list[str]
    write_set: list[str]


@dataclass(frozen=True)
class GraphView:
    run_id: str
    revision: int
    #: In topological order.
    tasks: list[GraphTaskView]


class _RefusingPrompter:
    """Revisions never run workers or the gate, so nothing may ever be asked."""

    async def ask_approval(self, action: Action) -> bool:
        return False

    async def confirm_merge(self, report: GateReport) -> bool:
        return False


def _latest_run_id() -> str:
    runs = list_runs(limit=1)
    if not runs:
        raise AppError("belum ada run")
    return runs[0].id


def get_graph(run_id: str | None = None) -> GraphView:
    """The run's current graph (latest run by default). Read-only: no writer lock."""
    run_id = run_id or _latest_run_id()
    _run_created(run_id)  # AppError if the run does not exist
    store = _readonly_store()
    if store is None:  # pragma: no cover - _run_created just read it
        raise AppError(f"run tidak ditemukan: {run_id}")
    try:
        tasks = {task.id: task for task in store.list_tasks(run_id)}
        revisions = [e for e in store.read_stream(f"graph:{run_id}") if e.type == "graph.revised"]
    finally:
        store.close()
    nodes = [
        GraphNode(id=t.id, blocked_by=tuple(t.spec.blocked_by), write_set=tuple(t.spec.write_set))
        for t in tasks.values()
    ]
    views = [
        GraphTaskView(
            plan_id=plan_id(task_id, run_id),
            state=tasks[task_id].state.value,
            blocked_by=[plan_id(b, run_id) for b in tasks[task_id].spec.blocked_by],
            write_set=list(tasks[task_id].spec.write_set),
        )
        for task_id in topological_order(nodes)
    ]
    revision = int(revisions[-1].payload["revision"]) if revisions else 0
    return GraphView(run_id=run_id, revision=revision, tasks=views)


def task_draft_from_file(path: Path) -> TaskDraft:
    """A `TaskDraft` from a file with one `[[task]]` (`PlanError` lists every problem)."""
    return TaskDraft.model_validate(load_task_file(path).model_dump())


def revise_graph(run_id: str, ops: Sequence[GraphOp], expected_revision: int | None = None) -> int:
    """Apply `ops` (plan ids) to a stopped run as one new graph revision; returns it.

    Takes the writer lock like `run`/`resume`, so it fails with `WriterLockedError` while the
    run is executing. Without `expected_revision` the current revision is read first.
    """
    created = _run_created(run_id)
    options = created.get("options") or {}
    orchestrator, _ = _assemble(
        Path(created["repo_path"]),
        [],  # no worker runs during a revision, so none (and no API key) is needed
        list(options.get("check_command") or ["true"]),
        _RefusingPrompter(),
        auto_merge=False,
    )
    try:
        expected = (
            orchestrator.graph_revision(run_id) if expected_revision is None else expected_revision
        )
        return orchestrator.revise_graph(run_id, ops, expected)
    finally:
        orchestrator.close()


def get_run_status(run_id: str | None = None, repo: Path | None = None) -> RunStatus | None:
    """The run (latest by default, of `repo` if given) with its tasks; None if there is none."""
    runs = list_runs(limit=1000, repo=None if run_id is not None else repo)
    if run_id is not None:
        runs = [run for run in runs if run.id == run_id]
        if not runs:
            raise AppError(f"run tidak ditemukan: {run_id}")
    if not runs:
        return None
    run = runs[0]
    store = _readonly_store()
    if store is None:  # pragma: no cover - list_runs just read it
        return RunStatus(run=run)
    try:
        tasks = [
            TaskStatus(
                id=task.id,
                state=task.state.value,
                attempts=task.attempts,
                worker=task.spec.worker,
                summary=_last_summary(store.read_stream(f"task:{task.id}")),
                plan_id=plan_id(task.id, run.id),
                blocked_by=[plan_id(blocker, run.id) for blocker in task.spec.blocked_by],
            )
            for task in store.list_tasks(run.id)
        ]
    finally:
        store.close()
    return RunStatus(run=run, tasks=tasks)


def _last_summary(events: list[Event]) -> str:
    """What happened last, without a transcript (EXT-04).

    DONE: the worker's report summary. Otherwise: why the task is where it is, followed by the
    latest attempt's report summary when it wrote one (e.g. why it failed or what it asks).
    """
    changes = [event for event in events if event.type == "task.state_changed"]
    if not changes:
        return ""
    last = changes[-1].payload
    results = [event.payload for event in events if event.type == "worker.result"]
    latest = results[-1] if results else {}
    report = latest.get("report") if isinstance(latest.get("report"), dict) else None
    told = str(report["summary"]) if report and report.get("summary") else ""
    if last.get("to_state") == "DONE":
        for payload in reversed(results):
            if payload.get("summary"):
                return str(payload["summary"])
        return told
    reason = str(last.get("reason") or "")
    return f"{reason} — {told}" if told and told not in reason else reason
