"""Deterministic 100%-synthetic clinical CSV fixture factory.

Zero dependency on `tests/` or any external/real dataset. Powers:
- `medveil adversarial` (12-scenario self-test matrix)
- `medveil demo-data` (shareable, PII-safe synthetic demo folders)
- CI determinism diff checks and Hypothesis/reusability tests
"""

from __future__ import annotations

import csv
import random
from datetime import date, timedelta
from pathlib import Path

HEADERS: dict[str, list[str]] = {
    "patients": [
        "Id",
        "BIRTHDATE",
        "DEATHDATE",
        "SSN",
        "DRIVERS",
        "PASSPORT",
        "PREFIX",
        "FIRST",
        "LAST",
        "SUFFIX",
        "MAIDEN",
        "MARITAL",
        "RACE",
        "ETHNICITY",
        "GENDER",
        "BIRTHPLACE",
        "ADDRESS",
        "CITY",
        "STATE",
        "COUNTY",
        "ZIP",
        "LAT",
        "LON",
        "HEALTHCARE_EXPENSES",
        "HEALTHCARE_COVERAGE",
    ],
    "conditions": ["START", "STOP", "PATIENT", "ENCOUNTER", "CODE", "DESCRIPTION"],
    "medications": [
        "START",
        "STOP",
        "PATIENT",
        "PAYER",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
        "BASE_COST",
        "PAYER_COVERAGE",
        "DISPENSES",
        "TOTALCOST",
        "REASONCODE",
        "REASONDESCRIPTION",
    ],
    "observations": [
        "DATE",
        "PATIENT",
        "ENCOUNTER",
        "CODE",
        "DESCRIPTION",
        "VALUE",
        "UNITS",
        "TYPE",
    ],
}

_FAKE_FIRST = ("Alex", "Jordan", "Casey", "Morgan", "Riley", "Taylor", "Quinn", "Avery")
_FAKE_LAST = ("Sampleton", "Synthwell", "Mockford", "Testridge", "Demoquist", "Fakebrook")
_FAKE_RACES = ("white", "black", "asian", "native")
_FAKE_ETHNICITIES = ("nonhispanic", "hispanic")
_FAKE_CITIES = (
    ("Boston", "Suffolk County", "02139", "42.3601000", "-71.0589000"),
    ("Cambridge", "Middlesex County", "02138", "42.3736000", "-71.1097000"),
    ("Worcester", "Worcester County", "01608", "42.2626000", "-71.8023000"),
)


def _synth_uuid(idx: int, kind: str = "4000") -> str:
    return f"00000000-0000-{kind}-8000-{idx:012d}"


def make_patient_row(pid: str, **overrides: str) -> dict[str, str]:
    """Build a syntactically valid synthetic patient row containing fake HIPAA PII."""
    row = {
        "Id": pid,
        "BIRTHDATE": "1975-05-10",
        "DEATHDATE": "",
        "SSN": "999-12-3456",
        "DRIVERS": "S99912345",
        "PASSPORT": "X12345678",
        "PREFIX": "Mx.",
        "FIRST": "SynthFirst101",
        "LAST": "SynthLast102",
        "SUFFIX": "",
        "MAIDEN": "",
        "MARITAL": "M",
        "RACE": "white",
        "ETHNICITY": "nonhispanic",
        "GENDER": "M",
        "BIRTHPLACE": "Boston Massachusetts US",
        "ADDRESS": "742 Evergreen Terrace Apt 99",
        "CITY": "Boston",
        "STATE": "Massachusetts",
        "COUNTY": "Suffolk County",
        "ZIP": "02139",
        "LAT": "42.3601000",
        "LON": "-71.0589000",
        "HEALTHCARE_EXPENSES": "12345.67",
        "HEALTHCARE_COVERAGE": "8901.23",
    }
    row.update(overrides)
    return row


def make_condition_row(pid: str, code: str = "44054006", **overrides: str) -> dict[str, str]:
    """Build a synthetic condition row."""
    row = {
        "START": "2018-01-10",
        "STOP": "",
        "PATIENT": pid,
        "ENCOUNTER": "11111111-1111-4111-8111-111111111111",
        "CODE": code,
        "DESCRIPTION": "Diabetes",
    }
    row.update(overrides)
    return row


