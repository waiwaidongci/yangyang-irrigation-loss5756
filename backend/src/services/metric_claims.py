"""Business flow for outsourced teams claiming sharded privacy metrics.

The claim protocol implements the handoff rules from the task:

* cross-count predictions and ground truth on the approved run's held-out
  branch and release Laplace-noised precision/recall;
* reuse same-version old reports that exactly tile the requested piece with
  disjoint branch membership, with no privacy charge;
* charge every branch of a fresh piece atomically (all-or-nothing);
* stay idempotent on ``Idempotency-Key`` retries, always reading back the
  original report.
"""
from __future__ import annotations

import secrets
from typing import Any

from psycopg.errors import UniqueViolation

from src.config import settings
from src.database import pool
from src.domain import privacy
from src.enums import RunState, Verdict
from src.errors import Problem
from src.models import audit, metric_claims as claims_model, reviews, runs
from src.schemas.metric_claims import BranchScopeInput, BudgetInput, ClaimInput


def _specs(data: ClaimInput) -> list[Any]:
    if data.branches is None:
        return []
    return [item.model_dump() if isinstance(item, BranchScopeInput) else item for item in data.branches]


def _load_approved_run(conn, run_id) -> dict[str, Any]:
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    if run["state"] != RunState.SUCCEEDED:
        raise Problem(409, "run_not_complete", "Metric claims require a successful run.")
    review = reviews.retrieve(conn, run_id)
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(
            409, "run_not_approved",
            "Metric claims use the approved model's held-out branch; approve the run first.",
        )
    return run


def _detail(row: dict[str, Any]) -> dict[str, Any]:
    detail = dict(row)
    metrics = detail.get("metrics") or {}
    if detail.get("precision") is None:
        detail["precision"] = metrics.get("precision")
    if detail.get("recall") is None:
        detail["recall"] = metrics.get("recall")
    return detail


def _candidate_blocks(conn, version_key: str) -> list[dict[str, Any]]:
    """Flatten stored noisy blocks from every same-version report, deduplicated
    to the original noise vector each block descends from."""
    reports = claims_model.version_reports(conn, version_key)
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for seq, report in enumerate(reports):
        report_id = str(report["id"])
        for index, block in enumerate(report.get("blocks") or []):
            origin = str(block.get("source_claim_id") or report_id)
            key = (origin, str(block.get("block_key") or index),
                   ",".join(sorted(block.get("member_ids") or [])))
            if key in seen:
                continue
            seen.add(key)
            candidates.append({
                "claim_id": report_id,
                "claim_created_seq": seq,
                "block_index": index,
                "block_key": block.get("block_key") or f"block-{index}",
                "branch_id": block.get("branch_id"),
                "member_ids": list(block.get("member_ids") or []),
                "raw_counts": block.get("raw_counts") or {},
                "noisy_counts": block.get("noisy_counts") or {},
                "noise": block.get("noise") or {},
                "origin_claim_id": origin,
            })
    return candidates


