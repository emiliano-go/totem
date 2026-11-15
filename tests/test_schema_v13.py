"""Schema v13: aliases, provenance, coverage, and event time."""

from __future__ import annotations

from totem_mcp.db import get_item
from totem_mcp.tools import (
    memory_aliases,
    memory_coverage,
    memory_create,
    memory_export,
    memory_get,
    memory_import,
    memory_provenance,
    memory_search,
)


def _decision(conn, **overrides):
    payload = {
        "type": "decision",
        "title": "Retry policy",
        "statement": "Retries stop after three attempts.",
        "tags": ["retry"],
        "aliases": ["three attempts only", "retry cap is three"],
        "event_time": "2026-11-14T12:00:00+00:00",
        "provenance": [{
            "source_kind": "session",
            "source_id": "s1",
            "unit_id": "3",
            "method": "inference",
        }],
    }
    payload.update(overrides)
    return memory_create(conn, **payload)


def test_create_persists_alias_provenance_event_time(fresh_db):
    created = _decision(fresh_db)
    stored = get_item(fresh_db, created["id"])
    assert stored.event_time.startswith("2026-11-14")
    assert memory_aliases(fresh_db, item_id=created["id"])["aliases"]
    assert memory_provenance(fresh_db, item_id=created["id"])["provenance"][0]["method"] == "inference"

    fetched = memory_get(fresh_db, created["id"])
    assert "three attempts only" in fetched["aliases"]
    assert fetched["provenance"][0]["sourceId"] == "s1"


def test_duplicate_statement_merges_aliases_and_provenance(fresh_db):
    first = _decision(fresh_db)
    second = _decision(
        fresh_db,
        aliases=["cap of three"],
        provenance=[{
            "source_kind": "file",
            "source_id": "src/retry.py",
            "method": "read",
        }],
    )
    assert second["duplicate"] is True
    assert second["id"] == first["id"]
    aliases = memory_aliases(fresh_db, item_id=first["id"])["aliases"]
    assert {entry["alias"] for entry in aliases} >= {
        "three attempts only", "retry cap is three", "cap of three",
    }
    provenance = memory_provenance(fresh_db, item_id=first["id"])["provenance"]
    assert {entry["sourceKind"] for entry in provenance} == {"session", "file"}


def test_coverage_status_tracks_covered_changed_uncovered(fresh_db):
    unit = {"unit_id": "turn-1", "fingerprint": "aaa"}
    status = memory_coverage(
        fresh_db, action="status", source_kind="session", source_id="s1",
        units=[unit], extractor_version="v1",
    )
    assert status["uncovered"] == ["turn-1"]

    memory_coverage(
        fresh_db, action="mark", source_kind="session", source_id="s1",
        unit_id="turn-1", fingerprint="aaa", extractor_version="v1",
    )
    covered = memory_coverage(
        fresh_db, action="status", source_kind="session", source_id="s1",
        units=[unit], extractor_version="v1",
    )
    assert covered["covered"] == ["turn-1"]

    changed = memory_coverage(
        fresh_db, action="status", source_kind="session", source_id="s1",
        units=[{"unit_id": "turn-1", "fingerprint": "bbb"}],
        extractor_version="v1",
    )
    assert changed["changed"] == ["turn-1"]

    reset = memory_coverage(
        fresh_db, action="reset", source_kind="session", source_id="s1",
    )
    assert reset["deleted"] == 1


def test_export_import_round_trips_v13_rows(fresh_db, tmp_path):
    created = _decision(fresh_db)
    export = memory_export(fresh_db)
    assert export["format_version"] == 3
    assert export["aliases"] and export["provenance"]

    from totem_mcp.db import connect, init_db

    copy = connect(db_path=tmp_path / "copy.db")
    init_db(copy)
    report = memory_import(copy, export)
    assert report["items_imported"] == 1
    assert report["aliases_imported"] == 2
    assert report["provenance_imported"] == 1
    fetched = memory_get(copy, created["id"])
    assert len(fetched["aliases"]) == 2
    copy.close()


def test_alias_participates_in_retrieval(fresh_db):
    created = memory_create(
        fresh_db, type="gotcha", title="Backoff", statement="Queue retries use jitter.",
        tags=["queue"], aliases=["exponential jitter policy"],
    )
    results = memory_search(fresh_db, "exponential jitter policy", limit=5)
    assert results[0]["id"] == created["id"]
    assert "alias" in results[0]["reasons"]
