"""Unit tests for the sharded privacy claim domain logic.

These tests exercise only the pure domain module and need no PostgreSQL or
Redis.  Run with ``pytest`` from ``backend/`` (or ``python -m pytest``).
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.domain import privacy  # noqa: E402


def _records():
    # 12 synthetic holdout rows.  Each 6-row half has 3 TP, 1 FP, 1 FN, 1 TN;
    # the doubled set therefore has tp=6, fp=2, fn=2, tn=2.
    labels = [
        (1, 1), (1, 1), (1, 1), (True, 0),   # tp x3, fp x1
        (False, 1),                           # fn x1
        (False, 0),                           # tn x1
    ] * 2
    rows = []
    for i, (pred, actual) in enumerate(labels):
        rows.append({"id": f"r{i:02d}", "review": pred, "confirmed_loss": actual})
    return rows


def test_confusion_counts():
    counts = privacy.confusion_counts(_records())
    assert counts == {"tp": 6, "fp": 2, "fn": 2, "tn": 2}


def test_canonical_branches_partition_disjoint_and_complete():
    records = _records()
    branches = privacy.canonical_branches(records, branch_size=5)
    all_members = [mid for b in branches for mid in b["member_ids"]]
    assert len(all_members) == len(records)
    assert len(set(all_members)) == len(records)
    assert [b["branch_id"] for b in branches] == ["branch-01", "branch-02", "branch-03"]
    assert [b["size"] for b in branches] == [5, 5, 2]


def test_resolve_scope_defaults_to_all_canonical_branches():
    scope = privacy.resolve_scope(_records(), None, branch_size=5)
    assert len(scope.branches) == 3
    assert set(scope.target_ids) == {f"r{i:02d}" for i in range(12)}


def test_resolve_scope_accepts_canonical_ids_and_rejects_unknown():
    scope = privacy.resolve_scope(_records(), ["branch-01"], branch_size=5)
    assert [b.branch_id for b in scope.branches] == ["branch-01"]
    with pytest.raises(ValueError):
        privacy.resolve_scope(_records(), ["branch-99"], branch_size=5)


def test_resolve_scope_rejects_outside_holdout_and_overlap():
    with pytest.raises(ValueError, match="outside the holdout"):
        privacy.resolve_scope(_records(), [{"branch_id": "x", "observation_ids": ["nope"]}], 5)
    with pytest.raises(ValueError, match="overlap"):
        privacy.resolve_scope(_records(), [
            {"branch_id": "a", "observation_ids": ["r00", "r01"]},
            {"branch_id": "b", "observation_ids": ["r01", "r02"]},
        ], 5)


def test_laplace_counts_is_deterministic_and_scaled():
    counts = {"tp": 6, "fp": 2, "fn": 2, "tn": 14}
    noisy_a, meta_a = privacy.laplace_counts(counts, epsilon=1.0, seed=123)
    noisy_b, _ = privacy.laplace_counts(counts, epsilon=1.0, seed=123)
    noisy_c, _ = privacy.laplace_counts(counts, epsilon=1.0, seed=124)
    assert noisy_a == noisy_b
    assert noisy_a != noisy_c
    assert meta_a["scale"] == 1.0 and meta_a["mechanism"] == "laplace"
    # Different epsilon -> different scale metadata.
    _, meta_half = privacy.laplace_counts(counts, epsilon=2.0, seed=123)
    assert meta_half["scale"] == 0.5


def test_precision_recall_from_counts():
    metrics = privacy.precision_recall({"tp": 6, "fp": 2, "fn": 2, "tn": 14})
    assert metrics["precision"] == pytest.approx(0.75, abs=1e-6)
    assert metrics["recall"] == pytest.approx(0.75, abs=1e-6)
    zero = privacy.precision_recall({"tp": 0, "fp": 0, "fn": 0, "tn": 10})
    assert zero["precision"] == 0.0 and zero["recall"] == 0.0


def test_exact_cover_assembles_disjoint_blocks():
    blocks = [
        {"claim_id": "c1", "claim_created_seq": 0, "block_index": 0, "block_key": "b1",
         "member_ids": ["r00", "r01", "r02", "r03", "r04"],
         "noisy_counts": {"tp": 1.0, "fp": 0.0, "fn": 0.0, "tn": 4.0}},
        {"claim_id": "c2", "claim_created_seq": 1, "block_index": 0, "block_key": "b2",
         "member_ids": ["r05", "r06", "r07", "r08", "r09"],
         "noisy_counts": {"tp": 1.0, "fp": 1.0, "fn": 1.0, "tn": 2.0}},
        {"claim_id": "c3", "claim_created_seq": 2, "block_index": 0, "block_key": "b3",
         "member_ids": ["r10", "r11"],
         "noisy_counts": {"tp": 0.0, "fp": 0.0, "fn": 0.0, "tn": 2.0}},
    ]
    target = [f"r{i:02d}" for i in range(12)]
    cover = privacy.exact_cover(target, blocks)
    assert cover is not None and len(cover) == 3
    total = privacy.aggregate_blocks(cover)
    assert total["tp"] == 2.0 and total["tn"] == 8.0

    # Overlapping / incomplete blocks cannot tile the target.
    bad = [dict(blocks[0]), dict(blocks[1])]
    assert privacy.exact_cover(target, bad) is None


def test_version_key_stable_to_repeated_calls_and_sensitive_to_lineage():
    run = {
        "parameters": {"iterations": 40},
        "report": {"dataset_sha256": "a" * 64},
    }
    assert privacy.version_key_for(run) == privacy.version_key_for(dict(run))
    other_params = {"parameters": {"iterations": 50}, "report": {"dataset_sha256": "a" * 64}}
    other_data = {"parameters": {"iterations": 40}, "report": {"dataset_sha256": "b" * 64}}
    assert privacy.version_key_for(run) != privacy.version_key_for(other_params)
    assert privacy.version_key_for(run) != privacy.version_key_for(other_data)
