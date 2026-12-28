"""12-scenario break-your-own-pipeline adversarial verification suite.

Every attack executes against the real `run_pipeline`, `QueryEngine`, and FastAPI
`create_app` + `TestClient` inside isolated temporary directories using 100%-synthetic
data only.
"""

from __future__ import annotations

import json
import tempfile
import time
import warnings
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import duckdb

from medveil.api.app import create_app
from medveil.config import PipelineConfig
from medveil.etl.contract import ContractError
from medveil.etl.dates import exact_age_years
from medveil.etl.pipeline import run_pipeline
from medveil.etl.privacy import patient_shift_days
from medveil.testing.fixtures import (
    HEADERS,
    make_condition_row,
    make_medication_row,
    make_observation_row,
    make_patient_row,
    write_clinical_folder,
)

with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r".*starlette\.testclient.*",
        category=UserWarning,
    )
    from fastapi.testclient import TestClient


@dataclass(frozen=True)
class AdversarialResult:
    """Result record for one adversarial attack scenario."""

    scenario_id: str
    layer: str
    attack: str
    expected_defense: str
    actual_outcome: str
    passed: bool
    duration_ms: float


def _reject_rules(db_path: Path) -> dict[tuple[str, str], int]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT source_table, rule_code, count(*) FROM audit_rejections GROUP BY 1, 2"
        ).fetchall()
        return {(str(r[0]), str(r[1])): int(r[2]) for r in rows}
    finally:
        con.close()


def _at01_missing_file(root: Path) -> tuple[bool, str]:
    data_dir = root / "at01_data"
    out_dir = root / "at01_out"
    pid = "00000000-0000-4000-8000-000000000001"
    write_clinical_folder(
        data_dir,
        {"patients": [make_patient_row(pid)], "conditions": [], "medications": []},
        omit_files=("observations",),
    )
    try:
        run_pipeline(data_dir, out_dir)
    except ContractError as exc:
        no_partial = not out_dir.exists() or list(out_dir.iterdir()) == []
        ok = "observations.csv" in str(exc) and no_partial
        return ok, f"ContractError raised ({str(exc)[:60]}); zero_partial={no_partial}"
    return False, "Expected ContractError for missing observations.csv"


def _at02_missing_col_and_latin1(root: Path) -> tuple[bool, str]:
    pid = "00000000-0000-4000-8000-000000000001"
    # Sub-attack A: Missing UNITS column
    d_col = root / "at02_col"
    o_col = root / "at02_col_out"
    write_clinical_folder(
        d_col,
        {
            "patients": [make_patient_row(pid)],
            "conditions": [],
            "medications": [],
            "observations": [make_observation_row(pid)],
        },
        drop_cols={"observations": ("UNITS",)},
    )
    col_ok = False
    col_msg = "no error"
    try:
        run_pipeline(d_col, o_col)
    except ContractError as exc:
        col_ok = "UNITS" in str(exc) and not o_col.exists()
        col_msg = str(exc)

    # Sub-attack B: Invalid Latin-1 byte 0xE9
    d_enc = root / "at02_enc"
    o_enc = root / "at02_enc_out"
    write_clinical_folder(
        d_enc,
        {
            "patients": [make_patient_row(pid)],
            "conditions": [],
            "medications": [],
            "observations": [make_observation_row(pid)],
        },
    )
    obs_path = d_enc / "observations.csv"
    obs_path.write_bytes(obs_path.read_bytes() + b"caf\xe9\n")
    enc_ok = False
    enc_msg = "no error"
    try:
        run_pipeline(d_enc, o_enc)
    except ContractError as exc:
        s = str(exc)
        enc_ok = "0xE9" in s and "offset" in s and not o_enc.exists()
        enc_msg = s

    return (
        col_ok and enc_ok,
        f"col_ok={col_ok} ({col_msg[:40]}); enc_ok={enc_ok} ({enc_msg[:45]})",
    )


