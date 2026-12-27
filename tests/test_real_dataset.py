"""Slow regression test running against the full 341 MB Coherent dataset (outside repo)."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from medveil.api.app import create_app
from medveil.config import PipelineConfig
from medveil.etl.pipeline import run_pipeline
from medveil.query.engine import QueryEngine, verify_dual_implementation
from medveil.query.privacy_gate import CohortRefusedError
from medveil.query.schema import (
    CohortCriterion,
    CohortQuery,
    ValueFilter,
    build_reference_research_funnel,
    build_reference_research_query,
)

REAL_DATA_DIR = Path("/Users/vaibhavpandey/Documents/Data/PROJECTS/dumroo/data/coherent-clinical-data-csv")


@pytest.mark.slow
def test_real_coherent_dataset_full_pipeline_and_dateshift_invariance(tmp_path: Path):
    if not REAL_DATA_DIR.exists():
        pytest.skip("Real Coherent CSV folder not present outside repo.")

    key = bytes.fromhex("ab" * 32)
    unshifted = run_pipeline(
        REAL_DATA_DIR,
        tmp_path / "unshifted",
        config=PipelineConfig(date_shift=False),
        key_override=key,
    )
    shifted = run_pipeline(
        REAL_DATA_DIR,
        tmp_path / "shifted",
        config=PipelineConfig(date_shift=True),
        key_override=key,
    )

    m = unshifted.manifest
    assert m["conservation"]["patients"]["physical_records"] == 3539
    assert m["conservation"]["conditions"]["physical_records"] == 35874
    assert m["conservation"]["medications"]["physical_records"] == 371210
    assert m["conservation"]["observations"]["physical_records"] == 1480409
    assert m["invariants"]["conservation_passed"] is True
    assert m["invariants"]["referential_integrity_passed"] is True
    assert m["invariants"]["unit_uniqueness_passed"] is True
    assert m["zero_pii_gate"]["passed"] is True
    assert m["zero_pii_gate"]["total_hits"] == 0
    assert m["durations_ms"]["total"] < 20000

    cohort = m["reference_cohort"]
    assert cohort["patients"] == 66
    assert cohort["qualifying_observation_rows"] == 658
    assert cohort["deceased_in_final_cohort"] == 33
    assert cohort["metformin_crosscheck"]["codes_and_names_agree"] is True
    assert [s["patients"] for s in cohort["funnel"]] == [3539, 382, 215, 215, 215, 206, 66]

    # Date-shift invariance must hold identically (delta = 0)
    assert shifted.manifest["reference_cohort"]["patients"] == 66
    assert shifted.manifest["reference_cohort"]["qualifying_observation_rows"] == 658
    assert shifted.manifest["reference_cohort"]["funnel"] == cohort["funnel"]
    assert shifted.manifest["zero_pii_gate"]["passed"] is True

    # All 164 distinct medications normalized to non-empty generic names
    con = duckdb.connect(str(unshifted.db_path), read_only=True)
    try:
        empty_drugs = con.execute(
            "SELECT count(*) FROM dim_medications_norm WHERE generic_name IS NULL OR trim(generic_name) = '' OR generic_name = 'unknown'"
        ).fetchone()[0]
        assert empty_drugs == 0
        # Verify real dataset rejections match our profiling
        rej = dict(
            con.execute(
                "SELECT source_table || ':' || rule_code, count(*) FROM audit_rejections GROUP BY 1"
            ).fetchall()
        )
        assert rej.get("medications:STOP_BEFORE_START") == 70
        assert rej.get("observations:EXACT_DUPLICATE") == 1249
    finally:
        con.close()

    # QueryEngine + Dual-Implementation Cross-Check + Live Step-Delta Suppression on Real Data!
    engine = QueryEngine(unshifted.db_path)
    q_res = engine.count_cohort(build_reference_research_query())
    assert q_res["patient_count"] == 66
    assert q_res["qualifying_rows"] == 658

    dual = verify_dual_implementation(REAL_DATA_DIR, unshifted.db_path)
    assert dual["matched"] is True
    assert dual["python_csv"]["patients"] == 66
    assert dual["python_csv"]["qualifying_rows"] == 658

    client = TestClient(create_app(unshifted.db_path))
    f_resp = client.post(
        "/api/v1/cohort/funnel",
        json=build_reference_research_funnel().model_dump(mode="json"),
    )
    assert f_resp.status_code == 200
    steps = f_resp.json()["steps"]
    assert steps[0]["patient_count"] == 3539
    assert steps[1]["patient_count"] == 382
    assert steps[2]["patient_count"] == 215
    assert steps[3]["patient_count"] == 215
    # Real dataset drop 215 -> 206 is exactly -9 (< 10) -> triggers Step-Delta Suppression live!
    assert steps[4]["suppressed"] is True
    assert steps[4]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
    assert steps[5]["patient_count"] == 66
    assert f_resp.json()["qualifying_rows"] == 658

    # Monotonicity sweep across HbA1c thresholds 3.0..9.0
    prev = 10**9
    for thr in (3.0, 4.5, 5.0, 5.7, 6.0, 6.5, 7.0, 8.0, 9.0):
        mq = CohortQuery(
            criteria=[
                CohortCriterion(id="t2dm", domain="condition", codes=["44054006"]),
                CohortCriterion(
                    id="a1c",
                    domain="observation",
                    codes=["4548-4"],
                    value_filter=ValueFilter(op=">", value=thr, unit="%"),
                ),
            ]
        )
        try:
            cur = engine.count_cohort(mq)["patient_count"]
        except CohortRefusedError:
            cur = 0
        assert cur <= prev
        prev = cur
