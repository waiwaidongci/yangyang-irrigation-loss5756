from typing import Annotated

from fastapi import APIRouter, Depends, Query

from src.cache import client
from src.config import settings
from src.database import pool
from src.domain import contract, decision
from src.enums import Role
from src.models import audit
from src.principal import require


router = APIRouter(tags=["Operations"])


@router.get("/healthz")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    client.ping()
    return {"status": "healthy", "project": contract.SLUG, "postgres": "ready", "redis": "ready"}


@router.get("/api/workflow")
def workflow():
    return {
        "project": contract.SLUG, "title": contract.TITLE, "method": contract.METHOD,
        "team": contract.TEAM, "workflow": contract.WORKFLOW, "downstream": contract.DOWNSTREAM,
        "resource": f"/api/{contract.RESOURCE}", "sample_file": contract.SAMPLE_FILE,
        "observation": contract.Observation.model_json_schema(),
        "parameters": contract.Parameters.model_json_schema(),
        "handoff_rule": decision.RULE,
        "privacy_claims": {
            "description": "外包队按片领取获批模型留出支线的拉普拉斯噪声精确率/召回率。",
            "catalog": "GET /api/metric-branches?run_id=<run_id>",
            "claim": "POST /api/metric-claims",
            "assemble": "POST /api/metric-claims/assemble",
            "preview": "GET /api/metric-claims/assembly-preview?run_id=<run_id>&branches=branch-01",
            "read": "GET /api/metric-claims/{claim_id}",
            "list": "GET /api/metric-claims?run_id=<run_id>",
            "budget": "POST /api/metric-branches/budget",
            "idempotency_header": "Idempotency-Key",
            "modes": ["auto", "fresh", "reuse"],
            "noise_scopes": ["branch", "piece"],
            "branch_size": settings.privacy_branch_size,
            "epsilon_default": settings.privacy_epsilon_default,
            "epsilon_max": settings.privacy_epsilon_max,
            "default_balance": settings.privacy_default_balance,
            "aliases": [
                "/api/shard-claims", "/api/claims", "/api/privacy-claims",
                "/api/shard-branches", "/api/privacy-branches",
            ],
        },
    }


@router.get("/api/audit")
def recent_audit(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    _user=Depends(require(Role.REVIEWER)),
):
    with pool.connection() as conn:
        return audit.recent(conn, limit)
