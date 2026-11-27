"""File-state pruning never removes durable memories."""

from __future__ import annotations

from totem_mcp.tools import memory_create, memory_list, memory_prune_file_state


def test_prune_removes_only_old_operational_file_state(fresh_db):
    old = memory_create(
        fresh_db,
        type="implementation",
        title="File: .spike/candidate/impl.ts",
        statement="Temporary candidate implementation.",
        tags=["file-tldr"],
        metadata={
            "fileKind": "file_tldr", "path": ".spike/candidate/impl.ts",
            "subject": "candidate", "kind": "module",
        },
    )
    durable = memory_create(
        fresh_db,
        type="decision",
        title="Keep the candidate rule out of memory",
        statement="Scratch candidate code never becomes durable project knowledge.",
        tags=["memory"],
        metadata={"rationale": "Scratch paths are not project facts."},
    )
    dry = memory_prune_file_state(fresh_db, max_age_days=0, dry_run=True)
    assert old["id"] in [item["id"] for item in dry["items"]]
    assert dry["removed"] == []

    applied = memory_prune_file_state(fresh_db, max_age_days=0, dry_run=False)
    assert old["id"] in applied["removed"]
    active = memory_list(fresh_db, limit=50)
    ids = {item["id"] for item in active}
    assert old["id"] not in ids
    assert durable["id"] in ids


def test_prune_removes_spike_symbol_notes_but_not_source_symbols(fresh_db):
    scratch = memory_create(
        fresh_db,
        type="implementation",
        title="derive_key — recover.py",
        statement="Temporary spike helper.",
        tags=["implementation"],
        metadata={
            "path": ".spike/recover.py", "subject": "derive_key", "kind": "function",
        },
    )
    source = memory_create(
        fresh_db,
        type="implementation",
        title="openStore — store.ts",
        statement="Opens the append-only store.",
        tags=["implementation"],
        metadata={
            "path": "src/store.ts", "subject": "openStore", "kind": "function",
        },
    )
    applied = memory_prune_file_state(fresh_db, max_age_days=0, dry_run=False)
    assert scratch["id"] in applied["removed"]
    assert source["id"] not in applied["removed"]
