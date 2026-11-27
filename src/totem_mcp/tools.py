"""High-level tool functions for totem (§43)."""

from __future__ import annotations

import functools
import hashlib
import json
import re
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import turso

from .conflicts import detect_conflicts
from .file_summary import summarize_file
from .db import (
    atomic,
    get_operation,
    put_operation,
    find_by_statement_normalized,
    find_by_title,
    find_locator_item,
    find_locator_item_by_path,
    upsert_locator,
    get_all_relations,
    get_all_entities,
    get_aliases,
    get_aliases_for_items,
    get_provenance,
    add_alias,
    add_provenance,
    coverage_status,
    mark_coverage,
    reset_coverage,
    get_entities_for_item,
    get_items_for_entity,
    get_history,
    get_relations_for_item,
    get_all_conflicts,
    insert_relation,
    link_entity,
    upsert_entity,
    get_all_items,
    get_check,
    get_item,
    get_head_commit,
    get_overlapping_items,
    import_items as db_import_items,
    init_db,
    insert_conflict,
    insert_history,
    insert_item,
    record_check,
    record_feedback,
    list_feedback,
    list_items,
    resolve_conflict as db_resolve_conflict,
    soft_delete,
    update_item_row,
    verify_history,
)
from .hashing import (
    check_staleness,
    hash_content,
    hash_symbol,
    locate_symbol,
    verification_fresh,
)
from .identity import identity_candidates, merge_identity
from .arguments import (
    create_argument,
    delete_argument,
    list_arguments,
    simplify_arguments,
)
from .ranking import cosine
from .taxonomy import (
    entity_candidates as _taxonomy_entity_candidates,
    is_file_state as _is_file_state_item,
    is_temp_path as _is_temp_path,
    memory_class as _memory_class,
    provenance_tier as _provenance_tier,
    under_prefix as _under_prefix,
)
from .paths import EvidencePathError, contained_path, project_root
from .models import (
    LIMITS,
    SCOPE_KINDS,
    Applicability,
    AssertedBy,
    Conflict,
    Evidence,
    MemoryItem,
    MemoryStatus,
    MemoryType,
    default_confidence,
    validate_status_transition,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_SYMBOL_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|function|func|fn|type)\s+([A-Za-z_][A-Za-z0-9_]*)"
)


def _guess_symbol(lines: list[str], start_line: int) -> str | None:
    """Nearest enclosing def/class above the range; best-effort, language-light."""
    for i in range(start_line - 1, max(-1, start_line - 200), -1):
        match = _SYMBOL_RE.match(lines[i])
        if match:
            return match.group(1)
    return None


def _content_digest(root: Path, files: list[str], per_file: int = 2_000_000) -> str:
    """Digest the observed bytes of changed files, bounded per file."""
    digest = hashlib.sha256()
    for rel in files[:200]:
        digest.update(rel.encode("utf-8", "replace"))
        digest.update(b"\0")
        try:
            with open(root / rel, "rb") as handle:
                digest.update(handle.read(per_file))
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\0")
    return digest.hexdigest()


def _git_change_snapshot(root: Path | None) -> dict:
    """Files git observes as changed, plus a bounded content digest.

    The commit gate otherwise trusts the agent's declaration. This records what
    actually moved, so a claimed write that changed nothing (or changed other
    files) is visible in history.
    """
    if root is None:
        return {}
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "-z"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    files: list[str] = []
    for entry in result.stdout.split("\0"):
        if not entry or len(entry) < 4:
            continue
        name = entry[3:]
        if " -> " in name:
            name = name.split(" -> ", 1)[1]
        files.append(name)
    files = sorted(set(files))
    return {
        "actualChangedFiles": files,
        "diffDigest": _content_digest(root, files),
    }


def _normalize_tags(tags: list[str]) -> list[str]:
    """Normalize tags: lowercase, trim, spaces → hyphens."""
    return [t.strip().lower().replace(" ", "-") for t in tags if t.strip()]


def idempotent(fn):
    """Replay a write by ``operation_id``: return the stored result, no redo."""
    @functools.wraps(fn)
    def wrapper(conn, *args, **kwargs):
        op_id = kwargs.get("operation_id")
        if op_id:
            existing = get_operation(conn, op_id)
            if existing is not None:
                return {**existing, "replayed": True} if isinstance(existing, dict) else existing
        result = fn(conn, *args, **kwargs)
        if op_id:
            put_operation(conn, op_id, result)
        return result

    return wrapper


