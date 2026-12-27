"""Slow regression test running against the full 341 MB Coherent dataset (outside repo)."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from medveil.config import PipelineConfig
from medveil.etl.pipeline import run_pipeline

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
