"""Adversarial FastAPI tests: uniform 0..9 refusal, complementary suppression, catalog k>=10, SQLi, rate limit."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from medveil.api.app import create_app
from medveil.config import PipelineConfig
from medveil.etl.pipeline import run_pipeline
from tests.conftest import (
    base_condition,
    base_medication,
    base_observation,
    base_patient,
)


def _build_api_test_db(make_folder, tmp_path: Path) -> Path:
    """Create a 35-patient DB engineered with exact boundary counts:

    - Condition `C_0`: 0 patients (non-existent code)
    - Condition `C_1`: 1 patient
    - Condition `C_5`: 5 patients
    - Condition `C_9`: 9 patients
    - Condition `C_10`: 10 patients
    - Condition `C_11`: 11 patients
    - Condition `C_RARE`: 4 patients (must be HIDDEN from /catalog/conditions!)
    - Condition `C_2STRATA`: 25 patients (21 M, 4 F -> BOTH suppressed!)
    - Condition `C_3STRATA`: 35 patients (20 white, 12 black, 3 asian -> 3 primary + 12 complementary!)
    """
    patients = []
    conditions = []
    medications = []
    observations = []

    for i in range(1, 36):
        pid = f"30000000-0000-4000-8000-{i:012d}"
        gender = "M" if i <= 21 else "F"
        race = "white" if i <= 20 else ("black" if i <= 32 else "asian")
        patients.append(
            base_patient(pid, GENDER=gender, RACE=race, SSN=f"999-30-{i:04d}")
        )
        conditions.append(base_condition(pid, code="C_3STRATA", DESCRIPTION="Three strata"))
        if i <= 25:
            conditions.append(base_condition(pid, code="C_2STRATA", DESCRIPTION="Two strata"))
        if i == 1:
            conditions.append(base_condition(pid, code="C_1", DESCRIPTION="One"))
        if i <= 4:
            conditions.append(base_condition(pid, code="C_RARE", DESCRIPTION="Rare Secret"))
        if i <= 5:
            conditions.append(base_condition(pid, code="C_5", DESCRIPTION="Five"))
        if i <= 9:
            conditions.append(base_condition(pid, code="C_9", DESCRIPTION="Nine"))
        if i <= 10:
            conditions.append(base_condition(pid, code="C_10", DESCRIPTION="Ten"))
        if i <= 11:
            conditions.append(base_condition(pid, code="C_11", DESCRIPTION="Eleven"))
        if i <= 22:
            medications.append(base_medication(pid, START="2020-01-01T10:00:00Z"))
        if i <= 18:
            observations.append(base_observation(pid, DATE="2020-06-01T09:00:00Z", VALUE="6.2"))

    data_dir = make_folder(
        {
            "patients": patients,
            "conditions": conditions,
            "medications": medications,
            "observations": observations,
        },
        subdir="api35",
    )
    res = run_pipeline(data_dir, tmp_path / "out_api35", config=PipelineConfig(min_cohort_size=10))
    return res.db_path


def test_uniform_refusal_for_0_to_9_vs_200_for_10_and_11(make_folder, tmp_path: Path):
    db = _build_api_test_db(make_folder, tmp_path)
    client = TestClient(create_app(db))

    refusal_bodies: list[bytes] = []
    for code in ("C_0", "C_1", "C_5", "C_9"):
        resp = client.post(
            "/api/v1/cohort/count",
            json={"criteria": [{"id": "c", "domain": "condition", "codes": [code]}]},
        )
        assert resp.status_code == 403
        refusal_bodies.append(resp.content)
        payload = resp.json()
        assert payload["suppressed"] is True
        assert payload["patient_count"] is None

    # Byte-for-byte identical response across 0, 1, 5, and 9!
    assert len(set(refusal_bodies)) == 1

    # Boundary k=10 and k=11 MUST succeed with exact counts and zero patient IDs
    for code, expected in (("C_10", 10), ("C_11", 11)):
        resp = client.post(
            "/api/v1/cohort/count",
            json={"criteria": [{"id": "c", "domain": "condition", "codes": [code]}]},
        )
        assert resp.status_code == 200
        assert resp.json()["patient_count"] == expected
        assert "PAT-" not in resp.text


def test_complementary_suppression_2_and_3_strata(make_folder, tmp_path: Path):
    db = _build_api_test_db(make_folder, tmp_path)
    client = TestClient(create_app(db))

    # 2 strata: total=25, M=21, F=4 -> BOTH suppressed!
    r2 = client.post(
        "/api/v1/cohort/count",
        json={
            "criteria": [{"id": "c", "domain": "condition", "codes": ["C_2STRATA"]}],
            "stratify_by": "gender",
        },
    )
    assert r2.status_code == 200
    s2 = {x["value"]: x for x in r2.json()["strata"]}
    assert s2["F"]["suppressed"] is True and s2["F"]["suppression_type"] == "PRIMARY"
    assert s2["M"]["suppressed"] is True and s2["M"]["suppression_type"] == "COMPLEMENTARY"
    assert s2["F"]["patient_count"] is None and s2["M"]["patient_count"] is None

    # 3 strata: total=35, white=20, black=12, asian=3 -> asian PRIMARY + black COMPLEMENTARY!
    r3 = client.post(
        "/api/v1/cohort/count",
        json={
            "criteria": [{"id": "c", "domain": "condition", "codes": ["C_3STRATA"]}],
            "stratify_by": "race",
        },
    )
    assert r3.status_code == 200
    s3 = {x["value"]: x for x in r3.json()["strata"]}
    assert s3["asian"]["suppressed"] is True and s3["asian"]["suppression_type"] == "PRIMARY"
    assert s3["black"]["suppressed"] is True and s3["black"]["suppression_type"] == "COMPLEMENTARY"
    assert s3["white"]["suppressed"] is False and s3["white"]["patient_count"] == 20


def test_catalog_hides_rare_codes_under_10(make_folder, tmp_path: Path):
    db = _build_api_test_db(make_folder, tmp_path)
    client = TestClient(create_app(db))

    resp = client.get("/api/v1/catalog/conditions")
    assert resp.status_code == 200
    codes = {item["code"] for item in resp.json()["items"]}
    assert "C_10" in codes and "C_11" in codes and "C_3STRATA" in codes
    assert "C_RARE" not in codes and "C_1" not in codes and "C_5" not in codes and "C_9" not in codes


def test_sqli_disallowed_fields_and_rate_limit(make_folder, tmp_path: Path):
    db = _build_api_test_db(make_folder, tmp_path)
    app = create_app(db, rate_limit_max=5, rate_limit_window_s=3600)
    client = TestClient(app)

    # Disallowed fields rejected cleanly without echoing input payload
    for bad_body in (
        {"criteria": [], "zip": "02139"},
        {"criteria": [], "patient_id": "PAT-123"},
        {"criteria": [], "raw_sql": "SELECT * FROM dim_patient"},
        {"criteria": [], "stratify_by": "zip"},
    ):
        r = client.post("/api/v1/cohort/count", json=bad_body)
        assert r.status_code == 422
        assert "02139" not in r.text
        assert "SELECT *" not in r.text
        assert "Traceback" not in r.text

    # SQL injection string in filter code is safely bound as literal -> 0 patients -> uniform 403!
    sqli = "C_10' OR '1'='1' --"
    r_sqli = client.post(
        "/api/v1/cohort/count",
        json={"criteria": [{"id": "c", "domain": "condition", "codes": [sqli]}]},
    )
    assert r_sqli.status_code == 403
    assert r_sqli.json()["reason"] == "COHORT_BELOW_PRIVACY_THRESHOLD"
    assert "OR '1'='1" not in r_sqli.text

    # Funnel step-delta masking over HTTP: 35 -> 22 (-13 disclosed) -> 18 (-4 masked!)
    r_f = client.post(
        "/api/v1/cohort/funnel",
        json={
            "steps": [
                {"label": "All"},
                {"label": "Metformin", "criterion": {"id": "met", "domain": "medication", "codes": ["860975"]}},
                {"label": "HbA1c", "criterion": {"id": "a1c", "domain": "observation", "codes": ["4548-4"]}},
            ]
        },
    )
    assert r_f.status_code == 200
    f_steps = r_f.json()["steps"]
    assert f_steps[0]["patient_count"] == 35
    assert f_steps[1]["patient_count"] == 22
    assert f_steps[2]["suppressed"] is True
    assert f_steps[2]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"

    # Rate limit triggers 429 cleanly after 5 requests (2 already counted above)
    statuses = [
        client.get("/api/v1/catalog/conditions").status_code
        for _ in range(5)
    ]
    assert 429 in statuses
    assert len(app.state.query_audit_log) >= 5


def test_web_console_assets_and_security_headers(make_folder, tmp_path: Path):
    db = _build_api_test_db(make_folder, tmp_path)
    client = TestClient(create_app(db, dataset_mode="warehouse"))

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["dataset_mode"] == "warehouse"

    for path, expected_ctype in (
        ("/", "text/html"),
        ("/ui/styles.css", "text/css"),
        ("/ui/app.js", "application/javascript"),
    ):
        resp = client.get(path)
        assert resp.status_code == 200
        assert expected_ctype in resp.headers.get("content-type", "")
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("referrer-policy") == "no-referrer"
        csp = resp.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp

    # Ensure zero inline script blocks or inline event handlers in index.html
    html = client.get("/").text
    assert "onclick=" not in html.lower()
    assert "<script src=\"/ui/app.js\" defer></script>" in html


def test_research_funnel_and_adversarial_endpoints(make_folder, tmp_path: Path):
    db = _build_api_test_db(make_folder, tmp_path)
    client = TestClient(create_app(db))

    r_funnel = client.get("/api/v1/research/funnel")
    assert r_funnel.status_code == 200
    data = r_funnel.json()
    assert data["min_cohort_size"] == 10
    assert isinstance(data["steps"], list) and len(data["steps"]) == 6
    assert data["steps"][0]["patient_count"] == 35

    r_adv1 = client.post("/api/v1/adversarial/run")
    assert r_adv1.status_code == 200
    p1 = r_adv1.json()
    assert p1["total"] == 12
    assert p1["passed"] == 12
    assert p1["cached"] is False
    assert len(p1["results"]) == 12

    # Second call within TTL serves cached payload cleanly
    r_adv2 = client.post("/api/v1/adversarial/run")
    assert r_adv2.status_code == 200
    assert r_adv2.json()["cached"] is True


def test_asgi_synthetic_sandbox_cold_startup(monkeypatch, tmp_path: Path):
    import importlib

    import medveil.api.asgi as asgi_mod

    sandbox_dir = tmp_path / "asgi_sandbox"
    monkeypatch.setenv("MEDVEIL_SYNTHETIC_DEMO", "true")
    monkeypatch.setenv("MEDVEIL_DEMO_DIR", str(sandbox_dir))
    monkeypatch.delenv("MEDVEIL_DB_PATH", raising=False)

    reloaded = importlib.reload(asgi_mod)
    client = TestClient(reloaded.app)
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["dataset_mode"] == "synthetic_sandbox"

    r_fun = client.get("/api/v1/research/funnel")
    assert r_fun.status_code == 200
    assert r_fun.json()["steps"][4]["suppressed"] is True
    assert r_fun.json()["steps"][4]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
    assert client.get("/").status_code == 200


def test_forwarded_ip_rate_limit_isolation_and_audit_limit(make_folder, tmp_path: Path):
    db = _build_api_test_db(make_folder, tmp_path)
    client = TestClient(create_app(db, rate_limit_max=2, rate_limit_window_s=3600))

    h_a = {"X-Forwarded-For": "203.0.113.10, 10.0.0.1"}
    h_b = {"X-Forwarded-For": "203.0.113.20, 10.0.0.1"}

    # Client A exhausts its 2-request budget via /api/v1/audit/summary
    assert client.get("/api/v1/audit/summary", headers=h_a).status_code == 200
    assert client.get("/api/v1/audit/summary", headers=h_a).status_code == 200
    assert client.get("/api/v1/audit/summary", headers=h_a).status_code == 429

    # Client B behind the same proxy still has its own independent 2-request bucket
    assert client.get("/api/v1/audit/summary", headers=h_b).status_code == 200
    assert client.get("/api/v1/audit/summary", headers=h_b).status_code == 200
    assert client.get("/api/v1/audit/summary", headers=h_b).status_code == 429

