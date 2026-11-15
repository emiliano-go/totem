"""Turso storage layer for totem.

Single-user by design: the user DB is owned by the OS user running totem (no
tenancy or authorization). Do not share one user DB across OS users.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import turso

try:
    import fcntl
except ImportError:  # non-POSIX: multiprocess locking is best-effort
    fcntl = None

from .models import (
    SCHEMA_VERSION,
    Conflict,
    Evidence,
    MemoryItem,
    MemoryStatus,
    MemoryType,
)

CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS memory_items (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    statement TEXT NOT NULL,
    statement_normalized TEXT,
    details TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    confidence REAL NOT NULL DEFAULT 1.0,
    importance REAL NOT NULL DEFAULT 0.5,
    scope TEXT,
    evidence TEXT NOT NULL DEFAULT '[]',
    related_memory_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    verified_at TEXT,
    verified_commit TEXT,
    metadata TEXT,
    schema_version INTEGER NOT NULL DEFAULT 1,
    asserted_by TEXT,
    applicability TEXT,
    valid_from TEXT,
    valid_to TEXT,
    event_time TEXT
);
"""

CREATE_FTS = """
CREATE INDEX IF NOT EXISTS memory_items_fts ON memory_items USING fts (title, statement, details, tags);
"""
# NOTE: This FTS index uses Turso/libSQL's FTS5 implementation. It is NOT compatible
# with standard sqlite3's FTS5: the internal schema entries (__turso_internal_fts_dir_*)
# cause "malformed database schema" errors if accessed via `import sqlite3`. Use pyturso
# exclusively for all database access.

CREATE_CONFLICTS = """
CREATE TABLE IF NOT EXISTS conflicts (
    id TEXT PRIMARY KEY,
    item_a TEXT NOT NULL,
    item_b TEXT NOT NULL,
    claim_a TEXT NOT NULL,
    claim_b TEXT NOT NULL,
    condition TEXT NOT NULL,
    resolution_options TEXT NOT NULL,
    recommended TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT
);
"""

CREATE_RELATIONS = """
CREATE TABLE IF NOT EXISTS memory_relations (
    id TEXT PRIMARY KEY,
    from_id TEXT NOT NULL,
    to_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL,
    recorded_at TEXT,
    valid_from TEXT,
    valid_to TEXT,
    source_episode TEXT,
    UNIQUE (from_id, to_id, kind)
);
"""
CREATE_RELATIONS_INDEXES = """
CREATE INDEX IF NOT EXISTS memory_relations_from ON memory_relations (from_id);
CREATE INDEX IF NOT EXISTS memory_relations_to ON memory_relations (to_id);
"""

CREATE_ITEM_INDEXES = """
CREATE INDEX IF NOT EXISTS memory_items_stmt_norm ON memory_items (statement_normalized);
"""

CREATE_ENTITIES = """
CREATE TABLE IF NOT EXISTS memory_entities (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    canonical TEXT NOT NULL,
    metadata TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (kind, canonical)
);
CREATE TABLE IF NOT EXISTS memory_entity_links (
    item_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (item_id, entity_id, relation)
);
CREATE INDEX IF NOT EXISTS memory_entity_links_entity ON memory_entity_links (entity_id);
"""

CREATE_ALIASES = """
CREATE TABLE IF NOT EXISTS memory_aliases (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    normalized TEXT NOT NULL,
    source TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (item_id, normalized)
);
CREATE INDEX IF NOT EXISTS memory_aliases_normalized ON memory_aliases (normalized);
CREATE INDEX IF NOT EXISTS memory_aliases_item ON memory_aliases (item_id);
"""

CREATE_COVERAGE = """
CREATE TABLE IF NOT EXISTS memory_coverage (
    id TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    extractor_version TEXT NOT NULL,
    covered_at TEXT NOT NULL,
    metadata TEXT,
    UNIQUE (source_kind, source_id, unit_id, fingerprint, extractor_version)
);
CREATE INDEX IF NOT EXISTS memory_coverage_lookup
    ON memory_coverage (source_kind, source_id);
CREATE INDEX IF NOT EXISTS memory_coverage_fingerprint
    ON memory_coverage (fingerprint);
"""

CREATE_PROVENANCE = """
CREATE TABLE IF NOT EXISTS memory_provenance (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    unit_id TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL,
    evidence_hash TEXT,
    observed_at TEXT,
    recorded_at TEXT NOT NULL,
    metadata TEXT,
    UNIQUE (item_id, source_kind, source_id, unit_id, method)
);
CREATE INDEX IF NOT EXISTS memory_provenance_item
    ON memory_provenance (item_id);
CREATE INDEX IF NOT EXISTS memory_provenance_source
    ON memory_provenance (source_kind, source_id);
"""

CREATE_ARGUMENTS = """
CREATE TABLE IF NOT EXISTS memory_arguments (
    id TEXT PRIMARY KEY,
    conclusion_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_episode TEXT,
    recorded_at TEXT NOT NULL,
    valid_from TEXT,
    valid_to TEXT,
    metadata TEXT
);
CREATE INDEX IF NOT EXISTS memory_arguments_conclusion
    ON memory_arguments (conclusion_id);
CREATE TABLE IF NOT EXISTS memory_argument_premises (
    argument_id TEXT NOT NULL,
    premise_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (argument_id, premise_id)
);
CREATE INDEX IF NOT EXISTS memory_argument_premises_premise
    ON memory_argument_premises (premise_id);
CREATE TABLE IF NOT EXISTS memory_argument_history (
    id TEXT PRIMARY KEY,
    argument_id TEXT NOT NULL,
    event TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);
"""

