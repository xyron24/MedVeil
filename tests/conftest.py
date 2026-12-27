"""Shared synthetic fixture builders for MedVeil Phase 1 tests."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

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


def base_patient(pid: str, **overrides: str) -> dict[str, str]:
    """Build a syntactically valid synthetic patient row with realistic fake PII."""
    row = {
        "Id": pid,
        "BIRTHDATE": "1975-05-10",
        "DEATHDATE": "",
        "SSN": "999-12-3456",
        "DRIVERS": "S99912345",
        "PASSPORT": "X12345678",
        "PREFIX": "Mr.",
        "FIRST": "CanaryFirst901",
        "LAST": "CanaryLast902",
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


def base_condition(pid: str, code: str = "44054006", **overrides: str) -> dict[str, str]:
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


def base_medication(pid: str, **overrides: str) -> dict[str, str]:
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


def base_observation(pid: str, **overrides: str) -> dict[str, str]:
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


@pytest.fixture
def make_folder(tmp_path: Path):
    """Write a complete 4-CSV clinical folder to tmp_path and return its Path."""

    def _make(
        rows_by_file: dict[str, list[dict[str, str] | list[str]]],
        *,
        subdir: str = "data",
        headers: dict[str, list[str]] | None = None,
        drop_cols: dict[str, tuple[str, ...]] | None = None,
        encoding: str = "utf-8",
        newline: str = "\n",
        extra_files: dict[str, str] | None = None,
        omit_files: tuple[str, ...] = (),
    ) -> Path:
        target = tmp_path / subdir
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

    return _make


@pytest.fixture
def mini_8_patients(make_folder) -> Path:
    """8-patient reference fixture pinning every cohort rule (expected answer = 2)."""
    pids = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 9)]
    patients = [
        base_patient(pids[0], BIRTHDATE="1980-01-01", SSN="999-01-0001"),  # P1: IN
        base_patient(pids[1], BIRTHDATE="1980-01-01", SSN="999-01-0002"),  # P2: same day -> OUT
        base_patient(pids[2], BIRTHDATE="1980-01-01", SSN="999-01-0003"),  # P3: == 5.7 -> OUT
        base_patient(pids[3], BIRTHDATE="2010-01-01", SSN="999-01-0004"),  # P4: age 10 -> OUT
        base_patient(pids[4], BIRTHDATE="1980-01-01", SSN="999-01-0005"),  # P5: no T2DM -> OUT
        base_patient(pids[5], BIRTHDATE="1980-01-01", SSN="999-01-0006"),  # P6: no metformin -> OUT
        base_patient(pids[6], BIRTHDATE="1980-01-01", SSN="999-01-0007"),  # P7: A1c before met -> OUT
        base_patient(pids[7], BIRTHDATE="1980-01-01", SSN="999-01-0008"),  # P8: 2 scripts, earliest used -> IN
    ]
    conditions = [
        base_condition(pids[0]),
        base_condition(pids[1]),
        base_condition(pids[2]),
        base_condition(pids[3]),
        base_condition(pids[5]),
        base_condition(pids[6]),
        base_condition(pids[7]),
    ]
    medications = [
        base_medication(pids[0], START="2020-01-01T10:00:00Z"),
        base_medication(pids[1], START="2020-01-01T10:00:00Z"),
        base_medication(pids[2], START="2020-01-01T10:00:00Z"),
        base_medication(pids[3], START="2020-01-01T10:00:00Z"),
        base_medication(pids[4], START="2020-01-01T10:00:00Z"),
        base_medication(pids[6], START="2020-01-01T10:00:00Z"),
        base_medication(pids[7], START="2019-01-01T10:00:00Z"),
        base_medication(pids[7], START="2021-01-01T10:00:00Z"),
    ]
    observations = [
        base_observation(pids[0], DATE="2020-06-01T09:00:00Z", VALUE="6.0"),
        base_observation(pids[1], DATE="2020-01-01T12:00:00Z", VALUE="7.2"),
        base_observation(pids[2], DATE="2020-06-01T09:00:00Z", VALUE="5.7"),
        base_observation(pids[3], DATE="2020-06-01T09:00:00Z", VALUE="6.8"),
        base_observation(pids[4], DATE="2020-06-01T09:00:00Z", VALUE="6.8"),
        base_observation(pids[5], DATE="2020-06-01T09:00:00Z", VALUE="6.8"),
        base_observation(pids[6], DATE="2019-12-31T09:00:00Z", VALUE="6.8"),
        base_observation(pids[7], DATE="2020-06-01T09:00:00Z", VALUE="6.5"),
    ]
    return make_folder(
        {
            "patients": patients,
            "conditions": conditions,
            "medications": medications,
            "observations": observations,
        },
        subdir="mini8",
    )
