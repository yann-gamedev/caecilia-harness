"""Output lines for the inline fake agents of the external worker tests (EXT-04)."""

from __future__ import annotations

import json


def done_line(summary: str = "ok") -> str:
    """A result line whose final message carries the report for dispatch `t:1:0`."""
    report = {"dispatch_id": "t:1:0", "status": "done", "summary": summary}
    return json.dumps({"event": "result", "ok": True, "text": json.dumps(report)})