# Locators: indexed retrieval of implementation memories by (path, subject) so
# registration never scans the whole corpus.
CREATE_LOCATORS = """
CREATE TABLE IF NOT EXISTS memory_locators (
    item_id TEXT NOT NULL,
    path TEXT NOT NULL,
    subject TEXT,
    symbol TEXT,
    PRIMARY KEY (item_id, path)
);
"""
CREATE_LOCATORS_INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS memory_locators_path_subject ON memory_locators (path, subject);
CREATE INDEX IF NOT EXISTS memory_locators_path_symbol ON memory_locators (path, symbol);
"""

CREATE_META = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

CREATE_OPERATIONS = """
CREATE TABLE IF NOT EXISTS memory_operations (
    op_id TEXT PRIMARY KEY,
    result TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

CREATE_HISTORY = """
CREATE TABLE IF NOT EXISTS memory_history (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    event TEXT NOT NULL,
    field TEXT,
    old_value TEXT,
    new_value TEXT,
    reason TEXT,
    actor TEXT,
    session TEXT,
    source TEXT,
    commit_sha TEXT,
    request_id TEXT,
    timestamp TEXT NOT NULL,
    prev_hash TEXT,
    hash TEXT,
    state_hash TEXT
);
"""

CREATE_CHECKS = """
CREATE TABLE IF NOT EXISTS memory_checks (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    name TEXT NOT NULL,
    command TEXT,
    cwd TEXT,
    exit_code INTEGER NOT NULL,
    output_hash TEXT,
    evidence_hash TEXT,
    commit_sha TEXT,
    ran_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_checks_item ON memory_checks (item_id);
"""

CREATE_EMBEDDINGS = """
CREATE TABLE IF NOT EXISTS memory_embeddings (
    item_id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_embeddings_model ON memory_embeddings (model);
"""

CREATE_FEEDBACK = """
CREATE TABLE IF NOT EXISTS memory_feedback (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    signal TEXT NOT NULL,
    query TEXT,
    tags TEXT,
    weight REAL NOT NULL DEFAULT 1.0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_feedback_item ON memory_feedback (item_id);
CREATE INDEX IF NOT EXISTS memory_feedback_signal ON memory_feedback (signal);
"""


def get_git_root() -> Path | None:
    """Return git repo root, or None if not in a repo."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return Path(result.stdout.strip())
    except Exception:
        pass
    return None


def get_head_commit() -> str | None:
    """Current git HEAD sha, or None outside a repo. Used as verified_commit."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return None


def get_db_path(project: str | None = None) -> Path:
    if project:
        return Path(project) / ".totem" / "totem.db"
    git_root = get_git_root()
    if git_root:
        return git_root / ".totem" / "totem.db"
    return Path.cwd() / ".totem" / "totem.db"


def get_user_db_path() -> Path:
    """Global user memory DB; ``TOTEM_USER_DB`` overrides the default location.

    Hosts that keep their data in a volume (Hestia) point this at a persistent
    path, and tests isolate it to a temp directory.
    """
    override = os.environ.get("TOTEM_USER_DB")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "totem" / "totem.db"


_FEATURES = "index_method,multiprocess_wal"


def connect(db_path: Path | None = None, project: str | None = None) -> turso.Connection:
    path = db_path or get_db_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    return _connect(str(path))


def _connect(path: str) -> turso.Connection:
    """Open a DB, serializing the first open so the shared WAL is created once.

    ``multiprocess_wal`` lets several agent processes share one project DB.
    Without it Turso takes an exclusive file lock per process and the second
    opener fails with "File is locked by another process". Creating the shared
    WAL coordination is itself racy across processes (magic mismatch / smaller
    than coordination file), so guard the open with an advisory lock. The lock
    is held only for the open call, not the connection's lifetime.
    """
    if fcntl is None:
        conn = turso.connect(path, experimental_features=_FEATURES)
    else:
        with open(path + ".lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                conn = turso.connect(path, experimental_features=_FEATURES)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    conn._totem_path = path
    return conn


@contextmanager
def db_connection(project: str | None = None):
    """Context manager: connect, init schema, auto-init agent config on first use, auto-close."""
    from pathlib import Path

    project_dir = Path(project) if project else get_git_root()
    if project_dir is None:
        project_dir = Path.cwd()

    totem_db = project_dir / ".totem" / "totem.db"
    db_is_new = not totem_db.exists()

    conn = connect(project=project)
    try:
        init_db(conn)
        if db_is_new:
            init_project(project_dir)
    except Exception:
        conn.close()
        raise

    try:
        yield conn
    finally:
        conn.close()


def _has_column(conn: turso.Connection, table: str, name: str) -> bool:
    try:
        row = conn.execute(
            f"SELECT 1 FROM pragma_table_info('{table}') WHERE name = '{name}'"
        ).fetchone()
        return row is not None
    except Exception:
        return False


def _schema_version(conn: turso.Connection) -> int:
    """Current schema version; legacy DBs are inferred from their columns."""
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is not None:
            return int(row[0])
    except Exception:
        pass
    # DBs created before the meta table: scope marks v3, otherwise v1
    return 3 if _has_column(conn, "memory_items", "scope") else 1


def _set_schema_version(conn: turso.Connection, version: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (str(version),),
    )


def init_db(conn: turso.Connection) -> None:
    """Create/migrate the schema, serialized for the first bootstrap.

    Every statement is idempotent (IF NOT EXISTS) and ``_migrate`` is atomic, so
    re-running the whole bootstrap after a Busy error is safe. The advisory lock
    is taken only while the schema is not yet current, so concurrent first runs
    (two agents in the same project) cannot race the shared-WAL setup or DDL;
    already-current opens skip it.
    """
    path = getattr(conn, "_totem_path", None)
    if fcntl is None or path is None:
        _init_db_retry(conn)
        return
    with open(path + ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            # Read the version only inside the lock: a pre-lock read can pin a
            # snapshot that another process's migration then makes stale.
            if _schema_version(conn) >= SCHEMA_VERSION:
                return
            _init_db_retry(conn)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _init_db_retry(conn: turso.Connection) -> None:
    deadline = time.monotonic() + 5.0
    while True:
        try:
            _init_db_once(conn)
            return
        except Exception as exc:
            if not _is_retryable_lock(exc) or time.monotonic() >= deadline:
                raise
            _safe_rollback(conn)
            time.sleep(0.05)


def _init_db_once(conn: turso.Connection) -> None:
    conn.executescript(CREATE_TABLE)
    conn.executescript(CREATE_FTS)
    conn.executescript(CREATE_CONFLICTS)
    conn.executescript(CREATE_HISTORY)
    conn.executescript(CREATE_CHECKS)
    conn.executescript(CREATE_EMBEDDINGS)
    conn.executescript(CREATE_FEEDBACK)
    conn.executescript(CREATE_RELATIONS)
    conn.executescript(CREATE_RELATIONS_INDEXES)
    conn.executescript(CREATE_ENTITIES)
    conn.executescript(CREATE_ALIASES)
    conn.executescript(CREATE_COVERAGE)
    conn.executescript(CREATE_PROVENANCE)
    conn.executescript(CREATE_ARGUMENTS)
    conn.executescript(CREATE_LOCATORS)
    conn.executescript(CREATE_LOCATORS_INDEXES)
    conn.executescript(CREATE_META)
    conn.executescript(CREATE_OPERATIONS)
    _migrate(conn)
    conn.commit()


def _is_retryable_lock(exc: Exception) -> bool:
    """True for contention errors worth retrying (Busy/locked/stale snapshot).

    Matches on the type name too: Turso raises a native ``BusySnapshot`` that the
    DB-API mapping does not expose, so it is not a ``DatabaseError`` subclass.
    """
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return (
        "busy" in name
        or "snapshot" in name
        or "busy" in msg
        or "locked" in msg
        or "snapshot" in msg
    )


def _safe_rollback(conn: turso.Connection) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def _begin_write(conn: turso.Connection, timeout_s: float = 5.0) -> None:
    """Begin a write transaction, waiting out cross-process lock contention.

    The Turso binding exposes no ``busy_timeout`` and maps its ``Busy`` error to
    ``OperationalError``; a stale snapshot (another process committed since this
    connection last read) surfaces as ``BusySnapshot`` -> ``DatabaseError``. Both
    are retried. Taking the write lock up front is what serializes
    read-then-write composites across processes.
    """
    deadline = time.monotonic() + timeout_s
    delay = 0.02
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except Exception as exc:
            if not _is_retryable_lock(exc) or time.monotonic() >= deadline:
                raise
            _safe_rollback(conn)
            time.sleep(delay)
            delay = min(delay * 2, 0.25)


@contextmanager
def transaction(conn: turso.Connection):
    """Run a block atomically; commit on success, roll back on any exception.

    Nested calls reuse the outer transaction, so composite operations (create +
    history + relation + status update) commit or fail as one unit. Low-level
    helpers never commit; the semantic operation owns the boundary.
    """
    if getattr(conn, "in_transaction", False):
        yield conn
        return
    _begin_write(conn)
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def atomic(fn):
    """Decorator: run a tool function inside one transaction (first arg is conn)."""
    import functools

    @functools.wraps(fn)
    def wrapper(conn, *args, **kwargs):
        with transaction(conn):
            return fn(conn, *args, **kwargs)

    return wrapper


def _columns(conn: turso.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r[1] for r in rows}


def _has_index(conn: turso.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _has_table(conn: turso.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _add_columns(
    conn: turso.Connection, table: str, columns: list[tuple[str, str]]
) -> None:
    """Add missing columns. Presence is checked so real failures surface."""
    existing = _columns(conn, table)
    for name, ddl in columns:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def _migrate_conflicts(conn: turso.Connection) -> None:
    """v2: resolved_at/resolution columns on conflicts."""
    _add_columns(
        conn,
        "conflicts",
        [("resolved_at", "resolved_at TEXT"), ("resolution", "resolution TEXT")],
    )


def _migrate_v3(conn: turso.Connection) -> None:
    """v3: verified_commit and scope columns on memory_items."""
    _add_columns(
        conn,
        "memory_items",
        [("verified_commit", "verified_commit TEXT"), ("scope", "scope TEXT")],
    )


def _migrate_epistemics(conn: turso.Connection) -> None:
    """v4: provenance and applicability columns."""
    _add_columns(
        conn,
        "memory_items",
        [("asserted_by", "asserted_by TEXT"), ("applicability", "applicability TEXT")],
    )


def _migrate_relations(conn: turso.Connection) -> None:
    """v5: dedupe relations, then add unique + lookup indexes."""
    conn.execute(
        "DELETE FROM memory_relations WHERE id NOT IN "
        "(SELECT MIN(id) FROM memory_relations GROUP BY from_id, to_id, kind)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS memory_relations_from ON memory_relations (from_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS memory_relations_to ON memory_relations (to_id)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS memory_relations_unique "
        "ON memory_relations (from_id, to_id, kind)"
    )


def _normalize_statement(statement: str) -> str:
    return " ".join((statement or "").lower().split())


def _migrate_history_audit(conn: turso.Connection) -> None:
    """v7: actor/session/source/commit/request_id on memory_history."""
    _add_columns(
        conn,
        "memory_history",
        [
            ("actor", "actor TEXT"),
            ("session", "session TEXT"),
            ("source", "source TEXT"),
            ("commit_sha", "commit_sha TEXT"),
            ("request_id", "request_id TEXT"),
        ],
    )


def _migrate_operations(conn: turso.Connection) -> None:
    """v8: idempotency operations table."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_operations ("
        "op_id TEXT PRIMARY KEY, result TEXT NOT NULL, created_at TEXT NOT NULL)"
    )


def _migrate_locators(conn: turso.Connection) -> None:
    """v9: locator identity is (path, subject); enforce it uniquely."""
    conn.execute(
        "DELETE FROM memory_locators WHERE rowid NOT IN "
        "(SELECT MIN(rowid) FROM memory_locators GROUP BY path, subject)"
    )
    conn.execute("DROP INDEX IF EXISTS memory_locators_path_subject")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS memory_locators_path_subject "
        "ON memory_locators (path, subject)"
    )


def _migrate_indexes(conn: turso.Connection) -> None:
    """v6: statement_normalized column + locator table, with backfill."""
    _add_columns(
        conn, "memory_items", [("statement_normalized", "statement_normalized TEXT")]
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS memory_locators ("
        "item_id TEXT NOT NULL, path TEXT NOT NULL, subject TEXT, symbol TEXT, "
        "PRIMARY KEY (item_id, path))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS memory_locators_path_subject "
        "ON memory_locators (path, subject)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS memory_locators_path_symbol "
        "ON memory_locators (path, symbol)"
    )
    for item_id, statement in conn.execute(
        "SELECT id, statement FROM memory_items"
    ).fetchall():
        conn.execute(
            "UPDATE memory_items SET statement_normalized = ? WHERE id = ?",
            (_normalize_statement(statement), item_id),
        )
    for item_id, meta_json in conn.execute(
        "SELECT id, metadata FROM memory_items "
        "WHERE type = 'implementation' AND status != 'deleted'"
    ).fetchall():
        try:
            meta = json.loads(meta_json) if meta_json else {}
        except ValueError:
            meta = {}
        path = meta.get("path")
        if path:
            conn.execute(
                "INSERT OR REPLACE INTO memory_locators (item_id, path, subject, symbol) "
                "VALUES (?, ?, ?, ?)",
                (item_id, path, meta.get("subject"), meta.get("symbol")),
            )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS memory_items_stmt_norm "
        "ON memory_items (statement_normalized)"
    )


_HISTORY_FIELDS = (
    "item_id", "event", "field", "old_value", "new_value", "reason", "actor",
    "session", "source", "commit_sha", "request_id", "timestamp", "state_hash",
)


def _canonical(obj) -> str:
    """Stable JSON used by every hash in this module."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _item_digest(conn: turso.Connection, item_id: str) -> str:
    """Digest of an item's stored row, or "" when it does not exist.

    Recorded on each history row so a direct ``UPDATE memory_items`` that never
    wrote history is detectable after the fact.
    """
    try:
        row = conn.execute(
            f"SELECT {ITEM_COLS} FROM memory_items WHERE id = ?", (item_id,)
        ).fetchone()
    except Exception:
        return ""
    if row is None:
        return ""
    payload = {name: row[i] for i, name in enumerate(COLUMNS)}
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _history_digest(entry: dict, prev_hash: str) -> str:
    payload = {**entry, "prev_hash": prev_hash}
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _migrate_checks_and_chain(conn: turso.Connection) -> None:
    """v10: evidence checks, plus a hash chain over memory_history."""
    _add_columns(
        conn,
        "memory_history",
        [
            ("prev_hash", "prev_hash TEXT"),
            ("hash", "hash TEXT"),
            ("state_hash", "state_hash TEXT"),
        ],
    )
    conn.executescript(CREATE_CHECKS)
    # Backfill the chain over existing rows, in insertion order. Legacy rows
    # have no recorded state digest, so state_hash stays NULL for them.
    columns = (
        "item_id, event, field, old_value, new_value, reason, actor, session, "
        "source, commit_sha, request_id, timestamp, state_hash"
    )
    rows = conn.execute(
        f"SELECT rowid, {columns}, hash FROM memory_history ORDER BY rowid"
    ).fetchall()
    prev = ""
    for row in rows:
        entry = {name: row[i + 1] for i, name in enumerate(_HISTORY_FIELDS)}
        if row[-1]:
            prev = row[-1]
            continue
        digest = _history_digest(entry, prev)
        conn.execute(
            "UPDATE memory_history SET prev_hash = ?, hash = ? WHERE rowid = ?",
            (prev, digest, row[0]),
        )
        prev = digest


def _migrate_retrieval_v2(conn: turso.Connection) -> None:
    """v11: persisted embeddings, feedback, and temporal validity."""
    _add_columns(
        conn,
        "memory_items",
        [("valid_from", "valid_from TEXT"), ("valid_to", "valid_to TEXT")],
    )
    conn.executescript(CREATE_EMBEDDINGS)
    conn.executescript(CREATE_FEEDBACK)


def _migrate_memory_os(conn: turso.Connection) -> None:
    """v12: access heat, bi-temporal relation edges, and entities."""
    _add_columns(
        conn,
        "memory_items",
        [
            ("access_count", "access_count INTEGER DEFAULT 0"),
            ("last_accessed_at", "last_accessed_at TEXT"),
        ],
    )
    _add_columns(
        conn,
        "memory_relations",
        [
            ("recorded_at", "recorded_at TEXT"),
            ("valid_from", "valid_from TEXT"),
            ("valid_to", "valid_to TEXT"),
            ("source_episode", "source_episode TEXT"),
        ],
    )
    conn.executescript(CREATE_ENTITIES)
    conn.execute(
        "UPDATE memory_relations SET recorded_at = created_at "
        "WHERE recorded_at IS NULL"
    )


def _migrate_provenance_v13(conn: turso.Connection) -> None:
    """v13: event time, aliases, coverage, and source provenance."""
    _add_columns(conn, "memory_items", [("event_time", "event_time TEXT")])
    conn.executescript(CREATE_ALIASES)
    conn.executescript(CREATE_COVERAGE)
    conn.executescript(CREATE_PROVENANCE)


def _migrate_arguments_v14(conn: turso.Connection) -> None:
    """v14: multi-premise argument chains."""
    conn.executescript(CREATE_ARGUMENTS)


MIGRATIONS = [
    (2, _migrate_conflicts),
    (3, _migrate_v3),
    (4, _migrate_epistemics),
    (5, _migrate_relations),
    (6, _migrate_indexes),
    (7, _migrate_history_audit),
    (8, _migrate_operations),
    (9, _migrate_locators),
    (10, _migrate_checks_and_chain),
    (11, _migrate_retrieval_v2),
    (12, _migrate_memory_os),
    (13, _migrate_provenance_v13),
    (14, _migrate_arguments_v14),
]


def _verify_migration(conn: turso.Connection, target: int) -> None:
    """Postcondition check; raises so a bad migration is never stamped."""
    if target == 2:
        missing = {"resolved_at", "resolution"} - _columns(conn, "conflicts")
    elif target == 3:
        missing = {"verified_commit", "scope"} - _columns(conn, "memory_items")
    elif target == 4:
        missing = {"asserted_by", "applicability"} - _columns(conn, "memory_items")
    elif target == 5:
        missing = (
            set()
            if _has_index(conn, "memory_relations_unique")
            else {"memory_relations_unique"}
        )
    elif target == 6:
        missing = set()
        if "statement_normalized" not in _columns(conn, "memory_items"):
            missing.add("statement_normalized")
        if not _has_index(conn, "memory_items_stmt_norm"):
            missing.add("memory_items_stmt_norm")
        if not _has_table(conn, "memory_locators"):
            missing.add("memory_locators")
    elif target == 7:
        missing = {
            "actor",
            "session",
            "source",
            "commit_sha",
            "request_id",
        } - _columns(conn, "memory_history")
    elif target == 8:
        missing = set() if _has_table(conn, "memory_operations") else {"memory_operations"}
    elif target == 9:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'memory_locators_path_subject'"
        ).fetchone()
        missing = (
            set()
            if row and "UNIQUE" in (row[0] or "").upper()
            else {"memory_locators_path_subject"}
        )
    elif target == 10:
        missing = {"prev_hash", "hash", "state_hash"} - _columns(
            conn, "memory_history"
        )
        if not _has_table(conn, "memory_checks"):
            missing.add("memory_checks")
        if not _has_index(conn, "memory_checks_item"):
            missing.add("memory_checks_item")
    elif target == 11:
        missing = {"valid_from", "valid_to"} - _columns(conn, "memory_items")
        if not _has_table(conn, "memory_embeddings"):
            missing.add("memory_embeddings")
        if not _has_table(conn, "memory_feedback"):
            missing.add("memory_feedback")
        if not _has_index(conn, "memory_embeddings_model"):
            missing.add("memory_embeddings_model")
        if not _has_index(conn, "memory_feedback_item"):
            missing.add("memory_feedback_item")
    elif target == 12:
        missing = {"access_count", "last_accessed_at"} - _columns(conn, "memory_items")
        missing |= {"recorded_at", "valid_from", "valid_to", "source_episode"} - _columns(
            conn, "memory_relations"
        )
        if not _has_table(conn, "memory_entities"):
            missing.add("memory_entities")
        if not _has_table(conn, "memory_entity_links"):
            missing.add("memory_entity_links")
    elif target == 13:
        missing = {"event_time"} - _columns(conn, "memory_items")
        for table in ("memory_aliases", "memory_coverage", "memory_provenance"):
            if not _has_table(conn, table):
                missing.add(table)
        for index in (
            "memory_aliases_normalized",
            "memory_aliases_item",
            "memory_coverage_lookup",
            "memory_coverage_fingerprint",
            "memory_provenance_item",
            "memory_provenance_source",
        ):
            if not _has_index(conn, index):
                missing.add(index)
    elif target == 14:
        missing = set()
        for table in (
            "memory_arguments", "memory_argument_premises",
            "memory_argument_history",
        ):
            if not _has_table(conn, table):
                missing.add(table)
        for index in (
            "memory_arguments_conclusion",
            "memory_argument_premises_premise",
        ):
            if not _has_index(conn, index):
                missing.add(index)
    else:
        missing = set()
    if missing:
        raise RuntimeError(
            f"migration v{target} postcondition failed: missing {sorted(missing)}"
        )


def _migrate(conn: turso.Connection) -> None:
    """Run ordered migrations under a write lock, atomically.

    Commits only after every migration and its postcondition pass; on any
    failure everything rolls back and the schema version is left unchanged, so
    the next run retries cleanly. A no-op when already current.
    """
    version = _schema_version(conn)
    if version >= SCHEMA_VERSION:
        return
    owns = not getattr(conn, "in_transaction", False)
    if owns:
        try:
            _begin_write(conn)  # cross-process write lock
        except Exception:
            conn.execute("BEGIN")
    try:
        for target, fn in MIGRATIONS:
            if version < target:
                fn(conn)
                _verify_migration(conn, target)
        _set_schema_version(conn, SCHEMA_VERSION)
    except BaseException:
        if owns:
            conn.rollback()
        raise
    if owns:
        conn.commit()


COLUMNS = [
    "id", "type", "title", "statement", "details", "tags", "status",
    "confidence", "importance", "evidence", "related_memory_ids",
    "created_at", "updated_at", "verified_at", "metadata",
    "schema_version", "verified_commit", "scope", "asserted_by", "applicability",
    "valid_from", "valid_to", "event_time",
]
COL_IDX = {name: i for i, name in enumerate(COLUMNS)}
# Explicit column list for SELECTs. NEVER use SELECT * on memory_items:
# fresh CREATE_TABLE puts `scope` mid-table while migrated DBs have it
# appended at the end, so positional reads with SELECT * misalign.
ITEM_COLS = ", ".join(COLUMNS)
ITEM_COLS_M = ", ".join(f"m.{c}" for c in COLUMNS)


def _row_to_item(row: tuple) -> MemoryItem:
    r = COL_IDX
    return MemoryItem(
        id=row[r["id"]],
        type=MemoryType(row[r["type"]]),
        title=row[r["title"]],
        statement=row[r["statement"]],
        details=row[r["details"]],
        tags=json.loads(row[r["tags"]]),
        status=MemoryStatus(row[r["status"]]),
        confidence=row[r["confidence"]],
        importance=row[r["importance"]],
        scope=row[r["scope"]],
        evidence=[Evidence.model_validate(e) for e in json.loads(row[r["evidence"]])],
        related_memory_ids=json.loads(row[r["related_memory_ids"]]),
        created_at=row[r["created_at"]],
        updated_at=row[r["updated_at"]],
        verified_at=row[r["verified_at"]],
        verified_commit=row[r["verified_commit"]],
        asserted_by=row[r["asserted_by"]],
        applicability=row[r["applicability"]],
        valid_from=row[r["valid_from"]],
        valid_to=row[r["valid_to"]],
        event_time=row[r["event_time"]],
        metadata=json.loads(row[r["metadata"]]) if row[r["metadata"]] else None,
    )


def insert_item(conn: turso.Connection, item: MemoryItem) -> None:
    conn.execute(
        """INSERT INTO memory_items
           (id, type, title, statement, statement_normalized, details, tags, status,
            confidence, importance, scope, evidence, related_memory_ids, created_at,
            updated_at, verified_at, verified_commit, metadata, schema_version,
            asserted_by, applicability, valid_from, valid_to, event_time)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            item.id,
            item.type.value,
            item.title,
            item.statement,
            _normalize_statement(item.statement),
            item.details,
            json.dumps(item.tags),
            item.status.value,
            item.confidence,
            item.importance,
            item.scope,
            json.dumps([e.model_dump(by_alias=True) for e in item.evidence]),
            json.dumps(item.related_memory_ids),
            item.created_at,
            item.updated_at,
            item.verified_at,
            item.verified_commit,
            json.dumps(item.metadata) if item.metadata else None,
            SCHEMA_VERSION,
            item.asserted_by,
            item.applicability,
            item.valid_from,
            item.valid_to,
            item.event_time,
        ),
    )


def insert_history(
    conn: turso.Connection,
    item_id: str,
    event: str,
    field: str | None = None,
    old_value: str | None = None,
    new_value: str | None = None,
    reason: str | None = None,
    actor: str | None = None,
    session: str | None = None,
    source: str | None = None,
    commit: str | None = None,
    request_id: str | None = None,
) -> None:
    """Append a hash-chained history event for the audit trail.

    Each row hashes the previous row's digest, so deleting or rewriting a row
    breaks every later link. ``state_hash`` snapshots the item row at event
    time, which makes an out-of-band ``UPDATE memory_items`` detectable too.
    """
    from datetime import datetime, timezone

    timestamp = datetime.now(timezone.utc).isoformat()
    state_hash = _item_digest(conn, item_id)
    entry = {
        "item_id": item_id,
        "event": event,
        "field": field,
        "old_value": old_value,
        "new_value": new_value,
        "reason": reason,
        "actor": actor,
        "session": session,
        "source": source,
        "commit_sha": commit,
        "request_id": request_id,
        "timestamp": timestamp,
        "state_hash": state_hash or None,
    }
    row = conn.execute(
        "SELECT hash FROM memory_history ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    prev = (row[0] if row and row[0] else "") or ""
    digest = _history_digest(entry, prev)
    conn.execute(
        """INSERT INTO memory_history
           (id, item_id, event, field, old_value, new_value, reason,
            actor, session, source, commit_sha, request_id, timestamp,
            prev_hash, hash, state_hash)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(uuid.uuid4()),
            item_id,
            event,
            field,
            old_value,
            new_value,
            reason,
            actor,
            session,
            source,
            commit,
            request_id,
            timestamp,
            prev,
            digest,
            state_hash or None,
        ),
    )


def verify_history(conn: turso.Connection) -> dict:
    """Recompute the memory_history hash chain and check current item state.

    Returns ``ok`` only when every link matches *and* the latest recorded
    state digest for each item matches its stored row.
    """
    columns = (
        "rowid, item_id, event, field, old_value, new_value, reason, actor, "
        "session, source, commit_sha, request_id, timestamp, state_hash, "
        "prev_hash, hash"
    )
    rows = conn.execute(
        f"SELECT {columns} FROM memory_history ORDER BY rowid"
    ).fetchall()
    prev = ""
    first_bad: int | None = None
    for row in rows:
        entry = {name: row[i + 1] for i, name in enumerate(_HISTORY_FIELDS)}
        expected = _history_digest(entry, prev)
        prev_hash = row[14] or ""
        digest = row[15] or ""
        if prev_hash != prev or digest != expected:
            first_bad = row[0]
            break
        prev = expected

    latest: dict[str, str] = {}
    for row in rows:
        state_hash = row[13]
        if state_hash:
            latest[row[1]] = state_hash
    mismatches: list[str] = []
    for item_id, state_hash in latest.items():
        if _item_digest(conn, item_id) != state_hash:
            mismatches.append(item_id)
    ok = first_bad is None and not mismatches
    reason = "chain intact" if ok else (
        "hash chain mismatch" if first_bad is not None
        else "item state does not match its last recorded digest"
    )
    return {
        "ok": ok,
        "rows": len(rows),
        "first_bad_id": first_bad,
        "state_mismatches": mismatches,
        "reason": reason,
    }


def rechain_history(conn: turso.Connection) -> dict:
    """Rebuild the history hash chain after an additive schema migration.

    The state digest covers the item columns, so adding a column changes the
    digest definition. This keeps every historical event and refreshes the
    latest state hash for each item, then rebuilds the chain links. It is an
    explicit repair, never an automatic migration.
    """
    columns = (
        "rowid, item_id, event, field, old_value, new_value, reason, actor, "
        "session, source, commit_sha, request_id, timestamp, state_hash, "
        "prev_hash, hash"
    )
    rows = conn.execute(
        f"SELECT {columns} FROM memory_history ORDER BY rowid"
    ).fetchall()
    latest: dict[str, int] = {}
    for row in rows:
        if row[13]:
            latest[row[1]] = row[0]
    prev = ""
    updated = 0
    for row in rows:
        entry = {name: row[i + 1] for i, name in enumerate(_HISTORY_FIELDS)}
        if latest.get(row[1]) == row[0]:
            entry["state_hash"] = _item_digest(conn, row[1]) or None
        digest = _history_digest(entry, prev)
        conn.execute(
            "UPDATE memory_history SET state_hash = ?, prev_hash = ?, hash = ? "
            "WHERE rowid = ?",
            (entry.get("state_hash"), prev, digest, row[0]),
        )
        prev = digest
        updated += 1
    conn.commit()
    return {"rows": updated, "items": len(latest)}


def get_meta(conn: turso.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except Exception:
        return None
    return row[0] if row else None


def set_meta(conn: turso.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
    )


def record_check(
    conn: turso.Connection,
    item_id: str,
    name: str,
    command: str | None,
    cwd: str | None,
    exit_code: int,
    output_hash: str | None = None,
    evidence_hash: str | None = None,
    commit: str | None = None,
    ran_at: str | None = None,
) -> dict:
    """Persist one observed check result for an item (never a model claim)."""
    from datetime import datetime, timezone

    check_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """INSERT INTO memory_checks
           (id, item_id, name, command, cwd, exit_code, output_hash,
            evidence_hash, commit_sha, ran_at, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            check_id, item_id, name, command, cwd, int(exit_code), output_hash,
            evidence_hash, commit, ran_at or now, now,
        ),
    )
    return {
        "id": check_id,
        "itemId": item_id,
        "name": name,
        "command": command,
        "cwd": cwd,
        "exitCode": int(exit_code),
        "outputHash": output_hash,
        "evidenceHash": evidence_hash,
        "commit": commit,
        "ranAt": ran_at or now,
    }


def get_check(conn: turso.Connection, check_id: str) -> dict | None:
    row = conn.execute(
        "SELECT id, item_id, name, command, cwd, exit_code, output_hash, "
        "evidence_hash, commit_sha, ran_at FROM memory_checks WHERE id = ?",
        (check_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row[0], "itemId": row[1], "name": row[2], "command": row[3],
        "cwd": row[4], "exitCode": row[5], "outputHash": row[6],
        "evidenceHash": row[7], "commit": row[8], "ranAt": row[9],
    }


def list_checks(conn: turso.Connection, item_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, item_id, name, command, cwd, exit_code, output_hash, "
        "evidence_hash, commit_sha, ran_at FROM memory_checks "
        "WHERE item_id = ? ORDER BY ran_at",
        (item_id,),
    ).fetchall()
    return [
        {
            "id": r[0], "itemId": r[1], "name": r[2], "command": r[3],
            "cwd": r[4], "exitCode": r[5], "outputHash": r[6],
            "evidenceHash": r[7], "commit": r[8], "ranAt": r[9],
        }
        for r in rows
    ]


def get_item(conn: turso.Connection, item_id: str) -> MemoryItem | None:
    row = conn.execute(
        f"SELECT {ITEM_COLS} FROM memory_items WHERE id = ? AND status != 'deleted'",
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_item(row)


def update_item_row(
    conn: turso.Connection,
    item_id: str,
    fields: dict[str, Any],
) -> None:
    if not fields:
        return
    if "statement" in fields:
        fields = {**fields, "statement_normalized": _normalize_statement(fields["statement"])}
    set_clauses = []
    values = []
    for key, val in fields.items():
        set_clauses.append(f"{key} = ?")
        values.append(val)
    values.append(item_id)
    conn.execute(
        f"UPDATE memory_items SET {', '.join(set_clauses)} WHERE id = ?",
        values,
    )


def soft_delete(conn: turso.Connection, item_id: str) -> None:
    from datetime import datetime, timezone

    update_item_row(
        conn,
        item_id,
        {
            "status": MemoryStatus.DELETED.value,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )


def list_items(
    conn: turso.Connection,
    type_: str | None = None,
    tags: list[str] | None = None,
    status: str | None = None,
    sort: str = "updated_at",
    limit: int = 50,
    include_children_tags: bool = False,
) -> list[MemoryItem]:
    if sort not in ("created_at", "updated_at", "importance"):
        sort = "updated_at"
    query = f"SELECT {ITEM_COLS} FROM memory_items WHERE status != 'deleted'"
    params: list[Any] = []
    if type_:
        query += " AND type = ?"
        params.append(type_)
    if status:
        query += " AND status = ?"
        params.append(status)
    if tags:
        if include_children_tags:
            # Expand tags to include children: auth → auth OR auth.% 
            conditions = []
            for tag in tags:
                conditions.append("json_each.value = ?")
                params.append(tag)
                conditions.append("json_each.value LIKE ?")
                params.append(f"{tag}.%")
            query += f" AND EXISTS (SELECT 1 FROM json_each(tags) WHERE {' OR '.join(conditions)})"
        else:
            placeholders = ",".join("?" for _ in tags)
            query += f" AND EXISTS (SELECT 1 FROM json_each(tags) WHERE json_each.value IN ({placeholders}))"
            params.extend(tags)
    query += f" ORDER BY {sort} DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(query, params).fetchall()
    return [_row_to_item(row) for row in rows]


_FTS_TOKEN_RE = re.compile(r"[\w.-]+")


def _sanitize_fts_query(query: str) -> str:
    """Strip FTS5 operator characters (: " ( ) * etc.) so user input can't break fts_match.
    Sane multi-word queries pass through unchanged (words joined by spaces)."""
    return " ".join(_FTS_TOKEN_RE.findall(query))


def _escape_fts_query(query: str) -> str:
    """Fully escaped form: every token becomes a quoted phrase, ANDed together."""
    tokens = _FTS_TOKEN_RE.findall(query)
    return " AND ".join(f'"{t}"' for t in tokens)


def search_fts(
    conn: turso.Connection,
    query: str,
    types: list[str] | None = None,
    tags: list[str] | None = None,
    include_stale: bool = False,
    limit: int = 20,
) -> list[MemoryItem]:
    sql = f"""
        SELECT {ITEM_COLS_M}, fts_score(m.title, m.statement, m.details, m.tags) AS score
        FROM memory_items m
        WHERE fts_match(m.title, m.statement, m.details, m.tags, ?)
          AND m.status != 'deleted'
    """
    params: list[Any] = [query]
    if not include_stale:
        sql += " AND m.status != 'potentially_stale'"
    if types:
        placeholders = ",".join("?" for _ in types)
        sql += f" AND m.type IN ({placeholders})"
        params.extend(types)
    if tags:
        tag_placeholders = ",".join("?" for _ in tags)
        sql += f" AND EXISTS (SELECT 1 FROM json_each(m.tags) WHERE json_each.value IN ({tag_placeholders}))"
        params.extend(tags)
    sql += " ORDER BY score DESC LIMIT ?"
    params.append(limit)
    sanitized = _sanitize_fts_query(query)
    if not sanitized:
        return []
    try:
        rows = conn.execute(sql, [sanitized] + params[1:]).fetchall()
    except Exception:
        escaped = _escape_fts_query(query)
        if not escaped or escaped == sanitized:
            raise
        rows = conn.execute(sql, [escaped] + params[1:]).fetchall()
    return [_row_to_item(row) for row in rows]


def get_overlapping_items(
    conn: turso.Connection,
    type_: str,
    path: str,
    start_line: int,
    end_line: int,
) -> list[MemoryItem]:
    """Find active items of the same type with overlapping evidence ranges."""
    rows = conn.execute(
        f"""SELECT {ITEM_COLS} FROM memory_items
           WHERE type = ? AND status = 'active' AND id != ''
           ORDER BY updated_at DESC""",
        (type_,),
    ).fetchall()
    results = []
    for row in rows:
        item = _row_to_item(row)
        for ev in item.evidence:
            if ev.path == path and ev.start_line <= end_line and ev.end_line >= start_line:
                results.append(item)
                break
    return results


CONFLICT_COLUMNS = [
    "id", "item_a", "item_b", "claim_a", "claim_b", "condition",
    "resolution_options", "recommended", "created_at",
]
CONFLICT_COL_IDX = {name: i for i, name in enumerate(CONFLICT_COLUMNS)}
# Explicit column list, safe prefix even on migrated DBs (resolved_at/resolution
# are appended at the end). NEVER use SELECT * on conflicts.
CONFLICT_COLS = ", ".join(CONFLICT_COLUMNS)


def insert_conflict(conn: turso.Connection, conflict: Conflict) -> None:
    """Persist a conflict to the conflicts table (§42)."""
    from datetime import datetime, timezone

    conn.execute(
        """INSERT INTO conflicts
           (id, item_a, item_b, claim_a, claim_b, condition,
            resolution_options, recommended, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(uuid.uuid4()),
            conflict.item_a,
            conflict.item_b,
            conflict.claim_a,
            conflict.claim_b,
            conflict.condition,
            json.dumps(conflict.resolution_options),
            conflict.recommended,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _conflict_from_row(row) -> Conflict:
    return Conflict(
        itemA=row[CONFLICT_COL_IDX["item_a"]],
        itemB=row[CONFLICT_COL_IDX["item_b"]],
        claimA=row[CONFLICT_COL_IDX["claim_a"]],
        claimB=row[CONFLICT_COL_IDX["claim_b"]],
        condition=row[CONFLICT_COL_IDX["condition"]],
        resolutionOptions=json.loads(row[CONFLICT_COL_IDX["resolution_options"]]),
        recommended=row[CONFLICT_COL_IDX["recommended"]],
    )


def get_conflicts_for_item(conn: turso.Connection, item_id: str) -> list[Conflict]:
    """Retrieve all conflicts involving a given item."""
    rows = conn.execute(
        f"SELECT {CONFLICT_COLS} FROM conflicts WHERE item_a = ? OR item_b = ?",
        (item_id, item_id),
    ).fetchall()
    return [_conflict_from_row(row) for row in rows]


def get_open_conflicts(conn: turso.Connection) -> list[Conflict]:
    """Unresolved conflicts: what the context compiler should surface."""
    rows = conn.execute(
        f"SELECT {CONFLICT_COLS} FROM conflicts WHERE resolved_at IS NULL"
    ).fetchall()
    return [_conflict_from_row(row) for row in rows]


def get_all_conflicts(conn: turso.Connection) -> list[Conflict]:
    """All stored conflicts, including resolved ones (audit/export)."""
    rows = conn.execute(f"SELECT {CONFLICT_COLS} FROM conflicts").fetchall()
    return [_conflict_from_row(row) for row in rows]


def resolve_conflict(
    conn: turso.Connection, conflict_id: str, resolution: str
) -> dict | None:
    """Mark a conflict as resolved (§45)."""
    from datetime import datetime, timezone

    row = conn.execute(
        "SELECT id FROM conflicts WHERE id = ?", (conflict_id,)
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE conflicts SET resolved_at = ?, resolution = ? WHERE id = ?",
        (datetime.now(timezone.utc).isoformat(), resolution, conflict_id),
    )
    return {"id": conflict_id, "resolution": resolution, "resolved": True}


def get_all_items(conn: turso.Connection) -> list[MemoryItem]:
    """Return all non-deleted memory items."""
    rows = conn.execute(
        f"SELECT {ITEM_COLS} FROM memory_items WHERE status != 'deleted'"
    ).fetchall()
    return [_row_to_item(row) for row in rows]


def import_items(conn: turso.Connection, items: list[dict]) -> dict:
    """Import memory items, skipping duplicates by ID (including soft-deleted rows).
    One bad item never aborts the import; it is counted as skipped."""
    imported = 0
    skipped = 0
    for item_dict in items:
        try:
            row = conn.execute(
                "SELECT id FROM memory_items WHERE id = ?",
                (item_dict["id"],),
            ).fetchone()
            if row is not None:
                skipped += 1
                continue
            item = MemoryItem.model_validate(item_dict)
            insert_item(conn, item)
            imported += 1
        except Exception:
            skipped += 1
    return {"imported": imported, "skipped": skipped}


def find_by_title(conn: turso.Connection, title: str) -> MemoryItem | None:
    """Find an active memory item by exact title match."""
    row = conn.execute(
        f"SELECT {ITEM_COLS} FROM memory_items WHERE title = ? AND status != 'deleted' LIMIT 1",
        (title,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_item(row)


def find_by_statement_normalized(
    conn: turso.Connection, statement: str
) -> MemoryItem | None:
    """Find a non-deleted item whose normalized statement matches (density dedup)."""
    row = conn.execute(
        f"SELECT {ITEM_COLS} FROM memory_items "
        "WHERE statement_normalized = ? AND status != 'deleted' LIMIT 1",
        (_normalize_statement(statement),),
    ).fetchone()
    return _row_to_item(row) if row is not None else None


def upsert_locator(
    conn: turso.Connection,
    item_id: str,
    path: str,
    subject: str | None = None,
    symbol: str | None = None,
) -> None:
    """Index an implementation memory by (path, subject) for O(1) lookup."""
    conn.execute(
        "INSERT INTO memory_locators (item_id, path, subject, symbol) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(item_id, path) DO UPDATE SET "
        "subject = excluded.subject, symbol = excluded.symbol",
        (item_id, path, subject, symbol),
    )


def find_locator_item(conn: turso.Connection, path: str, subject: str) -> str | None:
    """item_id for an implementation memory at (path, subject), or None."""
    row = conn.execute(
        "SELECT item_id FROM memory_locators WHERE path = ? AND subject = ? LIMIT 1",
        (path, subject),
    ).fetchone()
    return row[0] if row is not None else None


def find_locator_item_by_path(conn: turso.Connection, path: str) -> str | None:
    """item_id for the implementation memory at path (write path), or None."""
    row = conn.execute(
        "SELECT item_id FROM memory_locators WHERE path = ? LIMIT 1", (path,)
    ).fetchone()
    return row[0] if row is not None else None


def find_same_title_different_statement(
    conn: turso.Connection, title: str, statement: str, item_type: str, exclude_id: str
) -> list[MemoryItem]:
    """Find active items with same title but different statement (conceptual contradiction)."""
    rows = conn.execute(
        f"""SELECT {ITEM_COLS} FROM memory_items
           WHERE title = ? AND type = ? AND status = 'active'
           AND id != ? AND statement != ?""",
        (title, item_type, exclude_id, statement),
    ).fetchall()
    return [_row_to_item(row) for row in rows]


def list_task_items(conn: turso.Connection, limit: int = 10) -> list[MemoryItem]:
    """Find items with any tag starting with 'task:'."""
    rows = conn.execute(
        f"""SELECT {ITEM_COLS} FROM memory_items
           WHERE status != 'deleted'
           AND EXISTS (SELECT 1 FROM json_each(tags) WHERE json_each.value LIKE 'task:%')
           ORDER BY created_at DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [_row_to_item(row) for row in rows]


def list_command_items(conn: turso.Connection, limit: int = 20) -> list[MemoryItem]:
    """Find gotcha items with 'cmd:' tag prefix (command outcomes)."""
    rows = conn.execute(
        f"""SELECT {ITEM_COLS} FROM memory_items
           WHERE status != 'deleted' AND type = 'gotcha'
           AND EXISTS (SELECT 1 FROM json_each(tags) WHERE json_each.value LIKE 'cmd:%')
           ORDER BY created_at DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [_row_to_item(row) for row in rows]


def init_project(project_dir: Path) -> dict:
    """Initialize .totem/ directory, append agent config files, return status."""
    import shutil

    totem_dir = project_dir / ".totem"
    db_path = totem_dir / "totem.db"
    already_existed = db_path.exists()
    totem_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    init_db(conn)
    conn.close()

    agent_config_dir = Path(__file__).parent / "agent_config"
    copied = []

    if agent_config_dir.exists():
        agents_src = agent_config_dir / "AGENTS.md"
        skill_src = agent_config_dir / "SKILL.md"

        # opencode: append to ~/.config/opencode/AGENTS.md, create SKILL.md
        opencode_dir = Path.home() / ".config" / "opencode"
        if agents_src.exists():
            opencode_agents = opencode_dir / "AGENTS.md"
            opencode_dir.mkdir(parents=True, exist_ok=True)
            src_content = agents_src.read_text()
            if opencode_agents.exists():
                dst_content = opencode_agents.read_text()
                if "## totem Memory System" not in dst_content:
                    opencode_agents.write_text(dst_content.rstrip() + "\n\n" + src_content)
                    copied.append("opencode: AGENTS.md (appended)")
                else:
                    copied.append("opencode: AGENTS.md (already present)")
            else:
                shutil.copy2(agents_src, opencode_agents)
                copied.append("opencode: AGENTS.md (created)")
        if skill_src.exists():
            skills_dir = opencode_dir / "skills" / "totem"
            skills_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(skill_src, skills_dir / "SKILL.md")
            copied.append("opencode: skills/totem/SKILL.md")

        # Claude Code: append to project root AGENTS.md
        if agents_src.exists():
            claude_agents = project_dir / "AGENTS.md"
            src_content = agents_src.read_text()
            if claude_agents.exists():
                dst_content = claude_agents.read_text()
                if "## totem Memory System" not in dst_content:
                    claude_agents.write_text(dst_content.rstrip() + "\n\n" + src_content)
                    copied.append("claude: AGENTS.md (appended)")
                else:
                    copied.append("claude: AGENTS.md (already present)")
            else:
                shutil.copy2(agents_src, claude_agents)
                copied.append("claude: AGENTS.md (created)")

    return {
        "path": str(totem_dir),
        "db": str(db_path),
        "already_existed": already_existed,
        "agent_config_copied": copied or None,
    }


RELATION_KINDS = (
    "supersedes",
    "contradicts",
    "invalidates",
    "derived_from",
    "verified_by",
    "refines",
    "depends_on",
    "touches",
)


def _relation_reaches(
    conn: turso.Connection, start_id: str, target_id: str, kind: str, _seen: set | None = None
) -> bool:
    """True if following ``kind`` edges from start_id reaches target_id."""
    if _seen is None:
        _seen = set()
    if start_id == target_id:
        return True
    if start_id in _seen:
        return False
    _seen.add(start_id)
    rows = conn.execute(
        "SELECT to_id FROM memory_relations WHERE from_id = ? AND kind = ?",
        (start_id, kind),
    ).fetchall()
    return any(_relation_reaches(conn, r[0], target_id, kind, _seen) for r in rows)


def insert_relation(
    conn: turso.Connection,
    from_id: str,
    to_id: str,
    kind: str,
    valid_from: str | None = None,
    valid_to: str | None = None,
    source_episode: str | None = None,
    recorded_at: str | None = None,
) -> dict:
    """Create a typed relation between two memories.

    Idempotent for an existing (from, to, kind) triple. Rejects self-relations,
    dangling endpoints, and cycles for state-changing kinds (supersedes,
    invalidates). libSQL does not enforce foreign keys by default, so endpoints
    are validated here.
    """
    from datetime import datetime, timezone

    if kind not in RELATION_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(RELATION_KINDS)}")
    if from_id == to_id:
        raise ValueError("a memory cannot relate to itself")
    for endpoint in (from_id, to_id):
        row = conn.execute(
            "SELECT id FROM memory_items WHERE id = ? AND status != 'deleted'",
            (endpoint,),
        ).fetchone()
        if row is None:
            raise ValueError(f"relation endpoint not found: {endpoint}")
    existing = conn.execute(
        "SELECT id, from_id, to_id, kind, recorded_at, valid_from, valid_to, source_episode "
        "FROM memory_relations "
        "WHERE from_id = ? AND to_id = ? AND kind = ?",
        (from_id, to_id, kind),
    ).fetchone()
    if existing is not None:
        return {
            "id": existing[0],
            "from_id": existing[1],
            "to_id": existing[2],
            "kind": existing[3],
            "recorded_at": existing[4],
            "valid_from": existing[5],
            "valid_to": existing[6],
            "source_episode": existing[7],
        }
    if kind in ("supersedes", "invalidates") and _relation_reaches(conn, to_id, from_id, kind):
        raise ValueError(f"'{kind}' relation would create a cycle")
    relation_id = str(uuid.uuid4())
    now = recorded_at or datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memory_relations "
        "(id, from_id, to_id, kind, created_at, recorded_at, valid_from, valid_to, source_episode) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (relation_id, from_id, to_id, kind, now, now, valid_from, valid_to, source_episode),
    )
    return {
        "id": relation_id, "from_id": from_id, "to_id": to_id, "kind": kind,
        "recorded_at": now, "valid_from": valid_from, "valid_to": valid_to,
        "source_episode": source_episode,
    }


def _relation_from_row(row) -> dict:
    return {
        "id": row[0],
        "from_id": row[1],
        "to_id": row[2],
        "kind": row[3],
        "created_at": row[4],
        "recorded_at": row[5],
        "valid_from": row[6],
        "valid_to": row[7],
        "source_episode": row[8],
    }


def get_relations_for_item(conn: turso.Connection, item_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, from_id, to_id, kind, created_at, recorded_at, valid_from, valid_to, source_episode "
        "FROM memory_relations "
        "WHERE from_id = ? OR to_id = ?",
        (item_id, item_id),
    ).fetchall()
    return [_relation_from_row(r) for r in rows]


def get_relations_for_items(conn: turso.Connection, item_ids: list[str]) -> list[dict]:
    if not item_ids:
        return []
    placeholders = ", ".join("?" for _ in item_ids)
    rows = conn.execute(
        f"SELECT id, from_id, to_id, kind, created_at, recorded_at, valid_from, valid_to, source_episode "
        f"FROM memory_relations "
        f"WHERE from_id IN ({placeholders}) OR to_id IN ({placeholders})",
        (*item_ids, *item_ids),
    ).fetchall()
    return [_relation_from_row(r) for r in rows]


def get_all_relations(conn: turso.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, from_id, to_id, kind, created_at, recorded_at, valid_from, valid_to, source_episode "
        "FROM memory_relations"
    ).fetchall()
    return [_relation_from_row(r) for r in rows]


def upsert_entity(
    conn: turso.Connection,
    kind: str,
    name: str,
    metadata: dict | None = None,
) -> str:
    """Return the stable id of one named entity."""
    from datetime import datetime, timezone

    canonical = name.strip().lower()
    if not canonical:
        raise ValueError("entity name is required")
    row = conn.execute(
        "SELECT id FROM memory_entities WHERE kind = ? AND canonical = ?",
        (kind, canonical),
    ).fetchone()
    if row is not None:
        return row[0]
    entity_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memory_entities "
        "(id, kind, name, canonical, metadata, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (entity_id, kind, name.strip(), canonical, json.dumps(metadata or {}), now, now),
    )
    return entity_id


def link_entity(
    conn: turso.Connection,
    item_id: str,
    entity_id: str,
    relation: str = "about",
) -> None:
    """Link one memory to one entity, idempotently."""
    from datetime import datetime, timezone

    conn.execute(
        "INSERT OR IGNORE INTO memory_entity_links "
        "(item_id, entity_id, relation, created_at) VALUES (?, ?, ?, ?)",
        (item_id, entity_id, relation, datetime.now(timezone.utc).isoformat()),
    )


def get_entities_for_item(conn: turso.Connection, item_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT e.id, e.kind, e.name, l.relation "
        "FROM memory_entity_links l JOIN memory_entities e ON e.id = l.entity_id "
        "WHERE l.item_id = ? ORDER BY e.kind, e.name",
        (item_id,),
    ).fetchall()
    return [
        {"id": row[0], "kind": row[1], "name": row[2], "relation": row[3]}
        for row in rows
    ]


def get_items_for_entity(conn: turso.Connection, entity_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT item_id FROM memory_entity_links WHERE entity_id = ?",
        (entity_id,),
    ).fetchall()
    return [row[0] for row in rows]


def get_all_entities(conn: turso.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, kind, name FROM memory_entities ORDER BY kind, name"
    ).fetchall()
    return [{"id": row[0], "kind": row[1], "name": row[2]} for row in rows]


def add_alias(
    conn: turso.Connection,
    item_id: str,
    alias: str,
    source: str | None = None,
) -> dict | None:
    """Add one alias to an item; idempotent on normalized text."""
    text = (alias or "").strip()
    normalized = _normalize_statement(text)
    if not text or not normalized:
        return None
    existing = conn.execute(
        "SELECT id, item_id, alias, normalized, source, created_at "
        "FROM memory_aliases WHERE item_id = ? AND normalized = ?",
        (item_id, normalized),
    ).fetchone()
    if existing is not None:
        return {
            "id": existing[0], "itemId": existing[1], "alias": existing[2],
            "normalized": existing[3], "source": existing[4],
            "createdAt": existing[5],
        }
    alias_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memory_aliases "
        "(id, item_id, alias, normalized, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (alias_id, item_id, text, normalized, source, now),
    )
    return {
        "id": alias_id, "itemId": item_id, "alias": text,
        "normalized": normalized, "source": source, "createdAt": now,
    }


def get_aliases(conn: turso.Connection, item_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, item_id, alias, normalized, source, created_at "
        "FROM memory_aliases WHERE item_id = ? ORDER BY created_at",
        (item_id,),
    ).fetchall()
    return [
        {
            "id": row[0], "itemId": row[1], "alias": row[2],
            "normalized": row[3], "source": row[4], "createdAt": row[5],
        }
        for row in rows
    ]


def get_aliases_for_items(
    conn: turso.Connection, item_ids: list[str]
) -> dict[str, list[str]]:
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    rows = conn.execute(
        f"SELECT item_id, alias FROM memory_aliases "
        f"WHERE item_id IN ({placeholders}) ORDER BY created_at",
        item_ids,
    ).fetchall()
    out: dict[str, list[str]] = {}
    for item_id, alias in rows:
        out.setdefault(item_id, []).append(alias)
    return out


def add_provenance(
    conn: turso.Connection,
    item_id: str,
    source_kind: str,
    source_id: str,
    method: str,
    unit_id: str = "",
    evidence_hash: str | None = None,
    observed_at: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Record one auditable source for a memory; idempotent on its tuple."""
    now = datetime.now(timezone.utc).isoformat()
    existing = conn.execute(
        "SELECT id, item_id, source_kind, source_id, unit_id, method, "
        "evidence_hash, observed_at, recorded_at "
        "FROM memory_provenance WHERE item_id = ? AND source_kind = ? "
        "AND source_id = ? AND unit_id = ? AND method = ?",
        (item_id, source_kind, source_id, unit_id or "", method),
    ).fetchone()
    if existing is not None:
        return {
            "id": existing[0], "itemId": existing[1],
            "sourceKind": existing[2], "sourceId": existing[3],
            "unitId": existing[4], "method": existing[5],
            "evidenceHash": existing[6], "observedAt": existing[7],
            "recordedAt": existing[8],
        }
    provenance_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO memory_provenance "
        "(id, item_id, source_kind, source_id, unit_id, method, "
        "evidence_hash, observed_at, recorded_at, metadata) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            provenance_id, item_id, source_kind, source_id, unit_id or "",
            method, evidence_hash, observed_at, now,
            json.dumps(metadata) if metadata else None,
        ),
    )
    return {
        "id": provenance_id, "itemId": item_id,
        "sourceKind": source_kind, "sourceId": source_id,
        "unitId": unit_id or "", "method": method,
        "evidenceHash": evidence_hash, "observedAt": observed_at,
        "recordedAt": now,
    }


def get_provenance(conn: turso.Connection, item_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, item_id, source_kind, source_id, unit_id, method, "
        "evidence_hash, observed_at, recorded_at, metadata "
        "FROM memory_provenance WHERE item_id = ? ORDER BY recorded_at",
        (item_id,),
    ).fetchall()
    return [
        {
            "id": row[0], "itemId": row[1], "sourceKind": row[2],
            "sourceId": row[3], "unitId": row[4], "method": row[5],
            "evidenceHash": row[6], "observedAt": row[7],
            "recordedAt": row[8],
            "metadata": json.loads(row[9]) if row[9] else None,
        }
        for row in rows
    ]


def mark_coverage(
    conn: turso.Connection,
    source_kind: str,
    source_id: str,
    unit_id: str,
    fingerprint: str,
    extractor_version: str,
    metadata: dict | None = None,
) -> dict:
    """Record that one source unit was extracted at this fingerprint."""
    existing = conn.execute(
        "SELECT id, covered_at FROM memory_coverage "
        "WHERE source_kind = ? AND source_id = ? AND unit_id = ? "
        "AND fingerprint = ? AND extractor_version = ?",
        (source_kind, source_id, unit_id, fingerprint, extractor_version),
    ).fetchone()
    if existing is not None:
        return {
            "id": existing[0], "covered": True, "coveredAt": existing[1],
        }
    coverage_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memory_coverage "
        "(id, source_kind, source_id, unit_id, fingerprint, "
        "extractor_version, covered_at, metadata) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            coverage_id, source_kind, source_id, unit_id, fingerprint,
            extractor_version, now,
            json.dumps(metadata) if metadata else None,
        ),
    )
    return {"id": coverage_id, "covered": True, "coveredAt": now}


def coverage_status(
    conn: turso.Connection,
    source_kind: str,
    source_id: str,
    units: list[dict],
    extractor_version: str,
) -> dict:
    """Derive covered, changed, and uncovered units from the coverage ledger."""
    rows = conn.execute(
        "SELECT unit_id, fingerprint FROM memory_coverage "
        "WHERE source_kind = ? AND source_id = ? AND extractor_version = ?",
        (source_kind, source_id, extractor_version),
    ).fetchall()
    known = {(row[0], row[1]) for row in rows}
    by_unit: dict[str, set[str]] = {}
    for unit_id, fingerprint in known:
        by_unit.setdefault(unit_id, set()).add(fingerprint)
    covered: list[str] = []
    changed: list[str] = []
    uncovered: list[str] = []
    for unit in units:
        unit_id = str(unit.get("unit_id") or unit.get("unitId") or "")
        fingerprint = str(unit.get("fingerprint") or "")
        if not unit_id or not fingerprint:
            continue
        if (unit_id, fingerprint) in known:
            covered.append(unit_id)
        elif unit_id in by_unit:
            changed.append(unit_id)
        else:
            uncovered.append(unit_id)
    return {
        "sourceKind": source_kind,
        "sourceId": source_id,
        "extractorVersion": extractor_version,
        "covered": covered,
        "changed": changed,
        "uncovered": uncovered,
        "coveredCount": len(covered),
        "changedCount": len(changed),
        "uncoveredCount": len(uncovered),
    }


def reset_coverage(
    conn: turso.Connection, source_kind: str, source_id: str
) -> int:
    cursor = conn.execute(
        "DELETE FROM memory_coverage WHERE source_kind = ? AND source_id = ?",
        (source_kind, source_id),
    )
    return int(getattr(cursor, "rowcount", 0) or 0)


def get_history(conn: turso.Connection, item_id: str) -> list[dict]:
    """Immutable history events for one memory, oldest first."""
    rows = conn.execute(
        "SELECT id, item_id, event, field, old_value, new_value, reason, "
        "actor, session, source, commit_sha, request_id, timestamp "
        "FROM memory_history WHERE item_id = ? ORDER BY timestamp, id",
        (item_id,),
    ).fetchall()
    return [
        {
            "id": r[0],
            "item_id": r[1],
            "event": r[2],
            "field": r[3],
            "old_value": r[4],
            "new_value": r[5],
            "reason": r[6],
            "actor": r[7],
            "session": r[8],
            "source": r[9],
            "commit": r[10],
            "request_id": r[11],
            "timestamp": r[12],
        }
        for r in rows
    ]


def get_embedding(conn: turso.Connection, item_id: str, model: str) -> dict | None:
    row = conn.execute(
        "SELECT model, dim, vector, content_hash, updated_at "
        "FROM memory_embeddings WHERE item_id = ? AND model = ?",
        (item_id, model),
    ).fetchone()
    if row is None:
        return None
    return {
        "model": row[0],
        "dim": row[1],
        "vector": json.loads(row[2]),
        "contentHash": row[3],
        "updatedAt": row[4],
    }


def get_embeddings(conn: turso.Connection, model: str) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT item_id, dim, vector, content_hash, updated_at "
        "FROM memory_embeddings WHERE model = ?",
        (model,),
    ).fetchall()
    return {
        row[0]: {
            "dim": row[1],
            "vector": json.loads(row[2]),
            "contentHash": row[3],
            "updatedAt": row[4],
        }
        for row in rows
    }


def upsert_embedding(
    conn: turso.Connection,
    item_id: str,
    model: str,
    dim: int,
    vector: list[float],
    content_hash: str,
) -> None:
    from datetime import datetime, timezone

    conn.execute(
        "INSERT INTO memory_embeddings "
        "(item_id, model, dim, vector, content_hash, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(item_id) DO UPDATE SET "
        "model = excluded.model, dim = excluded.dim, vector = excluded.vector, "
        "content_hash = excluded.content_hash, updated_at = excluded.updated_at",
        (
            item_id, model, int(dim), json.dumps(vector),
            content_hash, datetime.now(timezone.utc).isoformat(),
        ),
    )


def delete_embedding(conn: turso.Connection, item_id: str) -> None:
    conn.execute("DELETE FROM memory_embeddings WHERE item_id = ?", (item_id,))


FEEDBACK_SIGNALS = ("useful", "wrong", "irrelevant", "verified", "stale")


def record_feedback(
    conn: turso.Connection,
    item_id: str,
    signal: str,
    query: str | None = None,
    tags: list[str] | None = None,
    weight: float = 1.0,
) -> dict:
    from datetime import datetime, timezone

    if signal not in FEEDBACK_SIGNALS:
        raise ValueError(f"signal must be one of: {', '.join(FEEDBACK_SIGNALS)}")
    if not (0.0 <= weight <= 10.0):
        raise ValueError("weight must be in [0, 10]")
    feedback_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO memory_feedback "
        "(id, item_id, signal, query, tags, weight, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            feedback_id, item_id, signal, query,
            json.dumps(tags) if tags else None, float(weight), now,
        ),
    )
    return {
        "id": feedback_id,
        "itemId": item_id,
        "signal": signal,
        "query": query,
        "tags": tags or [],
        "weight": float(weight),
        "createdAt": now,
    }


def list_feedback(
    conn: turso.Connection,
    item_id: str | None = None,
    limit: int = 200,
) -> list[dict]:
    if item_id:
        rows = conn.execute(
            "SELECT id, item_id, signal, query, tags, weight, created_at "
            "FROM memory_feedback WHERE item_id = ? ORDER BY created_at DESC LIMIT ?",
            (item_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, item_id, signal, query, tags, weight, created_at "
            "FROM memory_feedback ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "id": r[0], "itemId": r[1], "signal": r[2], "query": r[3],
            "tags": json.loads(r[4]) if r[4] else [],
            "weight": r[5], "createdAt": r[6],
        }
        for r in rows
    ]


def get_operation(conn: turso.Connection, op_id: str) -> dict | None:
    """Stored result for an idempotent operation, or None."""
    row = conn.execute(
        "SELECT result FROM memory_operations WHERE op_id = ?", (op_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except ValueError:
        return None


def put_operation(conn: turso.Connection, op_id: str, result) -> None:
    """Record an operation's result so a replay returns it instead of redoing."""
    from datetime import datetime, timezone

    conn.execute(
        "INSERT OR REPLACE INTO memory_operations (op_id, result, created_at) "
        "VALUES (?, ?, ?)",
        (op_id, json.dumps(result, default=str), datetime.now(timezone.utc).isoformat()),
    )