def make_medication_row(pid: str, **overrides: str) -> dict[str, str]:
    """Build a synthetic medication row."""
    row = {
        "START": "2020-01-01T10:00:00Z",
        "STOP": "",
        "PATIENT": pid,
        "PAYER": "22222222-2222-4222-8222-222222222222",
        "ENCOUNTER": "11111111-1111-4111-8111-111111111111",
        "CODE": "860975",
        "DESCRIPTION": "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
        "BASE_COST": "10.00",
        "PAYER_COVERAGE": "5.00",
        "DISPENSES": "1",
        "TOTALCOST": "10.00",
        "REASONCODE": "44054006",
        "REASONDESCRIPTION": "Diabetes",
    }
    row.update(overrides)
    return row


def make_observation_row(pid: str, **overrides: str) -> dict[str, str]:
    """Build a synthetic observation row."""
    row = {
        "DATE": "2020-06-01T09:00:00Z",
        "PATIENT": pid,
        "ENCOUNTER": "11111111-1111-4111-8111-111111111111",
        "CODE": "4548-4",
        "DESCRIPTION": "Hemoglobin A1c/Hemoglobin.total in Blood",
        "VALUE": "6.2",
        "UNITS": "%",
        "TYPE": "numeric",
    }
    row.update(overrides)
    return row


def write_clinical_folder(
    target_dir: Path,
    rows_by_file: dict[str, list[dict[str, str] | list[str]]],
    *,
    headers: dict[str, list[str]] | None = None,
    drop_cols: dict[str, tuple[str, ...]] | None = None,
    encoding: str = "utf-8",
    newline: str = "\n",
    extra_files: dict[str, str] | None = None,
    omit_files: tuple[str, ...] = (),
) -> Path:
    """Write a complete (or intentionally defective) 4-CSV clinical folder."""
    target = Path(target_dir)
    target.mkdir(parents=True, exist_ok=True)
    for name, base_hdr in (headers or HEADERS).items():
        if name in omit_files:
            continue
        drops = set((drop_cols or {}).get(name, ()))
        hdr = [c for c in base_hdr if c not in drops]
        p = target / f"{name}.csv"
        with p.open("w", encoding=encoding, newline="") as fh:
            writer = csv.writer(fh, lineterminator=newline)
            writer.writerow(hdr)
            for row in rows_by_file.get(name, []):
                if isinstance(row, list):
                    writer.writerow(row)
                elif row == {"__HEADER__": "1"}:
                    writer.writerow(hdr)
                else:
                    writer.writerow([row.get(c, "") for c in hdr])
    for fname, content in (extra_files or {}).items():
        (target / fname).write_text(content, encoding="utf-8")
    return target


