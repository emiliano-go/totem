"""Targeted evidence invalidation for changed paths."""

from __future__ import annotations

from totem_mcp.hashing import hash_content
from totem_mcp.tools import memory_create, memory_get, memory_invalidate_paths


def test_changed_evidence_becomes_stale(fresh_db, tmp_path):
    source = tmp_path / "retry.py"
    first = "RETRIES = 3\n"
    source.write_text(first)
    item = memory_create(
        fresh_db,
        type="decision",
        title="Retry count",
        statement="Retries are bounded at three.",
        tags=["retry"],
        metadata={"rationale": "Keep the retry budget small."},
        evidence=[{
            "path": str(source), "startLine": 1, "endLine": 1,
            "contentHash": hash_content(first),
            "capturedAt": "2026-01-01T00:00:00+00:00",
        }],
    )

    unchanged = memory_invalidate_paths(fresh_db, [str(source)])
    assert unchanged["count"] == 0

    source.write_text("RETRIES = 5\n")
    changed = memory_invalidate_paths(fresh_db, [str(source)], reason="retry budget changed")
    assert changed["count"] == 1
    assert item["id"] in changed["marked"]
    stored = memory_get(fresh_db, item["id"])
    assert stored["status"] == "potentially_stale"