@atomic
@idempotent
def memory_create(
    conn: turso.Connection,
    type: str,
    title: str,
    statement: str,
    tags: list[str],
    details: str | None = None,
    confidence: float | None = None,
    importance: float = 0.5,
    evidence: list[dict] | None = None,
    related_memory_ids: list[str] | None = None,
    metadata: dict | None = None,
    asserted_by: str | None = None,
    applicability: str | None = None,
    scope: str | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    event_time: str | None = None,
    aliases: list[str] | None = None,
    provenance: list[dict] | None = None,
    link_to: str | None = None,
    supersedes_id: str | None = None,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict:
    """Create a new memory item (§43 memory_create).

    ``confidence`` defaults from provenance (asserted_by): test 0.95, user/
    source/git/doc 0.9, runtime 0.7, agent 0.6; hypotheses cap at 0.4.
    ``asserted_by`` is who asserted the claim, not proof it is true; pass an
    explicit ``confidence`` to reach 1.0.
    """
    if not type or not title or not statement:
        raise ValueError("type, title, and statement are required")
    if not tags:
        raise ValueError("At least one tag is required")
    if importance is not None and not (0 <= importance <= 1):
        raise ValueError("importance must in [0, 1]")

    asserted_by = (asserted_by or AssertedBy.AGENT.value).strip().lower()
    if asserted_by not in {e.value for e in AssertedBy}:
        raise ValueError(
            "asserted_by must be one of: " + ", ".join(e.value for e in AssertedBy)
        )
    if applicability is not None:
        applicability = applicability.strip().lower()
        if applicability not in {e.value for e in Applicability}:
            raise ValueError(
                "applicability must be one of: " + ", ".join(e.value for e in Applicability)
            )
    if confidence is None:
        confidence = default_confidence(asserted_by)
        if MemoryType(type) == MemoryType.HYPOTHESIS:
            confidence = min(confidence, 0.4)
    if not (0 <= confidence <= 1):
        raise ValueError("confidence must be in [0, 1]")

    if scope is not None:
        scope = scope.strip()
        if not scope:
            scope = None
        elif scope.startswith("{"):
            try:
                data = json.loads(scope)
            except ValueError as exc:
                raise ValueError(f"scope JSON is invalid: {exc}") from exc
            if not isinstance(data, dict) or data.get("kind") not in SCOPE_KINDS:
                raise ValueError(
                    "scope JSON must be {'kind': one of " + ", ".join(SCOPE_KINDS) + "}"
                )
        elif scope not in SCOPE_KINDS:
            raise ValueError("scope must be one of: " + ", ".join(SCOPE_KINDS))

    tags = _normalize_tags(tags)
    alias_texts = list(dict.fromkeys(
        str(alias).strip() for alias in (aliases or []) if str(alias).strip()
    ))[:20]
    if link_to:
        target = get_item(conn, link_to)
        if target is None:
            raise ValueError(f"link_to item not found: {link_to}")
        for alias in alias_texts:
            add_alias(conn, target.id, alias, source="memory_create:link")
        _add_provenance_records(conn, target.id, provenance)
        if event_time and not target.event_time:
            update_item_row(
                conn, target.id,
                {"event_time": event_time, "updated_at": _now()},
            )
        insert_history(
            conn, target.id, "identity_linked", field="aliases",
            new_value=", ".join(alias_texts) or None,
            reason="explicit link_to", source="memory_create",
            actor=actor, session=session, request_id=request_id,
        )
        return {
            "id": target.id,
            "status": target.status.value,
            "linked": True,
            "duplicate": True,
            "aliases": alias_texts,
        }
    mem_type = MemoryType(type)
    if mem_type == MemoryType.INVARIANT:
        if not metadata or "verificationMethod" not in metadata:
            raise ValueError(
                "Invariant items require 'verificationMethod' in metadata (§41)"
            )

    if mem_type == MemoryType.DECISION:
        if not metadata:
            metadata = {}
        if "rationale" not in metadata:
            metadata["rationale"] = "see statement"
    metadata = dict(metadata or {})
    metadata.setdefault("memoryClass", _memory_class(mem_type.value, metadata))

    parsed_evidence = [Evidence.model_validate(e) for e in (evidence or [])]

    item = MemoryItem(
        type=mem_type,
        title=title,
        statement=statement,
        details=details,
        tags=tags,
        confidence=confidence,
        importance=importance,
        evidence=parsed_evidence,
        related_memory_ids=related_memory_ids or [],
        metadata=metadata,
        asserted_by=asserted_by,
        applicability=applicability,
        scope=scope,
        valid_from=valid_from or None,
        valid_to=valid_to or None,
        event_time=event_time or None,
    )

    superseded = None
    if supersedes_id:
        superseded = get_item(conn, supersedes_id)
        if superseded is None:
            raise ValueError(f"supersedes_id not found: {supersedes_id}")

    # Density: an identical claim updates rather than duplicates (indexed lookup).
    existing_item = find_by_statement_normalized(conn, statement)
    if existing_item is not None:
        for alias in alias_texts:
            add_alias(conn, existing_item.id, alias, source="memory_create")
        _add_provenance_records(conn, existing_item.id, provenance)
        return {
            "id": existing_item.id,
            "status": existing_item.status.value,
            "duplicate": True,
            "warnings": [
                f"Identical statement already stored as {existing_item.id}; "
                "update it instead of creating a duplicate."
            ],
        }

    conflicts = detect_conflicts(conn, item)
    identity_matches = identity_candidates(
        conn, statement, title=title, aliases=alias_texts,
        evidence_paths=[entry.path for entry in parsed_evidence],
        limit=3,
    )

    # Dedup: warn if title already exists
    existing = find_by_title(conn, title)
    dedup_warning = None
    if existing:
        dedup_warning = (
            f"Memory with title '{title}' already exists (id={existing.id}, "
            f"type={existing.type.value}). Consider updating instead."
        )

    insert_item(conn, item)
    for alias in alias_texts:
        add_alias(conn, item.id, alias, source="memory_create")
    _add_provenance_records(conn, item.id, provenance)
    _link_item_entities(conn, item.id, {**metadata, "tags": tags})
    insert_history(
        conn, item.id, "created", source="memory_create",
        actor=actor, session=session, request_id=request_id,
    )
    if superseded is not None:
        insert_relation(conn, item.id, superseded.id, "supersedes")
        update_item_row(
            conn,
            superseded.id,
            {"status": MemoryStatus.SUPERSEDED.value, "updated_at": _now()},
        )
        insert_history(
            conn, superseded.id, "superseded", reason=f"superseded by {item.id}",
            source="memory_create", actor=actor, session=session, request_id=request_id,
        )

    warnings = []
    for c in conflicts:
        warnings.append(
            f"Conflict with {c.item_b}: {c.claim_a} vs {c.claim_b}: {c.condition}"
        )
    if dedup_warning:
        warnings.append(dedup_warning)
    if len(statement.strip()) < 20:
        warnings.append(
            "Statement is very short; prefer a self-contained, durable claim."
        )

    return {
        "id": item.id,
        "status": item.status.value,
        "warnings": warnings or None,
        "conflicts": [c.model_dump(by_alias=True) for c in conflicts] or None,
        "identityCandidates": identity_matches or None,
    }


def memory_get(
    conn: turso.Connection,
    id: str,
    include_evidence: bool = True,
) -> dict | None:
    """Retrieve a memory item with staleness check (§43 memory_get)."""
    item = get_item(conn, id)
    if item is None:
        return None

    warnings: list[str] = []
    if include_evidence:
        stale_evidence = []
        for ev in item.evidence:
            if check_staleness(
                Path(ev.path),
                ev.start_line,
                ev.end_line,
                ev.content_hash,
                symbol=ev.symbol,
                blob_hash=ev.blob_hash,
                symbol_hash=ev.symbol_hash,
                root=project_root(conn),
            ):
                stale_evidence.append(ev)
                warnings.append(
                    f"Evidence stale: {ev.path}:{ev.start_line}-{ev.end_line}"
                )
        if stale_evidence and item.status == MemoryStatus.ACTIVE:
            update_item_row(
                conn,
                id,
                {
                    "status": MemoryStatus.POTENTIALLY_STALE.value,
                    "updated_at": _now(),
                },
            )
            item.status = MemoryStatus.POTENTIALLY_STALE
        if stale_evidence and item.verified_at:
            # TMS retraction: the justification (evidence) changed, so the
            # verification no longer holds. Drop back to provenance confidence.
            update_item_row(
                conn,
                id,
                {
                    "verified_at": None,
                    "verified_commit": None,
                    "confidence": default_confidence(item.asserted_by),
                    "updated_at": _now(),
                },
            )
            insert_history(
                conn, id, "verification_voided", reason="evidence changed",
                source="memory_get",
            )
            item.verified_at = None
            item.verified_commit = None
            item.confidence = default_confidence(item.asserted_by)
            warnings.append("Verification voided: evidence changed since verified")

    result = item.model_dump(by_alias=True)
    result["aliases"] = [entry["alias"] for entry in get_aliases(conn, id)]
    result["provenance"] = get_provenance(conn, id)
    if warnings:
        result["warnings"] = warnings
    return result


@atomic
def memory_invalidate_paths(
    conn: turso.Connection,
    paths: list[str],
    reason: str = "source changed",
    commit: str | None = None,
    actor: str | None = None,
) -> dict:
    """Mark memories whose evidence for these paths changed.

    This is a targeted, non-destructive invalidation: the item stays readable
    but becomes ``potentially_stale`` so a broad search cannot present it as a
    current fact. A write to the same content does not invalidate anything.
    """
    root = project_root(conn)
    wanted: set[str] = set()
    for raw in paths:
        path = Path(str(raw))
        if root is not None:
            try:
                path = path.resolve().relative_to(Path(root).resolve())
            except ValueError:
                path = path.resolve()
        wanted.add(path.as_posix())

    checked = 0
    marked: list[str] = []
    for item in get_all_items(conn):
        if item.status.value == "deleted":
            continue
        matched = False
        stale = False
        for ev in item.evidence:
            ev_path = Path(ev.path)
            if root is not None:
                try:
                    ev_path = ev_path.resolve().relative_to(Path(root).resolve())
                except ValueError:
                    ev_path = ev_path.resolve()
            if ev_path.as_posix() not in wanted:
                continue
            matched = True
            if check_staleness(
                Path(ev.path),
                ev.start_line,
                ev.end_line,
                ev.content_hash,
                symbol=ev.symbol,
                blob_hash=ev.blob_hash,
                symbol_hash=ev.symbol_hash,
                root=root,
            ):
                stale = True
                break
        if not matched:
            continue
        checked += 1
        if not stale or item.status.value != "active":
            continue
        update_item_row(
            conn,
            item.id,
            {"status": MemoryStatus.POTENTIALLY_STALE.value, "updated_at": _now()},
        )
        insert_history(
            conn,
            item.id,
            "evidence_invalidated",
            reason=reason,
            new_value=commit,
            source="memory_invalidate_paths",
            actor=actor,
        )
        marked.append(item.id)
    return {"paths": sorted(wanted), "checked": checked, "marked": marked, "count": len(marked)}


@atomic
@idempotent
def memory_update(
    conn: turso.Connection,
    id: str,
    reason: str | None = None,
    title: str | None = None,
    statement: str | None = None,
    details: str | None = None,
    tags: list[str] | None = None,
    status: str | None = None,
    confidence: float | None = None,
    importance: float | None = None,
    evidence: list[dict] | None = None,
    metadata: dict | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    event_time: str | None = None,
    aliases: list[str] | None = None,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict | None:
    """Update a memory item (§43 memory_update). reason is optional (defaults to 'maintenance')."""
    if not reason:
        reason = "maintenance"

    item = get_item(conn, id)
    if item is None:
        return None

    fields: dict = {"updated_at": _now()}
    changes: list[tuple[str, str | None, str | None]] = []  # (field, old, new)
    if title is not None:
        changes.append(("title", item.title, title))
        fields["title"] = title
    if statement is not None:
        changes.append(("statement", item.statement, statement))
        fields["statement"] = statement
    if details is not None:
        changes.append(("details", item.details, details))
        fields["details"] = details
    if tags is not None:
        if not tags:
            raise ValueError("At least one tag is required")
        tags = _normalize_tags(tags)
        old_tags = json.dumps(item.tags) if item.tags else "[]"
        changes.append(("tags", old_tags, json.dumps(tags)))
        fields["tags"] = json.dumps(tags)
    if status is not None:
        changes.append(("status", item.status.value if item.status else None, status))
        fields["status"] = status
    if confidence is not None:
        if not (0 <= confidence <= 1):
            raise ValueError("confidence must be in [0, 1]")
        changes.append(("confidence", str(item.confidence), str(confidence)))
        fields["confidence"] = confidence
    if importance is not None:
        if not (0 <= importance <= 1):
            raise ValueError("importance must be in [0, 1]")
        changes.append(("importance", str(item.importance), str(importance)))
        fields["importance"] = importance
    if evidence is not None:
        parsed = [Evidence.model_validate(e) for e in evidence]
        old_evidence = json.dumps([e.model_dump(by_alias=True) for e in item.evidence]) if item.evidence else "[]"
        new_evidence = json.dumps([e.model_dump(by_alias=True) for e in parsed])
        changes.append(("evidence", old_evidence, new_evidence))
        fields["evidence"] = new_evidence
    if metadata is not None:
        old_meta = json.dumps(item.metadata) if item.metadata else None
        # Bug state machine enforcement: validate transitions on update
        if item.type == MemoryType.BUG and metadata.get("state"):
            old_state = (item.metadata or {}).get("state")
            new_state = metadata["state"]
            if old_state and old_state != new_state:
                from .models import _BUG_TRANSITIONS
                allowed = _BUG_TRANSITIONS.get(old_state, set())
                if new_state not in allowed:
                    raise ValueError(
                        f"Bug state transition '{old_state}' → '{new_state}' not allowed. "
                        f"Valid transitions: {old_state} → {', '.join(sorted(allowed)) or '(none)'}"
                    )
        changes.append(("metadata", old_meta, json.dumps(metadata)))
        fields["metadata"] = json.dumps(metadata)
        # Reaching bug state "verified" is a verification: stamp it.
        if item.type == MemoryType.BUG and metadata.get("state") == "verified":
            fields["verified_at"] = fields["updated_at"]
            fields["verified_commit"] = get_head_commit()
    if valid_from is not None:
        changes.append(("valid_from", item.valid_from, valid_from or None))
        fields["valid_from"] = valid_from or None
    if valid_to is not None:
        changes.append(("valid_to", item.valid_to, valid_to or None))
        fields["valid_to"] = valid_to or None
    if event_time is not None:
        changes.append(("event_time", item.event_time, event_time or None))
        fields["event_time"] = event_time or None
    if aliases is not None:
        alias_texts = list(dict.fromkeys(
            str(alias).strip() for alias in aliases if str(alias).strip()
        ))[:20]
        for alias in alias_texts:
            add_alias(conn, id, alias, source="memory_update")
        changes.append(("aliases", None, json.dumps(alias_texts)))

    # Reconstruct the resulting item and validate it exactly like create/import
    # do, so update cannot produce a state create would reject.
    resulting = item.model_dump(by_alias=True)
    if title is not None:
        resulting["title"] = title
    if statement is not None:
        resulting["statement"] = statement
    if details is not None:
        resulting["details"] = details
    if tags is not None:
        resulting["tags"] = tags
    if confidence is not None:
        resulting["confidence"] = confidence
    if importance is not None:
        resulting["importance"] = importance
    if evidence is not None:
        resulting["evidence"] = [e.model_dump(by_alias=True) for e in parsed]
    if metadata is not None:
        resulting["metadata"] = metadata
    if status is not None:
        new_status = MemoryStatus(status)
        validate_status_transition(item.status, new_status)
        resulting["status"] = new_status
    if event_time is not None:
        resulting["eventTime"] = event_time or None
    MemoryItem.model_validate(resulting)

    update_item_row(conn, id, fields)
    insert_history(
        conn, id, "updated", reason=reason, source="memory_update",
        actor=actor, session=session, request_id=request_id,
    )
    for field_name, old_val, new_val in changes:
        insert_history(conn, id, "updated", field=field_name, old_value=old_val, new_value=new_val, reason=reason, source="memory_update", actor=actor, session=session, request_id=request_id)
    updated = get_item(conn, id)
    return updated.model_dump(by_alias=True) if updated else None


@atomic
@idempotent
def memory_verify(
    conn: turso.Connection,
    id: str,
    method: str | None = None,
    commit: str | None = None,
    confidence: float = 1.0,
    verified_by_id: str | None = None,
    check_id: str | None = None,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict | None:
    """Record that a memory was checked: sets verified_at and verified_commit.

    Evidence-derived verification is the strong path: pass ``check_id`` from
    :func:`memory_check_record` and the check must exist, belong to this item,
    have exited 0, and match the item's current evidence digest. Recording an
    assertion without a check still works for compatibility, but is marked
    ``verificationMode="assertion"`` so the context compiler and calibration
    model can weight it below an observed check.

    ``commit`` defaults to HEAD. An optional ``verified_by_id`` links the
    verification artifact via a ``verified_by`` relation.
    """
    item = get_item(conn, id)
    if item is None:
        return None
    if confidence is not None and not (0 <= confidence <= 1):
        raise ValueError("confidence must be in [0, 1]")

    warnings: list[str] = []
    mode = "assertion"
    check = None
    if check_id:
        check = get_check(conn, check_id)
        if check is None:
            raise ValueError(f"check not found: {check_id}")
        if check["itemId"] != id:
            raise ValueError(f"check {check_id} does not belong to {id}")
        if int(check["exitCode"]) != 0:
            raise ValueError(
                f"check {check_id} did not pass (exit {check['exitCode']})"
            )
        current = _evidence_digest(item)
        if check.get("evidenceHash") and check["evidenceHash"] != current:
            raise ValueError(
                "check was recorded against different evidence; re-run it"
            )
        mode = "check"
    else:
        warnings.append(
            "assertion-only verification: record an observed check with "
            "memory_check_record and pass check_id for evidence-derived trust"
        )

    commit = commit or get_head_commit()
    now = _now()
    meta = dict(item.metadata or {})
    meta["verificationMode"] = mode
    if check_id:
        meta["lastCheckId"] = check_id
    fields = {
        "verified_at": now,
        "verified_commit": commit,
        "updated_at": now,
        "metadata": json.dumps(meta),
    }
    if confidence is not None:
        fields["confidence"] = confidence
    update_item_row(conn, id, fields)
    insert_history(
        conn, id, "verified", field="verificationMethod",
        new_value=(f"check:{check_id}" if check_id else method),
        reason="memory_verify", source="memory_verify", actor=actor,
        session=session, request_id=request_id, commit=commit,
    )
    if verified_by_id:
        if get_item(conn, verified_by_id) is None:
            raise ValueError(f"verified_by_id not found: {verified_by_id}")
        insert_relation(conn, id, verified_by_id, "verified_by")
    updated = get_item(conn, id)
    if updated is None:
        return None
    result = updated.model_dump(by_alias=True)
    result["verificationMode"] = mode
    if check is not None:
        result["check"] = check
    if warnings:
        result["warnings"] = warnings
    return result


def _evidence_digest(item: MemoryItem) -> str:
    payload = [e.model_dump(by_alias=True) for e in item.evidence]
    return hash_content(json.dumps(payload, sort_keys=True, separators=(",", ":")))


@atomic
@idempotent
def memory_check_record(
    conn: turso.Connection,
    id: str,
    name: str,
    command: str | None = None,
    cwd: str | None = None,
    exit_code: int = 0,
    output: str | None = None,
    output_hash: str | None = None,
    evidence_hash: str | None = None,
    commit: str | None = None,
    ran_at: str | None = None,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict:
    """Record one observed check result against a memory item.

    The check is the evidence a later ``memory_verify(check_id=...)`` consumes.
    ``exit_code`` and the hashes are recorded as given: this layer never invents
    a verdict, it makes one attributable.
    """
    item = get_item(conn, id)
    if item is None:
        raise ValueError(f"item not found: {id}")
    if not name:
        raise ValueError("check name is required")
    if output and not output_hash:
        output_hash = hash_content(output[-20_000:])
    if evidence_hash is None:
        evidence_hash = _evidence_digest(item)
    record = record_check(
        conn,
        item_id=id,
        name=name,
        command=command,
        cwd=cwd,
        exit_code=exit_code,
        output_hash=output_hash,
        evidence_hash=evidence_hash,
        commit=commit or get_head_commit(),
        ran_at=ran_at,
    )
    insert_history(
        conn, id, "checked", field="name", new_value=name,
        reason=f"exit {exit_code}", source="memory_check_record", actor=actor,
        session=session, request_id=request_id, commit=commit,
    )
    return record


def memory_audit(conn: turso.Connection) -> dict:
    """Verify the history hash chain and each item's recorded state digest."""
    return verify_history(conn)


def memory_quality(conn: turso.Connection) -> dict:
    """Report whether the corpus is durable knowledge or activity noise."""
    items = get_all_items(conn)
    file_state = [item for item in items if _is_file_state_item(item)]
    durable = [item for item in items if not _is_file_state_item(item)]
    tiers = Counter(_provenance_tier(item) for item in items)
    conflict_total = conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0]
    conflict_open = conn.execute(
        "SELECT COUNT(*) FROM conflicts WHERE resolved_at IS NULL"
    ).fetchone()[0]
    duplicate_titles = sum(
        count - 1 for count in Counter(item.title for item in items).values() if count > 1
    )

    total_evidence = 0
    stale_evidence = 0
    stale_items: set[str] = set()
    stale_classes: Counter = Counter()
    stale_tiers: Counter = Counter()
    cache: dict = {}
    root = project_root(conn)
    for item in items:
        for evidence in item.evidence:
            total_evidence += 1
            try:
                stale = check_staleness(
                    Path(evidence.path),
                    evidence.start_line,
                    evidence.end_line,
                    evidence.content_hash,
                    symbol=evidence.symbol,
                    blob_hash=evidence.blob_hash,
                    symbol_hash=evidence.symbol_hash,
                    root=root,
                    cache=cache,
                )
            except Exception:
                stale = True
            if stale:
                stale_evidence += 1
                first_stale = item.id not in stale_items
                stale_items.add(item.id)
                if first_stale:
                    stale_classes[_memory_class(
                        item.type.value, item.metadata,
                        file_state=_is_file_state_item(item),
                    )] += 1
                    stale_tiers[_provenance_tier(item)] += 1

    def count(table: str) -> int:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0

    curated_digest = sorted(
        [
            item for item in durable
            if _provenance_tier(item) in ("curated", "verified")
        ],
        key=lambda item: (item.importance, item.updated_at),
        reverse=True,
    )
    derived_digest = sorted(
        [item for item in durable if _provenance_tier(item) == "derived"],
        key=lambda item: (item.importance, item.updated_at),
        reverse=True,
    )
    digest = (curated_digest or derived_digest)[:5]
    entity_kinds = Counter(
        row[0] for row in conn.execute(
            "SELECT kind FROM memory_entities"
        ).fetchall()
    )
    path_symbols = conn.execute(
        "SELECT COUNT(*) FROM memory_entities s "
        "WHERE s.kind = 'symbol' AND EXISTS ("
        "SELECT 1 FROM memory_entities f "
        "WHERE f.kind = 'file' AND f.canonical = s.canonical)"
    ).fetchone()[0]
    modules = [
        item for item in durable
        if (item.metadata or {}).get("kind") == "module_summary"
    ]
    excluded_modules = sum(
        1 for item in modules
        if _is_temp_path(str((item.metadata or {}).get("pathPrefix") or ""))
    )
    stale_modules = 0
    for module in modules:
        prefix = str((module.metadata or {}).get("pathPrefix") or "")
        tracked = set((module.metadata or {}).get("files") or [])
        members = [
            item for item in file_state
            if (
                str((item.metadata or {}).get("path") or "") in tracked
                if tracked else
                _under_prefix(str((item.metadata or {}).get("path") or ""), prefix)
            )
            and not _is_temp_path(str((item.metadata or {}).get("path") or ""))
        ]
        expected = (module.metadata or {}).get("sourceHash")
        if expected and _rollup_source_hash(members) != expected:
            stale_modules += 1
    return {
        "total": len(items),
        "byType": dict(Counter(item.type.value for item in items)),
        "byClass": dict(Counter(
            _memory_class(
                item.type.value, item.metadata,
                file_state=_is_file_state_item(item),
            ) for item in items
        )),
        "byTier": dict(tiers),
        "fileState": len(file_state),
        "durable": len(durable),
        "signalRatio": round(len(durable) / len(items), 3) if items else 0.0,
        "provenance": {
            "assertedBy": sum(1 for item in items if item.asserted_by),
            "scope": sum(1 for item in items if item.scope),
            "withEvidence": sum(1 for item in items if item.evidence),
        },
        "staleEvidence": {
            "evidence": stale_evidence,
            "total": total_evidence,
            "items": len(stale_items),
            "ratio": round(stale_evidence / total_evidence, 3) if total_evidence else 0.0,
            "byClass": dict(stale_classes),
            "byTier": dict(stale_tiers),
        },
        "conflicts": {
            "open": int(conflict_open),
            "resolved": int(conflict_total - conflict_open),
            "total": int(conflict_total),
        },
        "duplicateTitles": duplicate_titles,
        "relations": count("memory_relations"),
        "arguments": count("memory_arguments"),
        "checks": count("memory_checks"),
        "feedback": count("memory_feedback"),
        "embeddings": count("memory_embeddings"),
        "aliases": count("memory_aliases"),
        "provenanceRecords": count("memory_provenance"),
        "provenanceCoverage": int(
            conn.execute(
                "SELECT COUNT(DISTINCT item_id) FROM memory_provenance"
            ).fetchone()[0]
        ),
        "coverage": count("memory_coverage"),
        "eventTime": sum(1 for item in items if item.event_time),
        "entities": count("memory_entities"),
        "entityQuality": {
            "byKind": dict(entity_kinds),
            "pathSymbols": int(path_symbols),
            "links": count("memory_entity_links"),
        },
        "rollupQuality": {
            "modules": len(modules),
            "excludedPaths": excluded_modules,
            "stale": stale_modules,
        },
        "digest": [
            {
                "id": item.id,
                "type": item.type.value,
                "title": item.title,
                "class": _memory_class(
                    item.type.value, item.metadata,
                    file_state=_is_file_state_item(item),
                ),
                "tier": _provenance_tier(item),
                "stale": item.id in stale_items,
            }
            for item in digest
        ],
        "digestStale": sum(1 for item in digest if item.id in stale_items),
    }


@atomic
def memory_revalidate(
    conn: turso.Connection,
    dry_run: bool = True,
    actor: str | None = None,
) -> dict:
    """Void verifications whose evidence has since changed.

    Scans every verified item; any whose evidence is stale is retracted
    (verified_at/verified_commit cleared, confidence reset to provenance
    default). Dry-run is the default and reports candidates only.
    """
    rows = conn.execute(
        "SELECT id FROM memory_items "
        "WHERE verified_at IS NOT NULL AND status != 'deleted'"
    ).fetchall()
    voided: list[str] = []
    for (item_id,) in rows:
        item = get_item(conn, item_id)
        if item is None or verification_fresh(item, root=project_root(conn)):
            continue
        voided.append(item_id)
        if not dry_run:
            update_item_row(
                conn,
                item_id,
                {
                    "verified_at": None,
                    "verified_commit": None,
                    "confidence": default_confidence(item.asserted_by),
                    "updated_at": _now(),
                },
            )
            insert_history(
                conn, item_id, "verification_voided", reason="evidence changed",
                source="memory_revalidate", actor=actor,
            )
    return {"dry_run": dry_run, "voided": voided, "count": len(voided)}


@atomic
def memory_evidence_refresh(
    conn: turso.Connection,
    ids: list[str] | None = None,
    dry_run: bool = True,
    repair_orphans: bool = False,
    prune_orphaned: bool = False,
    actor: str | None = None,
) -> dict:
    """Re-hash evidence, relocate symbols, and report orphaned paths."""
    root = project_root(conn)
    all_items = get_all_items(conn)
    wanted = set(ids or [])
    items = [item for item in all_items if not wanted or item.id in wanted]
    refreshed: list[str] = []
    orphaned: list[dict] = []
    warnings: list[dict] = []
    unchanged = 0
    for item in items:
        if _is_file_state_item(item):
            rel = str((item.metadata or {}).get("path") or "")
            try:
                resolved = contained_path(rel, root) if rel else None
            except EvidencePathError:
                resolved = None
            if resolved is None or not resolved.exists():
                orphaned.append({"id": item.id, "title": item.title, "path": rel})
                if prune_orphaned and not dry_run:
                    soft_delete(conn, item.id)
                    insert_history(
                        conn, item.id, "orphaned_pruned",
                        reason="file-state source is outside the project or missing",
                        source="memory_evidence_refresh", actor=actor,
                    )
                continue
            if not dry_run:
                result = memory_file_context(conn, rel, refresh=True)
                if result.get("error"):
                    orphaned.append({
                        "id": item.id, "title": item.title, "path": rel,
                    })
                    if prune_orphaned:
                        soft_delete(conn, item.id)
                        insert_history(
                            conn, item.id, "orphaned_pruned",
                            reason=result["error"],
                            source="memory_evidence_refresh", actor=actor,
                        )
                    continue
                if result.get("changed") or result.get("created"):
                    refreshed.append(item.id)
            else:
                text = resolved.read_text(
                    encoding="utf-8", errors="replace",
                )
                if hash_content(text) == (item.metadata or {}).get("blobHash"):
                    unchanged += 1
                else:
                    refreshed.append(item.id)
            continue
        changed = False
        verification_broken = False
        updated_evidence: list[Evidence] = []
        for evidence in item.evidence:
            path = Path(evidence.path)
            try:
                path = contained_path(path, root)
            except EvidencePathError:
                orphaned.append({
                    "id": item.id, "title": item.title, "path": evidence.path,
                })
                updated_evidence.append(evidence)
                continue
            if not path.exists():
                replacement = _find_evidence_replacement(root, evidence.path)
                orphaned.append({
                    "id": item.id, "title": item.title, "path": evidence.path,
                    **({"replacement": str(replacement)} if replacement else {}),
                })
                if replacement is not None and not dry_run and repair_orphans:
                    replacement_text = replacement.read_text(
                        encoding="utf-8", errors="replace",
                    )
                    blob_hash = hash_content(replacement_text)
                    updated_evidence.append(Evidence(
                        path=str(replacement.relative_to(root)),
                        startLine=1,
                        endLine=max(1, replacement_text.count("\n") + 1),
                        contentHash=blob_hash,
                        kind=evidence.kind,
                        capturedAt=_now(),
                        blobHash=blob_hash,
                        symbol=None,
                        symbolHash=None,
                    ))
                    changed = True
                else:
                    updated_evidence.append(evidence)
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            blob_hash = hash_content(text)
            symbol_hash = (
                hash_symbol(path, evidence.symbol, text)
                if evidence.symbol else None
            )
            symbol_range = (
                locate_symbol(path, evidence.symbol, text)
                if evidence.symbol else None
            )
            if blob_hash == evidence.blob_hash and (
                evidence.symbol is None
                or symbol_hash == evidence.symbol_hash
            ):
                unchanged += 1
                updated_evidence.append(evidence)
                continue
            # A moved-but-unchanged symbol is still valid knowledge. Update its
            # localized range without retracting verification.
            if (
                evidence.symbol
                and symbol_hash is not None
                and evidence.symbol_hash
                and symbol_hash == evidence.symbol_hash
            ):
                start_line, end_line = symbol_range or (
                    evidence.start_line, evidence.end_line,
                )
                if (
                    blob_hash == evidence.blob_hash
                    and start_line == evidence.start_line
                    and end_line == evidence.end_line
                ):
                    unchanged += 1
                    updated_evidence.append(evidence)
                    continue
                changed = True
                updated_evidence.append(Evidence(
                    path=evidence.path,
                    startLine=start_line,
                    endLine=end_line,
                    contentHash=evidence.content_hash,
                    kind=evidence.kind,
                    capturedAt=_now(),
                    blobHash=blob_hash,
                    symbol=evidence.symbol,
                    symbolHash=symbol_hash,
                ))
                continue
            changed = True
            verification_broken = True
            if evidence.symbol and symbol_hash is None:
                warnings.append({
                    "id": item.id,
                    "title": item.title,
                    "path": evidence.path,
                    "warning": f"symbol {evidence.symbol!r} is no longer resolvable",
                })
            if evidence.symbol and symbol_range is not None:
                start_line, end_line = symbol_range
                line_text = "\n".join(
                    text.splitlines()[start_line - 1:end_line]
                )
                content_hash = hash_content(line_text)
            else:
                start_line = 1
                end_line = max(1, text.count("\n") + 1)
                content_hash = blob_hash
            updated_evidence.append(Evidence(
                path=evidence.path,
                startLine=start_line,
                endLine=end_line,
                contentHash=content_hash,
                kind=evidence.kind,
                capturedAt=_now(),
                blobHash=blob_hash,
                symbol=evidence.symbol,
                symbolHash=symbol_hash,
            ))
        if changed:
            refreshed.append(item.id)
            if not dry_run:
                fields: dict = {
                    "evidence": json.dumps(
                        [evidence.model_dump(by_alias=True)
                         for evidence in updated_evidence]
                    ),
                    "updated_at": _now(),
                }
                if verification_broken:
                    fields["verified_at"] = None
                    fields["verified_commit"] = None
                update_item_row(
                    conn, item.id, fields,
                )
                insert_history(
                    conn, item.id, "evidence_refreshed",
                    field="evidence",
                    reason=(
                        "source content changed"
                        if verification_broken
                        else "symbol range moved; body unchanged"
                    ),
                    source="memory_evidence_refresh", actor=actor,
                )
    return {
        "dry_run": dry_run,
        "refreshed": refreshed,
        "refreshedCount": len(refreshed),
        "unchanged": unchanged,
        "orphaned": orphaned,
        "orphanedCount": len(orphaned),
        "warnings": warnings,
        "warningCount": len(warnings),
    }


def _find_evidence_replacement(root: str | Path, path: str) -> Path | None:
    """Find one non-temporary file with the same trailing path suffix."""
    source = Path(path)
    suffix_parts = source.parts[-2:]
    suffix = "/".join(suffix_parts)
    matches: list[Path] = []
    for candidate in Path(root).rglob(source.name):
        if len(matches) > 8:
            break
        if not candidate.is_file():
            continue
        relative = candidate.relative_to(Path(root))
        if _is_temp_path(relative.as_posix()):
            continue
        if any(
            part in {"site-packages", ".cache", "_test-env", "packaging"}
            for part in relative.parts
        ):
            continue
        if not relative.as_posix().endswith(suffix):
            continue
        matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


@atomic
@idempotent
def memory_delete(
    conn: turso.Connection,
    id: str,
    reason: str,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict:
    """Soft-delete a memory item (§43 memory_delete). reason is required."""
    if not reason:
        raise ValueError("reason is required for deletion (§3)")
    item = get_item(conn, id)
    if item is None:
        return {"error": f"Item {id} not found"}
    soft_delete(conn, id)
    insert_history(
        conn, id, "deleted", reason=reason, source="memory_delete",
        actor=actor, session=session, request_id=request_id,
    )
    return {"id": id, "status": "deleted"}


@atomic
@idempotent
def memory_relate(
    conn: turso.Connection,
    from_id: str,
    to_id: str,
    kind: str,
    valid_from: str | None = None,
    valid_to: str | None = None,
    source_episode: str | None = None,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict:
    """Create a typed relation between two memories (supersedes, contradicts,
    invalidates, derived_from, verified_by, refines, depends_on)."""
    if get_item(conn, from_id) is None:
        raise ValueError(f"from_id not found: {from_id}")
    if get_item(conn, to_id) is None:
        raise ValueError(f"to_id not found: {to_id}")
    relation = insert_relation(
        conn, from_id, to_id, kind,
        valid_from=valid_from, valid_to=valid_to, source_episode=source_episode,
    )
    insert_history(
        conn, from_id, "related", field=kind, new_value=to_id,
        source="memory_relate", actor=actor, session=session, request_id=request_id,
    )
    if kind == "supersedes":
        update_item_row(
            conn, to_id, {"status": MemoryStatus.SUPERSEDED.value, "updated_at": _now()}
        )
        insert_history(
            conn, to_id, "superseded", reason=f"superseded by {from_id}",
            source="memory_relate", actor=actor, session=session, request_id=request_id,
        )
    elif kind == "invalidates":
        update_item_row(
            conn, to_id, {"status": MemoryStatus.INVALIDATED.value, "updated_at": _now()}
        )
        insert_history(
            conn, to_id, "invalidated", reason=f"invalidated by {from_id}",
            source="memory_relate", actor=actor, session=session, request_id=request_id,
        )
    return relation


def memory_relations(conn: turso.Connection, id: str) -> list[dict]:
    """All relations involving one memory."""
    return get_relations_for_item(conn, id)


@atomic
def memory_aliases(
    conn: turso.Connection,
    action: str = "list",
    item_id: str | None = None,
    alias: str | None = None,
    source: str | None = None,
    limit: int = 200,
) -> dict:
    """Add or list alternate phrasings for one or more memories."""
    if action == "add":
        if item_id is None or alias is None:
            raise ValueError("item_id and alias are required for add")
        if get_item(conn, item_id) is None:
            raise ValueError(f"item not found: {item_id}")
        record = add_alias(conn, item_id, alias, source=source or "memory_aliases")
        if record is not None:
            insert_history(
                conn, item_id, "alias_added", field="aliases",
                new_value=record["alias"], source="memory_aliases",
            )
        return {"action": "add", "alias": record}
    if action != "list":
        raise ValueError("action must be add or list")
    if item_id is not None:
        if get_item(conn, item_id) is None:
            raise ValueError(f"item not found: {item_id}")
        return {"action": "list", "itemId": item_id, "aliases": get_aliases(conn, item_id)}
    rows = conn.execute(
        "SELECT item_id, alias, normalized, source, created_at "
        "FROM memory_aliases ORDER BY created_at DESC LIMIT ?",
        (max(1, min(int(limit), 1000)),),
    ).fetchall()
    return {
        "action": "list",
        "aliases": [
            {
                "itemId": row[0], "alias": row[1], "normalized": row[2],
                "source": row[3], "createdAt": row[4],
            }
            for row in rows
        ],
    }


@atomic
def memory_provenance(
    conn: turso.Connection,
    action: str = "list",
    item_id: str | None = None,
    source_kind: str | None = None,
    source_id: str | None = None,
    method: str | None = None,
    unit_id: str = "",
    evidence_hash: str | None = None,
    observed_at: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Add or list auditable sources for a memory."""
    if action == "add":
        if item_id is None or not source_kind or not source_id or not method:
            raise ValueError("item_id, source_kind, source_id, and method are required")
        if get_item(conn, item_id) is None:
            raise ValueError(f"item not found: {item_id}")
        record = add_provenance(
            conn, item_id, source_kind=source_kind, source_id=source_id,
            method=method, unit_id=unit_id, evidence_hash=evidence_hash,
            observed_at=observed_at, metadata=metadata,
        )
        insert_history(
            conn, item_id, "provenance_added", field="provenance",
            new_value=f"{source_kind}:{source_id}:{method}",
            source="memory_provenance",
        )
        return {"action": "add", "provenance": record}
    if action != "list":
        raise ValueError("action must be add or list")
    if item_id is not None:
        if get_item(conn, item_id) is None:
            raise ValueError(f"item not found: {item_id}")
        return {"action": "list", "itemId": item_id, "provenance": get_provenance(conn, item_id)}
    rows = conn.execute(
        "SELECT id, item_id, source_kind, source_id, unit_id, method, "
        "evidence_hash, observed_at, recorded_at FROM memory_provenance "
        "ORDER BY recorded_at DESC LIMIT 500"
    ).fetchall()
    return {
        "action": "list",
        "provenance": [
            {
                "id": row[0], "itemId": row[1], "sourceKind": row[2],
                "sourceId": row[3], "unitId": row[4], "method": row[5],
                "evidenceHash": row[6], "observedAt": row[7], "recordedAt": row[8],
            }
            for row in rows
        ],
    }


@atomic
def memory_coverage(
    conn: turso.Connection,
    action: str = "status",
    source_kind: str | None = None,
    source_id: str | None = None,
    units: list[dict] | None = None,
    extractor_version: str = "",
    unit_id: str | None = None,
    fingerprint: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Derive or update the extraction coverage ledger for one source."""
    if action == "status":
        if not source_kind or not source_id:
            raise ValueError("source_kind and source_id are required")
        return coverage_status(
            conn, source_kind, source_id, units or [], extractor_version,
        )
    if action == "mark":
        if not source_kind or not source_id or not unit_id or not fingerprint:
            raise ValueError("source_kind, source_id, unit_id, and fingerprint are required")
        return mark_coverage(
            conn, source_kind, source_id, unit_id, fingerprint,
            extractor_version, metadata,
        )
    if action == "reset":
        if not source_kind or not source_id:
            raise ValueError("source_kind and source_id are required")
        deleted = reset_coverage(conn, source_kind, source_id)
        return {"deleted": deleted, "sourceKind": source_kind, "sourceId": source_id}
    if action == "list":
        clauses = []
        params: list = []
        if source_kind:
            clauses.append("source_kind = ?")
            params.append(source_kind)
        if source_id:
            clauses.append("source_id = ?")
            params.append(source_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT id, source_kind, source_id, unit_id, fingerprint, "
            f"extractor_version, covered_at FROM memory_coverage {where} "
            "ORDER BY covered_at DESC LIMIT 1000",
            params,
        ).fetchall()
        return {
            "action": "list",
            "coverage": [
                {
                    "id": row[0], "sourceKind": row[1], "sourceId": row[2],
                    "unitId": row[3], "fingerprint": row[4],
                    "extractorVersion": row[5], "coveredAt": row[6],
                }
                for row in rows
            ],
        }
    raise ValueError("action must be status, mark, reset, or list")


@atomic
def memory_identity(
    conn: turso.Connection,
    action: str = "check",
    statement: str | None = None,
    title: str | None = None,
    aliases: list[str] | None = None,
    evidence_paths: list[str] | None = None,
    entity_ids: list[str] | None = None,
    duplicate_id: str | None = None,
    canonical_id: str | None = None,
    dry_run: bool = True,
    reason: str | None = None,
    limit: int = 5,
) -> dict:
    """Find likely duplicate claims, or merge one duplicate into a canonical."""
    if action == "check":
        if not statement:
            raise ValueError("statement is required for check")
        return {
            "action": "check",
            "candidates": identity_candidates(
                conn, statement, title=title, aliases=aliases,
                evidence_paths=evidence_paths, entity_ids=entity_ids,
                limit=limit,
            ),
        }
    if action == "merge":
        if not duplicate_id or not canonical_id:
            raise ValueError("duplicate_id and canonical_id are required for merge")
        return {
            "action": "merge",
            **merge_identity(
                conn, duplicate_id, canonical_id,
                dry_run=dry_run, reason=reason,
            ),
        }
    raise ValueError("action must be check or merge")


@atomic
def memory_argument(
    conn: turso.Connection,
    action: str = "list",
    conclusion_id: str | None = None,
    premise_ids: list[str] | None = None,
    kind: str = "entails",
    source_episode: str | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    metadata: dict | None = None,
    argument_id: str | None = None,
    apply: bool = True,
    item_id: str | None = None,
) -> dict:
    """Create, list, delete, or simplify multi-premise arguments."""
    if action == "create":
        if not conclusion_id:
            raise ValueError("conclusion_id is required")
        return {
            "action": "create",
            **create_argument(
                conn, conclusion_id, premise_ids or [], kind=kind,
                source_episode=source_episode, valid_from=valid_from,
                valid_to=valid_to, metadata=metadata,
            ),
        }
    if action == "list":
        return {
            "action": "list",
            "arguments": list_arguments(conn, item_id or conclusion_id),
        }
    if action == "delete":
        if not argument_id:
            raise ValueError("argument_id is required")
        return {"action": "delete", **delete_argument(conn, argument_id)}
    if action == "simplify":
        return {"action": "simplify", **simplify_arguments(conn, apply=apply)}
    raise ValueError("action must be create, list, delete, or simplify")


def memory_history(conn: turso.Connection, id: str) -> list[dict]:
    """The immutable timeline of one memory (created/updated/deleted events)."""
    return get_history(conn, id)


def memory_list(
    conn: turso.Connection,
    type: str | None = None,
    tags: list[str] | None = None,
    status: str | None = None,
    sort: str = "updated_at",
    limit: int = 50,
) -> list[dict]:
    """List memory items with optional filters (§43 memory_list)."""
    items = list_items(conn, type_=type, tags=tags, status=status, sort=sort, limit=limit)
    return [item.model_dump(by_alias=True) for item in items]


def memory_recent(
    conn: turso.Connection,
    limit: int = 5,
) -> list[dict]:
    """List most recently created memories (§43 memory_recent)."""
    return memory_list(conn, sort="created_at", limit=limit)


@atomic
@idempotent
def resolve_conflict(
    conn: turso.Connection,
    conflict_id: str,
    resolution: str,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict | None:
    """Mark a conflict as resolved (§45); recorded in the items' history."""
    row = conn.execute(
        "SELECT item_a, item_b FROM conflicts WHERE id = ?", (conflict_id,)
    ).fetchone()
    result = db_resolve_conflict(conn, conflict_id, resolution)
    if result is not None and row is not None:
        for item_id in {row[0], row[1]}:
            insert_history(
                conn, item_id, "conflict_resolved", new_value=resolution,
                source="resolve_conflict", actor=actor, session=session,
                request_id=request_id,
            )
    return result


@atomic
def memory_gc(
    conn: turso.Connection,
    retention_days: int = 90,
    dry_run: bool = True,
    actor: str | None = None,
) -> dict:
    """Purge terminal-state memories older than ``retention_days``.

    Eligible items are ``superseded``/``invalidated``/``resolved``, untouched for
    the retention window, and not referenced by any relation. Dry-run is the
    default: it reports candidates and changes nothing.
    """
    if retention_days < 0:
        raise ValueError("retention_days must be >= 0")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    rows = conn.execute(
        "SELECT id FROM memory_items "
        "WHERE status IN ('superseded', 'invalidated', 'resolved') "
        "AND updated_at < ? "
        "AND verified_at IS NULL "
        "AND id NOT IN (SELECT to_id FROM memory_relations) "
        "ORDER BY updated_at",
        (cutoff,),
    ).fetchall()
    ids = [r[0] for r in rows]
    if not dry_run:
        for item_id in ids:
            soft_delete(conn, item_id)
            insert_history(
                conn, item_id, "gc_deleted", reason="memory_gc",
                source="memory_gc", actor=actor,
            )
    return {
        "dry_run": dry_run,
        "count": len(ids),
        "deleted": 0 if dry_run else len(ids),
        "candidates": ids,
    }


EXPORT_FORMAT_VERSION = 3


def memory_export(conn: turso.Connection) -> dict:
    """Export memories, conflicts, and relations as the archival format.

    JSON is the portability boundary; the underlying DB is replaceable.
    """
    from .db import SCHEMA_VERSION

    items = get_all_items(conn)
    conflicts = get_all_conflicts(conn)
    relations = get_all_relations(conn)
    checks = [
        {
            "id": row[0], "itemId": row[1], "name": row[2], "command": row[3],
            "cwd": row[4], "exitCode": row[5], "outputHash": row[6],
            "evidenceHash": row[7], "commit": row[8], "ranAt": row[9],
        }
        for row in conn.execute(
            "SELECT id, item_id, name, command, cwd, exit_code, output_hash, "
            "evidence_hash, commit_sha, ran_at FROM memory_checks"
        ).fetchall()
    ]
    aliases = [
        {
            "id": row[0], "itemId": row[1], "alias": row[2],
            "normalized": row[3], "source": row[4], "createdAt": row[5],
        }
        for row in conn.execute(
            "SELECT id, item_id, alias, normalized, source, created_at "
            "FROM memory_aliases ORDER BY created_at"
        ).fetchall()
    ]
    provenance = [
        {
            "id": row[0], "itemId": row[1], "sourceKind": row[2],
            "sourceId": row[3], "unitId": row[4], "method": row[5],
            "evidenceHash": row[6], "observedAt": row[7],
            "recordedAt": row[8],
        }
        for row in conn.execute(
            "SELECT id, item_id, source_kind, source_id, unit_id, method, "
            "evidence_hash, observed_at, recorded_at FROM memory_provenance "
            "ORDER BY recorded_at"
        ).fetchall()
    ]
    coverage = [
        {
            "id": row[0], "sourceKind": row[1], "sourceId": row[2],
            "unitId": row[3], "fingerprint": row[4],
            "extractorVersion": row[5], "coveredAt": row[6],
        }
        for row in conn.execute(
            "SELECT id, source_kind, source_id, unit_id, fingerprint, "
            "extractor_version, covered_at FROM memory_coverage "
            "ORDER BY covered_at"
        ).fetchall()
    ]
    return {
        "format_version": EXPORT_FORMAT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "exported_at": _now(),
        "items": [item.model_dump(by_alias=True) for item in items],
        "conflicts": [c.model_dump(by_alias=True) for c in conflicts],
        "relations": relations,
        "checks": checks,
        "aliases": aliases,
        "provenance": provenance,
        "coverage": coverage,
    }


@atomic
def memory_import(
    conn: turso.Connection,
    data: dict,
    mode: str = "normal",
    dry_run: bool = False,
) -> dict:
    """Import an export dict.

    Modes: ``normal`` (skip invalid records, import the rest), ``strict``
    (abort with no mutation if anything is invalid), ``replace`` (clear existing
    data first, then import). ``dry_run`` validates and reports without writing.
    Always returns a complete report with per-record errors.
    """
    if mode not in ("normal", "strict", "replace"):
        raise ValueError("mode must be normal, strict, or replace")
    if not isinstance(data, dict) or "items" not in data:
        raise ValueError("invalid export: 'items' is required")
    if len(json.dumps(data)) > LIMITS["import_bytes"]:
        raise ValueError(f"import exceeds {LIMITS['import_bytes']} bytes")
    format_version = int(data.get("format_version") or 0)
    if format_version > EXPORT_FORMAT_VERSION:
        raise ValueError(
            f"export format {format_version} is newer than supported "
            f"{EXPORT_FORMAT_VERSION}; upgrade totem"
        )

    items_raw = data.get("items", [])
    relations_raw = data.get("relations", []) if format_version >= 1 else []
    conflicts_raw = data.get("conflicts", [])
    checks_raw = data.get("checks", []) if format_version >= 2 else []
    aliases_raw = data.get("aliases", []) if format_version >= 3 else []
    provenance_raw = data.get("provenance", []) if format_version >= 3 else []
    coverage_raw = data.get("coverage", []) if format_version >= 3 else []
    errors: list[dict] = []

    # Validation phase: parse everything before any mutation.
    valid_items: list[MemoryItem] = []
    for i, raw in enumerate(items_raw):
        try:
            valid_items.append(MemoryItem.model_validate(raw))
        except Exception as e:
            errors.append(
                {"section": "items", "index": i, "id": (raw or {}).get("id"), "error": str(e)}
            )

    valid_relations: list[tuple[str, str, str]] = []
    for i, raw in enumerate(relations_raw):
        key = (raw.get("from_id"), raw.get("to_id"), raw.get("kind"))
        if not all(key):
            errors.append(
                {"section": "relations", "index": i, "error": "from_id, to_id, kind required"}
            )
        else:
            valid_relations.append(key)

    valid_conflicts: list[Conflict] = []
    for i, raw in enumerate(conflicts_raw):
        try:
            valid_conflicts.append(Conflict.model_validate(raw))
        except Exception as e:
            errors.append({"section": "conflicts", "index": i, "error": str(e)})

    valid_checks: list[dict] = []
    for i, raw in enumerate(checks_raw):
        if not isinstance(raw, dict) or not all(
            raw.get(key) for key in ("id", "itemId", "name")
        ):
            errors.append(
                {"section": "checks", "index": i,
                 "error": "id, itemId, and name are required"}
            )
        else:
            valid_checks.append(raw)

    valid_aliases: list[dict] = []
    for i, raw in enumerate(aliases_raw):
        if not isinstance(raw, dict) or not raw.get("itemId") or not raw.get("alias"):
            errors.append(
                {"section": "aliases", "index": i,
                 "error": "itemId and alias are required"}
            )
        else:
            valid_aliases.append(raw)

    valid_provenance: list[dict] = []
    for i, raw in enumerate(provenance_raw):
        if not isinstance(raw, dict) or not all(
            raw.get(key) for key in ("itemId", "sourceKind", "sourceId", "method")
        ):
            errors.append(
                {"section": "provenance", "index": i,
                 "error": "itemId, sourceKind, sourceId, and method are required"}
            )
        else:
            valid_provenance.append(raw)

    valid_coverage: list[dict] = []
    for i, raw in enumerate(coverage_raw):
        if not isinstance(raw, dict) or not all(
            raw.get(key) for key in (
                "sourceKind", "sourceId", "unitId", "fingerprint",
                "extractorVersion",
            )
        ):
            errors.append(
                {"section": "coverage", "index": i, "error": "incomplete coverage row"}
            )
        else:
            valid_coverage.append(raw)

    def _report(imported, skipped, r_imp, r_skip, c_imp, c_skip,
                ch_imp=0, ch_skip=0, a_imp=0, a_skip=0,
                p_imp=0, p_skip=0, cov_imp=0, cov_skip=0,
                aborted=False):
        return {
            "mode": mode,
            "dry_run": dry_run,
            "aborted": aborted,
            "items_imported": imported,
            "items_skipped": skipped,
            "relations_imported": r_imp,
            "relations_skipped": r_skip,
            "conflicts_imported": c_imp,
            "conflicts_skipped": c_skip,
            "checks_imported": ch_imp,
            "checks_skipped": ch_skip,
            "aliases_imported": a_imp,
            "aliases_skipped": a_skip,
            "provenance_imported": p_imp,
            "provenance_skipped": p_skip,
            "coverage_imported": cov_imp,
            "coverage_skipped": cov_skip,
            "errors": errors,
        }

    if mode == "strict" and errors:
        return _report(0, len(items_raw), 0, len(relations_raw), 0, len(conflicts_raw), aborted=True)

    if dry_run:
        return _report(
            len(valid_items), len(items_raw) - len(valid_items),
            len(valid_relations), len(relations_raw) - len(valid_relations),
            len(valid_conflicts), len(conflicts_raw) - len(valid_conflicts),
            0, len(checks_raw), 0, len(aliases_raw), 0, len(provenance_raw),
            0, len(coverage_raw),
        )

    if mode == "replace":
        conn.execute("DELETE FROM memory_relations")
        conn.execute("DELETE FROM conflicts")
        conn.execute("DELETE FROM memory_history")
        conn.execute("DELETE FROM memory_checks")
        conn.execute("DELETE FROM memory_aliases")
        conn.execute("DELETE FROM memory_provenance")
        conn.execute("DELETE FROM memory_coverage")
        conn.execute("DELETE FROM memory_items")

    # Apply items
    existing_ids = {item.id for item in get_all_items(conn)}
    items_imported = 0
    items_skipped = len(items_raw) - len(valid_items)
    for item in valid_items:
        if item.id in existing_ids:
            items_skipped += 1
            continue
        insert_item(conn, item)
        insert_history(conn, item.id, "created", reason="import", source="import")
        existing_ids.add(item.id)
        items_imported += 1

    known = {item.id for item in get_all_items(conn)}
    existing_checks = {
        row[0] for row in conn.execute("SELECT id FROM memory_checks").fetchall()
    }
    checks_imported = 0
    checks_skipped = len(checks_raw) - len(valid_checks)
    for check in valid_checks:
        if check["id"] in existing_checks or check["itemId"] not in known:
            checks_skipped += 1
            continue
        conn.execute(
            "INSERT INTO memory_checks "
            "(id, item_id, name, command, cwd, exit_code, output_hash, "
            "evidence_hash, commit_sha, ran_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                check["id"], check["itemId"], check["name"], check.get("command"),
                check.get("cwd"), int(check.get("exitCode") or 0),
                check.get("outputHash"), check.get("evidenceHash"),
                check.get("commit"), check.get("ranAt") or _now(), _now(),
            ),
        )
        existing_checks.add(check["id"])
        checks_imported += 1
    existing_relations = {
        (r["from_id"], r["to_id"], r["kind"]) for r in get_all_relations(conn)
    }
    relations_imported = 0
    relations_skipped = len(relations_raw) - len(valid_relations)
    for key in valid_relations:
        if key in existing_relations or key[0] not in known or key[1] not in known:
            relations_skipped += 1
            continue
        try:
            insert_relation(conn, key[0], key[1], key[2])
            existing_relations.add(key)
            relations_imported += 1
        except Exception as e:
            relations_skipped += 1
            errors.append({"section": "relations", "error": str(e)})

    existing_conflicts = {
        (c.item_a, c.item_b, c.claim_a, c.claim_b) for c in get_all_conflicts(conn)
    }
    conflicts_imported = 0
    conflicts_skipped = len(conflicts_raw) - len(valid_conflicts)
    for conflict in valid_conflicts:
        key = (conflict.item_a, conflict.item_b, conflict.claim_a, conflict.claim_b)
        if key in existing_conflicts:
            conflicts_skipped += 1
            continue
        try:
            insert_conflict(conn, conflict)
            existing_conflicts.add(key)
            conflicts_imported += 1
        except Exception as e:
            conflicts_skipped += 1
            errors.append({"section": "conflicts", "error": str(e)})

    aliases_imported = 0
    aliases_skipped = len(aliases_raw) - len(valid_aliases)
    for raw in valid_aliases:
        if raw["itemId"] not in known:
            aliases_skipped += 1
            continue
        try:
            add_alias(
                conn, raw["itemId"], raw["alias"],
                source=raw.get("source") or "import",
            )
            aliases_imported += 1
        except Exception as e:
            aliases_skipped += 1
            errors.append({"section": "aliases", "error": str(e)})

    provenance_imported = 0
    provenance_skipped = len(provenance_raw) - len(valid_provenance)
    for raw in valid_provenance:
        if raw["itemId"] not in known:
            provenance_skipped += 1
            continue
        try:
            add_provenance(
                conn, raw["itemId"],
                source_kind=raw["sourceKind"],
                source_id=raw["sourceId"],
                method=raw["method"],
                unit_id=raw.get("unitId") or "",
                evidence_hash=raw.get("evidenceHash"),
                observed_at=raw.get("observedAt"),
            )
            provenance_imported += 1
        except Exception as e:
            provenance_skipped += 1
            errors.append({"section": "provenance", "error": str(e)})

    coverage_imported = 0
    coverage_skipped = len(coverage_raw) - len(valid_coverage)
    for raw in valid_coverage:
        try:
            mark_coverage(
                conn,
                source_kind=raw["sourceKind"],
                source_id=raw["sourceId"],
                unit_id=raw["unitId"],
                fingerprint=raw["fingerprint"],
                extractor_version=raw["extractorVersion"],
            )
            coverage_imported += 1
        except Exception as e:
            coverage_skipped += 1
            errors.append({"section": "coverage", "error": str(e)})

    return _report(
        items_imported, items_skipped,
        relations_imported, relations_skipped,
        conflicts_imported, conflicts_skipped,
        checks_imported, checks_skipped,
        aliases_imported, aliases_skipped,
        provenance_imported, provenance_skipped,
        coverage_imported, coverage_skipped,
    )


def memory_search(
    conn: turso.Connection,
    query: str,
    types: list[str] | None = None,
    tags: list[str] | None = None,
    include_stale: bool = False,
    limit: int = 20,
    as_of: str | None = None,
    include_expired: bool = False,
    include_file_state: bool = False,
    include_derived: bool = False,
    seed_ids: list[str] | None = None,
) -> list[dict]:
    """Hybrid lexical and dense search over the whole memory corpus."""
    from .context import _parse_as_of
    from .retrieval import build_candidates

    candidates, _meta = build_candidates(
        conn, query, tags, None,
        limit=max(limit * 4, 50),
        include_stale=include_stale,
        include_expired=include_expired,
        as_of=_parse_as_of(as_of),
    )
    tag_set = set(tags or [])
    ranked = []
    for candidate in candidates:
        item = candidate.item
        if types and item.type.value not in types:
            continue
        if tag_set and not (tag_set & set(item.tags)):
            continue
        if not include_file_state and _is_file_state_item(item):
            continue
        if not include_derived and (item.metadata or {}).get("generated") is True:
            continue
        score = (
            0.38 * candidate.fused
            + 0.15 * candidate.lexical
            + 0.12 * candidate.dense
            + 0.08 * candidate.tag
            + 0.08 * candidate.path
            + 0.08 * candidate.alias
            + 0.08 * candidate.entity
            + 0.03 * candidate.argument
        )
        # Durable knowledge outranks operational file state on an equal
        # lexical match. File-state items are filtered below by default, but
        # symbol/implementation records are still operational enough to crowd
        # real decisions out of the top of a broad query.
        memory_class = _memory_class(item.type.value, item.metadata)
        provenance_tier = _provenance_tier(item)
        score += {
            "core": 0.12,
            "semantic": 0.10,
            "procedural": 0.04,
            "episodic": 0.0,
            "operational": -0.08,
        }.get(memory_class, 0.0)
        score += {
            "verified": 0.08,
            "curated": 0.05,
            "derived": -0.03,
            "operational": -0.05,
        }.get(provenance_tier, 0.0)
        score *= candidate.decay
        ranked.append((score, candidate))
    ranked.sort(key=lambda pair: pair[0], reverse=True)

    results = []
    for score, candidate in ranked[:limit]:
        item = candidate.item
        warnings: list[str] = []
        for ev in item.evidence:
            if check_staleness(
                Path(ev.path),
                ev.start_line,
                ev.end_line,
                ev.content_hash,
                symbol=ev.symbol,
                blob_hash=ev.blob_hash,
                symbol_hash=ev.symbol_hash,
                root=project_root(conn),
            ):
                warnings.append(f"Evidence stale: {ev.path}:{ev.start_line}-{ev.end_line}")
        d = item.model_dump(by_alias=True)
        d["score"] = round(score, 4)
        d["reasons"] = list(candidate.reasons)
        if warnings:
            d["warnings"] = warnings
        results.append(d)
    return results


def _entity_candidates(metadata: dict | None) -> list[tuple[str, str]]:
    return _taxonomy_entity_candidates(metadata)


def _link_item_entities(
    conn: turso.Connection, item_id: str, metadata: dict | None
) -> list[str]:
    linked: list[str] = []
    for kind, name in _entity_candidates(metadata):
        entity_id = upsert_entity(conn, kind, name)
        link_entity(conn, item_id, entity_id)
        linked.append(entity_id)
    return linked


def _add_provenance_records(
    conn: turso.Connection,
    item_id: str,
    records: list[dict] | None,
) -> list[dict]:
    """Validate and attach explicit provenance records to one memory."""
    added: list[dict] = []
    for raw in (records or [])[:50]:
        if not isinstance(raw, dict):
            continue
        source_kind = str(raw.get("source_kind") or raw.get("sourceKind") or "").strip()
        source_id = str(raw.get("source_id") or raw.get("sourceId") or "").strip()
        method = str(raw.get("method") or "").strip()
        if not source_kind or not source_id or not method:
            continue
        added.append(add_provenance(
            conn,
            item_id,
            source_kind=source_kind,
            source_id=source_id,
            method=method,
            unit_id=str(raw.get("unit_id") or raw.get("unitId") or ""),
            evidence_hash=(
                str(raw["evidence_hash"]) if raw.get("evidence_hash") else None
            ),
            observed_at=(
                str(raw["observed_at"]) if raw.get("observed_at") else None
            ),
            metadata=raw.get("metadata") if isinstance(raw.get("metadata"), dict) else None,
        ))
    return added


_NEGATIONS = {"not", "never", "no", "cannot", "can't", "without", "deprecated"}


def _polarity(text: str) -> int:
    tokens = set(re.findall(r"[a-z']+", (text or "").lower()))
    return -1 if tokens & _NEGATIONS else 1


@atomic
@idempotent
def memory_feedback(
    conn: turso.Connection,
    id: str,
    signal: str,
    query: str | None = None,
    tags: list[str] | None = None,
    weight: float = 1.0,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
    operation_id: str | None = None,
) -> dict:
    """Record whether a memory was useful, wrong, irrelevant, or stale."""
    item = get_item(conn, id)
    if item is None:
        return {"error": f"Item {id} not found"}
    record = record_feedback(
        conn, id, signal, query=query, tags=tags, weight=weight
    )
    insert_history(
        conn, id, "feedback", field="signal", new_value=signal,
        reason=f"feedback weight {weight}", source="memory_feedback",
        actor=actor, session=session, request_id=request_id,
    )
    return record


def memory_feedback_list(
    conn: turso.Connection,
    id: str | None = None,
    limit: int = 200,
) -> list[dict]:
    return list_feedback(conn, item_id=id, limit=limit)


def memory_train_models(
    conn: turso.Connection,
    min_examples: int = 24,
) -> dict:
    """Fit the reranker and calibrator from recorded feedback."""
    from .learning import train_models

    return train_models(conn, min_examples=min_examples)


@atomic
def memory_consolidate(
    conn: turso.Connection,
    apply: bool = False,
    threshold: float = 0.92,
    actor: str | None = None,
    session: str | None = None,
    request_id: str | None = None,
) -> dict:
    """Cluster near-duplicate memories and optionally supersede duplicates."""
    from .retrieval import get_encoder_bundle

    if not (0.5 <= threshold <= 1.0):
        raise ValueError("threshold must be in [0.5, 1.0]")
    items = [
        item for item in get_all_items(conn)
        if item.status.value in ("active", "potentially_stale")
        and not _is_file_state_item(item)
    ]
    if len(items) < 2:
        return {"dryRun": not apply, "clusters": [], "count": 0}

    bundle = get_encoder_bundle(conn, items)
    vectors = bundle.vectors
    clusters: list[dict] = []
    for item in items:
        vector = vectors.get(item.id)
        if not vector:
            continue
        best_index = None
        best_similarity = 0.0
        for index, cluster in enumerate(clusters):
            similarity = max(
                (
                    cosine(vector, vectors.get(member_id, []))
                    for member_id in cluster["memberIds"]
                ),
                default=0.0,
            )
            if similarity > best_similarity:
                best_similarity = similarity
                best_index = index
        if best_index is not None and best_similarity >= threshold:
            clusters[best_index]["memberIds"].append(item.id)
            clusters[best_index]["similarity"][item.id] = round(best_similarity, 4)
        else:
            clusters.append({
                "memberIds": [item.id],
                "similarity": {item.id: 1.0},
            })

    by_id = {item.id: item for item in items}
    report = []
    for cluster in clusters:
        members = [
            by_id[item_id] for item_id in cluster["memberIds"] if item_id in by_id
        ]
        if len(members) < 2:
            continue
        canonical = max(
            members,
            key=lambda item: (
                1 if item.verified_at else 0,
                item.importance,
                item.confidence,
                item.updated_at,
            ),
        )
        duplicates = [item for item in members if item.id != canonical.id]
        contradiction = any(
            _polarity(canonical.statement) != _polarity(item.statement)
            for item in duplicates
        )
        if apply:
            for duplicate in duplicates:
                update_item_row(
                    conn, duplicate.id,
                    {
                        "status": MemoryStatus.SUPERSEDED.value,
                        "updated_at": _now(),
                    },
                )
                try:
                    insert_relation(conn, duplicate.id, canonical.id, "refines")
                except turso.IntegrityError:
                    pass
                insert_history(
                    conn, duplicate.id, "consolidated",
                    reason=f"near-duplicate of {canonical.id}",
                    source="memory_consolidate", actor=actor,
                    session=session, request_id=request_id,
                )
        report.append({
            "canonical": canonical.id,
            "duplicates": [item.id for item in duplicates],
            "maxSimilarity": max(
                (cluster["similarity"].get(item.id, 0.0) for item in duplicates),
                default=1.0,
            ),
            "contradictionCandidate": contradiction,
        })

    return {
        "dryRun": not apply,
        "threshold": threshold,
        "clusters": report,
        "count": len(report),
        "backend": bundle.backend,
    }


def totem_init(project: str | None = None) -> dict:
    """Initialize totem for a project: create .totem/, ensure DB exists, return status."""
    from .db import init_project, get_db_path

    db_path = get_db_path(project)
    project_dir = db_path.parent.parent
    return init_project(project_dir)


@atomic
def memory_file_context(
    conn: turso.Connection,
    path: str,
    reason: str | None = None,
    statement: str | None = None,
    details: str | None = None,
    tags: list[str] | None = None,
    refresh: bool = True,
    title: str | None = None,
) -> dict:
    """Return and refresh one file's current-state TLDR.

    The memory is keyed by project-relative path and content hash. An unchanged
    file returns the cached TLDR with ``fresh: true`` and performs no write.
    """
    root = project_root(conn)
    try:
        file_path = contained_path(path, root)
    except EvidencePathError as e:
        return {"error": str(e)}
    if not file_path.is_file():
        return {"error": f"File not found: {path}"}
    try:
        text = file_path.read_text(encoding="utf-8")
    except (PermissionError, UnicodeDecodeError) as e:
        return {"error": f"Cannot read {path}: {e}"}

    try:
        rel_path = file_path.relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        rel_path = file_path.as_posix()
    summary_text = text[:1_000_000]
    summary = summarize_file(rel_path, summary_text)
    blob_hash = hash_content(text)
    content_hash = hash_content(text)

    existing_id = (
        find_locator_item_by_path(conn, rel_path)
        or find_locator_item_by_path(conn, file_path.as_posix())
        or find_locator_item_by_path(conn, path)
    )
    existing = get_item(conn, existing_id) if existing_id else None
    existing_meta = (existing.metadata or {}) if existing else {}
    is_file_state = existing_meta.get("fileKind") == "file_tldr"
    fresh = bool(existing and is_file_state and existing_meta.get("blobHash") == blob_hash)

    symbols = [symbol.to_dict() for symbol in summary.symbols]
    tldr = (statement or summary.tldr).strip()[:800]
    if details is None:
        lines = []
        for symbol in summary.symbols:
            line = f"{symbol.kind} {symbol.signature or symbol.name}"
            if symbol.detail:
                line += f": {symbol.detail}"
            lines.append(line)
        details = "\n".join(lines)[:2000] or None
    item_title = (title or f"File: {rel_path}")[:200]
    item_tags = _normalize_tags(list(dict.fromkeys(
        ["file-tldr", summary.language, *(tags or [])]
    )))
    metadata = {
        "kind": "module",
        "fileKind": "file_tldr",
        "memoryClass": "operational",
        "subject": rel_path,
        "path": rel_path,
        "blobHash": blob_hash,
        "contentHash": content_hash,
        "language": summary.language,
        "lineCount": summary.line_count,
        "byteCount": summary.byte_count,
        "symbols": symbols,
        **({"reason": reason} if reason else {}),
    }

    result = {
        "path": rel_path,
        "title": item_title,
        "tldr": tldr,
        "language": summary.language,
        "symbols": symbols,
        "lineCount": summary.line_count,
        "byteCount": summary.byte_count,
        "blobHash": blob_hash,
        "fresh": fresh,
        "changed": bool(existing and not fresh),
        "created": existing is None,
    }
    if fresh or (existing is not None and not refresh):
        result.update({
            "id": existing.id,
            "tldr": existing.statement if fresh else tldr,
            "updatedAt": existing.updated_at,
        })
        return result

    evidence = Evidence(
        path=rel_path,
        startLine=1,
        endLine=max(1, text.count("\n") + 1),
        contentHash=content_hash,
        kind="source",
        capturedAt=_now(),
        blobHash=blob_hash,
    )
    if existing is not None:
        update_item_row(
            conn,
            existing.id,
            {
                "title": item_title,
                "statement": tldr,
                "details": details,
                "tags": json.dumps(item_tags),
                "evidence": json.dumps([evidence.model_dump(by_alias=True)]),
                "metadata": json.dumps(metadata),
                "importance": 0.4,
                "confidence": 0.9,
                "asserted_by": "source",
                "updated_at": _now(),
            },
        )
        upsert_locator(conn, existing.id, rel_path, "file_tldr")
        _link_item_entities(conn, existing.id, metadata)
        insert_history(
            conn, existing.id, "file_context_refreshed",
            reason=reason or "file content changed",
            source="memory_file_context",
        )
        result.update({"id": existing.id, "updatedAt": _now()})
        return result

    item = MemoryItem(
        type=MemoryType.IMPLEMENTATION,
        title=item_title,
        statement=tldr,
        details=details,
        tags=item_tags,
        evidence=[evidence],
        metadata=metadata,
        asserted_by="source",
        confidence=0.9,
        importance=0.4,
    )
    insert_item(conn, item)
    _link_item_entities(conn, item.id, metadata)
    try:
        upsert_locator(conn, item.id, rel_path, "file_tldr")
    except turso.IntegrityError:
        conn.execute("DELETE FROM memory_items WHERE id = ?", (item.id,))
        return memory_file_context(
            conn, path, reason=reason, statement=statement,
            details=details, tags=tags, refresh=refresh, title=title,
        )
    insert_history(
        conn, item.id, "file_context_created",
        reason=reason or "initial file TLDR", source="memory_file_context",
    )
    result.update({"id": item.id, "updatedAt": _now()})
    return result


@atomic
def memory_session_summary(
    conn: turso.Connection,
    session_id: str,
    summary: str,
    files: list[str] | None = None,
    tools: list[str] | None = None,
    commit: str | None = None,
    title: str | None = None,
    reason: str | None = None,
) -> dict:
    """Create or update one compact summary for a work session."""
    text = _clean_summary(summary)[:800]
    if not text:
        raise ValueError("summary is required")
    paths = list(dict.fromkeys(
        str(path).replace("\\", "/") for path in (files or []) if str(path).strip()
    ))
    commit = commit or get_head_commit()
    details = "\n".join(f"- {path}" for path in paths[:80])[:2000] or None
    item_title = (title or f"Session: {text[:80]}")[:200]
    metadata = {
        "observation": text,
        "kind": "session_summary",
        "memoryClass": "episodic",
        "generated": True,
        "provenanceTier": "derived",
        "sessionId": session_id,
        "files": paths,
        "tools": list(dict.fromkeys(str(tool) for tool in (tools or [])))[:40],
        **({"commit": commit} if commit else {}),
        **({"reason": reason} if reason else {}),
    }
    existing = None
    if session_id:
        row = conn.execute(
            "SELECT id FROM memory_items "
            "WHERE status != 'deleted' "
            "AND json_extract(metadata, '$.kind') = 'session_summary' "
            "AND json_extract(metadata, '$.sessionId') = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        existing = get_item(conn, row[0]) if row else None

    if existing is not None:
        update_item_row(
            conn,
            existing.id,
            {
                "title": item_title,
                "statement": text,
                "details": details,
                "metadata": json.dumps(metadata),
                "updated_at": _now(),
            },
        )
        insert_history(
            conn, existing.id, "session_summary_updated",
            reason=reason or "session progressed", source="memory_session_summary",
        )
        _link_item_entities(conn, existing.id, metadata)
        linked = _link_session_files(conn, existing.id, paths)
        return {
            "id": existing.id, "action": "updated", "sessionId": session_id,
            "files": paths, "commit": commit, "linked": linked,
        }

    item = MemoryItem(
        type=MemoryType.OBSERVATION,
        title=item_title,
        statement=text,
        details=details,
        tags=["session-summary", "work-log"],
        metadata=metadata,
        asserted_by="agent",
        confidence=0.8,
        importance=0.5,
    )
    insert_item(conn, item)
    _link_item_entities(conn, item.id, metadata)
    insert_history(
        conn, item.id, "session_summary_created",
        reason=reason or "session summary", source="memory_session_summary",
    )
    linked = _link_session_files(conn, item.id, paths)
    return {
        "id": item.id, "action": "created", "sessionId": session_id,
        "files": paths, "commit": commit, "linked": linked,
    }


def _link_session_files(
    conn: turso.Connection, session_id: str, paths: list[str]
) -> int:
    """Link one session summary to the file-state memories it touched."""
    linked = 0
    root = project_root(conn)
    for raw in paths[:80]:
        normalized = raw.replace("\\", "/")
        if root is not None and Path(raw).is_absolute():
            try:
                normalized = Path(raw).resolve().relative_to(
                    Path(root).resolve()
                ).as_posix()
            except ValueError:
                pass
        file_id = (
            find_locator_item_by_path(conn, normalized)
            or find_locator_item_by_path(conn, raw)
        )
        if not file_id or file_id == session_id:
            continue
        try:
            insert_relation(conn, session_id, file_id, "touches")
            linked += 1
        except turso.IntegrityError:
            pass
    return linked


@atomic
def memory_workflow(
    conn: turso.Connection,
    name: str,
    steps: list[str],
    preconditions: list[str] | None = None,
    verification: list[str] | None = None,
    failure_modes: list[str] | None = None,
    tags: list[str] | None = None,
    summary: str | None = None,
    scope: str = "project",
    asserted_by: str = "agent",
    provenance_tier: str = "curated",
) -> dict:
    """Create or update one reusable procedure."""
    clean_steps = [str(step).strip() for step in steps if str(step).strip()]
    if not name.strip() or not clean_steps:
        raise ValueError("workflow name and at least one step are required")
    text = summary or f"{name}: " + " -> ".join(clean_steps[:6])
    metadata = {
        "kind": "workflow",
        "memoryClass": "procedural",
        "generated": provenance_tier == "derived",
        "provenanceTier": provenance_tier,
        "name": name.strip(),
        "component": f"workflow:{name.strip()}",
        "responsibility": text[:500],
        "steps": clean_steps[:40],
        "preconditions": preconditions or [],
        "verification": verification or [],
        "failureModes": failure_modes or [],
    }
    row = conn.execute(
        "SELECT id FROM memory_items WHERE status != 'deleted' "
        "AND json_extract(metadata, '$.kind') = 'workflow' "
        "AND json_extract(metadata, '$.name') = ? LIMIT 1",
        (name.strip(),),
    ).fetchone()
    if row is not None:
        update_item_row(
            conn, row[0],
            {
                "title": f"Workflow: {name.strip()}"[:200],
                "statement": text[:2000],
                "details": "\n".join(f"- {step}" for step in clean_steps)[:2000],
                "metadata": json.dumps(metadata),
                "updated_at": _now(),
            },
        )
        _link_item_entities(conn, row[0], metadata)
        insert_history(conn, row[0], "workflow_updated", source="memory_workflow")
        return {"id": row[0], "action": "updated", "name": name.strip()}
    created = memory_create(
        conn,
        type="architecture",
        title=f"Workflow: {name.strip()}",
        statement=text,
        tags=["workflow", *(tags or [])],
        details="\n".join(f"- {step}" for step in clean_steps),
        metadata=metadata,
        asserted_by=asserted_by,
        scope=scope,
        importance=0.6,
    )
    return {"id": created["id"], "action": "created", "name": name.strip()}


@atomic
def memory_profile(
    conn: turso.Connection,
    section: str,
    content: str,
    source: str = "user",
) -> dict:
    """Create or update one always-on core profile block."""
    text = " ".join(content.split())[:2000]
    if not section.strip() or not text:
        raise ValueError("profile section and content are required")
    metadata = {
        "kind": "core_profile",
        "memoryClass": "core",
        "observation": text,
        "section": section.strip(),
        "subject": section.strip(),
    }
    row = conn.execute(
        "SELECT id FROM memory_items WHERE status != 'deleted' "
        "AND json_extract(metadata, '$.kind') = 'core_profile' "
        "AND json_extract(metadata, '$.section') = ? LIMIT 1",
        (section.strip(),),
    ).fetchone()
    if row is not None:
        update_item_row(
            conn, row[0],
            {
                "statement": text,
                "metadata": json.dumps(metadata),
                "updated_at": _now(),
            },
        )
        insert_history(conn, row[0], "profile_updated", source="memory_profile")
        return {"id": row[0], "action": "updated", "section": section.strip()}
    created = memory_create(
        conn,
        type="observation",
        title=f"Profile: {section.strip()}"[:200],
        statement=text,
        tags=["core-profile", f"profile:{section.strip()}"],
        metadata=metadata,
        asserted_by=source,
        scope="user",
        importance=0.9,
    )
    return {"id": created["id"], "action": "created", "section": section.strip()}


def memory_graph(
    conn: turso.Connection,
    entity: str | None = None,
    limit: int = 50,
) -> dict:
    """Return the entity graph around one name, or the whole graph summary."""
    limit = max(1, min(int(limit), 200))
    if entity is None:
        rows = conn.execute(
            "SELECT e.id, e.kind, e.name, COUNT(l.item_id) "
            "FROM memory_entities e LEFT JOIN memory_entity_links l ON l.entity_id = e.id "
            "GROUP BY e.id, e.kind, e.name ORDER BY e.kind, e.name LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT e.id, e.kind, e.name, COUNT(l.item_id) "
            "FROM memory_entities e LEFT JOIN memory_entity_links l ON l.entity_id = e.id "
            "WHERE e.name LIKE ? "
            "GROUP BY e.id, e.kind, e.name ORDER BY e.kind, e.name LIMIT ?",
            (f"%{entity}%", limit),
        ).fetchall()
    entities = [
        {"id": row[0], "kind": row[1], "name": row[2], "items": int(row[3])}
        for row in rows
    ]
    if entity is not None and not entities:
        return {"entity": entity, "entities": [], "items": [], "relations": []}
    selected = entities[:limit]
    item_ids: set[str] = set()
    for node in selected:
        item_ids.update(get_items_for_entity(conn, node["id"]))
    items = []
    for item_id in list(item_ids)[:limit]:
        item = get_item(conn, item_id)
        if item is not None:
            items.append({
                "id": item.id,
                "type": item.type.value,
                "title": item.title,
                "memoryClass": _memory_class(
                    item.type.value, item.metadata,
                    file_state=_is_file_state_item(item),
                ),
            })
    relations = [
        relation for relation in get_all_relations(conn)
        if relation["from_id"] in item_ids or relation["to_id"] in item_ids
    ][:limit]
    return {"entity": entity, "entities": selected, "items": items, "relations": relations}


@atomic
def memory_rollup(
    conn: turso.Connection,
    path_prefix: str = "",
    apply: bool = False,
    min_files: int = 2,
) -> dict:
    """Summarize file TLDRs into module and project-level memories."""
    items = get_all_items(conn)
    files = [
        item for item in items
        if _is_file_state_item(item)
        and _under_prefix(str((item.metadata or {}).get("path") or ""), path_prefix)
        and not _is_temp_path(str((item.metadata or {}).get("path") or ""))
    ]
    groups: dict[str, list] = {}
    for item in files:
        rel = str(item.metadata.get("path"))
        parent = str(Path(rel).parent)
        prefix = "." if parent in ("", ".") else parent
        if _is_temp_path(prefix):
            continue
        groups.setdefault(prefix, []).append(item)
    proposed = []
    for prefix, members in sorted(groups.items()):
        if len(members) < min_files:
            continue
        summaries = []
        for item in members[:8]:
            statement = item.statement.split(". ")[0].strip()
            summaries.append(f"{Path(item.metadata['path']).name}: {statement}")
        text = "; ".join(summaries)[:2000]
        proposed.append({
            "prefix": prefix,
            "fileCount": len(members),
            "summary": text,
            "sourceHash": _rollup_source_hash(members),
            "files": sorted(str(item.metadata["path"]) for item in members),
        })
    removed: list[str] = []
    if apply:
        for item in items:
            if (item.metadata or {}).get("kind") != "module_summary":
                continue
            prefix = str((item.metadata or {}).get("pathPrefix") or "")
            if _is_temp_path(prefix):
                soft_delete(conn, item.id)
                insert_history(
                    conn, item.id, "rollup_removed",
                    reason="temporary or excluded path",
                    source="memory_rollup",
                )
                removed.append(item.id)
        for proposal in proposed:
            _upsert_rollup(
                conn, proposal["prefix"], "module_summary",
                f"Module: {proposal['prefix']}",
                proposal["summary"],
                {
                    "pathPrefix": proposal["prefix"],
                    "fileCount": proposal["fileCount"],
                    "sourceHash": proposal["sourceHash"],
                    "files": proposal["files"],
                },
            )
        project_text = "; ".join(
            f"{proposal['prefix']} ({proposal['fileCount']} files)"
            for proposal in proposed[:20]
        ) or "No module summaries yet."
        project_hash = hash_content(
            "\n".join(proposal["sourceHash"] for proposal in proposed)
        )
        _upsert_rollup(
            conn, "", "project_summary", "Project memory map",
            project_text,
            {
                "pathPrefix": "", "moduleCount": len(proposed),
                "sourceHash": project_hash,
            },
        )
    return {
        "apply": apply, "modules": proposed, "count": len(proposed),
        "removed": removed,
    }


def _rollup_source_hash(members: list) -> str:
    payload = "\n".join(sorted(
        f"{item.metadata.get('path')}:{item.metadata.get('blobHash')}"
        for item in members
    ))
    return hash_content(payload)


def _upsert_rollup(
    conn: turso.Connection,
    prefix: str,
    kind: str,
    title: str,
    statement: str,
    metadata: dict,
) -> None:
    meta = {
        "kind": kind,
        "memoryClass": "semantic",
        "generated": True,
        "provenanceTier": "derived",
        "subject": prefix or "project",
        "component": f"rollup:{prefix or 'project'}",
        "responsibility": statement[:500],
        **metadata,
    }
    row = conn.execute(
        "SELECT id FROM memory_items WHERE status != 'deleted' "
        "AND json_extract(metadata, '$.kind') = ? "
        "AND json_extract(metadata, '$.pathPrefix') = ? LIMIT 1",
        (kind, prefix),
    ).fetchone()
    if row is not None:
        update_item_row(
            conn, row[0],
            {
                "title": title[:200],
                "statement": statement[:2000],
                "metadata": json.dumps(meta),
                "updated_at": _now(),
            },
        )
        insert_history(conn, row[0], "rollup_updated", source="memory_rollup")
        return
    memory_create(
        conn,
        type="architecture",
        title=title,
        statement=statement,
        tags=["rollup", kind],
        metadata=meta,
        asserted_by="source",
        importance=0.6,
    )


def memory_heat(conn: turso.Connection, limit: int = 20) -> dict:
    """Rank memories by recency, importance, and observed access."""
    now = datetime.now(timezone.utc)
    scored = []
    for item in get_all_items(conn):
        try:
            updated = datetime.fromisoformat(item.updated_at.replace("Z", "+00:00"))
        except ValueError:
            updated = now
        age_days = max(0.0, (now - updated).total_seconds() / 86400)
        recency = pow(0.5, age_days / 30)
        access = 0.0
        row = conn.execute(
            "SELECT access_count, last_accessed_at FROM memory_items WHERE id = ?",
            (item.id,),
        ).fetchone()
        if row is not None and row[0]:
            access = min(1.0, float(row[0]) / 20.0)
        score = 0.55 * recency + 0.30 * item.importance + 0.15 * access
        scored.append({
            "id": item.id,
            "title": item.title,
            "memoryClass": _memory_class(
                item.type.value, item.metadata,
                file_state=_is_file_state_item(item),
            ),
            "heat": round(score, 3),
            "ageDays": round(age_days, 1),
        })
    scored.sort(key=lambda entry: entry["heat"], reverse=True)
    return {"count": len(scored), "top": scored[:limit], "cold": scored[-limit:]}


@atomic
def memory_touch(conn: turso.Connection, ids: list[str]) -> dict:
    """Record that memories were read, feeding the heat score."""
    touched = 0
    now = _now()
    for item_id in list(dict.fromkeys(ids))[:100]:
        row = conn.execute(
            "SELECT id FROM memory_items WHERE id = ? AND status != 'deleted'",
            (item_id,),
        ).fetchone()
        if row is None:
            continue
        conn.execute(
            "UPDATE memory_items SET access_count = COALESCE(access_count, 0) + 1, "
            "last_accessed_at = ? WHERE id = ?",
            (now, item_id),
        )
        touched += 1
    return {"touched": touched, "ids": ids[:100]}


@atomic
def memory_decay(
    conn: turso.Connection,
    days: int = 180,
    dry_run: bool = True,
    min_importance: float = 0.5,
) -> dict:
    """Archive low-heat operational and episodic memories past their TTL."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, days))
    candidates = []
    for item in get_all_items(conn):
        if item.importance >= min_importance:
            continue
        if _memory_class(
            item.type.value, item.metadata,
            file_state=_is_file_state_item(item),
        ) not in ("operational", "episodic"):
            continue
        try:
            updated = datetime.fromisoformat(item.updated_at.replace("Z", "+00:00"))
        except ValueError:
            continue
        if updated < cutoff:
            candidates.append(item)
    if not dry_run:
        for item in candidates:
            soft_delete(conn, item.id)
            insert_history(
                conn, item.id, "decayed", reason=f"older than {days} days",
                source="memory_decay",
            )
    return {
        "dry_run": dry_run,
        "days": days,
        "count": len(candidates),
        "ids": [item.id for item in candidates],
    }


@atomic
def memory_induce_workflow(
    conn: turso.Connection,
    session_id: str,
    apply: bool = False,
    name: str | None = None,
) -> dict:
    """Turn one session summary into a reusable workflow draft."""
    row = conn.execute(
        "SELECT id FROM memory_items WHERE status != 'deleted' "
        "AND json_extract(metadata, '$.kind') = 'session_summary' "
        "AND json_extract(metadata, '$.sessionId') = ? LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"session summary not found: {session_id}")
    item = get_item(conn, row[0])
    metadata = item.metadata or {}
    files = [str(path) for path in metadata.get("files") or []]
    steps = [f"Inspect {path}" for path in files] + [
        "Apply the change",
        "Run the relevant tests",
        "Record the outcome",
    ]
    proposed = {
        "name": name or item.title.removeprefix("Session: ")[:80],
        "steps": steps,
        "summary": item.statement,
        "sessionId": session_id,
    }
    if not apply:
        return {"apply": False, "proposed": proposed}
    created = memory_workflow(
        conn, proposed["name"], steps,
        verification=["Relevant tests pass", "Audit remains clean"],
        summary=proposed["summary"],
        tags=[f"session:{session_id}"],
        provenance_tier="derived",
    )
    return {"apply": True, **created}


def memory_maintenance(conn: turso.Connection, apply: bool = False) -> dict:
    """Run the background consolidation cycle in one call."""
    return {
        "entities": memory_backfill_entities(conn),
        "dedupe": memory_dedupe_entities(conn),
        "entityCleanup": memory_entity_cleanup(conn),
        "fileStateDedupe": memory_dedupe_file_state(conn, apply=apply),
        "provenance": memory_backfill_provenance(conn),
        "evidence": memory_evidence_refresh(conn, dry_run=not apply),
        "revalidate": memory_revalidate(conn, dry_run=not apply),
        "rollup": memory_rollup(conn, apply=apply),
        "arguments": simplify_arguments(conn, apply=apply),
        "decay": memory_decay(conn, dry_run=not apply),
        "consolidate": memory_consolidate(conn, apply=apply),
    }


@atomic
def memory_prune_file_state(
    conn: turso.Connection,
    max_age_days: int = 14,
    paths: list[str] | None = None,
    dry_run: bool = True,
    only_stale: bool = False,
) -> dict:
    """Remove stale operational file-state TLDRs.

    File-state memories are a cache, not durable knowledge. This prune is
    scoped to operational file-state items only, so decisions, gotchas, and
    architecture records are never touched. ``paths`` limits the prune to
    matching path prefixes; omitted means the known scratch/benchmark roots.
    """
    root = project_root(conn)
    prefixes = [str(path).replace("\\", "/").strip("/") for path in (paths or [
        ".spike", ".tmp-", "bench/runs", "designs", "research",
    ])]
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, max_age_days))
    candidates: list[dict] = []
    for item in get_all_items(conn):
        metadata = item.metadata or {}
        path = str(metadata.get("path") or "").replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        if root is not None and Path(path).is_absolute():
            try:
                path = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                pass
        scratch_match = any(
            path == prefix or path.startswith(f"{prefix}/") or path.startswith(prefix)
            for prefix in prefixes
        )
        if not scratch_match and not (only_stale and paths is None and _is_file_state_item(item)):
            continue
        # File-state TLDRs may be pruned anywhere the caller named. Symbol
        # implementation notes are only pruned under scratch prefixes; a real
        # source symbol is durable implementation knowledge.
        if not _is_file_state_item(item) and not (
            item.type.value == "implementation" and paths is None
        ):
            continue
        if only_stale:
            stale = any(
                check_staleness(
                    Path(ev.path),
                    ev.start_line,
                    ev.end_line,
                    ev.content_hash,
                    symbol=ev.symbol,
                    blob_hash=ev.blob_hash,
                    symbol_hash=ev.symbol_hash,
                    root=root,
                )
                for ev in item.evidence
            )
            if not stale:
                continue
        try:
            updated = datetime.fromisoformat(str(item.updated_at).replace("Z", "+00:00"))
        except ValueError:
            updated = datetime.now(timezone.utc)
        if updated > cutoff:
            continue
        candidates.append({"id": item.id, "path": path, "updatedAt": item.updated_at})

    removed: list[str] = []
    if not dry_run:
        for entry in candidates:
            soft_delete(conn, entry["id"])
            insert_history(
                conn, entry["id"], "file_state_pruned",
                reason=f"older than {max_age_days} days",
                source="memory_prune_file_state",
            )
            removed.append(entry["id"])
    return {
        "dry_run": dry_run,
        "maxAgeDays": max_age_days,
        "paths": prefixes,
        "count": len(candidates),
        "removed": removed,
        "items": candidates[:200],
    }


@atomic
def memory_dedupe_file_state(conn: turso.Connection, apply: bool = True) -> dict:
    """Keep one current-state record per file path."""
    groups: dict[str, list] = {}
    root = project_root(conn)
    for item in get_all_items(conn):
        if not _is_file_state_item(item):
            continue
        path = str((item.metadata or {}).get("path") or "").strip()
        if path and root is not None and Path(path).is_absolute():
            try:
                path = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
            except ValueError:
                pass
        if not path:
            continue
        groups.setdefault(path, []).append(item)
    removed: list[str] = []
    for path, members in groups.items():
        if len(members) < 2:
            continue
        canonical = max(
            members,
            key=lambda item: (
                1 if find_locator_item_by_path(conn, path) == item.id else 0,
                item.updated_at,
            ),
        )
        for item in members:
            if item.id == canonical.id:
                continue
            removed.append(item.id)
            if apply:
                soft_delete(conn, item.id)
                insert_history(
                    conn, item.id, "file_state_duplicate",
                    reason=f"duplicate of {canonical.id}",
                    source="memory_dedupe_file_state",
                )
    return {"groups": sum(1 for m in groups.values() if len(m) > 1), "removed": len(removed), "ids": removed}


@atomic
def memory_backfill_provenance(conn: turso.Connection) -> dict:
    """Seed provenance and aliases from existing metadata/evidence."""
    records = 0
    aliases = 0
    for item in get_all_items(conn):
        if not get_provenance(conn, item.id):
            metadata = item.metadata or {}
            session_id = str(
                metadata.get("sessionId") or metadata.get("session") or ""
            ).strip()
            path = str(metadata.get("path") or "").strip()
            if session_id:
                add_provenance(
                    conn, item.id, "session", session_id,
                    method="summary", unit_id="",
                )
                records += 1
            elif path and not _is_temp_path(path):
                add_provenance(
                    conn, item.id, "file", path, method="read",
                )
                records += 1
            elif item.evidence:
                first = item.evidence[0]
                add_provenance(
                    conn, item.id, "file", first.path, method="read",
                    evidence_hash=first.content_hash,
                )
                records += 1
        for alias in (item.metadata or {}).get("aliases") or []:
            if isinstance(alias, str) and add_alias(
                conn, item.id, alias, source="backfill",
            ):
                aliases += 1
    return {"records": records, "aliases": aliases}


@atomic
def memory_backfill_entities(conn: turso.Connection) -> dict:
    """Link existing memories to entities without changing their statements."""
    linked = 0
    for item in get_all_items(conn):
        linked += len(_link_item_entities(
            conn, item.id, {**(item.metadata or {}), "tags": item.tags},
        ))
    return {"links": linked, "entities": len(get_all_entities(conn))}


@atomic
def memory_dedupe_entities(conn: turso.Connection) -> dict:
    """Merge path-valued symbol entities into their file entity."""
    rows = conn.execute(
        "SELECT s.id, f.id FROM memory_entities s "
        "JOIN memory_entities f ON f.kind = 'file' AND f.canonical = s.canonical "
        "WHERE s.kind = 'symbol'"
    ).fetchall()
    merged = 0
    for symbol_id, file_id in rows:
        links = conn.execute(
            "SELECT item_id, relation FROM memory_entity_links WHERE entity_id = ?",
            (symbol_id,),
        ).fetchall()
        for item_id, relation in links:
            conn.execute(
                "INSERT OR IGNORE INTO memory_entity_links "
                "(item_id, entity_id, relation, created_at) VALUES (?, ?, ?, ?)",
                (item_id, file_id, relation, _now()),
            )
        conn.execute(
            "DELETE FROM memory_entity_links WHERE entity_id = ?", (symbol_id,)
        )
        conn.execute("DELETE FROM memory_entities WHERE id = ?", (symbol_id,))
        merged += 1
    return {"merged": merged, "remaining": len(get_all_entities(conn))}


@atomic
def memory_entity_cleanup(conn: turso.Connection) -> dict:
    """Remove temp-path, heading-like, rollup, and unlinked entities."""
    rows = conn.execute(
        "SELECT id, kind, name, canonical FROM memory_entities"
    ).fetchall()
    removed: list[str] = []
    for entity_id, kind, name, canonical in rows:
        text = str(canonical or "")
        generic = (
            (kind == "file" and _is_temp_path(text))
            or (kind == "component" and text.startswith("rollup:"))
            or (
                kind == "symbol"
                and (
                    " " in text
                    or len(text) > 60
                    or text.startswith((".", "#", "`", "1.", "2.", "3."))
                    or text.count(".") > 2
                )
            )
        )
        linked = conn.execute(
            "SELECT 1 FROM memory_entity_links WHERE entity_id = ? LIMIT 1",
            (entity_id,),
        ).fetchone()
        if generic or linked is None:
            conn.execute(
                "DELETE FROM memory_entity_links WHERE entity_id = ?", (entity_id,)
            )
            conn.execute("DELETE FROM memory_entities WHERE id = ?", (entity_id,))
            removed.append(str(name))
    return {
        "removed": len(removed),
        "sample": removed[:20],
        "remaining": len(get_all_entities(conn)),
    }


def _clean_summary(text: str) -> str:
    return " ".join((text or "").split())


@atomic
def register_file_read(
    conn: turso.Connection,
    path: str,
    statement: str,
    subject: str,
    kind: str,
    tags: list[str],
    start_line: int | None = None,
    end_line: int | None = None,
    title: str | None = None,
    details: str | None = None,
    symbol: str | None = None,
) -> dict:
    """Register facts learned from reading a file.

    Facts are keyed by (path, subject): the same file can hold several distinct
    memories; the same fact updates in place. Evidence stores a whole-file blob
    hash plus an optional symbol so moved code is not reported stale.
    """
    try:
        file_path = contained_path(path, project_root(conn))
    except EvidencePathError as e:
        return {"error": str(e)}
    if not file_path.is_file():
        return {"error": f"File not found: {path}"}

    # Read file and compute hash
    try:
        content = file_path.read_text(encoding="utf-8")
    except (PermissionError, UnicodeDecodeError) as e:
        return {"error": f"Cannot read {path}: {e}"}

    lines = content.splitlines(keepends=True)
    actual_start = start_line if start_line and start_line >= 1 else 1
    actual_end = end_line if end_line and end_line <= len(lines) else len(lines)
    if actual_start > actual_end:
        return {"error": f"Invalid line range: {start_line}-{end_line}"}

    range_content = "".join(lines[actual_start - 1 : actual_end])
    content_hash = hash_content(range_content)
    blob_hash = hash_content(content)
    symbol = symbol or _guess_symbol(lines, actual_start)
    symbol_hash = hash_symbol(file_path, symbol, text=content) if symbol else None

    # Locate the existing implementation memory via the locator index (no scan).
    existing_id = find_locator_item(conn, path, subject)
    existing = get_item(conn, existing_id) if existing_id else None

    evidence = Evidence(
        path=path,
        startLine=actual_start,
        endLine=actual_end,
        contentHash=content_hash,
        kind="source",
        capturedAt=_now(),
        symbol=symbol,
        symbolHash=symbol_hash,
        blobHash=blob_hash,
    )

    if title is None:
        title = f"File: {file_path.name} — {subject}" if subject else f"File: {file_path.name}"
        title_provided = False
    else:
        title_provided = True

    tags = _normalize_tags(tags)

    if existing:
        # Update existing: refresh statement, evidence, hash
        update_fields = {
            "statement": statement,
            "evidence": json.dumps([evidence.model_dump(by_alias=True)]),
            "tags": json.dumps(tags),
            "updated_at": _now(),
        }
        if title_provided:
            update_fields["title"] = title
        if details is not None:
            update_fields["details"] = details
        # Update metadata
        meta = existing.metadata or {}
        meta["subject"] = subject
        meta["kind"] = kind
        meta["path"] = path
        if start_line is not None:
            meta["startLine"] = actual_start
        if end_line is not None:
            meta["endLine"] = actual_end
        meta["contentHash"] = content_hash
        meta["blobHash"] = blob_hash
        if symbol:
            meta["symbol"] = symbol
        if symbol_hash:
            meta["symbolHash"] = symbol_hash
        update_fields["metadata"] = json.dumps(meta)
        update_item_row(conn, existing.id, update_fields)
        upsert_locator(conn, existing.id, path, subject, symbol)
        insert_history(conn, existing.id, "updated", reason="register_file_read", source="register_file_read")
        return {
            "id": existing.id,
            "action": "updated",
            "statement": statement,
            "evidence": {
                "path": path,
                "startLine": actual_start,
                "endLine": actual_end,
                "contentHash": content_hash,
                "blobHash": blob_hash,
                "symbol": symbol,
                "symbolHash": symbol_hash,
            },
        }
    else:
        # Create new
        item = MemoryItem(
            type=MemoryType.IMPLEMENTATION,
            title=title,
            statement=statement,
            details=details,
            tags=tags,
            evidence=[evidence],
            metadata={
                "subject": subject,
                "kind": kind,
                "path": path,
                **({"startLine": actual_start} if start_line is not None else {}),
                **({"endLine": actual_end} if end_line is not None else {}),
                "contentHash": content_hash,
                "blobHash": blob_hash,
                **({"symbol": symbol} if symbol else {}),
                **({"symbolHash": symbol_hash} if symbol_hash else {}),
            },
        )
        insert_item(conn, item)
        try:
            upsert_locator(conn, item.id, path, subject, symbol)
        except turso.IntegrityError:
            # Lost a cross-process race for (path, subject): drop our orphan and
            # let the retry take the update path against the winner.
            conn.execute("DELETE FROM memory_items WHERE id = ?", (item.id,))
            return register_file_read(
                conn,
                path=path,
                statement=statement,
                subject=subject,
                kind=kind,
                tags=tags,
                start_line=start_line,
                end_line=end_line,
                title=title,
                details=details,
                symbol=symbol,
            )
        insert_history(conn, item.id, "created", reason="register_file_read", source="register_file_read")
        return {
            "id": item.id,
            "action": "created",
            "statement": statement,
            "evidence": {
                "path": path,
                "startLine": actual_start,
                "endLine": actual_end,
                "contentHash": content_hash,
                "blobHash": blob_hash,
                "symbol": symbol,
                "symbolHash": symbol_hash,
            },
        }


@atomic
def register_file_write(
    conn: turso.Connection,
    path: str,
    statement: str,
    reason: str,
    tags: list[str],
    start_line: int | None = None,
    end_line: int | None = None,
    title: str | None = None,
    details: str | None = None,
    symbol: str | None = None,
) -> dict:
    """Register a file write/modification. Updates existing memory for same path, or creates new."""
    try:
        file_path = contained_path(path, project_root(conn))
    except EvidencePathError as e:
        return {"error": str(e)}
    if not file_path.is_file():
        return {"error": f"File not found: {path}"}

    # Read file and compute hash
    try:
        content = file_path.read_text(encoding="utf-8")
    except (PermissionError, UnicodeDecodeError) as e:
        return {"error": f"Cannot read {path}: {e}"}

    lines = content.splitlines(keepends=True)
    actual_start = start_line if start_line and start_line >= 1 else 1
    actual_end = end_line if end_line and end_line <= len(lines) else len(lines)
    if actual_start > actual_end:
        return {"error": f"Invalid line range: {start_line}-{end_line}"}

    range_content = "".join(lines[actual_start - 1 : actual_end])
    content_hash = hash_content(range_content)
    blob_hash = hash_content(content)
    symbol_hash = hash_symbol(file_path, symbol, text=content) if symbol else None
    change_snapshot = _git_change_snapshot(project_root(conn))

    # Locate the existing implementation memory via the locator index (no scan).
    existing_id = find_locator_item_by_path(conn, path)
    existing = get_item(conn, existing_id) if existing_id else None

    evidence = Evidence(
        path=path,
        startLine=actual_start,
        endLine=actual_end,
        contentHash=content_hash,
        kind="source",
        capturedAt=_now(),
        symbol=symbol,
        symbolHash=symbol_hash,
        blobHash=blob_hash,
    )

    if title is None:
        title = f"File: {file_path.name}"
        title_provided = False
    else:
        title_provided = True

    tags = _normalize_tags(tags)

    if existing:
        # Update existing: refresh statement, evidence, hash, append change record
        update_fields = {
            "statement": statement,
            "evidence": json.dumps([evidence.model_dump(by_alias=True)]),
            "tags": json.dumps(tags),
            "updated_at": _now(),
        }
        if title_provided:
            update_fields["title"] = title
        if details is not None:
            update_fields["details"] = details
        meta = existing.metadata or {}
        meta["subject"] = path
        meta["kind"] = "module"
        meta["path"] = path
        meta["changeType"] = "write"
        meta["reason"] = reason
        meta["contentHash"] = content_hash
        meta["blobHash"] = blob_hash
        meta.update(change_snapshot)
        if symbol:
            meta["symbol"] = symbol
        if symbol_hash:
            meta["symbolHash"] = symbol_hash
        if start_line is not None:
            meta["startLine"] = actual_start
        if end_line is not None:
            meta["endLine"] = actual_end
        update_fields["metadata"] = json.dumps(meta)
        update_item_row(conn, existing.id, update_fields)
        upsert_locator(conn, existing.id, path, path, symbol)
        insert_history(conn, existing.id, "updated", reason=f"register_file_write: {reason}", source="register_file_write")
        return {
            "id": existing.id,
            "action": "updated",
            "statement": statement,
            "reason": reason,
            **change_snapshot,
            "evidence": {"path": path, "startLine": actual_start, "endLine": actual_end, "contentHash": content_hash, "symbolHash": symbol_hash},
        }
    else:
        # Create new
        item = MemoryItem(
            type=MemoryType.IMPLEMENTATION,
            title=title,
            statement=statement,
            details=details,
            tags=tags,
            evidence=[evidence],
            metadata={
                "subject": path,
                "kind": "module",
                "path": path,
                "changeType": "write",
                "reason": reason,
                "contentHash": content_hash,
                **change_snapshot,
                **({"startLine": actual_start} if start_line is not None else {}),
                **({"endLine": actual_end} if end_line is not None else {}),
                **({"symbolHash": symbol_hash} if symbol_hash else {}),
            },
        )
        insert_item(conn, item)
        try:
            upsert_locator(conn, item.id, path, path, symbol)
        except turso.IntegrityError:
            # Lost a cross-process race for this path: drop our orphan and let
            # the retry update the winner.
            conn.execute("DELETE FROM memory_items WHERE id = ?", (item.id,))
            return register_file_write(
                conn,
                path=path,
                statement=statement,
                reason=reason,
                tags=tags,
                start_line=start_line,
                end_line=end_line,
                title=title,
                details=details,
                symbol=symbol,
            )
        insert_history(conn, item.id, "created", reason=f"register_file_write: {reason}", source="register_file_write")
        return {
            "id": item.id,
            "action": "created",
            "statement": statement,
            "reason": reason,
            **change_snapshot,
            "evidence": {"path": path, "startLine": actual_start, "endLine": actual_end, "contentHash": content_hash, "symbolHash": symbol_hash},
        }
