from __future__ import annotations

import pytest

from totem_mcp.tools import memory_argument, memory_create
from totem_mcp.retrieval import build_candidates


def _decision(conn, title, statement):
    return memory_create(
        conn, type="decision", title=title, statement=statement,
        tags=["arg"], metadata={"rationale": "test"},
    )


def test_create_and_list_argument(fresh_db):
    conclusion = _decision(fresh_db, "Retry cap", "Retries stop at three.")
    first = _decision(fresh_db, "Queue policy", "Queue retries are bounded.")
    second = _decision(fresh_db, "Failure budget", "Three failures exhaust the budget.")
    created = memory_argument(
        fresh_db, action="create", conclusion_id=conclusion["id"],
        premise_ids=[first["id"], second["id"]],
    )
    assert created["kind"] == "entails"
    listed = memory_argument(fresh_db, action="list", item_id=conclusion["id"])
    assert len(listed["arguments"]) == 1
    assert set(listed["arguments"][0]["premiseIds"]) == {
        first["id"], second["id"],
    }


def test_duplicate_and_self_reject(fresh_db):
    conclusion = _decision(fresh_db, "C", "Conclusion claim.")
    premise = _decision(fresh_db, "P", "Premise claim.")
    first = memory_argument(
        fresh_db, action="create", conclusion_id=conclusion["id"],
        premise_ids=[premise["id"]],
    )
    again = memory_argument(
        fresh_db, action="create", conclusion_id=conclusion["id"],
        premise_ids=[premise["id"]],
    )
    assert again["id"] == first["id"]
    assert again["duplicate"] is True
    with pytest.raises(ValueError, match="own premise"):
        memory_argument(
            fresh_db, action="create", conclusion_id=conclusion["id"],
            premise_ids=[conclusion["id"]],
        )


def test_entails_cycle_rejected(fresh_db):
    one = _decision(fresh_db, "One", "First claim.")
    two = _decision(fresh_db, "Two", "Second claim.")
    memory_argument(
        fresh_db, action="create", conclusion_id=one["id"],
        premise_ids=[two["id"]],
    )
    with pytest.raises(ValueError, match="cycle"):
        memory_argument(
            fresh_db, action="create", conclusion_id=two["id"],
            premise_ids=[one["id"]],
        )


def test_simplify_drops_superset(fresh_db):
    conclusion = _decision(fresh_db, "C", "Conclusion claim.")
    one = _decision(fresh_db, "One", "First premise.")
    two = _decision(fresh_db, "Two", "Second premise.")
    broad = memory_argument(
        fresh_db, action="create", conclusion_id=conclusion["id"],
        premise_ids=[one["id"], two["id"]],
    )
    lean = memory_argument(
        fresh_db, action="create", conclusion_id=conclusion["id"],
        premise_ids=[one["id"]],
    )
    report = memory_argument(fresh_db, action="simplify", apply=True)
    assert report["dropped"] == 1
    remaining = memory_argument(fresh_db, action="list", item_id=conclusion["id"])
    assert [entry["id"] for entry in remaining["arguments"]] == [lean["id"]]


def test_argument_neighbor_is_a_candidate(fresh_db):
    conclusion = _decision(
        fresh_db, "Retry cap conclusion", "Retries stop after three attempts."
    )
    premise = _decision(
        fresh_db, "Failure budget premise", "Three failures exhaust the budget."
    )
    memory_argument(
        fresh_db, action="create", conclusion_id=conclusion["id"],
        premise_ids=[premise["id"]],
    )
    candidates, _meta = build_candidates(
        fresh_db, "retries stop after three attempts", [], None
    )
    by_id = {candidate.item.id: candidate for candidate in candidates}
    assert premise["id"] in by_id
    assert "argument" in by_id[premise["id"]].reasons