def generate_demo_dataset(
    out_dir: Path,
    n_patients: int = 60,
    seed: int = 42,
) -> dict:
    """Generate a deterministic 100%-synthetic 4-CSV folder showcasing every MedVeil feature.

    Features baked into every generated dataset (`n_patients >= 35`):
    - >= 25 adult T2DM + metformin patients (scales proportionally with `n_patients`)
    - Deliberate 4-7 (< 10) patient drop at the post-metformin HbA1c step so the
      Step-Delta < 10 Privacy Guard fires live on the Attrition Funnel
    - Multi-unit labs: `mmol/mol` HbA1c (IFCC -> %), `[iU]/L` ALT (-> U/L), `mL/min` eGFR
    - Combo drug string (`Hydrochlorothiazide / Lisinopril`)
    - Rare `< 10` diagnosis (`C_RARE`) hidden from `/api/v1/catalog/conditions`
    - 1 exact duplicate observation row (quarantined as `EXACT_DUPLICATE`)
    - Fake HIPAA PII (`SSN`, `DRIVERS`, `ADDRESS`, `ZIP`, `LAT`, `LON`) + 1 `90+` patient
    """
    if n_patients < 35:
        raise ValueError("n_patients must be >= 35 so core demo cohorts stay above k=10.")

    rng = random.Random(seed)
    target = Path(out_dir)

    # Cohort partition keeping counts deterministic, >= 25 adult T2DM+metformin,
    # and clean Step-Delta < 10 masking uniquely at Step 4 (post-metformin HbA1c).
    n_drop_no_post_a1c = 4 + (seed % 4)  # 4..7 (< 10)
    if n_patients >= 50:
        n_minor_t2dm_met = 0
        n_t2dm_no_met = max(10, n_patients // 6)
        n_adult_t2dm_met = max(28, (n_patients * 52) // 100)
        if n_adult_t2dm_met + n_t2dm_no_met > n_patients - 10:
            n_adult_t2dm_met = n_patients - n_t2dm_no_met - 10
    else:
        n_minor_t2dm_met = 0
        n_adult_t2dm_met = max(25, n_patients - 10)
        n_t2dm_no_met = max(0, n_patients - n_adult_t2dm_met)
    n_with_post_a1c = n_adult_t2dm_met - n_drop_no_post_a1c
    n_qual_high = max(12, n_with_post_a1c - 10)

    patients: list[dict[str, str] | list[str]] = []
    conditions: list[dict[str, str] | list[str]] = []
    medications: list[dict[str, str] | list[str]] = []
    observations: list[dict[str, str] | list[str]] = []

    enc_seq = 1
    dup_obs_row: dict[str, str] | None = None
    rare_cond_count = 0

    for i in range(1, n_patients + 1):
        pid = _synth_uuid(i)
        enc_id = _synth_uuid(enc_seq, "4100")
        enc_seq += 1
        city, county, zip_code, lat, lon = _FAKE_CITIES[(i + seed) % len(_FAKE_CITIES)]
        gender = "M" if (i % 2 == 0) else "F"
        race = _FAKE_RACES[(i + rng.randint(0, 3)) % len(_FAKE_RACES)]
        ethnicity = _FAKE_ETHNICITIES[0 if i % 4 != 0 else 1]

        # Ensure patient #1 is aged 90+ for HIPAA Safe Harbor top-coding demo
        if i == 1:
            birth = date(1928, 3, 14)
        elif n_adult_t2dm_met < i <= n_adult_t2dm_met + n_minor_t2dm_met:
            birth = date(2010, 4, 15) + timedelta(days=rng.randint(0, 200))
        else:
            birth_year = rng.randint(1950, 1995)
            birth = date(birth_year, rng.randint(1, 12), rng.randint(1, 28))

        first_name = f"{_FAKE_FIRST[i % len(_FAKE_FIRST)]}{100 + i}"
        last_name = f"{_FAKE_LAST[(i + seed) % len(_FAKE_LAST)]}{200 + i}"
        ssn = f"999-{(i % 89) + 10:02d}-{i:04d}"
        drivers = f"S{90000000 + i:08d}"

        patients.append(
            make_patient_row(
                pid,
                BIRTHDATE=birth.isoformat(),
                DEATHDATE="",
                SSN=ssn,
                DRIVERS=drivers,
                PASSPORT=f"X{70000000 + i:08d}",
                FIRST=first_name,
                LAST=last_name,
                RACE=race,
                ETHNICITY=ethnicity,
                GENDER=gender,
                ADDRESS=f"{100 + i} Synthetic Lane Apt {i}",
                CITY=city,
                COUNTY=county,
                ZIP=zip_code,
                LAT=lat,
                LON=lon,
            )
        )

        # Rare condition (< 10 patients) so safe catalog suppression is demonstrable
        if i <= 4:
            rare_cond_count += 1
            conditions.append(
                make_condition_row(
                    pid,
                    code="C_RARE",
                    ENCOUNTER=enc_id,
                    START="2019-06-01",
                    DESCRIPTION="Synthetic Rare Condition",
                )
            )

        # Group A: Adult T2DM + metformin
        if i <= n_adult_t2dm_met:
            conditions.append(
                make_condition_row(pid, code="44054006", ENCOUNTER=enc_id, START="2018-02-01")
            )
            met_day = date(2019, 3, 1) + timedelta(days=rng.randint(0, 60))
            medications.append(
                make_medication_row(
                    pid,
                    ENCOUNTER=enc_id,
                    START=f"{met_day.isoformat()}T10:00:00Z",
                )
            )
            # Combo medication string to exercise ingredient splitting
            if i % 3 == 0:
                medications.append(
                    make_medication_row(
                        pid,
                        ENCOUNTER=enc_id,
                        START=f"{(met_day + timedelta(days=10)).isoformat()}T10:00:00Z",
                        CODE="310798",
                        DESCRIPTION="Hydrochlorothiazide 12.5 MG / Lisinopril 10 MG Oral Tablet",
                        REASONCODE="59621000",
                        REASONDESCRIPTION="Hypertension",
                    )
                )
            # Multi-unit labs: ALT ([iU]/L -> U/L) & eGFR (mL/min -> mL/min/{1.73_m2})
            if i % 5 == 0:
                observations.append(
                    make_observation_row(
                        pid,
                        ENCOUNTER=enc_id,
                        DATE=f"{(met_day + timedelta(days=20)).isoformat()}T08:00:00Z",
                        CODE="1742-6",
                        DESCRIPTION="Alanine aminotransferase [Enzymatic activity/volume] in Serum or Plasma",
                        VALUE=str(round(20.0 + rng.uniform(1.0, 25.0), 1)),
                        UNITS="[iU]/L",
                    )
                )
                observations.append(
                    make_observation_row(
                        pid,
                        ENCOUNTER=enc_id,
                        DATE=f"{(met_day + timedelta(days=20)).isoformat()}T08:00:00Z",
                        CODE="33914-3",
                        DESCRIPTION="Glomerular filtration rate/1.73 sq M.predicted",
                        VALUE=str(round(70.0 + rng.uniform(1.0, 30.0), 1)),
                        UNITS="mL/min",
                    )
                )

            if i <= n_with_post_a1c:
                obs_day = met_day + timedelta(days=30 + rng.randint(1, 150))
                if i <= n_qual_high:
                    # Mix canonical '%' and convertible IFCC 'mmol/mol'
                    if i % 4 == 0:
                        obs = make_observation_row(
                            pid,
                            ENCOUNTER=enc_id,
                            DATE=f"{obs_day.isoformat()}T09:00:00Z",
                            VALUE=str(42 + rng.randint(0, 18)),  # 6.0%..7.6%
                            UNITS="mmol/mol",
                        )
                    else:
                        obs = make_observation_row(
                            pid,
                            ENCOUNTER=enc_id,
                            DATE=f"{obs_day.isoformat()}T09:00:00Z",
                            VALUE=str(round(rng.uniform(5.9, 8.2), 1)),
                            UNITS="%",
                        )
                else:
                    obs = make_observation_row(
                        pid,
                        ENCOUNTER=enc_id,
                        DATE=f"{obs_day.isoformat()}T09:00:00Z",
                        VALUE=str(round(rng.uniform(4.8, 5.6), 1)),
                        UNITS="%",
                    )
                observations.append(obs)
                if dup_obs_row is None and i == 2:
                    dup_obs_row = dict(obs)
            else:
                # Baseline same-day or pre-metformin HbA1c only (no strictly-later HbA1c!)
                observations.append(
                    make_observation_row(
                        pid,
                        ENCOUNTER=enc_id,
                        DATE=f"{(met_day - timedelta(days=5)).isoformat()}T09:00:00Z",
                        VALUE="6.9",
                        UNITS="%",
                    )
                )

        # Group B: Minor T2DM + metformin (filtered out by exact age >= 18)
        elif i <= n_adult_t2dm_met + n_minor_t2dm_met:
            conditions.append(
                make_condition_row(pid, code="44054006", ENCOUNTER=enc_id, START="2019-01-01")
            )
            medications.append(
                make_medication_row(
                    pid,
                    ENCOUNTER=enc_id,
                    START="2020-02-01T10:00:00Z",
                )
            )
            observations.append(
                make_observation_row(
                    pid,
                    ENCOUNTER=enc_id,
                    DATE="2020-06-01T09:00:00Z",
                    VALUE="6.8",
                    UNITS="%",
                )
            )

        # Group C: Adult T2DM without metformin
        elif i <= n_adult_t2dm_met + n_minor_t2dm_met + n_t2dm_no_met:
            conditions.append(
                make_condition_row(pid, code="44054006", ENCOUNTER=enc_id, START="2018-05-01")
            )
            observations.append(
                make_observation_row(
                    pid,
                    ENCOUNTER=enc_id,
                    DATE="2020-06-01T09:00:00Z",
                    VALUE="6.4",
                    UNITS="%",
                )
            )

        # Group D: Healthy control patients
        else:
            conditions.append(
                make_condition_row(
                    pid,
                    code="444814009",
                    ENCOUNTER=enc_id,
                    START="2020-01-15",
                    DESCRIPTION="Viral sinusitis",
                )
            )
            observations.append(
                make_observation_row(
                    pid,
                    ENCOUNTER=enc_id,
                    DATE="2020-07-01T09:00:00Z",
                    VALUE="5.2",
                    UNITS="%",
                )
            )

    if dup_obs_row is not None:
        observations.append(dup_obs_row)

    write_clinical_folder(
        target,
        {
            "patients": patients,
            "conditions": conditions,
            "medications": medications,
            "observations": observations,
        },
    )
    return {
        "out_dir": str(target),
        "seed": seed,
        "patients": len(patients),
        "expected_adult_t2dm_met": n_adult_t2dm_met,
        "expected_step_delta_post_a1c": n_drop_no_post_a1c,
        "expected_qualifying": n_qual_high,
        "rare_condition_patients": rare_cond_count,
        "duplicate_obs_injected": 1 if dup_obs_row is not None else 0,
    }
