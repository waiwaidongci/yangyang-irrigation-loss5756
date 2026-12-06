from fastapi import FastAPI

from src.domain.contract import TITLE, WORKFLOW
from src.errors import configure_errors
from src.lifecycle import lifespan
from src.middleware import limit_body, request_context
from src.routes import auth, datasets, metric_claims, ops, reviews, runs


app = FastAPI(title=TITLE, description=WORKFLOW, version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)
configure_errors(app)
app.middleware("http")(limit_body)
app.middleware("http")(request_context)
app.include_router(ops.router)
for router in (auth.router, datasets.router, runs.router, reviews.router):
    app.include_router(router, prefix="/api")

# Sharded privacy metric claims.  The primary resources are
# /api/metric-claims and /api/metric-branches; the extra prefixes are stable
# aliases for the same protocol so teams integrating under either vocabulary
# reach the same service.
for prefix in ("/api/metric-claims", "/api/shard-claims", "/api/claims", "/api/privacy-claims"):
    app.include_router(metric_claims.claims_router, prefix=prefix)
for prefix in ("/api/metric-branches", "/api/shard-branches", "/api/privacy-branches"):
    app.include_router(metric_claims.branches_router, prefix=prefix)
app.include_router(metric_claims.run_scoped_router, prefix="/api")
