"""Sharded privacy metric claims.

An approved run's held-out branch (the immutable ``artifact.records`` of its
report) is partitioned into stable 支线 (branch lines).  A 片 (piece) is a
set of branches.  Predictions (``review`` flags) and ground truth
(``confirmed_loss``) are cross-counted into a confusion table; independent
Laplace noise is added to the counts before precision/recall are derived.

Same-version old claim reports whose noisy branch blocks tile a requested
scope exactly with disjoint membership can be assembled and reused without
touching the per-branch privacy balance.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from src.domain.contract import METHOD, SLUG
from src.domain.numeric import number

# Bumped whenever the holdout/noise contract changes, so reports produced by
# different calculations are never treated as the same 同版.
PRIVACY_CONTRACT = "privacy-shards-v1"
HOLDOUT_SEED = 15
HOLDOUT_TEST_SIZE = 0.28
INSPECTION_THRESHOLD = 0.55

COUNT_KEYS = ("tp", "fp", "fn", "tn")


def version_key_for(run: dict[str, Any]) -> str:
    """Stable identity of a model version: input batch + tuned parameters +
    the fixed holdout/algorithm contract."""
    report = run.get("report") or {}
    payload = {
        "project": SLUG,
        "method": METHOD,
        "privacy_contract": PRIVACY_CONTRACT,
        "dataset_sha256": report.get("dataset_sha256"),
        "parameters": run.get("parameters") or {},
        "holdout_seed": HOLDOUT_SEED,
        "holdout_test_size": HOLDOUT_TEST_SIZE,
        "inspection_threshold": INSPECTION_THRESHOLD,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def holdout_records(run: dict[str, Any]) -> list[dict[str, Any]]:
    report = run.get("report")
    if not isinstance(report, dict):
        raise ValueError("Run has no saved report.")
    records = (report.get("artifact") or {}).get("records")
    if not isinstance(records, list) or not records:
        raise ValueError("Run report has no held-out records.")
    for record in records:
        if "id" not in record or "confirmed_loss" not in record or "review" not in record:
            raise ValueError("Held-out records are missing prediction or truth fields.")
    return records


def canonical_branches(records: Sequence[dict[str, Any]], branch_size: int) -> list[dict[str, Any]]:
    """Partition the stored holdout order into stable, disjoint branches."""
    if branch_size < 1:
        raise ValueError("branch_size must be positive.")
    branches: list[dict[str, Any]] = []
    for index, start in enumerate(range(0, len(records), branch_size), start=1):
        chunk = records[start:start + branch_size]
        branches.append({
            "branch_id": f"branch-{index:02d}",
            "label": f"支线 {index:02d}",
            "member_ids": [row["id"] for row in chunk],
            "size": len(chunk),
        })
    return branches


@dataclass(frozen=True)
class ResolvedBranch:
    branch_id: str
    member_ids: tuple[str, ...]
    canonical: bool
    block_key: str


@dataclass
class ResolvedScope:
    branches: list[ResolvedBranch] = field(default_factory=list)

    @property
    def target_ids(self) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for branch in self.branches:
            for member in branch.member_ids:
                if member not in seen:
                    seen.add(member)
                    ordered.append(member)
        return ordered

    @property
    def target_set(self) -> frozenset[str]:
        return frozenset(self.target_ids)


def _block_key(member_ids: Sequence[str]) -> str:
    digest = hashlib.sha1(
        json.dumps(sorted(member_ids), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return f"members:{digest}"


def resolve_scope(
    records: Sequence[dict[str, Any]],
    specs: Sequence[Any] | None,
    branch_size: int,
) -> ResolvedScope:
    """Validate a claim's branch selector against the approved holdout.

    ``specs`` is ``None``/empty (or contains ``"all"``) for the whole holdout.
    Each spec is either a canonical branch id (``branch-01`` ...) or an
    explicit ``{branch_id, observation_ids}`` grouping.  Members may not
    repeat across branches of one piece.
    """
    by_id = {row["id"]: row for row in records}
    catalog = {b["branch_id"]: b for b in canonical_branches(records, branch_size)}

    if not specs:
        specs = list(catalog)
    elif len(specs) == 1 and (isinstance(specs[0], str) and specs[0].lower() == "all"):
        specs = list(catalog)

    scope = ResolvedScope()
    used_members: set[str] = set()
    used_branch_ids: set[str] = set()
    for spec in specs:
        canonical = False
        if isinstance(spec, str):
            branch_id = spec
            if branch_id not in catalog:
                raise ValueError(f"Unknown branch '{branch_id}'.")
            member_ids = tuple(catalog[branch_id]["member_ids"])
            canonical = True
        else:
            branch_id = str(spec.get("branch_id") or "").strip()
            if not branch_id or len(branch_id) > 64:
                raise ValueError("Each explicit branch needs a non-empty branch_id.")
            raw_members = spec.get("observation_ids")
            if not isinstance(raw_members, list) or not raw_members:
                raise ValueError(f"Branch '{branch_id}' needs observation_ids.")
            member_ids = tuple(str(mid) for mid in raw_members)
            if len(set(member_ids)) != len(member_ids):
                raise ValueError(f"Branch '{branch_id}' contains duplicate observation ids.")
            unknown = [mid for mid in member_ids if mid not in by_id]
            if unknown:
                raise ValueError(f"Branch '{branch_id}' references observations outside the holdout: {unknown[:5]}")
        if branch_id in used_branch_ids:
            raise ValueError(f"Branch '{branch_id}' appears more than once in the piece.")
        overlap = used_members.intersection(member_ids)
        if overlap:
            raise ValueError(f"Branches in the piece overlap at observations: {sorted(overlap)[:5]}")
        used_branch_ids.add(branch_id)
        used_members.update(member_ids)
        scope.branches.append(ResolvedBranch(
            branch_id=branch_id,
            member_ids=member_ids,
            canonical=canonical and branch_id in catalog,
            block_key=f"branch:{branch_id}" if canonical else _block_key(member_ids),
        ))
    return scope


def confusion_counts(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Cross-tabulate predicted flag (``review``) against ``confirmed_loss``."""
    counts = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    for row in rows:
        actual = int(row["confirmed_loss"])
        predicted = bool(row["review"])
        if predicted and actual == 1:
            counts["tp"] += 1
        elif predicted and actual == 0:
            counts["fp"] += 1
        elif not predicted and actual == 1:
            counts["fn"] += 1
        else:
            counts["tn"] += 1
    return counts


