"""Deterministic identity resolution for memory claims.

The extractor proposes; this module finds likely existing claims and performs
an auditable merge. It never auto-merges: callers must pass an explicit
canonical id, and every moved row is recorded in history.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import turso

from .db import (
    add_alias,
    add_provenance,
    get_aliases,
    get_all_items,
    get_entities_for_item,
    get_item,
    get_provenance,
    insert_history,
    insert_relation,
)
from .models import MemoryStatus


def normalize_identity(text: str) -> str:
    return " ".join((text or "").lower().split())


def _evidence_paths(item) -> set[str]:
    return {
        str(evidence.path).replace("\\", "/")
        for evidence in (item.evidence or [])
    }


def identity_candidates(
    conn: turso.Connection,
    statement: str,
    title: str | None = None,
    aliases: list[str] | None = None,
    evidence_paths: list[str] | None = None,
    entity_ids: list[str] | None = None,
    limit: int = 5,
) -> list[dict]:
    """Rank existing claims that may be the same fact.

    Deterministic signals only: normalized statement, title, alias, shared
    evidence path, and shared entity. The caller decides link-or-create.
    """
    normalized = normalize_identity(statement)
    title_norm = normalize_identity(title or "")
    alias_norms = {
        normalize_identity(alias) for alias in (aliases or []) if alias.strip()
    }
    paths = {path.replace("\\", "/") for path in (evidence_paths or [])}
    entities = set(entity_ids or [])
    scored: dict[str, dict] = {}

    def add(item_id: str, score: float, reason: str) -> None:
        entry = scored.setdefault(
            item_id, {"id": item_id, "score": 0.0, "reasons": []}
        )
        entry["score"] = max(entry["score"], score)
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)

    for item in get_all_items(conn):
        item_norm = normalize_identity(item.statement)
        if normalized and item_norm == normalized:
            add(item.id, 1.0, "statement")
        elif title_norm and normalize_identity(item.title) == title_norm:
            add(item.id, 0.90, "title")
        shared_paths = paths & _evidence_paths(item)
        if shared_paths:
            add(item.id, 0.75, "evidence")
        item_entities = {entry["id"] for entry in get_entities_for_item(conn, item.id)}
        if len(entities & item_entities) >= 2:
            add(item.id, 0.60, "entities")

    if alias_norms:
        placeholders = ",".join("?" for _ in alias_norms)
        rows = conn.execute(
            f"SELECT item_id, normalized FROM memory_aliases "
            f"WHERE normalized IN ({placeholders})",
            list(alias_norms),
        ).fetchall()
        for item_id, _normalized in rows:
            add(item_id, 0.98, "alias")

    ordered = sorted(
        scored.values(),
        key=lambda entry: (entry["score"], entry["id"]),
        reverse=True,
    )[:max(1, min(int(limit), 20))]
    return ordered


def merge_identity(
    conn: turso.Connection,
    duplicate_id: str,
    canonical_id: str,
    dry_run: bool = True,
    reason: str | None = None,
) -> dict:
    """Merge one duplicate into a canonical claim, preserving provenance."""
    if duplicate_id == canonical_id:
        raise ValueError("duplicate_id and canonical_id must differ")
    duplicate = get_item(conn, duplicate_id)
    canonical = get_item(conn, canonical_id)
    if duplicate is None:
        raise ValueError(f"duplicate item not found: {duplicate_id}")
    if canonical is None:
        raise ValueError(f"canonical item not found: {canonical_id}")
    if canonical.status in (
        MemoryStatus.DELETED, MemoryStatus.SUPERSEDED,
        MemoryStatus.INVALIDATED,
    ):
        raise ValueError(f"canonical item is not active: {canonical.status.value}")

    aliases = [entry["alias"] for entry in get_aliases(conn, duplicate_id)]
    provenance = get_provenance(conn, duplicate_id)
    tags = list(dict.fromkeys([*canonical.tags, *duplicate.tags]))
    report = {
        "dryRun": dry_run,
        "duplicate": duplicate_id,
        "canonical": canonical_id,
        "aliases": len(aliases),
        "provenance": len(provenance),
        "tags": tags,
        "relations": 0,
        "entities": 0,
        "checks": 0,
    }
    if dry_run:
        return report

    for alias in aliases:
        add_alias(conn, canonical_id, alias, source="identity_merge")
    for record in provenance:
        add_provenance(
            conn, canonical_id,
            source_kind=record["sourceKind"],
            source_id=record["sourceId"],
            method=record["method"],
            unit_id=record["unitId"],
            evidence_hash=record["evidenceHash"],
            observed_at=record["observedAt"],
        )

    duplicate_entities = get_entities_for_item(conn, duplicate_id)
    for entity in duplicate_entities:
        conn.execute(
            "INSERT OR IGNORE INTO memory_entity_links "
            "(item_id, entity_id, relation, created_at) VALUES (?, ?, ?, ?)",
            (canonical_id, entity["id"], entity["relation"], _now()),
        )
        report["entities"] += 1

    relation_rows = conn.execute(
        "SELECT id, from_id, to_id, kind FROM memory_relations "
        "WHERE from_id = ? OR to_id = ?",
        (duplicate_id, duplicate_id),
    ).fetchall()
    for relation_id, from_id, to_id, kind in relation_rows:
        new_from = canonical_id if from_id == duplicate_id else from_id
        new_to = canonical_id if to_id == duplicate_id else to_id
        if new_from == new_to:
            continue
        try:
            insert_relation(conn, new_from, new_to, kind)
            report["relations"] += 1
        except (ValueError, turso.IntegrityError):
            pass
    conn.execute(
        "DELETE FROM memory_relations WHERE from_id = ? OR to_id = ?",
        (duplicate_id, duplicate_id),
    )
    conn.execute(
        "UPDATE memory_checks SET item_id = ? WHERE item_id = ?",
        (canonical_id, duplicate_id),
    )
    report["checks"] = int(
        conn.execute(
            "SELECT COUNT(*) FROM memory_checks WHERE item_id = ?",
            (canonical_id,),
        ).fetchone()[0]
    )

    conn.execute(
        "UPDATE memory_items SET tags = ?, updated_at = ? WHERE id = ?",
        (json.dumps(tags), _now(), canonical_id),
    )
    conn.execute(
        "UPDATE memory_items SET status = ?, updated_at = ? WHERE id = ?",
        (MemoryStatus.SUPERSEDED.value, _now(), duplicate_id),
    )
    insert_relation(conn, canonical_id, duplicate_id, "supersedes")
    insert_history(
        conn, canonical_id, "identity_canonical", reason=reason or "identity merge",
        source="memory_identity",
    )
    insert_history(
        conn, duplicate_id, "identity_merged", reason=reason or "identity merge",
        source="memory_identity",
    )
    return report


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
