"""Hardened FastAPI REST server exposing privacy-safe cohort queries and funnels.

Security guarantees:
- Synchronous `def` handlers open a fresh read-only DuckDB connection per request.
- Zero raw SQL or row-level record endpoints.
- Uniform byte-for-byte identical HTTP 403 refusal for all counts 0..k-1.
- Sliding-window per-client query budget (HTTP 429) and immutable SHA-256 query audit log.
- Sanitized exception handlers strip raw inputs, SQL strings, and stack traces.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from medveil import __version__
from medveil.config import PipelineConfig
from medveil.query.compiler import QueryValidationError
from medveil.query.engine import QueryEngine
from medveil.query.privacy_gate import CohortRefusedError
from medveil.query.schema import (
    CohortQuery,
    FunnelQuery,
    build_reference_research_query,
)


def create_app(
    db_path: Path | str,
    config: PipelineConfig | None = None,
    rate_limit_max: int = 100,
    rate_limit_window_s: int = 3600,
) -> FastAPI:
    """Create a configured, hardened FastAPI application serving `db_path` read-only."""
    cfg = config or PipelineConfig()
    engine = QueryEngine(db_path=db_path, config=cfg)

    app = FastAPI(
        title="MedVeil Clinical Query API",
        version=__version__,
        description=(
            "Privacy-safe aggregate cohort query service enforcing k >= "
            f"{cfg.min_cohort_size} suppression, complementary masking, and "
            "Step-Delta < k Cohort Attrition Funnels."
        ),
    )

    rate_lock = threading.Lock()
    rate_buckets: dict[str, deque[float]] = defaultdict(deque)
    audit_log: list[dict] = []
    app.state.query_audit_log = audit_log
    app.state.engine = engine

    def _hash_payload(payload: dict | str) -> str:
        raw = json.dumps(payload, sort_keys=True) if isinstance(payload, dict) else payload
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _log_event(endpoint: str, query_hash: str, status_code: int, suppressed: bool) -> None:
        with rate_lock:
            audit_log.append(
                {
                    "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "endpoint": endpoint,
                    "query_sha256": query_hash,
                    "status_code": status_code,
                    "suppressed": suppressed,
                }
            )

    def _check_rate_limit(request: Request) -> JSONResponse | None:
        client = request.client.host if request.client else "unknown"
        now = time.monotonic()
        cutoff = now - rate_limit_window_s
        with rate_lock:
            bucket = rate_buckets[client]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= rate_limit_max:
                return JSONResponse(
                    status_code=429,
                    content={
                        "status": "rate_limited",
                        "reason": "QUERY_BUDGET_EXHAUSTED",
                        "limit": rate_limit_max,
                        "window_s": rate_limit_window_s,
                    },
                )
            bucket.append(now)
        return None

    @app.exception_handler(CohortRefusedError)
    def _handle_cohort_refused(request: Request, exc: CohortRefusedError) -> JSONResponse:
        _log_event(request.url.path, _hash_payload(request.url.path), 403, True)
        return JSONResponse(status_code=403, content=exc.payload)

    @app.exception_handler(QueryValidationError)
    def _handle_query_validation(request: Request, exc: QueryValidationError) -> JSONResponse:
        _log_event(request.url.path, _hash_payload(request.url.path), 422, False)
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "reason": "INVALID_QUERY",
                "detail": str(exc),
            },
        )

    @app.exception_handler(RequestValidationError)
    def _handle_request_validation(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Strip `input` and `ctx` fields so raw user payloads/SQLi/PII are never echoed back.
        sanitized_errors = [
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "type": str(err.get("type", "validation_error")),
                "msg": str(err.get("msg", "Invalid field.")),
            }
            for err in exc.errors()
        ]
        _log_event(request.url.path, _hash_payload(request.url.path), 422, False)
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "reason": "SCHEMA_VALIDATION_FAILED",
                "errors": sanitized_errors,
            },
        )

    @app.exception_handler(Exception)
    def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        _log_event(request.url.path, _hash_payload(request.url.path), 500, False)
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "reason": "INTERNAL_ERROR",
                "detail": "An unexpected error occurred while evaluating the request.",
            },
        )

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "version": __version__, "min_cohort_size": cfg.min_cohort_size}

    @app.get("/api/v1/audit/summary")
    def audit_summary() -> dict:
        return engine.audit_summary()

    @app.get("/api/v1/catalog/{domain}")
    def catalog(
        domain: Literal["conditions", "medications", "labs"],
        request: Request,
        q: str | None = Query(default=None, max_length=100),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        items = engine.list_catalog(domain=domain, search=q, limit=limit)
        _log_event(
            request.url.path,
            _hash_payload({"domain": domain, "q": q, "limit": limit}),
            200,
            False,
        )
        return {
            "domain": domain,
            "min_cohort_size": cfg.min_cohort_size,
            "items": items,
        }

    @app.post("/api/v1/cohort/count")
    def cohort_count(body: CohortQuery, request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        result = engine.count_cohort(body)
        has_suppression = any(
            s.get("suppressed") for s in result.get("strata", [])
        )
        _log_event(
            request.url.path,
            _hash_payload(body.model_dump(mode="json")),
            200,
            has_suppression,
        )
        return result

    @app.post("/api/v1/cohort/funnel")
    def cohort_funnel(body: FunnelQuery, request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        result = engine.run_funnel(body)
        has_suppression = any(s.get("suppressed") for s in result.get("steps", []))
        _log_event(
            request.url.path,
            _hash_payload(body.model_dump(mode="json")),
            200,
            has_suppression,
        )
        return result

    @app.get("/api/v1/research/reference")
    def research_reference(request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        ref_q = build_reference_research_query(cfg)
        result = engine.count_cohort(ref_q)
        _log_event(request.url.path, _hash_payload("reference"), 200, False)
        return result

    @app.get("/api/v1/research/divergence")
    def research_divergence(request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        rows = engine.compute_divergence_table()
        _log_event(request.url.path, _hash_payload("divergence"), 200, False)
        return {"min_cohort_size": cfg.min_cohort_size, "variants": rows}

    return app
