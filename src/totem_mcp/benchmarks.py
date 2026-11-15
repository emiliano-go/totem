"""Compatibility adapter for the one deterministic evaluator.

The title-level benchmark predated ``eval_bench``. Keep the CLI entry point
working by resolving titles to ids and delegating to the context evaluator,
so there is one metric implementation and one promotion gate.
"""

from __future__ import annotations

from pathlib import Path

import turso

from .context import engineering_context
from .eval_bench import Case, evaluate


def load_cases(path: str | Path) -> list[dict]:
    """Load raw cases so title expectations survive adapter normalization."""
    import json

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(cases, list) or not cases:
        raise ValueError("benchmark file must contain a non-empty cases list")
    return cases


def run_cases(
    conn: turso.Connection,
    cases: list[dict],
    k: int = 5,
) -> dict:
    """Score cases through ``engineering_context``.

    ``Case`` objects are accepted directly; legacy dictionaries are converted.
    ``expect_titles`` is resolved to stored ids before scoring.
    """
    normalized: list[Case] = []
    for raw in cases:
        if isinstance(raw, Case):
            normalized.append(raw)
            continue
        data = dict(raw)
        if "task" not in data and "query" in data:
            data["task"] = data["query"]
        if data.get("abstain") is True:
            data["kind"] = "abstention"
        case = Case.from_dict(data)
        titles = [str(value) for value in raw.get("expect") or []]
        if titles and not case.expected:
            resolved = []
            for title in titles:
                row = conn.execute(
                    "SELECT id FROM memory_items WHERE title LIKE ? "
                    "AND status != 'deleted' ORDER BY length(title) LIMIT 1",
                    (f"%{title}%",),
                ).fetchone()
                if row:
                    resolved.append(row[0])
            # An unresolved title is a failed case, not a free recall point.
            case.expected = resolved or ["__unresolved_expect_title__"]
        normalized.append(case)

    return evaluate(
        normalized,
        lambda case: engineering_context(
            conn,
            tags=case.tags,
            task=case.task or None,
            paths=case.paths or None,
            as_of=case.as_of,
            include_expired=case.include_expired,
            include_user=False,
        ),
        k=k,
    )
