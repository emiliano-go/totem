"""Pydantic models for totem memory items."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

# Single source of truth for the on-disk schema. ``db`` imports this constant;
# keeping a second copy here silently diverged (8 vs 9) and made every model
# instance claim a schema it was not stored under.
SCHEMA_VERSION = 14

# Hard resource limits: an agent must not be able to persist an unbounded blob.
LIMITS = {
    "title": 500,
    "statement": 20_000,
    "details": 100_000,
    "tags": 50,
    "tag_len": 100,
    "metadata_bytes": 64_000,
    "evidence": 50,
    "import_bytes": 50_000_000,
}


class MemoryType(str, Enum):
    DECISION = "decision"
    INVARIANT = "invariant"
    GOTCHA = "gotcha"
    REJECTED_IDEA = "rejected_idea"
    ASSUMPTION = "assumption"
    OPEN_QUESTION = "open_question"
    AMBIGUITY = "ambiguity"
    CONTRACT = "contract"
    CONSTRAINT = "constraint"
    HYPOTHESIS = "hypothesis"
    OBSERVATION = "observation"
    BUG = "bug"
    ARCHITECTURE = "architecture"
    IMPLEMENTATION = "implementation"


class MemoryStatus(str, Enum):
    ACTIVE = "active"
    POTENTIALLY_STALE = "potentially_stale"
    INVALIDATED = "invalidated"
    DELETED = "deleted"
    RESOLVED = "resolved"
    SUPERSEDED = "superseded"


class AssertedBy(str, Enum):
    """Who/what established a claim; drives the default confidence."""

    USER = "user"
    TEST = "test"
    SOURCE = "source"
    GIT = "git"
    DOC = "doc"
    RUNTIME = "runtime"
    AGENT = "agent"


class Applicability(str, Enum):
    """Whether a (possibly still true) claim still applies now."""

    CURRENT = "current"
    LEGACY = "legacy"
    DEPRECATED = "deprecated"
    PLANNED = "planned"


SCOPE_KINDS = ("user", "project", "path", "task")

# Provenance -> default confidence (used when the caller does not pass one).
# This is who asserted the claim, NOT whether it is verified. Only an explicit
# confidence or corroborating evidence reaches the top of the range.
CONFIDENCE_BY_SOURCE = {
    "user": 0.9,
    "test": 0.95,
    "source": 0.9,
    "git": 0.9,
    "doc": 0.9,
    "runtime": 0.7,
    "agent": 0.6,
}


def default_confidence(asserted_by: str | None) -> float:
    return CONFIDENCE_BY_SOURCE.get((asserted_by or "agent").lower(), 0.6)


def scope_kind(scope: str | None) -> str:
    """Scope kind for scoring/grouping; tolerates legacy raw strings."""
    if not scope:
        return "project"
    text = scope.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict) and data.get("kind") in SCOPE_KINDS:
                return data["kind"]
        except ValueError:
            pass
    return text if text in SCOPE_KINDS else "project"


class EvidenceKind(str, Enum):
    SOURCE = "source"
    TEST = "test"
    DOC = "doc"
    CONFIG = "config"
    GIT = "git"
    USER = "user"
    RUNTIME = "runtime"
    AGENT = "agent"


class Evidence(BaseModel):
    path: str
    start_line: int = Field(alias="startLine")
    end_line: int = Field(alias="endLine")
    content_hash: str = Field(alias="contentHash")
    kind: EvidenceKind = EvidenceKind.SOURCE
    commit: str | None = None
    captured_at: str = Field(alias="capturedAt")
    symbol: str | None = None
    symbol_hash: str | None = Field(default=None, alias="symbolHash")
    blob_hash: str | None = Field(default=None, alias="blobHash")

    model_config = {"populate_by_name": True}

    @field_validator("path")
    @classmethod
    def _reject_traversal(cls, value: str) -> str:
        if not value or "\0" in value:
            msg = "evidence path must be a non-empty string without NUL bytes"
            raise ValueError(msg)
        if ".." in value.replace("\\", "/").split("/"):
            msg = "evidence path may not contain '..'"
            raise ValueError(msg)
        return value


# Bug state machine: open → confirmed → fixed → verified
_BUG_TRANSITIONS = {
    "open": {"confirmed"},
    "confirmed": {"fixed"},
    "fixed": {"verified"},
    "verified": set(),
}

# Memory lifecycle: active <-> potentially_stale -> {invalidated, superseded,
# resolved} -> deleted. Terminal states (invalidated/superseded/resolved) may
# only be deleted; deleted is final.
_STATUS_TRANSITIONS = {
    MemoryStatus.ACTIVE: {
        MemoryStatus.POTENTIALLY_STALE,
        MemoryStatus.INVALIDATED,
        MemoryStatus.SUPERSEDED,
        MemoryStatus.RESOLVED,
        MemoryStatus.DELETED,
    },
    MemoryStatus.POTENTIALLY_STALE: {
        MemoryStatus.ACTIVE,
        MemoryStatus.INVALIDATED,
        MemoryStatus.SUPERSEDED,
        MemoryStatus.RESOLVED,
        MemoryStatus.DELETED,
    },
    MemoryStatus.INVALIDATED: {MemoryStatus.DELETED},
    MemoryStatus.SUPERSEDED: {MemoryStatus.DELETED},
    MemoryStatus.RESOLVED: {MemoryStatus.DELETED},
    MemoryStatus.DELETED: set(),
}


def validate_status_transition(old: MemoryStatus, new: MemoryStatus) -> None:
    """Reject illegal memory lifecycle transitions."""
    if old == new:
        return
    if new not in _STATUS_TRANSITIONS.get(old, set()):
        msg = f"status transition '{old.value}' -> '{new.value}' is not allowed"
        raise ValueError(msg)


class MemoryItem(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    type: MemoryType
    title: str
    statement: str
    details: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: MemoryStatus = MemoryStatus.ACTIVE
    confidence: float = Field(ge=0.0, le=1.0, default=0.6)
    importance: float = Field(ge=0.0, le=1.0, default=0.5)
    scope: str | None = None
    asserted_by: str | None = Field(default=None, alias="assertedBy")
    applicability: str | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    related_memory_ids: list[str] = Field(
        default_factory=list, alias="relatedMemoryIds"
    )
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        alias="createdAt",
    )
    updated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        alias="updatedAt",
    )
    verified_at: str | None = Field(default=None, alias="verifiedAt")
    verified_commit: str | None = Field(default=None, alias="verifiedCommit")
    valid_from: str | None = Field(default=None, alias="validFrom")
    valid_to: str | None = Field(default=None, alias="validTo")
    event_time: str | None = Field(default=None, alias="eventTime")
    schema_version: int = Field(default=SCHEMA_VERSION, alias="schemaVersion")
    metadata: dict[str, Any] | None = None

    model_config = {"populate_by_name": True}

    @model_validator(mode="after")
    def _validate_validity_window(self) -> "MemoryItem":
        if self.valid_from and self.valid_to:
            try:
                start = datetime.fromisoformat(self.valid_from.replace("Z", "+00:00"))
                end = datetime.fromisoformat(self.valid_to.replace("Z", "+00:00"))
            except ValueError as exc:
                msg = f"valid_from/valid_to must be ISO timestamps: {exc}"
                raise ValueError(msg) from exc
            if end <= start:
                msg = "valid_to must be later than valid_from"
                raise ValueError(msg)
        return self

    @field_validator("event_time")
    @classmethod
    def _validate_event_time(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        try:
            datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            msg = f"event_time must be an ISO timestamp: {exc}"
            raise ValueError(msg) from exc
        return str(value)

    @model_validator(mode="after")
    def _validate_type_specific_metadata(self) -> MemoryItem:
        meta = self.metadata or {}
        if self.type == MemoryType.INVARIANT:
            if "verificationMethod" not in meta:
                msg = "Invariant items require 'verificationMethod' in metadata"
                raise ValueError(msg)
            if "condition" not in meta:
                msg = "Invariant items require 'condition' in metadata"
                raise ValueError(msg)
        elif self.type == MemoryType.DECISION:
            if "rationale" not in meta:
                meta["rationale"] = "see statement"
        elif self.type == MemoryType.REJECTED_IDEA:
            if "proposal" not in meta:
                msg = "Rejected idea items require 'proposal' in metadata"
                raise ValueError(msg)
            if "reasonRejected" not in meta:
                msg = "Rejected idea items require 'reasonRejected' in metadata"
                raise ValueError(msg)
        elif self.type == MemoryType.ASSUMPTION:
            if "claimCategory" not in meta:
                msg = "Assumption items require 'claimCategory' in metadata (fact/assumption/hypothesis/guarantee)"
                raise ValueError(msg)
            if meta["claimCategory"] not in ("fact", "assumption", "hypothesis", "guarantee"):
                msg = "claimCategory must be one of: fact, assumption, hypothesis, guarantee"
                raise ValueError(msg)
            if "basis" not in meta:
                msg = "Assumption items require 'basis' in metadata (what establishes this claim)"
                raise ValueError(msg)
        elif self.type == MemoryType.OPEN_QUESTION:
            if "question" not in meta:
                msg = "Open question items require 'question' in metadata"
                raise ValueError(msg)
            if "impact" not in meta:
                msg = "Open question items require 'impact' in metadata (low/medium/high/critical)"
                raise ValueError(msg)
            if meta["impact"] not in ("low", "medium", "high", "critical"):
                msg = "impact must be one of: low, medium, high, critical"
                raise ValueError(msg)
            if "blocking" not in meta:
                msg = "Open question items require 'blocking' in metadata (boolean)"
                raise ValueError(msg)
        elif self.type == MemoryType.AMBIGUITY:
            if "question" not in meta:
                msg = "Ambiguity items require 'question' in metadata"
                raise ValueError(msg)
            if "interpretations" not in meta:
                msg = "Ambiguity items require 'interpretations' in metadata (list of {id, description})"
                raise ValueError(msg)
            if "impact" not in meta:
                msg = "Ambiguity items require 'impact' in metadata (low/medium/high/critical)"
                raise ValueError(msg)
            if meta["impact"] not in ("low", "medium", "high", "critical"):
                msg = "impact must be one of: low, medium, high, critical"
                raise ValueError(msg)
        elif self.type == MemoryType.CONTRACT:
            if "subject" not in meta:
                msg = "Contract items require 'subject' in metadata"
                raise ValueError(msg)
        elif self.type == MemoryType.CONSTRAINT:
            if "constraint" not in meta:
                msg = "Constraint items require 'constraint' in metadata"
                raise ValueError(msg)
        elif self.type == MemoryType.HYPOTHESIS:
            if "hypothesis" not in meta:
                msg = "Hypothesis items require 'hypothesis' in metadata"
                raise ValueError(msg)
        elif self.type == MemoryType.OBSERVATION:
            if "observation" not in meta:
                msg = "Observation items require 'observation' in metadata"
                raise ValueError(msg)
        elif self.type == MemoryType.BUG:
            if "symptom" not in meta:
                msg = "Bug items require 'symptom' in metadata"
                raise ValueError(msg)
            if "severity" not in meta:
                msg = "Bug items require 'severity' in metadata (low/medium/high/critical)"
                raise ValueError(msg)
            if meta["severity"] not in ("low", "medium", "high", "critical"):
                msg = "severity must be one of: low, medium, high, critical"
                raise ValueError(msg)
            if "state" not in meta:
                msg = "Bug items require 'state' in metadata (open/confirmed/fixed/verified)"
                raise ValueError(msg)
            if meta["state"] not in ("open", "confirmed", "fixed", "verified"):
                msg = "state must be one of: open, confirmed, fixed, verified"
                raise ValueError(msg)
        elif self.type == MemoryType.ARCHITECTURE:
            if "component" not in meta:
                msg = "Architecture items require 'component' in metadata"
                raise ValueError(msg)
            if "responsibility" not in meta:
                msg = "Architecture items require 'responsibility' in metadata"
                raise ValueError(msg)
        elif self.type == MemoryType.IMPLEMENTATION:
            if "subject" not in meta:
                msg = "Implementation items require 'subject' in metadata"
                raise ValueError(msg)
            if "kind" not in meta:
                msg = "Implementation items require 'kind' in metadata (api/function/module/type/config/schema)"
                raise ValueError(msg)
            if meta["kind"] not in ("api", "function", "module", "type", "config", "schema"):
                msg = "kind must be one of: api, function, module, type, config, schema"
                raise ValueError(msg)
            if "path" not in meta:
                msg = "Implementation items require 'path' in metadata"
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_limits(self) -> MemoryItem:
        if len(self.title) > LIMITS["title"]:
            msg = f"title exceeds {LIMITS['title']} characters"
            raise ValueError(msg)
        if len(self.statement) > LIMITS["statement"]:
            msg = f"statement exceeds {LIMITS['statement']} characters"
            raise ValueError(msg)
        if self.details and len(self.details) > LIMITS["details"]:
            msg = f"details exceeds {LIMITS['details']} characters"
            raise ValueError(msg)
        if len(self.tags) > LIMITS["tags"]:
            msg = f"too many tags ({len(self.tags)} > {LIMITS['tags']})"
            raise ValueError(msg)
        for tag in self.tags:
            if len(tag) > LIMITS["tag_len"]:
                msg = f"tag exceeds {LIMITS['tag_len']} characters: {tag[:40]}"
                raise ValueError(msg)
        if self.metadata is not None and len(json.dumps(self.metadata)) > LIMITS["metadata_bytes"]:
            msg = f"metadata exceeds {LIMITS['metadata_bytes']} bytes"
            raise ValueError(msg)
        if len(self.evidence) > LIMITS["evidence"]:
            msg = f"too many evidence entries ({len(self.evidence)} > {LIMITS['evidence']})"
            raise ValueError(msg)
        return self


class Conflict(BaseModel):
    item_a: str = Field(alias="itemA")
    item_b: str = Field(alias="itemB")
    claim_a: str = Field(alias="claimA")
    claim_b: str = Field(alias="claimB")
    condition: str
    resolution_options: list[str] = Field(alias="resolutionOptions")
    recommended: str | None = None
    resolved_at: str | None = Field(default=None, alias="resolvedAt")
    resolution: str | None = None

    model_config = {"populate_by_name": True}
