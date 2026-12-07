"""Adapter for the official Claude Code CLI in headless stream-JSON mode (EXT-02, ADR-0018).

Verified against `claude --help` / `claude --version` of Claude Code 2.1.337 on 2026-12-05:

- `-p/--print` with `--output-format stream-json` needs `--verbose`; the prompt is read from
  stdin when no prompt argument is given (the harness never puts it in argv: Windows limits
  argv length).
- `--model`, `--resume <session>`, `--append-system-prompt`, `--allowedTools`/`--disallowedTools`
  and `--permission-mode` exist as expected. `--max-turns` is **not** in this version's help.
- Permission flags the adapter relies on:
  - `--permission-mode dontAsk`: anything not pre-approved by a rule is denied. With
    `acceptEdits` the recording showed shell redirections (`printf >> file`) being accepted.
  - `--permission-prompts none`: nobody answers prompts in `-p` mode; they are denied.
  - `--restricted`: drops the built-in tools that run commands unless `--tools` names them,
    ignores user/project/local settings files (so a person's own allow rules cannot widen what
    a task may do), confines the file tools to the working directory, and refuses
    `bypassPermissions`.
  - `--strict-mcp-config`: no MCP servers besides the ones `--mcp-config` names (none).
  - `--tools`: the built-in tools that exist at all; Bash only when `allow_commands` is set.
- Known limit: once Bash is on, Claude Code itself accepts commands it classifies as read-only
  (`git log`, `cat`), on top of the `Bash(<prefix> *)` rules. Writes through the shell are
  still denied, and the gate runs the check command itself.
- Stream events (one JSON object per line): `system/init` (session_id, claude_code_version,
  tools, permissionMode), `assistant` (message.content blocks: text, thinking, tool_use; an
  `error` field such as `authentication_failed` on API errors), `user` (tool_result blocks),
  `system/permission_denied`, `rate_limit_event`, `system/status|compact_boundary`, and a final
  `result` (is_error, result, session_id, usage, total_cost_usd, permission_denials,
  `startup_failure_reason = resume_target_not_found` when `--resume` names no session).
- Not logged in: an assistant message with `error = "authentication_failed"` and a result with
  `is_error = true`, "Not logged in · Please run /login", exit code 1.
- `--resume <id>` works from a different working directory (a retry gets a new worktree).

Recordings: `tests/fixtures/agents/claude_code/<version>/`. A version without recordings gets a
warning once per worker and still runs; output this parser cannot read fails the task with
"format output Claude Code versi X belum didukung".

The harness never reads `~/.claude`, credential files or the keychain, and never runs
`claude auth login` (ADR-0018 point 2).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from caecilia_harness.core.models import (
    ContextPack,
    TaskSpec,
    Usage,
    WorkerCapabilities,
    WorkerEvent,
)
from caecilia_harness.security.untrusted import wrap_untrusted
from caecilia_harness.workers.dispatch import report_instructions
from caecilia_harness.workers.external.base import (
    AgentOutputError,
    AgentReport,
    AgentRun,
    ExternalAgentWorker,
    ParsedLine,
    Parser,
)
from caecilia_harness.workers.external.process import AgentProcess, AgentProcessError
from caecilia_harness.workers.external.profile import AgentProfile
from caecilia_harness.workers.native.prompts import build_user_message

#: Claude Code versions whose stream-JSON output is recorded under tests/fixtures.
RECORDED_VERSIONS: frozenset[str] = frozenset({"2.1.337"})

#: File tools a task may always use; Claude Code confines them to the worktree (`--restricted`).
FILE_TOOLS: tuple[str, ...] = ("Read", "Edit", "Write", "Glob", "Grep")

#: Flags `extra_args` may not carry: the adapter owns the protocol and the permissions.
_OWNED_FLAGS = frozenset(
    {
        "-p",
        "--print",
        "--output-format",
        "--input-format",
        "--verbose",
        "--permission-mode",
        "--permission-prompts",
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--restricted",
        "--tools",
        "--allowedTools",
        "--allowed-tools",
        "--disallowedTools",
        "--disallowed-tools",
        "--settings",
        "--setting-sources",
        "--mcp-config",
        "--strict-mcp-config",
        "--add-dir",
        "--bare",
        "-r",
        "--resume",
        "-c",
        "--continue",
        "--session-id",
        "--fork-session",
    }
)
#: Characters that would break or widen a `Bash(...)` permission rule.
_RULE_UNSAFE = frozenset(" \t\r\n(),*\"'`")
#: How much assistant text / tool input / result text one event keeps.
_TEXT_LIMIT = 200
_SUMMARY_LIMIT = 500
#: Tool input fields worth showing in progress; file contents and edits are left out.
_TOOL_FIELDS = ("file_path", "path", "pattern", "command", "description", "glob")
#: `system` subtypes that carry nothing the harness needs (the raw line stays in the log).
_IGNORED_SYSTEM = frozenset(
    {
        "hook_started",
        "hook_response",
        "thinking_tokens",
        "commands_changed",
        "status",
        "compact_boundary",
        "ui_invalidate",
    }
)

LOGIN_HINT = (
    "Claude Code belum login atau login-nya kedaluwarsa. Jalankan `claude` di terminal lalu "
    "`/login` (atau `claude auth login`) sendiri, kemudian ulangi task ini"
)
QUOTA_HINT = (
    "batas pemakaian Claude Code tercapai. Tunggu sampai batasnya reset, lalu ulangi task ini "
    "(harness tidak mencoba ulang otomatis)"
)


class ClaudeCodeArgsError(ValueError):
    """`allow_commands` or `extra_args` cannot be turned into safe Claude Code arguments."""


def bash_rules(allow_commands: Sequence[Sequence[str]]) -> list[str]:
    """Claude Code permission rules for the approved argv prefixes of `.caecilia.toml`.

    `["uv", "run", "pytest"]` becomes `Bash(uv run pytest)` and `Bash(uv run pytest *)`: the
    command alone, or with more arguments. Tokens that would change the rule's meaning (spaces,
    parentheses, commas, wildcards, quotes) are refused instead of escaped.
    """
    rules: list[str] = []
    for prefix in allow_commands:
        if not prefix:
            raise ClaudeCodeArgsError("allow_commands berisi argv kosong")
        for token in prefix:
            if not token or any(char in _RULE_UNSAFE for char in token):
                raise ClaudeCodeArgsError(
                    f"allow_commands {list(prefix)!r}: token {token!r} tidak bisa dijadikan "
                    "aturan izin Claude Code (tanpa spasi, tanda kutip, (), koma, atau *)"
                )
        command = " ".join(prefix)
        rules += [f"Bash({command})", f"Bash({command} *)"]
    return rules


def check_extra_args(extra_args: Sequence[str]) -> None:
    """Refuse `extra_args` that would change the protocol or the permissions."""
    for arg in extra_args:
        if arg.split("=", 1)[0] in _OWNED_FLAGS:
            raise ClaudeCodeArgsError(
                f"extra_args tidak boleh memuat {arg!r}: flag itu diatur adapter Claude Code "
                "(izin dan format output); untuk melewati izin pakai --unsafe-agent-permissions"
            )


def build_argv(
    profile: AgentProfile,
    *,
    allow_commands: Sequence[Sequence[str]] = (),
    resume: str | None = None,
    unsafe_permissions: bool = False,
    leading_args: Sequence[str] = (),
) -> list[str]:
    """The argv for one headless task. The prompt itself goes to stdin, never here.

    `leading_args` come right after the program (the fake CLI's script path in tests).
    Without `unsafe_permissions` the agent may read, search and edit files in its worktree and
    run only the `allow_commands` prefixes; nothing can prompt, so anything else is denied.
    """
    check_extra_args(profile.extra_args)
    argv = [profile.binary, *leading_args, "-p", "--output-format", "stream-json", "--verbose"]
    if unsafe_permissions:
        # Only with --unsafe-agent-permissions on this run (recorded in run.created).
        argv += ["--dangerously-skip-permissions", "--strict-mcp-config"]
    else:
        rules = bash_rules(allow_commands)
        tools = [*FILE_TOOLS, *(["Bash"] if rules else [])]
        argv += [
            "--permission-mode",
            "dontAsk",
            "--permission-prompts",
            "none",
            "--restricted",
            "--strict-mcp-config",
            "--tools",
            ",".join(tools),
            "--allowedTools",
            ",".join([*FILE_TOOLS, *rules]),
        ]
    if profile.model:
        argv += ["--model", profile.model]
    if resume:
        argv += ["--resume", resume]
    return [*argv, *profile.extra_args]


def resume_message(spec: TaskSpec, ctx: ContextPack, dispatch_id: str) -> str:
    """What a resumed session is told: only what changed, not the whole task again.

    It is a new attempt, so it carries the new dispatch id the final report must name.
    """
    lines = [
        f"Continue the same task: {spec.title}.",
        f"This is a new attempt. task_id: {spec.id}",
        f"dispatch_id: {dispatch_id}",
        "Reports for any earlier dispatch_id are no longer accepted.",
    ]
    if ctx.handoff_notes:
        notes = "\n".join(f"- {note}" for note in ctx.handoff_notes)
        lines += [
            "The previous attempt did not pass. Fix what the notes below report.",
            "",
            wrap_untrusted(notes, "handoff-notes"),
        ]
    else:
        lines.append(
            "The previous attempt was interrupted before it finished. The worktree may be a "
            "fresh copy: check the files, then complete the task."
        )
    if spec.acceptance:
        lines += ["", "Acceptance criteria:", *(f"- {item}" for item in spec.acceptance)]
    lines += ["", report_instructions(dispatch_id)]
    return "\n".join(lines)


def _short(text: str, limit: int = _TEXT_LIMIT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _int(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


@dataclass
class ClaudeStreamParser:
    """Turns Claude Code's stream JSON into `WorkerEvent`s and a final `AgentReport`.

    One instance per run: it remembers the session, the tool names behind tool_use ids, and
    whether the agent reported a login or quota problem before its result line.
    """

    #: Called with an unrecorded version; returns True the first time (warn once per worker).
    first_unknown: Callable[[str], bool] | None = None
    known_versions: frozenset[str] = RECORDED_VERSIONS
    session_id: str | None = None
    version: str | None = None
    auth_failed: bool = False
    quota_hit: bool = False
    resume_not_found: bool = False
    tools: dict[str, str] = field(default_factory=dict)

    def __call__(self, line: str) -> ParsedLine | None:
        text = line.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise self._unsupported("baris output bukan JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("type"), str):
            raise self._unsupported("objek tanpa field type")
        kind = data["type"]
        if kind == "system":
            return self._system(data)
        if kind == "assistant":
            return self._assistant(data)
        if kind == "user":
            return self._user(data)
        if kind == "rate_limit_event":
            return self._rate_limit(data)
        if kind == "result":
            return self._result(data)
        return None  # unknown event: kept raw in the worker log, otherwise ignored

    def _unsupported(self, detail: str) -> AgentOutputError:
        version = self.version or "tidak diketahui"
        return AgentOutputError(
            f"agent_output_unsupported: format output Claude Code versi {version} belum "
            f"didukung ({detail})"
        )

    def _system(self, data: dict[str, Any]) -> ParsedLine | None:
        subtype = data.get("subtype")
        if subtype == "init":
            session = data.get("session_id")
            if not isinstance(session, str) or not session:
                raise self._unsupported("system/init tanpa session_id")
            self.session_id = session
            version = data.get("claude_code_version")
            self.version = version if isinstance(version, str) else None
            payload: dict[str, Any] = {
                "status": "agent_started",
                "agent": "claude-code",
                "session_id": session,
                "version": self.version,
                "model": data.get("model"),
                "permission_mode": data.get("permissionMode"),
            }
            if (
                self.version not in self.known_versions
                and self.first_unknown is not None
                and self.first_unknown(self.version or "?")
            ):
                payload["warning"] = (
                    f"Claude Code versi {self.version or '?'} belum punya rekaman di harness "
                    f"(teruji: {', '.join(sorted(self.known_versions))}); tetap dijalankan"
                )
            # Durable: the orchestrator stores the session as `worker.session`.
            return ParsedLine(event=WorkerEvent(kind="progress", data=payload, durable=True))
        if subtype == "permission_denied":
            return ParsedLine(
                event=WorkerEvent(
                    kind="progress",
                    data={
                        "status": "permission_denied",
                        "tool": str(data.get("tool_name") or ""),
                        "reason": str(data.get("decision_reason_type") or ""),
                    },
                )
            )
        if subtype in _IGNORED_SYSTEM:
            return None
        return None

    def _assistant(self, data: dict[str, Any]) -> ParsedLine | None:
        message = data.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            raise self._unsupported("assistant tanpa message.content")
        error = data.get("error")
        if error == "authentication_failed":
            self.auth_failed = True
        elif error in ("rate_limit", "billing_error"):
            self.quota_hit = True
        events: list[WorkerEvent] = []
        for block in message["content"]:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                events.append(WorkerEvent(kind="log", data={"text": _short(block["text"])}))
            elif block.get("type") == "tool_use":
                name = str(block.get("name") or "")
                self.tools[str(block.get("id") or "")] = name
                raw = block.get("input")
                brief = {
                    key: _short(value)
                    for key, value in (raw.items() if isinstance(raw, dict) else ())
                    if key in _TOOL_FIELDS and isinstance(value, str)
                }
                events.append(WorkerEvent(kind="tool_call", data={"name": name, "input": brief}))
        return ParsedLine(events=tuple(events)) if events else None

    def _user(self, data: dict[str, Any]) -> ParsedLine | None:
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return None
        events = [
            WorkerEvent(
                kind="tool_result",
                data={
                    "name": self.tools.get(str(block.get("tool_use_id") or ""), ""),
                    "ok": not bool(block.get("is_error")),
                },
            )
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        return ParsedLine(events=tuple(events)) if events else None

    def _rate_limit(self, data: dict[str, Any]) -> ParsedLine | None:
        info = data.get("rate_limit_info")
        if not isinstance(info, dict) or info.get("status") != "rejected":
            return None
        self.quota_hit = True
        return ParsedLine(
            event=WorkerEvent(
                kind="progress",
                data={
                    "status": "rate_limited",
                    "limit": str(info.get("rateLimitType") or ""),
                    "resets_at": info.get("resetsAt"),
                },
            )
        )

    def _result(self, data: dict[str, Any]) -> ParsedLine:
        is_error = data.get("is_error")
        if not isinstance(is_error, bool):
            raise self._unsupported("result tanpa is_error")
        session = data.get("session_id")
        if isinstance(session, str) and session and self.session_id is None:
            self.session_id = session
        raw_usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        assert isinstance(raw_usage, dict)  # noqa: S101 - narrowed above
        # Cached prompt tokens are still tokens the model read for this task.
        tokens_in = sum(
            _int(raw_usage.get(name))
            for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        tokens_out = _int(raw_usage.get("output_tokens"))
        cost = data.get("total_cost_usd")
        usage = Usage(
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_usd=float(cost) if isinstance(cost, int | float) else None,
        )
        text = data.get("result") if isinstance(data.get("result"), str) else ""
        assert isinstance(text, str)  # noqa: S101 - narrowed above
        report = AgentReport(
            ok=not is_error, summary=_short(text, _SUMMARY_LIMIT), usage=usage, text=text
        )
        if is_error:
            report = AgentReport(
                ok=False, summary="", usage=usage, error=self._error_code(data, text)
            )
        events: list[WorkerEvent] = []
        if tokens_in or tokens_out:
            events.append(
                WorkerEvent(
                    kind="usage",
                    data={"input_tokens": tokens_in, "output_tokens": tokens_out},
                    durable=True,
                )
            )
        return ParsedLine(report=report, events=tuple(events))

    def _error_code(self, data: dict[str, Any], text: str) -> str:
        status = data.get("api_error_status")
        errors = data.get("errors")
        if not text and isinstance(errors, list):
            text = "; ".join(str(item) for item in errors)
        detail = _short(text, _SUMMARY_LIMIT)
        if data.get("startup_failure_reason") == "resume_target_not_found":
            self.resume_not_found = True
            return f"agent_resume_failed: {detail or 'sesi tidak ditemukan'}"
        if self.auth_failed or status in (401, 403) or "/login" in text:
            return f"agent_auth: {LOGIN_HINT} ({detail or 'tidak login'})"
        if self.quota_hit or status == 429:
            return f"agent_quota: {QUOTA_HINT} ({detail or 'batas tercapai'})"
        subtype = str(data.get("subtype") or "error")
        return f"agent_error:{subtype}: {detail or 'Claude Code melaporkan kegagalan'}"


class ClaudeCodeWorker(ExternalAgentWorker):
    """`WorkerAdapter` that runs the official `claude` CLI headless in the task worktree."""

    def __init__(
        self,
        profile: AgentProfile,
        *,
        env: Mapping[str, str],
        allow_commands: Sequence[Sequence[str]] = (),
        unsafe_permissions: bool = False,
        leading_args: Sequence[str] = (),
        known_versions: frozenset[str] = RECORDED_VERSIONS,
        grace_s: float = 5.0,
        secrets: Sequence[str] = (),
    ) -> None:
        super().__init__(profile, env=env, grace_s=grace_s, secrets=secrets)
        self.allow_commands = [list(prefix) for prefix in allow_commands]
        self.unsafe_permissions = unsafe_permissions
        self.leading_args = tuple(leading_args)
        self.known_versions = known_versions
        # Fail at construction (before any lock or DB) on unusable config.
        build_argv(profile, allow_commands=self.allow_commands, leading_args=self.leading_args)
        self._warned_versions: set[str] = set()
        #: Sessions Claude Code said it does not know; never offered to --resume again.
        self._dead_sessions: set[str] = set()

    def capabilities(self) -> WorkerCapabilities:
        return WorkerCapabilities(
            streams_events=True,
            supports_cancel=True,
            supports_resume=True,
            reports_usage=True,
            edits_files=True,
            needs_network=True,
        )

    def argv(self) -> list[str]:
        return self._argv(None)

    def _argv(self, resume: str | None) -> list[str]:
        return build_argv(
            self.profile,
            allow_commands=self.allow_commands,
            resume=resume,
            unsafe_permissions=self.unsafe_permissions,
            leading_args=self.leading_args,
        )

    def _resume(self, ctx: ContextPack) -> str | None:
        session = ctx.resume_session
        return session if session and session not in self._dead_sessions else None

    def argv_for(self, spec: TaskSpec, ctx: ContextPack) -> list[str]:
        return self._argv(self._resume(ctx))

    def prompt_for(self, spec: TaskSpec, ctx: ContextPack, dispatch_id: str) -> str:
        if self._resume(ctx):
            return resume_message(spec, ctx, dispatch_id)
        return build_user_message(spec, ctx, dispatch_id)

    def new_parser(self) -> Parser:
        return ClaudeStreamParser(
            first_unknown=self._first_unknown, known_versions=self.known_versions
        )

    def _first_unknown(self, version: str) -> bool:
        if version in self._warned_versions:
            return False
        self._warned_versions.add(version)
        return True

    async def _drive(self, run: AgentRun, prompt: str) -> str | None:
        error = await super()._drive(run, prompt)
        parser = run.parse
        if not (isinstance(parser, ClaudeStreamParser) and parser.resume_not_found):
            return error
        if run.cancelled or run.proc is None:
            return error
        # The old session is gone: start a new one with the full task (and its rework notes).
        args = run.proc.argv
        if "--resume" in args:
            self._dead_sessions.add(args[args.index("--resume") + 1])
        await run.queue.put(
            WorkerEvent(
                kind="progress",
                data={"status": "resume_failed", "action": "sesi baru dimulai"},
            )
        )
        run.report = None
        run.parse = self.new_parser()
        proc = AgentProcess(self._argv(None), run.proc.cwd, self.env, grace_s=self.grace_s)
        try:
            await proc.start()
        except (OSError, AgentProcessError) as exc:
            return self._redact(f"agent_spawn_failed:{exc}")
        run.proc = proc
        if run.cancelled:  # cancel() arrived while the new process was starting
            await proc.cancel("hard")
        ctx = run.ctx or ContextPack(task=run.spec)
        return await super()._drive(run, build_user_message(run.spec, ctx, run.dispatch_id))


__all__ = [
    "FILE_TOOLS",
    "LOGIN_HINT",
    "QUOTA_HINT",
    "RECORDED_VERSIONS",
    "ClaudeCodeArgsError",
    "ClaudeCodeWorker",
    "ClaudeStreamParser",
    "bash_rules",
    "build_argv",
    "check_extra_args",
    "resume_message",
]