def _fresh_payload(data: ClaimInput, request_fp: str, run: dict[str, Any],
                   actor_id, request_key: str | None, scope: privacy.ResolvedScope,
                   records_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    base_seed = data.seed if data.seed is not None else secrets.randbits(63)
    target_ids = scope.target_ids
    raw_total = privacy.counts_for_members(records_by_id, target_ids)

    if data.noise_scope == "branch":
        blocks: list[dict[str, Any]] = []
        for index, branch in enumerate(scope.branches):
            raw = privacy.counts_for_members(records_by_id, branch.member_ids)
            seed = (base_seed + index * 1_000_003) % (2**63)
            noisy, meta = privacy.laplace_counts(raw, data.epsilon, seed)
            blocks.append({
                "block_index": index,
                "block_key": branch.block_key,
                "branch_id": branch.branch_id,
                "canonical": branch.canonical,
                "member_ids": list(branch.member_ids),
                "raw_counts": raw,
                "noisy_counts": noisy,
                "noise": meta,
                "source_claim_id": None,
            })
        noisy_total = privacy.aggregate_blocks(blocks)
        noise_meta = {
            "mechanism": "laplace",
            "epsilon": float(data.epsilon),
            "scale": round(1.0 / data.epsilon, 12),
            "scope": "branch",
            "layers": len(blocks),
            "note": "One independent Laplace vector per branch; the piece counts are the sum of the noisy branch counts.",
            "base_seed": base_seed,
        }
    else:
        noisy_total, meta = privacy.laplace_counts(raw_total, data.epsilon, base_seed)
        block_key = f"piece:{privacy.fingerprint(target_ids)[:16]}"
        blocks = [{
            "block_index": 0,
            "block_key": block_key,
            "branch_id": None,
            "canonical": False,
            "member_ids": list(target_ids),
            "raw_counts": raw_total,
            "noisy_counts": noisy_total,
            "noise": meta,
            "source_claim_id": None,
        }]
        noise_meta = {
            "mechanism": "laplace",
            "epsilon": float(data.epsilon),
            "scale": round(1.0 / data.epsilon, 12),
            "scope": "piece",
            "layers": 1,
            "note": "A single Laplace vector over the whole piece, stacking fewer noise copies than branch-wise release.",
            "base_seed": base_seed,
        }

    metrics = privacy.precision_recall(noisy_total)
    scope_json = {
        "piece": data.piece,
        "requested_noise_scope": data.noise_scope,
        "branches": [
            {"branch_id": b.branch_id, "canonical": b.canonical, "member_ids": list(b.member_ids)}
            for b in scope.branches
        ],
        "target_ids": target_ids,
    }
    charges = [{"branch_id": b.branch_id, "cost": float(data.epsilon), "deducted": True}
               for b in scope.branches]
    return {
        "run_id": run["id"],
        "version_key": privacy.version_key_for(run),
        "actor_id": actor_id,
        "request_key": request_key,
        "fingerprint": request_fp,
        "piece": data.piece,
        "kind": "fresh",
        "noise_scope": data.noise_scope,
        "mode": data.mode,
        "epsilon": data.epsilon,
        "seed": base_seed,
        "status": "succeeded",
        "scope": scope_json,
        "blocks": blocks,
        "raw_counts": raw_total,
        "noisy_counts": noisy_total,
        "metrics": metrics,
        "noise": noise_meta,
        "reused": False,
        "assembled_from": [],
        "charges": charges,
    }


def _assembled_payload(data: ClaimInput, request_fp: str, run: dict[str, Any],
                       actor_id, request_key: str | None, scope: privacy.ResolvedScope,
                       cover: list[dict[str, Any]], records_by_id) -> dict[str, Any]:
    blocks = []
    for index, block in enumerate(cover):
        blocks.append({
            "block_index": index,
            "block_key": block["block_key"],
            "branch_id": block.get("branch_id"),
            "member_ids": list(block["member_ids"]),
            "raw_counts": block["raw_counts"],
            "noisy_counts": block["noisy_counts"],
            "noise": block.get("noise") or {"mechanism": "laplace", "reused": True},
            "source_claim_id": block["claim_id"],
        })
    noisy_total = privacy.aggregate_blocks(blocks)
    target_ids = scope.target_ids
    raw_total = privacy.counts_for_members(records_by_id, target_ids)
    metrics = privacy.precision_recall(noisy_total)
    report_ids = sorted({block["claim_id"] for block in cover})
    origins = sorted({block["origin_claim_id"] for block in cover})
    scope_json = {
        "piece": data.piece,
        "requested_noise_scope": data.noise_scope,
        "branches": [
            {"branch_id": b.branch_id, "canonical": b.canonical, "member_ids": list(b.member_ids)}
            for b in scope.branches
        ],
        "target_ids": target_ids,
    }
    return {
        "run_id": run["id"],
        "version_key": privacy.version_key_for(run),
        "actor_id": actor_id,
        "request_key": request_key,
        "fingerprint": request_fp,
        "piece": data.piece,
        "kind": "assembled",
        "noise_scope": "assembly",
        "mode": data.mode,
        "epsilon": data.epsilon,
        "seed": None,
        "status": "succeeded",
        "scope": scope_json,
        "blocks": blocks,
        "raw_counts": raw_total,
        "noisy_counts": noisy_total,
        "metrics": metrics,
        "noise": {
            "mechanism": "laplace",
            "scope": "assembly",
            "layers": len(blocks),
            "stacked_vectors": len(blocks),
            "assembled_from": report_ids,
            "noise_origins": origins,
            "note": "No new noise and no privacy charge; noisy blocks from same-version old reports were summed.",
        },
        "reused": True,
        "assembled_from": report_ids,
        "charges": [],
    }


def create_claim(data: ClaimInput, actor_id, request_key: str | None) -> tuple[dict[str, Any], bool]:
    specs = _specs(data)
    request_fp = privacy.fingerprint({
        "run_id": str(data.run_id), "branches": specs, "mode": data.mode,
        "noise_scope": data.noise_scope, "epsilon": data.epsilon,
        "seed": data.seed, "piece": data.piece,
    })

    with pool.connection() as conn:
        run = _load_approved_run(conn, data.run_id)
        existing = claims_model.find_by_key(conn, actor_id, request_key) if request_key else None
        if existing is not None:
            if existing["fingerprint"] != request_fp:
                raise Problem(
                    409, "request_key_conflict",
                    "That idempotency key was used for a different claim request.",
                )
            return _detail(existing), False

        records = privacy.holdout_records(run)
        records_by_id = {row["id"]: row for row in records}
        try:
            scope = privacy.resolve_scope(records, specs, settings.privacy_branch_size)
        except ValueError as error:
            raise Problem(422, "invalid_branch_scope", str(error)) from None
        version_key = privacy.version_key_for(run)

        # Keep the canonical branch catalog aligned with this version's holdout.
        claims_model.upsert_branches(
            conn, version_key, run["id"],
            privacy.canonical_branches(records, settings.privacy_branch_size),
        )

        cover = None
        if data.mode in ("auto", "reuse"):
            cover = privacy.exact_cover(scope.target_ids, _candidate_blocks(conn, version_key))

        if cover is not None:
            payload = _assembled_payload(
                data, request_fp, run, actor_id, request_key, scope, cover, records_by_id,
            )
            saved = claims_model.insert_claim(conn, payload)
            if saved is None:  # concurrent retry with the same key won the insert
                conn.rollback()
                winner = claims_model.find_by_key(conn, actor_id, request_key)
                if winner is not None:
                    return _detail(winner), False
                raise Problem(409, "claim_key_conflict", "The claim could not be recorded.")
            audit.record(conn, actor_id, "metric_claim.assembled", saved["id"],
                         {"version_key": version_key, "assembled_from": payload["assembled_from"],
                          "branches": [b.branch_id for b in scope.branches]})
            full = claims_model.retrieve(conn, saved["id"])
            return _detail(full), True

        if data.mode == "reuse":
            raise Problem(
                409, "assembly_unavailable",
                "No set of same-version old reports tiles exactly the requested branches without overlap; "
                "submit a fresh claim to recompute and charge the branches.",
                extra={"version_key": version_key, "target_ids": scope.target_ids},
            )

        payload = _fresh_payload(
            data, request_fp, run, actor_id, request_key, scope, records_by_id,
        )

        # Serialize balance reservations per model version so concurrent teams
        # cannot interleave partial deductions on overlapping branches.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                      (f"metric-claim:{version_key}",))
        charges = [(branch.branch_id, data.epsilon) for branch in scope.branches]
        shortages = claims_model.reserve_charges(
            conn, version_key, charges, settings.privacy_default_balance,
        )
        if shortages:
            raise Problem(
                402, "privacy_budget_exhausted",
                "At least one branch balance is insufficient; the whole piece stopped "
                "without deduction or computation. Assemblable old reports can still be read.",
                extra={"version_key": version_key, "shortages": shortages,
                       "hint": "Use mode=reuse or GET /api/metric-claims/assembly-preview for stored numbers."},
            )

        try:
            saved = claims_model.insert_claim(conn, payload)
        except UniqueViolation:
            saved = None
        if saved is None:
            # A concurrent request with the same Idempotency-Key persisted first;
            # roll back this attempt's charges and read back the original report.
            conn.rollback()
            winner = claims_model.find_by_key(conn, actor_id, request_key) if request_key else None
            if winner is not None:
                return _detail(winner), False
            raise Problem(409, "claim_key_conflict", "The claim could not be recorded.")

        audit.record(conn, actor_id, "metric_claim.created", saved["id"], {
            "version_key": version_key,
            "kind": "fresh",
            "noise_scope": data.noise_scope,
            "branches": [b.branch_id for b in scope.branches],
            "charged": charges,
        })
        full = claims_model.retrieve(conn, saved["id"])
        return _detail(full), True


def read_claim(claim_id) -> dict[str, Any]:
    with pool.connection() as conn:
        claim = claims_model.retrieve(conn, claim_id)
    if claim is None:
        raise Problem(404, "claim_missing", "Metric claim report was not found.")
    return _detail(claim)


def list_claims(run_id, limit: int, offset: int) -> list[dict[str, Any]]:
    with pool.connection() as conn:
        return [dict(row) for row in claims_model.latest(conn, run_id, limit, offset)]


def catalog(run_id) -> dict[str, Any]:
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        if run["state"] != RunState.SUCCEEDED:
            raise Problem(409, "run_not_complete", "Catalog requires a successful run.")
        review = reviews.retrieve(conn, run_id)
        approved = review is not None and review["verdict"] == Verdict.APPROVE
        records = privacy.holdout_records(run)
        records_by_id = {row["id"]: row for row in records}
        branch_size = settings.privacy_branch_size
        branches = privacy.canonical_branches(records, branch_size)
        version_key = privacy.version_key_for(run)
        claims_model.upsert_branches(conn, version_key, run_id, branches)
        ledgers = claims_model.ledger_map(conn, version_key, [b["branch_id"] for b in branches])
        reports = claims_model.version_reports(conn, version_key)

        entries = []
        for branch in branches:
            raw = privacy.counts_for_members(records_by_id, branch["member_ids"])
            ledger = ledgers.get(branch["branch_id"])
            entries.append({
                "branch_id": branch["branch_id"],
                "label": branch["label"],
                "size": branch["size"],
                "member_ids": branch["member_ids"],
                "raw_counts": raw,
                "ledger": dict(ledger) if ledger is not None else None,
            })
        report_summaries = [
            {
                "id": str(row["id"]),
                "kind": row["kind"],
                "reused": row["reused"],
                "assembled_from": row["assembled_from"],
                "created_at": row["created_at"],
            }
            for row in reports[-20:]
        ]
        return {
            "run_id": run_id,
            "version_key": version_key,
            "approved": approved,
            "holdout_size": len(records),
            "branch_size": branch_size,
            "default_balance": settings.privacy_default_balance,
            "epsilon_default": settings.privacy_epsilon_default,
            "epsilon_max": settings.privacy_epsilon_max,
            "branches": entries,
            "reports": report_summaries,
        }


def set_budget(data: BudgetInput, actor_id) -> dict[str, Any]:
    if data.balance is None and data.delta is None:
        raise Problem(422, "budget_value_required", "Provide either balance or delta.")
    with pool.connection() as conn:
        run = runs.retrieve(conn, data.run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        version_key = privacy.version_key_for(run)
        row = claims_model.set_budget(
            conn, version_key, data.branch_id,
            balance=data.balance, delta=data.delta,
            default_balance=settings.privacy_default_balance,
        )
        audit.record(conn, actor_id, "privacy.budget_allocated", data.branch_id, {
            "version_key": version_key,
            "balance": data.balance,
            "delta": data.delta,
            "result": dict(row),
        })
        return {"version_key": version_key, "branch_id": data.branch_id, **dict(row)}


def assembly_preview(run_id, branch_specs, epsilon: float = 1.0) -> dict[str, Any]:
    """Dry-run exact-cover lookup for a scope without persisting a claim."""
    with pool.connection() as conn:
        run = _load_approved_run(conn, run_id)
        records = privacy.holdout_records(run)
        try:
            scope = privacy.resolve_scope(records, branch_specs, settings.privacy_branch_size)
        except ValueError as error:
            raise Problem(422, "invalid_branch_scope", str(error)) from None
        version_key = privacy.version_key_for(run)
        blocks = _candidate_blocks(conn, version_key)
        cover = privacy.exact_cover(scope.target_ids, blocks)
        if cover is None:
            return {
                "run_id": run_id, "version_key": version_key,
                "assemblable": False, "target_ids": scope.target_ids,
                "missing": _missing_members(scope.target_ids, blocks),
            }
        noisy_total = privacy.aggregate_blocks(cover)
        return {
            "run_id": run_id, "version_key": version_key,
            "assemblable": True,
            "target_ids": scope.target_ids,
            "assembled_from": sorted({b["claim_id"] for b in cover}),
            "blocks": [
                {"branch_id": b.get("branch_id"), "member_ids": b["member_ids"],
                 "noisy_counts": b["noisy_counts"]}
                for b in cover
            ],
            "noisy_counts": noisy_total,
            "metrics": privacy.precision_recall(noisy_total),
        }


def _missing_members(target_ids, blocks) -> list[str]:
    covered: set[str] = set()
    for block in blocks:
        covered.update(block.get("member_ids") or [])
    return [mid for mid in target_ids if mid not in covered]
