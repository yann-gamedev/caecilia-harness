"""Dispatch preamble and the structured final report (EXT-04, ADR-0019 point 5)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from caecilia_harness.core.models import ContextPack, TaskSpec, WorkerReport
from caecilia_harness.workers.dispatch import (
    MAX_SUMMARY_CHARS,
    ReportError,
    build_preamble,
    dispatch_id_for,
    find_report,
    parse_report,
    result_from_report,
)

SNAPSHOT = Path(__file__).parent / "snapshots" / "dispatch_preamble.txt"
SPEC = TaskSpec(
    id="r1-api",
    run_id="r1",
    title="Add the health endpoint",
    instructions="Add GET /health returning 200 and a JSON body.",
    acceptance=["GET /health returns 200", "a test covers it"],
    write_set=["src/api/**", "tests/api/test_health.py"],
)
CTX = ContextPack(task=SPEC, dispatch_id="r1-api:2:7", check_command=["uv", "run", "pytest", "-q"])
DISPATCH = "r1-api:2:7"


def _report(**fields: object) -> dict[str, object]:
    return {
        "dispatch_id": DISPATCH,
        "status": "done",
        "summary": "Added the endpoint. Added a test.",
        "files": ["src/api/health.py"],
        "question": None,
        "notes_for_next": None,
        **fields,
    }


# --- preamble -----------------------------------------------------------------------------


def test_preamble_matches_the_snapshot() -> None:
    # Deterministic and stable (provider prompt caching): any change must be deliberate.
    assert build_preamble(SPEC, CTX) == SNAPSHOT.read_text(encoding="utf-8")


def test_preamble_is_deterministic_and_ordered() -> None:
    text = build_preamble(SPEC, CTX)
    assert text == build_preamble(SPEC, CTX)
    order = [
        "task_id: r1-api",
        "dispatch_id: r1-api:2:7",
        "subagent",
        "src/api/**, tests/api/test_health.py",
        "commit",
        "exactly one final report",
        '"status": "question"',
        "Add GET /health",
        "GET /health returns 200",
        "uv run pytest -q",
    ]
    positions = [text.index(item) for item in order]
    assert positions == sorted(positions)


def test_preamble_without_write_set_or_check() -> None:
    spec = SPEC.model_copy(update={"write_set": [], "acceptance": []})
    text = build_preamble(spec, ContextPack(task=spec, dispatch_id="x:1:1"))
    assert "(the whole repository)" in text
    assert "The gate will run" not in text


def test_dispatch_id_comes_from_the_orchestrator_or_a_fallback() -> None:
    assert dispatch_id_for(SPEC, CTX, attempt=9) == DISPATCH
    assert dispatch_id_for(SPEC, ContextPack(task=SPEC), attempt=3) == "r1-api:3:0"


# --- parse_report -------------------------------------------------------------------------


def test_valid_report_from_the_last_json_block() -> None:
    text = (
        'Earlier I printed {"status": "done", "dispatch_id": "old"} by mistake.\n'
        "Final report:\n```json\n" + json.dumps(_report()) + "\n```\n"
    )
    report = parse_report(text, DISPATCH)
    assert report == WorkerReport(
        dispatch_id=DISPATCH,
        status="done",
        summary="Added the endpoint. Added a test.",
        files=["src/api/health.py"],
    )


def test_report_from_tool_arguments_gets_the_dispatch_id() -> None:
    args = _report()
    del args["dispatch_id"]
    report = parse_report(args, DISPATCH)
    assert report.dispatch_id == DISPATCH


def test_stale_dispatch_id_is_rejected() -> None:
    with pytest.raises(ReportError) as info:
        parse_report(json.dumps(_report(dispatch_id="r1-api:1:4")), DISPATCH)
    assert info.value.code == "stale_dispatch"


@pytest.mark.parametrize(
    "text",
    [
        '{"dispatch_id": "r1-api:2:7", "status": "done", "summary": "x"',  # cut off
        json.dumps(_report(status="finished")),
        json.dumps(_report(summary=None)),
        json.dumps(_report(files="a.py")),
    ],
)
def test_broken_report_is_rejected(text: str) -> None:
    with pytest.raises(ReportError) as info:
        parse_report(text, DISPATCH)
    assert info.value.code == "report_invalid"


def test_no_report_is_its_own_error() -> None:
    with pytest.raises(ReportError) as info:
        parse_report("I changed the file and ran the tests.", DISPATCH)
    assert info.value.code == "no_report"
    assert find_report("no json here") is None


def test_long_summary_is_cut_with_a_warning() -> None:
    long = "One. Two! Three? Four. Five."
    report = parse_report(json.dumps(_report(summary=long)), DISPATCH)
    assert report.summary == "One. Two! Three?"
    assert report.warnings and "3" in report.warnings[0]

    huge = "x" * (MAX_SUMMARY_CHARS + 50)
    report = parse_report(json.dumps(_report(summary=huge)), DISPATCH)
    assert len(report.summary) == MAX_SUMMARY_CHARS
    assert report.warnings


def test_unknown_report_fields_are_ignored() -> None:
    report = parse_report(json.dumps(_report(mood="great")), DISPATCH)
    assert report.status == "done"


# --- report -> result ---------------------------------------------------------------------


def test_result_from_each_status() -> None:
    done = result_from_report("t", parse_report(json.dumps(_report()), DISPATCH))
    assert done.success and done.error is None and done.report is not None
    assert done.summary == "Added the endpoint. Added a test."
    for status in ("failed", "question", "blocked"):
        result = result_from_report("t", parse_report(json.dumps(_report(status=status)), DISPATCH))
        assert not result.success
        assert result.error == f"worker_reported_{status}"
        assert result.report is not None and result.report.status == status