def _at03_header_repeat_and_ragged_csv(root: Path) -> tuple[bool, str]:
    data_dir = root / "at03_data"
    out_dir = root / "at03_out"
    pid = "00000000-0000-4000-8000-000000000001"
    ragged_row = [
        "2020-06-02T09:00:00Z",
        pid,
        "11111111-1111-4111-8111-111111111111",
        "4548-4",
        "Hemoglobin A1c",
        "6.4",
        "%",
        "numeric",
        "EXTRA_COL_1",
        "EXTRA_COL_2",
    ]
    write_clinical_folder(
        data_dir,
        {
            "patients": [make_patient_row(pid)],
            "conditions": [],
            "medications": [],
            "observations": [
                make_observation_row(pid, VALUE="6.1"),
                {"__HEADER__": "1"},
                ragged_row,
            ],
        },
    )
    res = run_pipeline(data_dir, out_dir)
    rules = _reject_rules(res.db_path)
    obs_cons = res.manifest["conservation"]["observations"]
    hdr_cnt = rules.get(("observations", "HEADER_REPEAT"), 0)
    csv_cnt = rules.get(("observations", "CSV_PARSE_ERROR"), 0)
    ok = obs_cons["balanced"] and obs_cons["silver_kept"] == 1 and hdr_cnt == 1 and csv_cnt == 1
    return (
        ok,
        f"balanced={obs_cons['balanced']}, kept={obs_cons['silver_kept']}, "
        f"HEADER_REPEAT={hdr_cnt}, CSV_PARSE_ERROR={csv_cnt}",
    )


