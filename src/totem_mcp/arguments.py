"""Multi-premise argument chains for semantic memories.

A chain is a hyperedge: a set of premises jointly entails, supports, or
explains one conclusion. Identity is the sorted premise set plus conclusion
and kind. Simplification is deterministic and only drops redundant
``entails`` chains.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import turso

from .db import get_item, insert_history

ARGUMENT_KINDS = {"entails", "supports", "explains"}
CONCLUSION_TYPES = {
    "decision", "contract", "invariant", "constraint", "architecture", "bug",
}
MAX_PREMISES = 12
MAX_ARGUMENTS_PER_ITEM = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _argument_rows(conn: turso.Connection, where: str = "", params=()):
    rows = conn.execute(
        "SELECT id, conclusion_id, kind, source_episode, recorded_at, "
        "valid_from, valid_to, metadata FROM memory_arguments "
        f"{where} ORDER BY recorded_at",
        params,
    ).fetchall()
    out = []
    for row in rows:
        premises = conn.execute(
            "SELECT premise_id FROM memory_argument_premises "
            "WHERE argument_id = ? ORDER BY position",
            (row[0],),
        ).fetchall()
        out.append({
            "id": row[0], "conclusionId": row[1], "kind": row[2],
            "sourceEpisode": row[3], "recordedAt": row[4],
            "validFrom": row[5], "validTo": row[6],
            "premiseIds": [entry[0] for entry in premises],
        })
    return out


def list_arguments(
    conn: turso.Connection, item_id: str | None = None
) -> list[dict]:
    if item_id is None:
        return _argument_rows(conn)
    if get_item(conn, item_id) is None:
        raise ValueError(f"item not found: {item_id}")
    arguments = _argument_rows(
        conn, "WHERE conclusion_id = ?", (item_id,)
    )
    seen = {argument["id"] for argument in arguments}
    rows = conn.execute(
        "SELECT argument_id FROM memory_argument_premises WHERE premise_id = ?",
        (item_id,),
    ).fetchall()
    for (argument_id,) in rows:
        if argument_id in seen:
            continue
        found = _argument_rows(conn, "WHERE id = ?", (argument_id,))
        arguments.extend(found)
        seen.add(argument_id)
    return arguments


def _reaches(
    conn: turso.Connection, start: str, target: str, kind: str
) -> bool:
    """Whether ``start`` reaches ``target`` following premise -> conclusion."""
    stack = [start]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        if current == target:
            return True
        if current in seen:
            continue
        seen.add(current)
        rows = conn.execute(
            "SELECT a.conclusion_id FROM memory_arguments a "
            "JOIN memory_argument_premises p ON p.argument_id = a.id "
            "WHERE p.premise_id = ? AND a.kind = ?",
            (current, kind),
        ).fetchall()
        stack.extend(row[0] for row in rows)
    return False


def create_argument(
    conn: turso.Connection,
    conclusion_id: str,
    premise_ids: list[str],
    kind: str = "entails",
    source_episode: str | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    metadata: dict | None = None,
) -> dict:
    if kind not in ARGUMENT_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(sorted(ARGUMENT_KINDS))}")
    conclusion = get_item(conn, conclusion_id)
    if conclusion is None:
        raise ValueError(f"conclusion not found: {conclusion_id}")
    if conclusion.type.value not in CONCLUSION_TYPES:
        raise ValueError(
            f"conclusion type {conclusion.type.value} may not carry arguments"
        )
    premises = list(dict.fromkeys(str(value) for value in premise_ids if value))
    if not premises:
        raise ValueError("at least one premise is required")
    if len(premises) > MAX_PREMISES:
        raise ValueError(f"too many premises ({len(premises)} > {MAX_PREMISES})")
    if conclusion_id in premises:
        raise ValueError("a conclusion cannot be its own premise")
    for premise_id in premises:
        premise = get_item(conn, premise_id)
        if premise is None:
            raise ValueError(f"premise not found: {premise_id}")
        if premise.status.value in {"deleted", "invalidated", "superseded"}:
            raise ValueError(f"premise is not active: {premise_id}")
    count = conn.execute(
        "SELECT COUNT(*) FROM memory_arguments WHERE conclusion_id = ?",
        (conclusion_id,),
    ).fetchone()[0]
    if int(count) >= MAX_ARGUMENTS_PER_ITEM:
        raise ValueError(f"too many arguments for {conclusion_id}")

    existing = _argument_rows(
        conn, "WHERE conclusion_id = ? AND kind = ?",
        (conclusion_id, kind),
    )
    wanted = set(premises)
    for argument in existing:
        if set(argument["premiseIds"]) == wanted:
            return {**argument, "duplicate": True}

    if kind == "entails":
        for premise_id in premises:
            if _reaches(conn, conclusion_id, premise_id, kind):
                raise ValueError("entails arguments would create a cycle")

    argument_id = uuid.uuid4().hex
    now = _now()
    conn.execute(
        "INSERT INTO memory_arguments "
        "(id, conclusion_id, kind, source_episode, recorded_at, "
        "valid_from, valid_to, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            argument_id, conclusion_id, kind, source_episode, now,
            valid_from, valid_to,
            json.dumps(metadata) if metadata else None,
        ),
    )
    for position, premise_id in enumerate(premises):
        conn.execute(
            "INSERT INTO memory_argument_premises "
            "(argument_id, premise_id, position) VALUES (?, ?, ?)",
            (argument_id, premise_id, position),
        )
    conn.execute(
        "INSERT INTO memory_argument_history "
        "(id, argument_id, event, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, argument_id, "created", None, now),
    )
    insert_history(
        conn, conclusion_id, "argument_created", field="arguments",
        new_value=argument_id, reason=kind, source="memory_argument",
    )
    return {**_argument_rows(conn, "WHERE id = ?", (argument_id,))[0]}


def delete_argument(
    conn: turso.Connection, argument_id: str
) -> dict:
    row = conn.execute(
        "SELECT conclusion_id FROM memory_arguments WHERE id = ?",
        (argument_id,),
    ).fetchone()
    if row is None:
        return {"deleted": False, "argumentId": argument_id}
    conn.execute(
        "DELETE FROM memory_argument_premises WHERE argument_id = ?",
        (argument_id,),
    )
    conn.execute("DELETE FROM memory_arguments WHERE id = ?", (argument_id,))
    conn.execute(
        "INSERT INTO memory_argument_history "
        "(id, argument_id, event, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, argument_id, "deleted", None, _now()),
    )
    insert_history(
        conn, row[0], "argument_deleted", field="arguments",
        old_value=argument_id, source="memory_argument",
    )
    return {"deleted": True, "argumentId": argument_id}


def simplify_arguments(
    conn: turso.Connection, apply: bool = True
) -> dict:
    """Drop redundant entails chains, keeping the leanest derivation."""
    all_arguments = _argument_rows(conn, "WHERE kind = 'entails'")
    by_conclusion: dict[str, list[dict]] = {}
    for argument in all_arguments:
        by_conclusion.setdefault(argument["conclusionId"], []).append(argument)
    dropped: list[dict] = []
    for conclusion_id, arguments in by_conclusion.items():
        ordered = sorted(
            arguments,
            key=lambda argument: (
                len(argument["premiseIds"]), argument["recordedAt"],
                argument["id"],
            ),
        )
        kept: list[set[str]] = []
        covered: set[str] = set()
        for argument in ordered:
            premises = set(argument["premiseIds"])
            redundant = any(premises > existing for existing in kept)
            if not redundant:
                redundant = bool(premises) and premises <= covered
            if redundant:
                dropped.append(argument)
                if apply:
                    delete_argument(conn, argument["id"])
                continue
            kept.append(premises)
            covered |= premises
    return {
        "apply": apply,
        "considered": len(all_arguments),
        "dropped": len(dropped),
        "ids": [argument["id"] for argument in dropped],
    }
