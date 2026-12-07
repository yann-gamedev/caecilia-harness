"""Dispatch preamble and structured final report shared by every worker (EXT-04, ADR-0019).

Every worker, native or external, starts from the same preamble: who it is (task and dispatch
id), the rules, how to finish, how to ask, then the task. It ends with one short report the
harness can read without a transcript. The dispatch id `<task_id>:<attempt>:<lease revision>`
fences attempts: a report naming another dispatch belongs to an older attempt and is refused.

The preamble is plain, stable English so a provider can cache it. Written from scratch for
this project; the idea (not the text) comes from Orca's dispatch preamble (docs/research/orca.md).
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping
from typing import Any, Literal, get_args

from caecilia_harness.core.models import (
    ContextPack,
    ReportStatus,
    TaskSpec,
    ToolSpec,
    WorkerReport,
    WorkerResult,
)

#: Longest summary kept, in characters and in sentences; longer ones are cut with a warning.
MAX_SUMMARY_CHARS = 600
MAX_SUMMARY_SENTENCES = 3
REPORT_TOOL = "submit_report"
_STATUSES: tuple[str, ...] = get_args(ReportStatus)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_DECODER = json.JSONDecoder()

ReportErrorCode = Literal["no_report", "stale_dispatch", "report_invalid"]


class ReportError(ValueError):
    """The worker's final report is missing, belongs to another attempt, or is malformed."""

    def __init__(self, code: ReportErrorCode, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code: ReportErrorCode = code
        self.detail = detail


def dispatch_id_for(spec: TaskSpec, ctx: ContextPack, attempt: int) -> str:
    """The id the orchestrator gave this attempt, or a local one when run outside it (tests)."""
    return ctx.dispatch_id or f"{spec.id}:{attempt}:0"


def report_example(dispatch_id: str) -> str:
    """The report format, filled with this dispatch's id."""
    example = {
        "dispatch_id": dispatch_id,
        "status": "done",
        "summary": "At most three sentences: what changed and how it was checked.",
        "files": ["path/changed.py"],
        "question": None,
        "notes_for_next": None,
    }
    return json.dumps(example)


def report_instructions(dispatch_id: str) -> str:
    """How to finish and how to ask; also sent alone to a resumed agent session."""
    return "\n".join(
        [
            "How to finish:",
            "- End with exactly one final report, then stop. If you have a "
            f"`{REPORT_TOOL}` tool, call it with these fields; otherwise make this JSON object "
            "the last block of your final message:",
            "```json",
            report_example(dispatch_id),
            "```",
            '- "status" is one of: done, failed, question, blocked. Use failed when you could '
            "not finish, blocked when something outside this task stops you.",
            '- "summary" is at most 3 sentences. "files" lists the paths you changed; the '
            "harness computes the real diff itself.",
            "",
            "If you are unsure:",
            '- Do not guess. Report with "status": "question" and your question in '
            '"question", then stop. You will be answered in a later attempt.',
        ]
    )


def build_preamble(spec: TaskSpec, ctx: ContextPack, dispatch_id: str | None = None) -> str:
    """The opening of every worker prompt: identity, rules, finishing, asking, the task.

    `dispatch_id` defaults to the context's (the orchestrator's) id.
    """
    dispatch_id = dispatch_id or dispatch_id_for(spec, ctx, attempt=1)
    write_set = ", ".join(spec.write_set) if spec.write_set else "(the whole repository)"
    lines = [
        "# Caecilia dispatch",
        f"task_id: {spec.id}",
        f"dispatch_id: {dispatch_id}",
        "",
        "Rules:",
        "- Work only on this task. Do not start subagents or hand the work to anyone else.",
        f"- Change only files matching the write set: {write_set}",
        "- Do not commit, push, merge or rebase. The harness integrates your changes after "
        "its gate passes.",
        "",
        report_instructions(dispatch_id),
        "",
        f"Task: {spec.title}",
        "",
        spec.instructions,
    ]
    if spec.acceptance:
        lines += ["", "Acceptance criteria:", *(f"- {item}" for item in spec.acceptance)]
    if ctx.check_command:
        lines += ["", f"The gate will run: {shlex.join(ctx.check_command)}"]
    return "\n".join(lines) + "\n"


def report_tool_spec() -> ToolSpec:
    """`submit_report` for the native worker; the worker fills in the dispatch id itself."""
    return ToolSpec(
        name=REPORT_TOOL,
        description=(
            "Finish the task with your one final report. Call it once, last; nothing runs after it."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": list(_STATUSES)},
                "summary": {"type": "string", "description": "At most 3 sentences."},
                "files": {"type": "array", "items": {"type": "string"}},
                "question": {"type": ["string", "null"]},
                "notes_for_next": {"type": ["string", "null"]},
            },
            "required": ["status", "summary"],
            "additionalProperties": False,
        },
    )


