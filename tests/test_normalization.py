"""Normalization, chronology, deduplication, drug parser, and unit conversion tests."""

from __future__ import annotations

from pathlib import Path

import duckdb

from medveil.etl.drugs import normalize_drug
from medveil.etl.pipeline import run_pipeline
from medveil.etl.units import convert_value
from tests.conftest import (
    base_condition,
    base_medication,
    base_observation,
    base_patient,
)


def test_tricky_drug_normalizations():
    cases = [
        ("860975", "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet", "metformin"),
        ("860974", "Metformin hydrochloride 500 MG Oral Tablet [Glucophage]", "metformin"),
        ("205532", "Pulmozyme (Dornase Alfa)", "dornase alfa"),
        ("308971", "Carbamazepine[Tegretol]", "carbamazepine"),
        ("856980", "Acetaminophen/Hydrocodone", "acetaminophen + hydrocodone"),
        ("834357", "3 ML Amiodarone hydrocholoride 50 MG/ML Prefilled Syringe", "amiodarone"),
        ("1049221", "Acetaminophen 325 MG / oxyCODONE Hydrochloride 5 MG Oral Tablet", "acetaminophen + oxycodone"),
        ("106892", "insulin human  isophane 70 UNT/ML / Regular Insulin  Human 30 UNT/ML Injectable Suspension [Humulin]", "insulin isophane + insulin regular"),
        ("235389", "Mestranol / Norethynodrel [Enovid]", "mestranol + norethynodrel"),
        ("748856", "Yaz 28 Day Pack", "drospirenone + ethinyl estradiol"),
        ("1946840", "Verzenio 100 MG Oral Tablet", "abemaciclib"),
        ("1860154", "Abuse-Deterrent 12 HR Oxycodone Hydrochloride 15 MG Extended Release Oral Tablet", "oxycodone"),
        ("310325", "ferrous sulfate 325 MG Oral Tablet", "ferrous sulfate"),
        ("1362805", "Calcium Carbonate 1250 MG / Cholecalciferol 1000 UNT / Vitamin K 0.4 MG Chewable Tablet", "calcium carbonate + cholecalciferol + vitamin k"),
        ("2123111", "NDA020503 200 ACTUAT Albuterol 0.09 MG/ACTUAT Metered Dose Inhaler", "albuterol"),
    ]
    for code, desc, expected in cases:
        out = normalize_drug(code, desc)
        assert out.generic_name == expected, f"{desc!r} -> {out.generic_name!r}, expected {expected!r}"


def test_unit_convert_value_helper():
    val, unit = convert_value("4548-4", 48.0, "mmol/mol", "%")
    assert unit == "%"
    assert round(val, 2) == 6.54

    val_g, unit_g = convert_value("2339-0", 10.0, "mmol/L", "mg/dL")
    assert unit_g == "mg/dL"
    assert round(val_g, 2) == 180.18


