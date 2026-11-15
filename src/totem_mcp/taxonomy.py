"""Shared memory taxonomy and path admission rules.

These functions are deliberately pure: quality, retrieval, context, and
maintenance must agree on what counts as operational, derived, curated, or
excluded. Keeping a second copy in a tool module caused drift.
"""

from __future__ import annotations

from pathlib import Path

from .models import MemoryItem

EXCLUDED_ROLLUP_PARTS = {
    ".git", ".pr-worktrees", "worktrees", "node_modules", ".venv", "venv",
    "dist", "build", "target", ".next", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "coverage", ".benchmarks",
}


def is_file_state(item) -> bool:
    metadata = getattr(item, "metadata", None) or {}
    if metadata.get("fileKind") == "file_tldr":
        return True
    item_type = getattr(getattr(item, "type", None), "value", "")
    return (
        item_type == "implementation"
        and str(getattr(item, "title", "")).startswith("File:")
        and str(getattr(item, "statement", "")).startswith(
            ("Read ", "Patched ", "Changed ")
        )
    )


def memory_class(
    type_value: str,
    metadata: dict | None = None,
    *,
    file_state: bool = False,
) -> str:
    """One of operational, episodic, procedural, core, semantic."""
    if file_state:
        return "operational"
    metadata = metadata or {}
    explicit = str(metadata.get("memoryClass") or "").strip().lower()
    if explicit in {"operational", "episodic", "procedural", "core", "semantic"}:
        return explicit
    kind = str(metadata.get("kind") or "").lower()
    if metadata.get("fileKind") == "file_tldr" or kind == "file_tldr":
        return "operational"
    if kind == "session_summary":
        return "episodic"
    if kind == "workflow":
        return "procedural"
    if kind in ("core_profile", "profile"):
        return "core"
    return "semantic"


def provenance_tier(item) -> str:
    """One of operational, derived, curated, verified."""
    metadata = getattr(item, "metadata", None) or {}
    if is_file_state(item):
        return "operational"
    if getattr(item, "verified_at", None):
        return "verified"
    explicit = str(metadata.get("provenanceTier") or "").strip().lower()
    if explicit in {"operational", "derived", "curated", "verified"}:
        return explicit
    if metadata.get("generated") is True or metadata.get("kind") in (
        "module_summary", "project_summary", "session_summary",
    ):
        return "derived"
    return "curated"


def is_temp_path(path: str) -> bool:
    parts = Path(str(path)).parts
    return any(part in EXCLUDED_ROLLUP_PARTS for part in parts)


def under_prefix(path: str, prefix: str) -> bool:
    prefix = str(prefix or "").strip("/")
    if prefix in ("", "."):
        return True
    return path == prefix or path.startswith(prefix + "/")


def entity_candidates(metadata: dict | None) -> list[tuple[str, str]]:
    """Source entities for one memory, with path and symbol hygiene."""
    from .file_summary import _LANGUAGES

    metadata = metadata or {}
    found: list[tuple[str, str]] = []
    path = metadata.get("path")
    if path and not is_temp_path(str(path)):
        found.append(("file", str(path)))

    symbols = metadata.get("symbols") or []
    language = str(metadata.get("language") or "").lower()
    code_language = language in {
        "python", "javascript", "typescript", "shell", "rust", "go",
        "java", "c", "cpp", "csharp", "ruby", "php",
    }
    for symbol in symbols:
        if not isinstance(symbol, dict):
            continue
        kind = str(symbol.get("kind") or "").lower()
        name = str(symbol.get("name") or "").strip()
        if not code_language or kind in {"heading", "key"}:
            continue
        if kind not in {
            "function", "class", "constant", "export", "method", "type",
            "interface", "struct", "enum", "variable",
        }:
            continue
        if len(name) < 3 or len(name.split()) > 2:
            continue
        found.append(("symbol", name))

    subject = metadata.get("subject")
    if subject and metadata.get("fileKind") != "file_tldr":
        text = str(subject)
        if "/" in text or "\\" in text or Path(text).suffix:
            if not is_temp_path(text):
                found.append(("file", text))
        elif len(text) >= 3 and len(text.split()) <= 2:
            found.append(("symbol", text))

    component = metadata.get("component")
    if component and not str(component).startswith("rollup:"):
        found.append(("component", str(component)))

    for tag in metadata.get("tags") or []:
        text = str(tag)
        for prefix, kind in (
            ("path:", "file"), ("symbol:", "symbol"), ("rule:", "rule"),
            ("pr:", "pull_request"), ("package:", "package"),
            ("architecture:", "component"),
        ):
            if text.startswith(prefix) and text[len(prefix):].strip():
                value = text[len(prefix):].strip()
                if kind == "file" and is_temp_path(value):
                    continue
                found.append((kind, value))
    return list(dict.fromkeys(found))