def counts_for_members(records_by_id: dict[str, dict[str, Any]], member_ids: Sequence[str]) -> dict[str, int]:
    return confusion_counts(records_by_id[mid] for mid in member_ids)


def laplace_sample(rng: random.Random, scale: float) -> float:
    """Draw one Laplace(0, scale) variate via inverse-CDF sampling."""
    point = rng.random()
    deviation = point - 0.5
    if deviation == 0.0:
        return 0.0
    # Keep the logarithm argument strictly positive (random() can be exactly 0).
    tail = max(1.0 - 2.0 * abs(deviation), 1e-12)
    return -scale * math.copysign(math.log(tail), deviation)


def laplace_counts(
    counts: dict[str, int],
    epsilon: float,
    seed: int,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Release one Laplace-noised copy of a confusion table.

    A single observation changes exactly one cell by one, so the count
    query has sensitivity 1 and the Laplace scale is ``1/epsilon``.
    """
    if epsilon <= 0:
        raise ValueError("epsilon must be positive.")
    rng = random.Random(seed)
    scale = 1.0 / float(epsilon)
    noisy = {key: round(float(counts[key]) + laplace_sample(rng, scale), 6) for key in COUNT_KEYS}
    meta = {
        "mechanism": "laplace",
        "distribution": "laplace",
        "sensitivity": 1,
        "epsilon": float(epsilon),
        "scale": round(scale, 12),
        "seed": int(seed),
    }
    return noisy, meta


def precision_recall(counts: dict[str, float | int]) -> dict[str, float]:
    """Derive precision/recall from (possibly noised) counts."""
    tp = float(counts["tp"])
    fp = float(counts["fp"])
    fn = float(counts["fn"])
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    return {
        "precision": number(precision),
        "recall": number(recall),
        "precision_rate": number(precision),
        "recall_rate": number(recall),
    }


def aggregate_blocks(blocks: Sequence[dict[str, Any]]) -> dict[str, float]:
    total = {key: 0.0 for key in COUNT_KEYS}
    for block in blocks:
        for key in COUNT_KEYS:
            total[key] += float(block["noisy_counts"][key])
    return {key: round(value, 6) for key, value in total.items()}


def exact_cover(target_ids: Sequence[str], blocks: Sequence[dict[str, Any]]) -> list[dict[str, Any] | None] | None:
    """Find a disjoint selection of stored noisy blocks whose member sets
    cover ``target_ids`` exactly.  Returns the selected blocks in deterministic
    order, or ``None`` when no such assembly exists."""
    target = frozenset(target_ids)
    candidates = [
        block for block in blocks
        if frozenset(block.get("member_ids", ())) <= target and block.get("noisy_counts")
    ]
    candidates.sort(key=lambda b: (
        int(b.get("claim_created_seq") or 0),
        str(b.get("claim_id")),
        int(b.get("block_index") or 0),
        str(b.get("block_key")),
    ))

    def search(remaining: frozenset[str], chosen: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        if not remaining:
            return chosen
        pivot = min(remaining)
        for block in candidates:
            members = frozenset(block["member_ids"])
            if pivot not in members or not members <= remaining:
                continue
            result = search(remaining - members, [*chosen, block])
            if result is not None:
                return result
        return None

    return search(target, [])


def fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