def test_dates_chronology_units_dedup_orphans_and_sentinels(make_folder, tmp_path: Path):
    pid = "00000000-0000-4000-8000-000000000021"
    ghost = "99999999-9999-4999-8999-999999999999"
    data = make_folder(
        {
            "patients": [base_patient(pid, BIRTHDATE="1970-05-10", DEATHDATE="2020-06-10")],
            "conditions": [
                base_condition(pid, START="2018-01-01"),
                base_condition(pid, START="04/27/2003"),  # INVALID_DATE_FORMAT
                base_condition(pid, START="2019-02-30"),  # IMPOSSIBLE_DATE
                base_condition(pid, START="2099-01-01"),  # IMPOSSIBLE_DATE (future)
                base_condition(pid, START="1960-01-01"),  # EVENT_BEFORE_BIRTH
                base_condition(ghost, START="2018-01-01"),  # ORPHAN_PATIENT_FK
            ],
            "medications": [
                # Two distinct same-day prescriptions must NOT be deduplicated!
                base_medication(pid, START="2019-01-01T10:00:00Z", STOP="2019-01-01T10:00:00Z", DISPENSES="1"),
                base_medication(pid, START="2019-01-01T10:00:00Z", STOP="2019-06-01T10:00:00Z", DISPENSES="5"),
                # Vocabulary drift: alternate RxCUI 860974 with Glucophage brand
                base_medication(pid, START="2019-02-01T10:00:00Z", CODE="860974", DESCRIPTION="Metformin hydrochloride 500 MG Oral Tablet [Glucophage]"),
                # STOP before START -> quarantined
                base_medication(pid, START="2019-05-01T10:00:00Z", STOP="2019-04-28T10:00:00Z"),
                # +1d UTC death grace -> kept & disclosed
                base_medication(pid, START="2020-06-11T01:00:00Z", STOP=""),
                # +30d after death -> quarantined
                base_medication(pid, START="2020-07-10T10:00:00Z", STOP=""),
            ],
            "observations": [
                # Valid HbA1c in % + exact duplicate (drop 1)
                base_observation(pid, DATE="2020-01-10T09:00:00Z", VALUE="2.3", UNITS="%"),  # Synthea <3.0% preserved!
                base_observation(pid, DATE="2020-01-10T09:00:00Z", VALUE="2.3", UNITS="%"),  # EXACT_DUPLICATE
                # Convertible HbA1c in mmol/mol -> 48 mmol/mol == 6.54% > 5.7%
                base_observation(pid, DATE="2020-02-10T09:00:00Z", VALUE="48", UNITS="mmol/mol"),
                # Incompatible unit -> quarantined
                base_observation(pid, DATE="2020-03-10T09:00:00Z", VALUE="6.5", UNITS="kg"),
                # Impossible negative % -> quarantined
                base_observation(pid, DATE="2020-03-11T09:00:00Z", VALUE="-5.0", UNITS="%"),
                # Non-numeric value on numeric row -> quarantined
                base_observation(pid, DATE="2020-03-12T09:00:00Z", VALUE="not done", UNITS="%"),
                # Post-mortem Cause of Death with literal "null" unit -> KEPT + sentinel normalized!
                base_observation(pid, DATE="2020-08-01T09:00:00Z", CODE="69453-9", DESCRIPTION="Cause of Death", VALUE="MI", UNITS="null", TYPE="text"),
                # Multi-unit UCUM alias `[iU]/L` -> `U/L`
                base_observation(pid, DATE="2020-02-10T09:00:00Z", CODE="1742-6", DESCRIPTION="ALT", VALUE="30", UNITS="[iU]/L"),
                base_observation(pid, DATE="2020-02-11T09:00:00Z", CODE="1742-6", DESCRIPTION="ALT", VALUE="32", UNITS="U/L"),
                # Numeric code with whitespace/trailing .0
                base_observation(pid, DATE="2020-02-12T09:00:00Z", CODE="6768-6", DESCRIPTION="ALP", VALUE="70", UNITS="U/L"),
            ],
        }
    )
    res = run_pipeline(data, tmp_path / "out_norm")
    m = res.manifest
    assert m["invariants"]["conservation_passed"] is True
    assert m["invariants"]["unit_uniqueness_passed"] is True
    assert m["zero_pii_gate"]["passed"] is True

    rej_map = {(r["source_table"], r["rule_code"]): r["count"] for r in m["rejection_summary"]}
    assert rej_map[("conditions", "INVALID_DATE_FORMAT")] == 1
    assert rej_map[("conditions", "IMPOSSIBLE_DATE")] == 2
    assert rej_map[("conditions", "EVENT_BEFORE_BIRTH")] == 1
    assert rej_map[("conditions", "ORPHAN_PATIENT_FK")] == 1
    assert rej_map[("medications", "STOP_BEFORE_START")] == 1
    assert rej_map[("medications", "EVENT_AFTER_DEATH")] == 1
    assert rej_map[("observations", "EXACT_DUPLICATE")] == 1
    assert rej_map[("observations", "INCOMPATIBLE_LAB_UNIT")] == 1
    assert rej_map[("observations", "IMPOSSIBLE_LAB_VALUE")] == 1
    assert rej_map[("observations", "NON_NUMERIC_VALUE")] == 1

    # Vocabulary drift detected (860974 caught by generic_name='metformin')
    assert m["reference_cohort"]["metformin_crosscheck"]["codes_and_names_agree"] is False
    assert m["reference_cohort"]["metformin_crosscheck"]["rows_by_generic_name"] == 4
    assert m["reference_cohort"]["patients"] == 1
    assert m["reference_cohort"]["hba1c_rows_below_3_pct"] == 1

    # Verify literal "null" normalized and mmol/mol converted to ~6.54%
    con = duckdb.connect(str(res.db_path), read_only=True)
    try:
        cod_unit = con.execute(
            "SELECT canonical_unit FROM fact_observation WHERE code = '69453-9'"
        ).fetchone()[0]
        assert cod_unit is None
        a1c_conv = con.execute(
            "SELECT value_num, canonical_unit, was_unit_converted FROM fact_observation WHERE code = '4548-4' AND value_num > 5.0"
        ).fetchone()
        assert a1c_conv[1] == "%"
        assert a1c_conv[2] is True
        assert round(a1c_conv[0], 2) == 6.54
        # Ensure both same-day prescriptions were kept (4 total kept meds)
        assert con.execute("SELECT count(*) FROM fact_medication").fetchone()[0] == 4
    finally:
        con.close()


def test_mini_8_patients_reference_answer(mini_8_patients: Path, tmp_path: Path):
    res = run_pipeline(mini_8_patients, tmp_path / "out_mini8")
    assert res.manifest["reference_cohort"]["patients"] == 2
    assert res.manifest["reference_cohort"]["qualifying_observation_rows"] == 2
    assert res.manifest["invariants"]["conservation_passed"] is True
    assert res.manifest["zero_pii_gate"]["passed"] is True
