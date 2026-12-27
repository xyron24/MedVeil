"""Declarative CohortQuery DSL, unit conversion, monotonicity, and Attrition Funnel tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from medveil.etl.pipeline import run_pipeline
from medveil.query.compiler import QueryValidationError, compile_cohort_query
from medveil.query.engine import QueryEngine, verify_dual_implementation
from medveil.query.privacy_gate import CohortRefusedError, apply_funnel_privacy
from medveil.query.schema import (
    AgeConstraint,
    CohortCriterion,
    CohortQuery,
    FunnelQuery,
    FunnelStep,
    TemporalConstraint,
    ValueFilter,
    build_reference_research_funnel,
    build_reference_research_query,
)
from tests.conftest import (
    base_condition,
    base_medication,
    base_observation,
    base_patient,
)


def _build_synthetic_cohort_db(make_folder, tmp_path: Path) -> tuple[Path, Path]:
    """Build a 30-patient synthetic warehouse supporting multiple cohort questions."""
    patients = []
    conditions = []
    medications = []
    observations = []

    for i in range(1, 31):
        pid = f"20000000-0000-4000-8000-{i:012d}"
        gender = "M" if i <= 20 else "F"
        patients.append(
            base_patient(
                pid,
                BIRTHDATE="1975-03-10",
                GENDER=gender,
                SSN=f"999-20-{i:04d}",
            )
        )
        # All 30 have T2DM
        conditions.append(base_condition(pid, code="44054006", START="2017-01-01"))
        # First 24 have hypertension
        if i <= 24:
            conditions.append(
                base_condition(pid, code="38341003", START="2017-06-01", DESCRIPTION="Hypertension")
            )
        # First 22 on metformin (i=1..22); i=1..12 also on lisinopril combo pill
        if i <= 22:
            medications.append(base_medication(pid, START="2019-01-10T10:00:00Z"))
        if i <= 12:
            medications.append(
                base_medication(
                    pid,
                    START="2019-03-01T10:00:00Z",
                    CODE="197884",
                    DESCRIPTION="Hydrochlorothiazide 12.5 MG / Lisinopril 10 MG Oral Tablet",
                )
            )
        # HbA1c post-metformin:
        # i=1..16 have HbA1c = 6.0 + 0.2*(i%5) (> 5.7%), i=17..22 have NO post-metformin HbA1c?
        # Let i=1..18 have post-metformin HbA1c (so 22 -> 18 drops 4 < 10 -> triggers STEP_DELTA!)
        if i <= 16:
            observations.append(
                base_observation(
                    pid,
                    DATE="2020-02-01T09:00:00Z",
                    VALUE=f"{6.0 + (i % 4) * 0.5:.1f}",
                )
            )
            observations.append(
                base_observation(
                    pid,
                    DATE="2020-08-01T09:00:00Z",
                    VALUE=f"{6.2 + (i % 3) * 0.6:.1f}",
                )
            )
        elif i in (17, 18):
            observations.append(
                base_observation(pid, DATE="2020-02-01T09:00:00Z", VALUE="5.2")
            )
        # Glucose in mg/dL for first 12 patients (> 180.18 mg/dL == 10.0 mmol/L)
        if i <= 12:
            observations.append(
                base_observation(
                    pid,
                    DATE="2020-05-01T09:00:00Z",
                    CODE="2339-0",
                    DESCRIPTION="Glucose",
                    VALUE="200.0",
                    UNITS="mg/dL",
                )
            )

    data_dir = make_folder(
        {
            "patients": patients,
            "conditions": conditions,
            "medications": medications,
            "observations": observations,
        },
        subdir="cohort30",
    )
    res = run_pipeline(data_dir, tmp_path / "out30")
    return data_dir, res.db_path


def test_schema_rejects_cycles_and_forbidden_fields():
    with pytest.raises(ValidationError):
        CohortQuery(
            criteria=[
                CohortCriterion(id="a", domain="condition", codes=["44054006"]),
                CohortCriterion(id="b", domain="medication", codes=["860975"]),
            ],
            temporal_constraints=[
                TemporalConstraint(event_id="a", reference_event_id="b", relation="strictly_after"),
                TemporalConstraint(event_id="b", reference_event_id="a", relation="strictly_after"),
            ],
        )

    with pytest.raises(ValidationError):
        CohortQuery.model_validate({"raw_sql": "SELECT * FROM dim_patient"})

    with pytest.raises(ValidationError):
        CohortQuery.model_validate({"stratify_by": "zip"})


def test_compile_rejects_incompatible_unit():
    q = CohortQuery(
        criteria=[
            CohortCriterion(
                id="a1c",
                domain="observation",
                codes=["4548-4"],
                value_filter=ValueFilter(op=">", value=5.7, unit="kg"),
            )
        ]
    )
    with pytest.raises(QueryValidationError):
        compile_cohort_query(q, {"4548-4": "%"})


def test_composable_queries_combo_ingredients_negation_and_unit_conversion(make_folder, tmp_path: Path):
    data_dir, db_path = _build_synthetic_cohort_db(make_folder, tmp_path)
    engine = QueryEngine(db_path)

    # 1. Reference question -> 16 patients, 32 qualifying observation rows
    ref = engine.count_cohort(build_reference_research_query())
    assert ref["patient_count"] == 16
    assert ref["qualifying_rows"] == 32

    # 2. Brand-new clinical question: Hypertension + lisinopril (combo ingredient!) + glucose > 10 mmol/L
    htn_q = CohortQuery(
        criteria=[
            CohortCriterion(id="htn", domain="condition", codes=["38341003"]),
            CohortCriterion(
                id="lisi",
                domain="medication",
                generic_names=["lisinopril"],
                match_combo_ingredients=True,
                occurrence="earliest",
            ),
            CohortCriterion(
                id="gluc",
                domain="observation",
                codes=["2339-0"],
                value_filter=ValueFilter(op=">", value=10.0, unit="mmol/L"),
            ),
        ],
        temporal_constraints=[
            TemporalConstraint(event_id="gluc", reference_event_id="lisi", relation="strictly_after")
        ],
        age_constraints=[AgeConstraint(at_event_id="lisi", op=">=", years=18)],
    )
    htn_res = engine.count_cohort(htn_q)
    assert htn_res["patient_count"] == 12

    # 3. Negation: T2DM patients NOT on metformin -> 30 - 22 = 8 -> MUST refuse (< 10)!
    neg_q = CohortQuery(
        criteria=[
            CohortCriterion(id="t2dm", domain="condition", codes=["44054006"]),
            CohortCriterion(id="met", domain="medication", codes=["860975"], negate=True),
        ]
    )
    with pytest.raises(CohortRefusedError):
        engine.count_cohort(neg_q)

    # 4. Monotonicity sweep across HbA1c thresholds 5.0..9.0
    counts = []
    for thr in (5.0, 5.7, 6.0, 6.5, 7.0):
        q = CohortQuery(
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
            counts.append(engine.count_cohort(q)["patient_count"])
        except CohortRefusedError:
            counts.append(0)
    assert all(a >= b for a, b in zip(counts[:-1], counts[1:], strict=True))

    # 5. Dual-implementation cross-check matches identically
    dual = verify_dual_implementation(data_dir, db_path)
    assert dual["matched"] is True
    assert dual["python_csv"]["patients"] == 16
    assert dual["python_csv"]["qualifying_rows"] == 32


def test_funnel_step_delta_suppression_unit_and_integration(make_folder, tmp_path: Path):
    # Unit test for Step-Delta < 10 masking & cumulative recovery
    unit_out = apply_funnel_privacy(
        [
            {"step": 0, "label": "All", "raw_patients": 100},
            {"step": 1, "label": "Small drop 5", "raw_patients": 95},  # masked!
            {"step": 2, "label": "Big cumulative drop 40", "raw_patients": 60},  # disclosed (100-60=40)
            {"step": 3, "label": "Below k", "raw_patients": 7},  # halted!
            {"step": 4, "label": "Downstream", "raw_patients": 5},  # halted!
        ],
        min_cohort_size=10,
    )
    steps = unit_out["steps"]
    assert steps[0]["patient_count"] == 100
    assert steps[1]["suppressed"] is True
    assert steps[1]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
    assert steps[2]["suppressed"] is False
    assert steps[2]["patient_count"] == 60
    assert steps[2]["excluded_count"] == 40
    assert steps[3]["suppressed"] is True
    assert steps[3]["suppression_reason"] == "BELOW_THRESHOLD"
    assert steps[4]["suppressed"] is True

    # Monotonicity violation raises loudly
    with pytest.raises(ValueError):
        apply_funnel_privacy(
            [
                {"step": 0, "label": "A", "raw_patients": 10},
                {"step": 1, "label": "B", "raw_patients": 12},
            ]
        )

    # Integration test on synthetic 30-patient DB:
    # 30 -> 30 (0) -> 22 (-8 MASKED!) -> 22 (-8 MASKED!) -> 18 (cumul -12 DISCLOSED!) -> 16 (-2 MASKED!)
    _, db_path = _build_synthetic_cohort_db(make_folder, tmp_path)
    engine = QueryEngine(db_path)
    res = engine.run_funnel(build_reference_research_funnel())
    assert res["steps"][0]["patient_count"] == 30
    assert res["steps"][1]["patient_count"] == 30
    assert res["steps"][2]["suppressed"] is True
    assert res["steps"][2]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
    assert res["steps"][3]["suppressed"] is True
    assert res["steps"][3]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
    assert res["steps"][4]["suppressed"] is False
    assert res["steps"][4]["patient_count"] == 18
    assert res["steps"][4]["excluded_count"] == 12
    assert res["steps"][5]["suppressed"] is True
    assert res["steps"][5]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
    assert res["qualifying_rows"] is None

    # Funnel with safe cumulative drop >= 10 discloses final step
    safe_f = FunnelQuery(
        steps=[
            FunnelStep(label="All"),
            FunnelStep(
                label="T2DM",
                criterion=CohortCriterion(id="t2dm", domain="condition", codes=["44054006"]),
            ),
            FunnelStep(
                label="Post-metformin HbA1c > 5.7",
                criterion=CohortCriterion(
                    id="met", domain="medication", codes=["860975"], occurrence="earliest"
                ),
            ),
            FunnelStep(
                label="High HbA1c",
                criterion=CohortCriterion(
                    id="hi",
                    domain="observation",
                    codes=["4548-4"],
                    value_filter=ValueFilter(op=">", value=5.7, unit="%"),
                ),
                temporal_constraints=[
                    TemporalConstraint(
                        event_id="hi", reference_event_id="met", relation="strictly_after"
                    )
                ],
            ),
        ],
        qualifying_event_id="hi",
    )
    safe_res = engine.run_funnel(safe_f)
    assert safe_res["steps"][0]["patient_count"] == 30
    assert safe_res["steps"][2]["suppressed"] is True  # 30 -> 22 (-8)
    assert safe_res["steps"][3]["patient_count"] == 16  # 30 -> 16 (-14 >= 10!)
    assert safe_res["qualifying_rows"] == 32
