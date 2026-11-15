from __future__ import annotations

from totem_mcp.db import get_item
from totem_mcp.tools import (
    memory_aliases,
    memory_check_record,
    memory_create,
    memory_identity,
    memory_relate,
)


def _claim(conn, statement, **overrides):
    payload = {
        "type": "decision",
        "title": "Retry policy",
        "statement": statement,
        "tags": ["retry"],
    }
    payload.update(overrides)
    return memory_create(conn, **payload)


def test_identity_finds_statement_and_alias(fresh_db):
    first = _claim(
        fresh_db, "Retries stop after three attempts.",
        aliases=["retry cap is three"],
    )
    by_statement = memory_identity(
        fresh_db, statement="Retries stop after three attempts.",
    )
    assert by_statement["candidates"][0]["id"] == first["id"]
    assert "statement" in by_statement["candidates"][0]["reasons"]

    by_alias = memory_identity(
        fresh_db, statement="Unrelated wording.",
        aliases=["retry cap is three"],
    )
    assert by_alias["candidates"][0]["id"] == first["id"]
    assert "alias" in by_alias["candidates"][0]["reasons"]


def test_merge_dry_run_changes_nothing(fresh_db):
    canonical = _claim(fresh_db, "Retries stop after three attempts.")
    duplicate = _claim(fresh_db, "Retry cap is three.", tags=["queue"])
    report = memory_identity(
        fresh_db, action="merge", duplicate_id=duplicate["id"],
        canonical_id=canonical["id"], dry_run=True,
    )
    assert report["dryRun"] is True
    assert get_item(fresh_db, duplicate["id"]).status.value == "active"


def test_merge_moves_alias_provenance_relations_and_checks(fresh_db):
    canonical = _claim(
        fresh_db, "Retries stop after three attempts.",
        provenance=[{
            "source_kind": "session", "source_id": "s1", "method": "inference",
        }],
    )
    duplicate = _claim(
        fresh_db, "Retry cap is three.", tags=["queue"],
        aliases=["three retries"],
        provenance=[{
            "source_kind": "file", "source_id": "src/retry.py", "method": "read",
        }],
    )
    other = _claim(fresh_db, "Backoff uses jitter.", title="Backoff")
    memory_relate(fresh_db, duplicate["id"], other["id"], "depends_on")
    memory_check_record(
        fresh_db, duplicate["id"], "pytest tests/test_retry.py",
        command="pytest tests/test_retry.py", cwd=".", exit_code=0,
        output="ok",
    )
    report = memory_identity(
        fresh_db, action="merge", duplicate_id=duplicate["id"],
        canonical_id=canonical["id"], dry_run=False, reason="same policy",
    )
    assert report["dryRun"] is False
    assert report["relations"] >= 1
    stored = get_item(fresh_db, duplicate["id"])
    assert stored.status.value == "superseded"
    assert "queue" in get_item(fresh_db, canonical["id"]).tags
    aliases = {
        entry["alias"]
        for entry in memory_aliases(fresh_db, item_id=canonical["id"])["aliases"]
    }
    assert "three retries" in aliases
    assert fresh_db.execute(
        "SELECT COUNT(*) FROM memory_checks WHERE item_id = ?",
        (canonical["id"],),
    ).fetchone()[0] == 1


def test_create_link_to_existing_claim(fresh_db):
    first = _claim(fresh_db, "Retries stop after three attempts.")
    linked = _claim(
        fresh_db, "Different wording for the same policy.",
        link_to=first["id"], aliases=["three tries"],
    )
    assert linked["linked"] is True
    assert linked["id"] == first["id"]
    assert fresh_db.execute(
        "SELECT COUNT(*) FROM memory_items WHERE status != 'deleted'"
    ).fetchone()[0] == 1
