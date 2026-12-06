"""Request and response models for sharded privacy metric claims."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class BranchScopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    branch_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    observation_ids: list[str] = Field(min_length=1, max_length=5000)


class ClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Required for the top-level /metric-claims endpoint; the run-scoped
    # /runs/{run_id}/metric-claims route fills it from the path.
    run_id: UUID | None = None
    # None/[] => every canonical branch (the whole holdout piece).
    branches: list[BranchScopeInput | str] | None = Field(default=None, max_length=200)
    # auto: reuse an exact disjoint assembly when possible, otherwise charge
    # and recompute.  fresh: always recompute and charge every branch.
    # reuse: only assemble stored reports; never charge.
    mode: Literal["auto", "fresh", "reuse"] = "auto"
    # branch: independent Laplace vector per branch block (noise stacks).
    # piece: one Laplace vector over the whole piece (fewer stacked noises).
    noise_scope: Literal["branch", "piece"] = "branch"
    epsilon: float = Field(default=1.0, ge=0.01, le=20.0)
    seed: int | None = Field(default=None, ge=0, le=2**63 - 1)
    piece: str | None = Field(default=None, min_length=1, max_length=80)


class BudgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    branch_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    balance: float | None = Field(default=None, ge=0, le=1_000_000)
    delta: float | None = Field(default=None, ge=-1_000_000, le=1_000_000)


class ClaimItem(BaseModel):
    id: UUID
    run_id: UUID
    version_key: str
    actor_id: UUID
    request_key: str | None
    piece: str | None
    kind: Literal["fresh", "assembled"]
    noise_scope: Literal["branch", "piece", "assembly"]
    mode: str
    epsilon: float
    seed: int | None
    status: str
    reused: bool
    assembled_from: list[Any]
    charges: list[Any]
    created_at: datetime


class ClaimDetail(ClaimItem):
    fingerprint: str
    scope: dict[str, Any]
    blocks: list[dict[str, Any]]
    raw_counts: dict[str, int]
    noisy_counts: dict[str, float]
    metrics: dict[str, float]
    noise: dict[str, Any]
    # Headline rates mirrored at the top level for callers that read the two
    # claimed rates directly; the canonical nesting remains ``metrics``.
    precision: float | None = None
    recall: float | None = None


class BranchCatalogEntry(BaseModel):
    branch_id: str
    label: str
    size: int
    member_ids: list[str]
    raw_counts: dict[str, int]
    ledger: dict[str, Any] | None = None


class BranchCatalog(BaseModel):
    run_id: UUID
    version_key: str
    approved: bool
    holdout_size: int
    branch_size: int
    default_balance: float
    epsilon_default: float
    branches: list[BranchCatalogEntry]
    reports: list[dict[str, Any]]
