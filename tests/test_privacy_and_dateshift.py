"""Privacy, Zero-PII binary scan, pseudonymization, leap-year date shift, and determinism tests."""

from __future__ import annotations

import json
import secrets
from pathlib import Path

import duckdb
import pytest

from medveil.config import PipelineConfig, resolve_pseudo_key
from medveil.etl.pipeline import run_pipeline
from medveil.etl.privacy import (
    FORBIDDEN_PII_COLUMNS,
    patient_shift_days,
    pseudonymize_id,
    register_duckdb_hmac_macros,
)
from tests.conftest import (
    base_condition,
    base_medication,
    base_observation,
    base_patient,
)


def test_weak_env_key_rejected(monkeypatch):
    monkeypatch.setenv("MEDVEIL_PSEUDO_KEY", "too-short-salt")
    with pytest.raises(ValueError):
        resolve_pseudo_key()


def test_duckdb_hmac_matches_python_stdlib_exact():
    key = secrets.token_bytes(32)
    con = duckdb.connect(":memory:")
    register_duckdb_hmac_macros(con, key)
    sample = "AbC-123-def-456"
    for domain, prefix in (("patient", "PAT"), ("encounter", "ENC"), ("payer", "PAY")):
        got = con.execute(
            "SELECT mv_pseudo_id(?, ?, ?)", [domain, prefix, sample]
        ).fetchone()[0]
        assert got == pseudonymize_id(key, domain, sample)
    got_shift = con.execute("SELECT mv_shift_days(?, 365)", [sample]).fetchone()[0]
    assert got_shift == patient_shift_days(key, sample, 365)
    con.close()


def test_canary_pii_zero_leak_including_quarantine_and_binary(make_folder, tmp_path: Path):
    canary_pid = "deadbeef-cafe-4bad-babe-0123456789ab"
    canary_first = "ZaphodCanary999"
    canary_last = "BeeblebroxCanary888"
    canary_ssn = "987-65-4321"
    canary_addr = "42 Improbability Drive Suite 9"
    canary_zip = "03601"
    canaries = {canary_pid, canary_first, canary_last, canary_ssn, canary_addr, canary_zip}

    # Include BOTH a valid canary patient AND a malformed canary row forced into audit_rejections!
    data = make_folder(
        {
            "patients": [
                base_patient(
                    canary_pid,
                    FIRST=canary_first,
                    LAST=canary_last,
                    SSN=canary_ssn,
                    ADDRESS=canary_addr,
                    ZIP=canary_zip,
                    BIRTHDATE="1930-01-01",  # Age > 89 -> must top-code to 90+!
                ),
                base_patient(
                    "badbeef0-cafe-4bad-babe-0123456789ac",
                    FIRST="QuarantineCanary777",
                    LAST="BadDateLast666",
                    SSN="555-44-3322",
                    ADDRESS="999 Malformed Lane",
                    BIRTHDATE="04/27/2003",  # Forced into audit_rejections!
                ),
            ],
            "conditions": [base_condition(canary_pid)],
            "medications": [base_medication(canary_pid)],
            "observations": [base_observation(canary_pid, VALUE="6.4")],
        }
    )
    canaries.update({"QuarantineCanary777", "BadDateLast666", "555-44-3322", "999 Malformed Lane"})

    res = run_pipeline(
        data,
        tmp_path / "out_canary",
        config=PipelineConfig(date_shift=True),
        extra_canary_tokens=canaries,
    )
    assert res.manifest["zero_pii_gate"]["passed"] is True
    assert res.manifest["zero_pii_gate"]["total_hits"] == 0

    # Extra explicit assertions: no forbidden columns & 90+ top-coding & zero canary bytes
    db_bytes = res.db_path.read_bytes()
    for tok in canaries:
        assert tok.encode("utf-8") not in db_bytes
    manifest_text = res.manifest_path.read_text(encoding="utf-8")
    for tok in canaries:
        assert tok not in manifest_text

    con = duckdb.connect(str(res.db_path), read_only=True)
    try:
        cols = {
            r[0].lower()
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'main'"
            ).fetchall()
        }
        assert cols.isdisjoint(FORBIDDEN_PII_COLUMNS)
        p_row = con.execute(
            "SELECT birth_year_safe, is_age_90_plus, age_band_5, age_band_10 FROM dim_patient"
        ).fetchone()
        assert p_row == (None, True, "90+", "90+")
        # Ensure malformed patient landed in audit_rejections with ZERO raw date or PII
        rej_cnt = con.execute(
            "SELECT count(*) FROM audit_rejections WHERE rule_code = 'INVALID_DATE_FORMAT'"
        ).fetchone()[0]
        assert rej_cnt == 1
    finally:
        con.close()