def find_report(text: str) -> dict[str, Any] | None:
    """The last JSON object in `text` that looks like a report (has `status`), or None."""
    found: dict[str, Any] | None = None
    index = text.find("{")
    while index != -1:
        try:
            value, end = _DECODER.raw_decode(text, index)
        except json.JSONDecodeError:
            index = text.find("{", index + 1)
            continue
        if isinstance(value, dict) and "status" in value:
            found = value
        index = text.find("{", end)
    return found


def _shorten(summary: str) -> tuple[str, list[str]]:
    warnings: list[str] = []
    summary = summary.strip()
    sentences = [part for part in _SENTENCE_END.split(summary) if part]
    if len(sentences) > MAX_SUMMARY_SENTENCES:
        summary = " ".join(sentences[:MAX_SUMMARY_SENTENCES])
        warnings.append(
            f"summary had {len(sentences)} sentences; kept the first {MAX_SUMMARY_SENTENCES}"
        )
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[: MAX_SUMMARY_CHARS - 1] + "…"
        warnings.append(f"summary was longer than {MAX_SUMMARY_CHARS} characters; cut")
    return summary, warnings


def _optional_text(data: Mapping[str, Any], name: str) -> str | None:
    value = data.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReportError("report_invalid", f"{name} must be a string or null")
    return value


def parse_report(source: str | Mapping[str, Any], dispatch_id: str) -> WorkerReport:
    """Read and check a final report: the last JSON block of `source`, or tool arguments.

    Raises `ReportError` with code `no_report`, `stale_dispatch` (another attempt's report) or
    `report_invalid`. A too long summary is cut and noted in `warnings`, not refused.
    """
    if isinstance(source, str):
        data = find_report(source)
        if data is None:
            if '"dispatch_id"' in source or '"status"' in source:
                raise ReportError("report_invalid", "the report is not valid JSON")
            raise ReportError("no_report", "no final report found")
    else:
        data = dict(source)
    claimed = data.get("dispatch_id", dispatch_id)
    if claimed != dispatch_id:
        raise ReportError(
            "stale_dispatch", f"report for {claimed!r}, but this attempt is {dispatch_id!r}"
        )
    status = data.get("status")
    if status not in _STATUSES:
        raise ReportError("report_invalid", f"status must be one of {', '.join(_STATUSES)}")
    summary = data.get("summary")
    if not isinstance(summary, str):
        raise ReportError("report_invalid", "summary must be a string")
    files = data.get("files", [])
    if files is None:
        files = []
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        raise ReportError("report_invalid", "files must be a list of paths")
    summary, warnings = _shorten(summary)
    return WorkerReport(
        dispatch_id=dispatch_id,
        status=status,
        summary=summary,
        files=files,
        question=_optional_text(data, "question"),
        notes_for_next=_optional_text(data, "notes_for_next"),
        warnings=warnings,
    )


def result_from_report(task_id: str, report: WorkerReport) -> WorkerResult:
    """The worker's verdict: `done` succeeds, anything else fails with the status as reason."""
    return WorkerResult(
        task_id=task_id,
        success=report.status == "done",
        summary=report.summary,
        error=None if report.status == "done" else f"worker_reported_{report.status}",
        report=report,
    )


__all__ = [
    "MAX_SUMMARY_CHARS",
    "MAX_SUMMARY_SENTENCES",
    "REPORT_TOOL",
    "ReportError",
    "build_preamble",
    "dispatch_id_for",
    "find_report",
    "parse_report",
    "report_example",
    "report_instructions",
    "report_tool_spec",
    "result_from_report",
]
