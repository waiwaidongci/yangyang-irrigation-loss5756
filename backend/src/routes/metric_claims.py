"""HTTP surface for outsourced teams claiming sharded privacy metrics.

Routers are prefix-less so the same protocol can be mounted under several
resource names (``/api/metric-claims`` is the primary path; shard/claims
aliases are registered in ``src.app``).
"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from src.cache import write_allowed
from src.errors import Problem
from src.principal import current_user
from src.schemas.metric_claims import BudgetInput, ClaimDetail, ClaimInput, ClaimItem
from src.services import metric_claims as service

claims_router = APIRouter(tags=["Privacy metric claims"])
branches_router = APIRouter(tags=["Privacy branch ledger"])
run_scoped_router = APIRouter(tags=["Privacy metric claims"])


def _require_run_id(data: ClaimInput) -> None:
    if data.run_id is None:
        raise Problem(422, "run_required", "The claim request must include run_id.")


def _claim_rate_limited(user) -> None:
    if not write_allowed(f"metric-claim:{user['id']}", 240):
        raise Problem(429, "claim_limited", "Metric claim quota reached.")


@run_scoped_router.post("/runs/{run_id}/metric-claims", response_model=ClaimDetail, status_code=201)
def create_run_scoped_claim(
    run_id: UUID,
    data: ClaimInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(current_user),
):
    """Run-nested variant of ``POST /api/metric-claims``; the path run wins."""
    _claim_rate_limited(user)
    data = data.model_copy(update={"run_id": run_id})
    claim, _created = service.create_claim(data, user["id"], key)
    return claim


@run_scoped_router.get("/runs/{run_id}/metric-claims", response_model=list[ClaimItem])
def list_run_scoped_claims(
    run_id: UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return service.list_claims(run_id, limit, offset)


@run_scoped_router.get("/runs/{run_id}/metric-branches")
def run_scoped_catalog(run_id: UUID, _user=Depends(current_user)):
    return service.catalog(run_id)


@claims_router.post("", response_model=ClaimDetail, status_code=201)
def create_claim(
    data: ClaimInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(current_user),
):
    _require_run_id(data)
    if not write_allowed(f"metric-claim:{user['id']}", 240):
        raise Problem(429, "claim_limited", "Metric claim quota reached.")
    claim, _created = service.create_claim(data, user["id"], key)
    return claim


@claims_router.post("/assemble", response_model=ClaimDetail, status_code=201)
def assemble_claim(
    data: ClaimInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(current_user),
):
    """Assemble same-version old reports into the requested piece; never charges."""
    _require_run_id(data)
    if not write_allowed(f"metric-claim:{user['id']}", 240):
        raise Problem(429, "claim_limited", "Metric claim quota reached.")
    reuse_data = data.model_copy(update={"mode": "reuse"})
    claim, _created = service.create_claim(reuse_data, user["id"], key)
    return claim


@claims_router.get("/assembly-preview")
def assembly_preview(
    run_id: UUID,
    branches: Annotated[list[str] | None, Query()] = None,
    _user=Depends(current_user),
):
    specs: list[str] = []
    for raw in branches or []:
        specs.extend(part.strip() for part in raw.split(",") if part.strip())
    return service.assembly_preview(run_id, specs or None)


@claims_router.get("", response_model=list[ClaimItem])
def list_claims(
    run_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return service.list_claims(run_id, limit, offset)


@claims_router.get("/{claim_id}", response_model=ClaimDetail)
def read_claim(claim_id: UUID, _user=Depends(current_user)):
    return service.read_claim(claim_id)


@branches_router.get("")
def branch_catalog(run_id: UUID, _user=Depends(current_user)):
    return service.catalog(run_id)


@branches_router.post("/budget")
def allocate_budget(body: BudgetInput, user=Depends(current_user)):
    return service.set_budget(body, user["id"])


@branches_router.put("/{branch_id}/budget")
def set_branch_budget(branch_id: str, body: BudgetInput, user=Depends(current_user)):
    if body.branch_id != branch_id:
        raise Problem(422, "budget_path_mismatch", "Branch id in the path and body must match.")
    return service.set_budget(body, user["id"])
