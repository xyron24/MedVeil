"""Hypothesis property tests, invariance checks, adversarial gate, and reusability tests."""

from __future__ import annotations

import random
from datetime import date, timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from medveil.cli import app
from medveil.config import PipelineConfig
from medveil.etl.dates import exact_age_years
from medveil.etl.drugs import normalize_drug
from medveil.etl.pipeline import run_pipeline
from medveil.query.engine import QueryEngine
from medveil.query.privacy_gate import apply_funnel_privacy, enforce_stratified_breakdown
from medveil.query.schema import build_reference_research_funnel
from medveil.testing.adversarial import run_adversarial_suite
from medveil.testing.fixtures import (
    generate_demo_dataset,
    make_condition_row,
    make_medication_row,
    make_observation_row,
    make_patient_row,
    write_clinical_folder,
)

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "medveil"
runner = CliRunner()


@settings(max_examples=25, deadline=None)
@given(
    k=st.integers(min_value=2, max_value=15),
    initial=st.integers(min_value=0, max_value=300),
    drops=st.lists(st.integers(min_value=0, max_value=40), min_size=1, max_size=8),
)
def test_prop_funnel_privacy_never_leaks_small_cells_or_small_deltas(
    k: int,
    initial: int,
    drops: list[int],
) -> None:
    """No disclosed funnel step may reveal a count < k or an adjacent drop in 1..k-1."""
    cur = initial
    raw_steps = [{"step": 0, "label": "Start", "raw_patients": cur}]
    for i, d in enumerate(drops, start=1):
        cur = max(0, cur - d)
        raw_steps.append({"step": i, "label": f"Step {i}", "raw_patients": cur})

    res = apply_funnel_privacy(raw_steps, min_cohort_size=k)
    steps = res["steps"]
    assert len(steps) == len(raw_steps)

    last_disclosed: int | None = None
    saw_below_threshold = False
    for s in steps:
        if s["suppressed"]:
            assert s["patient_count"] is None
            assert s["excluded_count"] is None
            if s["suppression_reason"] == "BELOW_THRESHOLD":
                saw_below_threshold = True
            else:
                assert not saw_below_threshold
                assert s["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
        else:
            assert not saw_below_threshold
            cnt = s["patient_count"]
            assert isinstance(cnt, int) and cnt >= k
            if last_disclosed is not None:
                diff = last_disclosed - cnt
                assert diff == 0 or diff >= k
                assert s["excluded_count"] == diff
            else:
                assert s["excluded_count"] is None
            last_disclosed = cnt


@settings(max_examples=25, deadline=None)
@given(
    k=st.integers(min_value=2, max_value=12),
    counts=st.lists(st.integers(min_value=0, max_value=50), min_size=2, max_size=6),
)
def test_prop_complementary_suppression_prevents_small_recovery(
    k: int,
    counts: list[int],
) -> None:
    """Whenever total >= k and any cell is < k, secondary suppression hides recovery."""
    total = sum(counts)
    if total < k:
        return
    strata = [(f"G{i}", c) for i, c in enumerate(counts)]
    res = enforce_stratified_breakdown(
        total_count=total,
        raw_strata=strata,
        stratify_by="gender",
        min_cohort_size=k,
    )
    out = res["strata"]
    visible = [s for s in out if not s["suppressed"]]
    suppressed = [s for s in out if s["suppressed"]]

    for s in visible:
        assert isinstance(s["patient_count"], int) and s["patient_count"] >= k
    for s in suppressed:
        assert s["patient_count"] is None

    if any(c < k for c in counts):
        assert len(suppressed) >= 2 or len(visible) == 0
        if visible:
            unaccounted = total - sum(s["patient_count"] for s in visible)
            assert unaccounted >= k


@settings(max_examples=25, deadline=None)
@given(
    code=st.text(
        alphabet=st.characters(whitelist_categories=("Nd",)), min_size=0, max_size=8
    ),
    raw_desc=st.text(
        alphabet=st.characters(
            whitelist_categories=("Ll", "Lu", "Nd", "Zs"),
            whitelist_characters="[]()/+-",
        ),
        min_size=0,
        max_size=80,
    ),
)
def test_prop_normalize_drug_total_and_nonempty(code: str, raw_desc: str) -> None:
    """normalize_drug is total (never raises) and always returns non-empty canonical output."""
    nd = normalize_drug(code, raw_desc)
    assert isinstance(nd.generic_name, str) and len(nd.generic_name.strip()) > 0
    assert len(nd.ingredients) >= 1
    assert list(nd.ingredients) == sorted(set(nd.ingredients))
    assert nd.generic_name == " + ".join(nd.ingredients)


@settings(max_examples=25, deadline=None)
@given(
    birth=st.dates(min_value=date(1920, 1, 1), max_value=date(2020, 12, 31)),
    offset_a=st.integers(min_value=0, max_value=20000),
    delta=st.integers(min_value=0, max_value=5000),
)
def test_prop_exact_age_monotonic_and_anniversary(
    birth: date,
    offset_a: int,
    delta: int,
) -> None:
    """Completed-birthday age is monotonic in anchor date and steps on the exact anniversary."""
    d1 = birth + timedelta(days=offset_a)
    d2 = d1 + timedelta(days=delta)
    assert exact_age_years(birth, d1) >= 0
    assert exact_age_years(birth, d2) >= exact_age_years(birth, d1)
    assert exact_age_years(birth, birth) == 0
    if not (birth.month == 2 and birth.day == 29):
        bday_18 = date(birth.year + 18, birth.month, birth.day)
        assert exact_age_years(birth, bday_18 - timedelta(days=1)) == 17
        assert exact_age_years(birth, bday_18) == 18


def test_row_shuffle_and_observation_duplication_invariance(tmp_path: Path) -> None:
    """Shuffling all 4 CSVs and duplicating observations leaves cohort count & rows unchanged."""
    patients = []
    conditions = []
    medications = []
    observations = []
    for i in range(1, 25):
        pid = f"00000000-0000-4000-8000-{i:012d}"
        patients.append(make_patient_row(pid, BIRTHDATE="1980-05-10"))
        conditions.append(make_condition_row(pid, code="44054006"))
        medications.append(make_medication_row(pid, START="2020-01-10T10:00:00Z"))
        obs = make_observation_row(pid, DATE="2020-06-10T09:00:00Z", VALUE="6.4")
        observations.append(obs)

    folder_orig = write_clinical_folder(
        tmp_path / "orig",
        {
            "patients": patients,
            "conditions": conditions,
            "medications": medications,
            "observations": observations,
        },
    )

    rng = random.Random(12345)
    p_shuf = list(patients)
    c_shuf = list(conditions)
    m_shuf = list(medications)
    o_shuf = list(observations) + [dict(observations[i]) for i in range(0, 10)]
    rng.shuffle(p_shuf)
    rng.shuffle(c_shuf)
    rng.shuffle(m_shuf)
    rng.shuffle(o_shuf)

    folder_shuf = write_clinical_folder(
        tmp_path / "shuf",
        {
            "patients": p_shuf,
            "conditions": c_shuf,
            "medications": m_shuf,
            "observations": o_shuf,
        },
    )

    fixed_key = b"\x11" * 32
    res_orig = run_pipeline(folder_orig, tmp_path / "out_orig", key_override=fixed_key)
    res_shuf = run_pipeline(folder_shuf, tmp_path / "out_shuf", key_override=fixed_key)

    assert res_orig.manifest["reference_cohort"]["patients"] == 24
    assert res_shuf.manifest["reference_cohort"] == res_orig.manifest["reference_cohort"]
    assert res_shuf.manifest["conservation"]["observations"]["silver_kept"] == 24
    assert any(
        r["source_table"] == "observations"
        and r["rule_code"] == "EXACT_DUPLICATE"
        and r["count"] == 10
        for r in res_shuf.manifest["rejection_summary"]
    )


def test_two_distinct_folders_cli_e2e(tmp_path: Path) -> None:
    """CLI works end-to-end on two independent synthetic folders with distinct seeds/sizes."""
    alpha_data = tmp_path / "alpha_batch"
    beta_data = tmp_path / "beta_batch"
    alpha_out = tmp_path / "alpha_out"
    beta_out = tmp_path / "beta_out"

    meta_a = generate_demo_dataset(alpha_data, n_patients=55, seed=7)
    meta_b = generate_demo_dataset(beta_data, n_patients=75, seed=99)
    assert meta_a["expected_qualifying"] != meta_b["expected_qualifying"]

    for d_dir, o_dir, meta in ((alpha_data, alpha_out, meta_a), (beta_data, beta_out, meta_b)):
        r_run = runner.invoke(
            app, ["run", "--data-dir", str(d_dir), "--out", str(o_dir)]
        )
        assert r_run.exit_code == 0, r_run.output
        assert f"Answer: {meta['expected_qualifying']} patients" in r_run.output

        r_funnel = runner.invoke(
            app, ["funnel", "--db", str(o_dir / "clinical.duckdb"), "--reference"]
        )
        assert r_funnel.exit_code == 0, r_funnel.output
        assert "MASKED" in r_funnel.output
        assert "STEP_DELTA_BELOW" in r_funnel.output

        engine = QueryEngine(o_dir / "clinical.duckdb", PipelineConfig())
        f_res = engine.run_funnel(build_reference_research_funnel())
        assert f_res["steps"][4]["suppressed"] is True
        assert f_res["steps"][4]["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD"
        assert f_res["steps"][5]["suppressed"] is False
        assert f_res["steps"][5]["patient_count"] == meta["expected_qualifying"]


def test_adversarial_suite_all_12_pass() -> None:
    """All 12 adversarial break-your-own-pipeline scenarios must pass."""
    results = run_adversarial_suite()
    assert len(results) == 12
    failed = [r for r in results if not r.passed]
    assert not failed, f"Adversarial failures: {failed}"


def test_no_hardcoded_dataset_paths_or_counts_in_src() -> None:
    """Production code under src/medveil must contain zero hardcoded local paths or dataset counts."""
    forbidden = ("/Users/", "1480409", "3539", "371210", "35874")
    violations: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*")):
        if not path.is_file() or path.suffix not in {".py", ".json"}:
            continue
        text = path.read_text(encoding="utf-8")
        for needle in forbidden:
            if needle in text:
                violations.append(f"{path.relative_to(SRC_ROOT)} contains '{needle}'")
    assert not violations, f"Hardcoded dataset references found: {violations}"