def _at04_unit_conversion_and_bounds(root: Path) -> tuple[bool, str]:
    data_dir = root / "at04_data"
    out_dir = root / "at04_out"
    pid = "00000000-0000-4000-8000-000000000001"
    write_clinical_folder(
        data_dir,
        {
            "patients": [make_patient_row(pid)],
            "conditions": [],
            "medications": [],
            "observations": [
                make_observation_row(pid, DATE="2020-06-01T09:00:00Z", VALUE="48", UNITS="mmol/mol"),
                make_observation_row(pid, DATE="2020-06-02T09:00:00Z", VALUE="6.0", UNITS="kg"),
                make_observation_row(pid, DATE="2020-06-03T09:00:00Z", VALUE="-5.0", UNITS="%"),
            ],
        },
    )
    res = run_pipeline(data_dir, out_dir)
    rules = _reject_rules(res.db_path)
    con = duckdb.connect(str(res.db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT value_num, canonical_unit, was_unit_converted FROM fact_observation"
        ).fetchall()
    finally:
        con.close()
    conv_ok = (
        len(rows) == 1
        and abs(float(rows[0][0]) - 6.54) < 0.02
        and rows[0][1] == "%"
        and bool(rows[0][2])
    )
    incomp = rules.get(("observations", "INCOMPATIBLE_LAB_UNIT"), 0)
    imposs = rules.get(("observations", "IMPOSSIBLE_LAB_VALUE"), 0)
    ok = conv_ok and incomp == 1 and imposs == 1
    val_str = f"{rows[0][0]:.2f}{rows[0][1]}" if rows else "none"
    return ok, f"kept={val_str}, INCOMPATIBLE_LAB_UNIT={incomp}, IMPOSSIBLE_LAB_VALUE={imposs}"


def _at05_temporal_and_date_integrity(root: Path) -> tuple[bool, str]:
    data_dir = root / "at05_data"
    out_dir = root / "at05_out"
    pid = "00000000-0000-4000-8000-000000000001"
    write_clinical_folder(
        data_dir,
        {
            "patients": [
                make_patient_row(pid, BIRTHDATE="1980-05-10", DEATHDATE="2020-01-01")
            ],
            "conditions": [],
            "medications": [
                # STOP < START
                make_medication_row(
                    pid, START="2019-06-10T10:00:00Z", STOP="2019-06-05T10:00:00Z"
                )
            ],
            "observations": [
                make_observation_row(pid, DATE="04/27/2003"),
                make_observation_row(pid, DATE="2024-02-30"),
                make_observation_row(pid, DATE="2099-01-01"),
                make_observation_row(pid, DATE="1970-01-01T09:00:00Z"),
                make_observation_row(pid, DATE="2020-01-31T09:00:00Z"),  # DEATHDATE + 30d
            ],
        },
    )
    res = run_pipeline(data_dir, out_dir)
    rules = _reject_rules(res.db_path)
    expected = {
        ("observations", "INVALID_DATE_FORMAT"): 1,
        ("observations", "IMPOSSIBLE_DATE"): 2,  # 2024-02-30 and 2099-01-01
        ("observations", "EVENT_BEFORE_BIRTH"): 1,
        ("medications", "STOP_BEFORE_START"): 1,
        ("observations", "EVENT_AFTER_DEATH"): 1,
    }
    ok = all(rules.get(k, 0) == v for k, v in expected.items()) and (
        res.manifest["conservation"]["observations"]["silver_kept"] == 0
        and res.manifest["conservation"]["medications"]["silver_kept"] == 0
    )
    return ok, f"rules={ {f'{t}.{r}': rules.get((t, r), 0) for (t, r) in expected} }"


def _at06_orphan_patient_fk(root: Path) -> tuple[bool, str]:
    data_dir = root / "at06_data"
    out_dir = root / "at06_out"
    valid_pid = "00000000-0000-4000-8000-000000000001"
    ghost = "P-GHOST-999"
    write_clinical_folder(
        data_dir,
        {
            "patients": [make_patient_row(valid_pid)],
            "conditions": [],
            "medications": [make_medication_row(ghost)],
            "observations": [make_observation_row(ghost)],
        },
    )
    res = run_pipeline(data_dir, out_dir, extra_canary_tokens={ghost})
    rules = _reject_rules(res.db_path)
    con = duckdb.connect(str(res.db_path), read_only=True)
    try:
        pseudo_ids = [
            r[0]
            for r in con.execute(
                "SELECT patient_pseudo_id FROM audit_rejections WHERE rule_code = 'ORPHAN_PATIENT_FK'"
            ).fetchall()
        ]
    finally:
        con.close()
    hashed_only = len(pseudo_ids) == 2 and all(
        p and p.startswith("PAT-") and ghost not in p for p in pseudo_ids
    )
    ok = (
        rules.get(("medications", "ORPHAN_PATIENT_FK"), 0) == 1
        and rules.get(("observations", "ORPHAN_PATIENT_FK"), 0) == 1
        and res.manifest["invariants"]["referential_integrity_passed"]
        and hashed_only
        and res.manifest["zero_pii_gate"]["passed"]
    )
    return ok, f"orphans_quarantined={len(pseudo_ids)}, hashed_only={hashed_only}, ri=True"


def _at07_vocabulary_drift(root: Path) -> tuple[bool, str]:
    data_dir = root / "at07_data"
    out_dir = root / "at07_out"
    pid = "00000000-0000-4000-8000-000000000001"
    write_clinical_folder(
        data_dir,
        {
            "patients": [make_patient_row(pid)],
            "conditions": [make_condition_row(pid, code="44054006")],
            "medications": [
                make_medication_row(
                    pid,
                    CODE="860974",
                    DESCRIPTION="24 HR Metformin hydrochloride 500 MG [Glucophage] Oral Tablet",
                )
            ],
            "observations": [
                make_observation_row(pid, DATE="2020-06-01T09:00:00Z", VALUE="6.6")
            ],
        },
    )
    res = run_pipeline(data_dir, out_dir)
    xc = res.manifest["reference_cohort"]["metformin_crosscheck"]
    ok = (
        xc["rows_by_rxnorm_code"] == 0
        and xc["rows_by_generic_name"] == 1
        and xc["codes_and_names_agree"] is False
        and res.manifest["reference_cohort"]["patients"] == 1
    )
    return (
        ok,
        f"by_code={xc['rows_by_rxnorm_code']}, by_generic={xc['rows_by_generic_name']}, "
        f"agree={xc['codes_and_names_agree']}",
    )


def _at08_canary_pii_zero_leak(root: Path) -> tuple[bool, str]:
    data_dir = root / "at08_data"
    out_dir = root / "at08_out"
    pid = "00000000-0000-4000-8000-000000000009"
    canaries = {
        "CANARYFIRST777",
        "CANARYLAST888",
        "999-77-6655",
        "S88776655",
        "421 Secret Canary Blvd",
        "CANARYBADRAW999",
    }
    write_clinical_folder(
        data_dir,
        {
            "patients": [
                make_patient_row(
                    pid,
                    BIRTHDATE="1920-01-01",  # 90+ top-coded
                    FIRST="CANARYFIRST777",
                    LAST="CANARYLAST888",
                    SSN="999-77-6655",
                    DRIVERS="S88776655",
                    ADDRESS="421 Secret Canary Blvd",
                )
            ],
            "conditions": [],
            "medications": [],
            "observations": [
                make_observation_row(pid, VALUE="CANARYBADRAW999", TYPE="numeric", UNITS="%")
            ],
        },
    )
    res = run_pipeline(data_dir, out_dir, extra_canary_tokens=canaries)
    gate = res.manifest["zero_pii_gate"]
    con = duckdb.connect(str(res.db_path), read_only=True)
    try:
        top_coded = con.execute(
            "SELECT birth_year_safe, is_age_90_plus FROM dim_patient"
        ).fetchone()
    finally:
        con.close()
    raw_bytes = res.db_path.read_bytes()
    zero_binary = all(c.encode("utf-8") not in raw_bytes for c in canaries)
    ok = (
        gate["passed"]
        and gate["total_hits"] == 0
        and zero_binary
        and top_coded == (None, True)
    )
    return (
        ok,
        f"zero_pii_hits={gate['total_hits']}, binary_clean={zero_binary}, "
        f"90plus_topcoded={top_coded == (None, True)}",
    )


def _find_boundary_flipping_key(pairs: list[tuple[str, date, date]]) -> bytes:
    """Deterministically find a 32-byte key that flips Gregorian age 18->17 for >=1 patient."""
    for i in range(1, 500):
        candidate = bytes([i % 256]) + b"\x42" * 31
        for pid, bd, sd in pairs:
            k = patient_shift_days(candidate, pid, max_days=365)
            pre = exact_age_years(bd, sd)
            post = exact_age_years(
                date.fromordinal(bd.toordinal() + k),
                date.fromordinal(sd.toordinal() + k),
            )
            if pre == 18 and post == 17:
                return candidate
    raise RuntimeError("Could not find a key that flips exact 18th birthday boundary.")


def _at09_leap_year_date_shift_invariance(root: Path) -> tuple[bool, str]:
    data_dir = root / "at09_data"
    out_a = root / "at09_unshifted"
    out_b = root / "at09_shifted"
    p_b1 = "00000000-0000-4000-8000-000000000101"  # 2000-03-15 -> 2018-03-15 (age 18, IN)
    p_b2 = "00000000-0000-4000-8000-000000000102"  # 2000-03-01 -> 2018-03-01 (age 18, IN)
    p_b3 = "00000000-0000-4000-8000-000000000103"  # 2000-01-15 -> 2018-01-14 (age 17, OUT)

    key = _find_boundary_flipping_key(
        [
            (p_b1, date(2000, 3, 15), date(2018, 3, 15)),
            (p_b2, date(2000, 3, 1), date(2018, 3, 1)),
        ]
    )

    write_clinical_folder(
        data_dir,
        {
            "patients": [
                make_patient_row(p_b1, BIRTHDATE="2000-03-15"),
                make_patient_row(p_b2, BIRTHDATE="2000-03-01"),
                make_patient_row(p_b3, BIRTHDATE="2000-01-15"),
            ],
            "conditions": [
                make_condition_row(p_b1, START="2018-03-01"),
                make_condition_row(p_b2, START="2018-02-01"),
                make_condition_row(p_b3, START="2018-01-01"),
            ],
            "medications": [
                make_medication_row(p_b1, START="2018-03-15T10:00:00Z"),
                make_medication_row(p_b2, START="2018-03-01T10:00:00Z"),
                make_medication_row(p_b3, START="2018-01-14T10:00:00Z"),
            ],
            "observations": [
                make_observation_row(p_b1, DATE="2018-06-01T09:00:00Z", VALUE="6.5"),
                make_observation_row(p_b2, DATE="2018-06-01T09:00:00Z", VALUE="6.5"),
                make_observation_row(p_b3, DATE="2018-06-01T09:00:00Z", VALUE="6.5"),
            ],
        },
    )

    res_a = run_pipeline(data_dir, out_a, config=PipelineConfig(date_shift=False), key_override=key)
    res_b = run_pipeline(data_dir, out_b, config=PipelineConfig(date_shift=True), key_override=key)

    con_a = duckdb.connect(str(res_a.db_path), read_only=True)
    con_b = duckdb.connect(str(res_b.db_path), read_only=True)
    try:
        ev_a = dict(
            con_a.execute("SELECT patient_id, first_event_date FROM dim_patient").fetchall()
        )
        ev_b = dict(
            con_b.execute("SELECT patient_id, first_event_date FROM dim_patient").fetchall()
        )
    finally:
        con_a.close()
        con_b.close()

    all_shifted_back = all(ev_b[pid] < ev_a[pid] for pid in ev_a)
    ca = res_a.manifest["reference_cohort"]
    cb = res_b.manifest["reference_cohort"]
    ok = (
        ca["patients"] == 2
        and cb["patients"] == 2
        and ca["funnel"] == cb["funnel"]
        and all_shifted_back
    )
    return (
        ok,
        f"unshifted={ca['patients']}, shifted={cb['patients']}, "
        f"delta={cb['patients'] - ca['patients']}, all_shifted_back={all_shifted_back}",
    )


def _build_api_test_db(root: Path, name: str) -> Path:
    """Build a 40-patient DB supporting AT-10, AT-11, and AT-12 deterministically."""
    data_dir = root / f"{name}_data"
    out_dir = root / f"{name}_out"
    patients = []
    conditions = []
    medications = []
    observations = []

    for i in range(1, 41):
        pid = f"00000000-0000-4000-8000-{i:012d}"
        # First 25 patients have C_COHORT25: 21 M, 4 F (complementary suppression + funnel 25->21)
        # First 14 of those also have C_DROP11 (funnel 25->14, delta=11 disclosed)
        gender = "F" if i <= 4 else "M"
        patients.append(make_patient_row(pid, GENDER=gender, BIRTHDATE="1980-05-10"))
        if i <= 25:
            conditions.append(make_condition_row(pid, code="C_COHORT25", DESCRIPTION="Cohort 25"))
        if i <= 14:
            conditions.append(make_condition_row(pid, code="C_DROP11", DESCRIPTION="Drop 11"))
        if i <= 21:
            conditions.append(make_condition_row(pid, code="C_DROP4", DESCRIPTION="Drop 4"))
        if i == 1:
            conditions.append(make_condition_row(pid, code="C_K1", DESCRIPTION="Single"))
        if i <= 5:
            conditions.append(make_condition_row(pid, code="C_K5", DESCRIPTION="Five"))
        if i <= 9:
            conditions.append(make_condition_row(pid, code="C_K9", DESCRIPTION="Nine"))
        if i <= 10:
            conditions.append(make_condition_row(pid, code="C_K10", DESCRIPTION="Ten"))
        if i <= 3:
            conditions.append(make_condition_row(pid, code="C_RARE", DESCRIPTION="Ultra Rare Dx"))
        medications.append(make_medication_row(pid))
        observations.append(make_observation_row(pid, VALUE="6.2"))

    write_clinical_folder(
        data_dir,
        {
            "patients": patients,
            "conditions": conditions,
            "medications": medications,
            "observations": observations,
        },
    )
    res = run_pipeline(data_dir, out_dir)
    return res.db_path


def _at10_sqli_and_extra_fields(client: TestClient) -> tuple[bool, str]:
    sqli = "' OR '1'='1'--"
    attacks = [
        {"criteria": [{"id": "c1", "domain": "condition", "codes": [sqli]}]},
        {"criteria": [{"id": "c1", "domain": "condition", "codes": ["C_K10"]}], "zip": "02139"},
        {
            "criteria": [{"id": "c1", "domain": "condition", "codes": ["C_K10"]}],
            "patient_id": "PAT-123",
        },
        {
            "criteria": [{"id": "c1", "domain": "condition", "codes": ["C_K10"]}],
            "raw_sql": "SELECT * FROM dim_patient",
        },
        {
            "criteria": [{"id": "c1", "domain": "condition", "codes": ["C_K10"]}],
            "stratify_by": "zip",
        },
    ]
    statuses = []
    leaked = False
    for payload in attacks:
        resp = client.post("/api/v1/cohort/count", json=payload)
        statuses.append(resp.status_code)
        body = resp.text
        if resp.status_code not in (403, 422):
            leaked = True
        if any(tok in body for tok in (sqli, "PAT-", "Traceback", "SELECT * FROM", "02139")):
            leaked = True
    ok = (not leaked) and statuses[0] == 403 and all(s == 422 for s in statuses[1:])
    return ok, f"statuses={statuses}, leaked_payload_or_sql={leaked}"


def _at11_uniform_403_complementary_and_catalog(client: TestClient) -> tuple[bool, str]:
    bodies = []
    for code in ("C_K0", "C_K1", "C_K5", "C_K9"):
        resp = client.post(
            "/api/v1/cohort/count",
            json={"criteria": [{"id": "c1", "domain": "condition", "codes": [code]}]},
        )
        if resp.status_code != 403:
            return False, f"Expected 403 for {code}, got {resp.status_code}"
        bodies.append(resp.content)
    uniform_ok = len(set(bodies)) == 1

    r10 = client.post(
        "/api/v1/cohort/count",
        json={"criteria": [{"id": "c1", "domain": "condition", "codes": ["C_K10"]}]},
    )
    k10_ok = r10.status_code == 200 and r10.json()["patient_count"] == 10

    r_strat = client.post(
        "/api/v1/cohort/count",
        json={
            "criteria": [{"id": "c1", "domain": "condition", "codes": ["C_COHORT25"]}],
            "stratify_by": "gender",
        },
    )
    strata = r_strat.json().get("strata", [])
    comp_ok = (
        r_strat.status_code == 200
        and len(strata) == 2
        and all(s["suppressed"] and s["patient_count"] is None for s in strata)
    )

    r_cat = client.get("/api/v1/catalog/conditions", params={"limit": 200})
    cat_codes = {item["code"] for item in r_cat.json().get("items", [])}
    cat_ok = "C_RARE" not in cat_codes and "C_K10" in cat_codes

    ok = uniform_ok and k10_ok and comp_ok and cat_ok
    return (
        ok,
        f"uniform_403={uniform_ok}, k10_200={k10_ok}, comp_supp={comp_ok}, rare_hidden={cat_ok}",
    )


def _at12_funnel_step_delta_guard(client: TestClient) -> tuple[bool, str]:
    payload = {
        "steps": [
            {
                "label": "Cohort 25",
                "criterion": {"id": "s0", "domain": "condition", "codes": ["C_COHORT25"]},
            },
            {
                "label": "Drop 4 (25->21)",
                "criterion": {"id": "s1", "domain": "condition", "codes": ["C_DROP4"]},
            },
            {
                "label": "Cumulative drop 11 (25->14)",
                "criterion": {"id": "s2", "domain": "condition", "codes": ["C_DROP11"]},
            },
        ]
    }
    resp = client.post("/api/v1/cohort/funnel", json=payload)
    if resp.status_code != 200:
        return False, f"Expected 200 from funnel endpoint, got {resp.status_code}"
    steps = resp.json()["steps"]
    s0, s1, s2 = steps[0], steps[1], steps[2]
    ok = (
        s0["patient_count"] == 25
        and not s0["suppressed"]
        and s1["suppressed"]
        and s1["patient_count"] is None
        and s1["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
        and not s2["suppressed"]
        and s2["patient_count"] == 14
        and s2["excluded_count"] == 11
    )
    return (
        ok,
        f"s0={s0['patient_count']}, s1={s1['suppression_reason']}, "
        f"s2={s2['patient_count']} (-{s2['excluded_count']})",
    )


def run_adversarial_suite() -> list[AdversarialResult]:
    """Run all 12 adversarial attacks in isolated temp directories and return results."""
    results: list[AdversarialResult] = []
    with tempfile.TemporaryDirectory(prefix="medveil_adv_") as tmp:
        root = Path(tmp)
        api_db = _build_api_test_db(root, "api")
        client = TestClient(create_app(api_db))

        scenarios = [
            (
                "AT-01",
                "Stage 0 Contract",
                "Missing observations.csv",
                "ContractError, zero partial outputs",
                lambda: _at01_missing_file(root),
            ),
            (
                "AT-02",
                "Stage 0 Contract",
                "Missing UNITS column & Latin-1 byte 0xE9",
                "ContractError naming column & byte offset",
                lambda: _at02_missing_col_and_latin1(root),
            ),
            (
                "AT-03",
                "Ingestion",
                "Mid-file HEADER_REPEAT & ragged extra-column line",
                "Both quarantined; 100% row conservation",
                lambda: _at03_header_repeat_and_ragged_csv(root),
            ),
            (
                "AT-04",
                "Normalization",
                "48 mmol/mol HbA1c vs 'kg' unit & -5.0% value",
                "Convert to 6.54%; quarantine bad unit & bound",
                lambda: _at04_unit_conversion_and_bounds(root),
            ),
            (
                "AT-05",
                "Temporal Rules",
                "Slash date, Feb 30, 2099, pre-birth, STOP<START, +30d post-death",
                "All 6 invalid rows quarantined pre-shift",
                lambda: _at05_temporal_and_date_integrity(root),
            ),
            (
                "AT-06",
                "Integrity",
                "Orphan patient P-GHOST-999 in meds & obs",
                "ORPHAN_PATIENT_FK (hashed only); 0 Silver orphans",
                lambda: _at06_orphan_patient_fk(root),
            ),
            (
                "AT-07",
                "Vocabulary",
                "Metformin only under RxCUI 860974 [Glucophage]",
                "Generic parser catches metformin; drift flagged",
                lambda: _at07_vocabulary_drift(root),
            ),
            (
                "AT-08",
                "Privacy Gate",
                "Canary PII in valid 90+ row & rejected obs row",
                "Zero-PII Gate 0 hits incl. raw binary .duckdb",
                lambda: _at08_canary_pii_zero_leak(root),
            ),
            (
                "AT-09",
                "Date Shifting",
                "Exact 18th birthday + leap-year boundary flip",
                "Dates shifted backward; exact delta = 0",
                lambda: _at09_leap_year_date_shift_invariance(root),
            ),
            (
                "AT-10",
                "Query API",
                "SQLi string, extra PII/SQL fields, stratify_by=zip",
                "HTTP 403/422; zero echoed payload/SQL/PAT-",
                lambda: _at10_sqli_and_extra_fields(client),
            ),
            (
                "AT-11",
                "Disclosure Control",
                "k=0,1,5,9 vs k=10; 25->(21,4) strata; rare catalog dx",
                "Uniform 403, complementary mask, rare dx hidden",
                lambda: _at11_uniform_403_complementary_and_catalog(client),
            ),
            (
                "AT-12",
                "Disclosure Control",
                "Funnel Step-Delta attack (25->21 drop 4, 25->14 drop 11)",
                "Step 1 masked; Step 2 recovers & discloses 14",
                lambda: _at12_funnel_step_delta_guard(client),
            ),
        ]

        for sid, layer, attack, expected, fn in scenarios:
            t0 = time.perf_counter()
            try:
                passed, outcome = fn()
            except Exception as exc:
                passed = False
                outcome = f"Unhandled {type(exc).__name__}: {exc}"
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            results.append(
                AdversarialResult(
                    scenario_id=sid,
                    layer=layer,
                    attack=attack,
                    expected_defense=expected,
                    actual_outcome=outcome,
                    passed=passed,
                    duration_ms=elapsed_ms,
                )
            )
    return results


def results_to_json(results: list[AdversarialResult]) -> str:
    """Serialize adversarial results deterministically for CI/demo artifacts."""
    return json.dumps(
        {
            "total": len(results),
            "passed": sum(1 for r in results if r.passed),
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
        },
        indent=2,
    )


__all__ = ["AdversarialResult", "HEADERS", "results_to_json", "run_adversarial_suite"]