def test_ephemeral_key_unlinkability_vs_fixed_key_determinism(mini_8_patients: Path, tmp_path: Path):
    r1 = run_pipeline(mini_8_patients, tmp_path / "e1")
    r2 = run_pipeline(mini_8_patients, tmp_path / "e2")

    c1 = duckdb.connect(str(r1.db_path), read_only=True)
    c2 = duckdb.connect(str(r2.db_path), read_only=True)
    try:
        ids1 = {r[0] for r in c1.execute("SELECT patient_id FROM dim_patient").fetchall()}
        ids2 = {r[0] for r in c2.execute("SELECT patient_id FROM dim_patient").fetchall()}
    finally:
        c1.close()
        c2.close()
    assert ids1.isdisjoint(ids2), "Ephemeral CSPRNG keys must produce unlinkable pseudonyms!"

    fixed_key = secrets.token_bytes(32)
    f1 = run_pipeline(mini_8_patients, tmp_path / "f1", key_override=fixed_key)
    f2 = run_pipeline(mini_8_patients, tmp_path / "f2", key_override=fixed_key)
    m1 = json.loads(f1.manifest_path.read_text(encoding="utf-8"))
    m2 = json.loads(f2.manifest_path.read_text(encoding="utf-8"))
    for drop in ("run_id", "timestamp_utc", "durations_ms"):
        m1.pop(drop, None)
        m2.pop(drop, None)
    assert m1 == m2, "Fixed key runs on same folder must produce identical manifests!"


def test_leap_year_boundary_date_shift_invariance(make_folder, tmp_path: Path):
    """Prove constant-day shift does NOT flip exact age >= 18 across leap-year boundaries!

    Case A: BIRTHDATE=2000-03-15, START=2018-03-15 -> exact age 18 (elapsed = 6,574 days).
            Shifting backward by k=-60 lands on 2000-01-15 -> 2018-01-14 (Gregorian age 17!).
    Case B: BIRTHDATE=2000-03-01, START=2018-03-01 -> exact age 18 (elapsed = 6,574 days).
            Shifting backward by k=-1 lands on 2000-02-29 -> 2018-02-28 (Gregorian age 17!).
    Case C: BIRTHDATE=2000-01-15, START=2018-01-14 -> exact age 17 (MUST remain excluded!).
    """
    p_a = "10000000-0000-4000-8000-00000000000a"
    p_b = "10000000-0000-4000-8000-00000000000b"
    p_c = "10000000-0000-4000-8000-00000000000c"
    data = make_folder(
        {
            "patients": [
                base_patient(p_a, BIRTHDATE="2000-03-15"),
                base_patient(p_b, BIRTHDATE="2000-03-01"),
                base_patient(p_c, BIRTHDATE="2000-01-15"),
            ],
            "conditions": [base_condition(p_a), base_condition(p_b), base_condition(p_c)],
            "medications": [
                base_medication(p_a, START="2018-03-15T10:00:00Z"),
                base_medication(p_b, START="2018-03-01T10:00:00Z"),
                base_medication(p_c, START="2018-01-14T10:00:00Z"),
            ],
            "observations": [
                base_observation(p_a, DATE="2018-04-01T09:00:00Z", VALUE="6.2"),
                base_observation(p_b, DATE="2018-04-01T09:00:00Z", VALUE="6.2"),
                base_observation(p_c, DATE="2018-04-01T09:00:00Z", VALUE="6.2"),
            ],
        }
    )

    for trial in range(5):
        key = secrets.token_bytes(32)
        unshifted = run_pipeline(
            data, tmp_path / f"u_{trial}", config=PipelineConfig(date_shift=False), key_override=key
        )
        shifted = run_pipeline(
            data, tmp_path / f"s_{trial}", config=PipelineConfig(date_shift=True), key_override=key
        )
        assert unshifted.manifest["reference_cohort"]["patients"] == 2
        assert shifted.manifest["reference_cohort"]["patients"] == 2
        assert unshifted.manifest["reference_cohort"]["funnel"] == shifted.manifest["reference_cohort"]["funnel"]

        # Verify dates actually shifted backward!
        cu = duckdb.connect(str(unshifted.db_path), read_only=True)
        cs = duckdb.connect(str(shifted.db_path), read_only=True)
        try:
            u_dates = dict(cu.execute("SELECT patient_id, start_date FROM fact_medication").fetchall())
            s_dates = dict(cs.execute("SELECT patient_id, start_date FROM fact_medication").fetchall())
            for pid in u_dates:
                assert s_dates[pid] < u_dates[pid]
        finally:
            cu.close()
            cs.close()
