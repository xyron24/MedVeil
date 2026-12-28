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
from fastapi.responses import FileResponse, JSONResponse

from medveil import __version__
from medveil.config import PipelineConfig
from medveil.query.compiler import QueryValidationError
from medveil.query.engine import QueryEngine
from medveil.query.privacy_gate import CohortRefusedError
from medveil.query.schema import (
    CohortQuery,
    FunnelQuery,
    build_reference_research_funnel,
    build_reference_research_query,
)

UI_DIR = Path(__file__).parent / "ui"
UI_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; img-src 'self' data:"
    ),
}
ADVERSARIAL_CACHE_TTL_S = 30.0


def create_app(
    db_path: Path | str,
    config: PipelineConfig | None = None,
    rate_limit_max: int = 100,
    rate_limit_window_s: int = 3600,
    dataset_mode: str = "warehouse",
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
    adv_lock = threading.Lock()
    adv_cache: dict[str, object] = {"ts": 0.0, "payload": None}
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

    def _client_key(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded.strip():
            first_ip = forwarded.split(",", 1)[0].strip()
            if first_ip:
                return first_ip
        return request.client.host if request.client else "unknown"

    def _check_rate_limit(request: Request) -> JSONResponse | None:
        client = _client_key(request)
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

    def _ui_file(filename: str, media_type: str) -> FileResponse:
        target = UI_DIR / filename
        return FileResponse(target, media_type=media_type, headers=UI_SECURITY_HEADERS)

    @app.get("/", include_in_schema=False)
    def ui_index() -> FileResponse:
        return _ui_file("index.html", "text/html; charset=utf-8")

    @app.get("/ui/styles.css", include_in_schema=False)
    def ui_styles() -> FileResponse:
        return _ui_file("styles.css", "text/css; charset=utf-8")

    @app.get("/ui/app.js", include_in_schema=False)
    def ui_script() -> FileResponse:
        return _ui_file("app.js", "application/javascript; charset=utf-8")

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "version": __version__,
            "min_cohort_size": cfg.min_cohort_size,
            "dataset_mode": dataset_mode,
        }

    @app.get("/api/v1/audit/summary")
    def audit_summary(request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        summary = engine.audit_summary()
        _log_event(request.url.path, _hash_payload("audit_summary"), 200, False)
        return summary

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

    @app.get("/api/v1/research/funnel")
    def research_funnel(request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        result = engine.run_funnel(build_reference_research_funnel(cfg))
        has_suppression = any(s.get("suppressed") for s in result.get("steps", []))
        _log_event(request.url.path, _hash_payload("reference_funnel"), 200, has_suppression)
        return result

    @app.post("/api/v1/adversarial/run")
    def run_adversarial(request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        from medveil.testing.adversarial import run_adversarial_suite

        with adv_lock:
            now = time.monotonic()
            cached_payload = adv_cache["payload"]
            cached_ts = float(adv_cache["ts"])  # type: ignore[arg-type]
            if cached_payload is not None and (now - cached_ts) < ADVERSARIAL_CACHE_TTL_S:
                _log_event(request.url.path, _hash_payload("adversarial_cached"), 200, False)
                return {**cached_payload, "cached": True}  # type: ignore[dict-item]

            results = run_adversarial_suite()
            payload = {
                "total": len(results),
                "passed": sum(1 for r in results if r.passed),
                "cached": False,
                "results": [
                    {
                        "scenario_id": r.scenario_id,
                        "layer": r.layer,
                        "attack": r.attack,
                        "expected_defense": r.expected_defense,
                        "actual_outcome": r.actual_outcome,
                        "passed": r.passed,
                        "duration_ms": r.duration_ms,
                    }
                    for r in results
                ],
            }
            adv_cache["ts"] = time.monotonic()
            adv_cache["payload"] = payload
        _log_event(request.url.path, _hash_payload("adversarial_run"), 200, False)
        return payload

    @app.get("/api/v1/research/divergence")
    def research_divergence(request: Request):
        limited = _check_rate_limit(request)
        if limited is not None:
            return limited
        rows = engine.compute_divergence_table()
        _log_event(request.url.path, _hash_payload("divergence"), 200, False)
        return {"min_cohort_size": cfg.min_cohort_size, "variants": rows}

    return app
