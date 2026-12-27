"""Stage 0 contract validation and row-conservation tests."""

from __future__ import annotations

import zipfile
from pathlib import Path

from typer.testing import CliRunner

from medveil.cli import app
from medveil.etl.pipeline import run_pipeline
from tests.conftest import (
    HEADERS,
    base_condition,
    base_medication,
    base_observation,
    base_patient,
)

runner = CliRunner()


def test_missing_required_file_exits_2(make_folder, tmp_path: Path):
    pid = "00000000-0000-4000-8000-000000000010"
    data = make_folder(
        {
            "patients": [base_patient(pid)],
            "conditions": [base_condition(pid)],
            "medications": [base_medication(pid)],
        },
        omit_files=("observations",),
    )
    out = tmp_path / "out_missing"
    result = runner.invoke(app, ["run", "--data-dir", str(data), "--out", str(out)])
    assert result.exit_code == 2
    assert "missing required file: observations.csv" in result.output
    assert not out.exists()


def test_missing_required_column_exits_2(make_folder, tmp_path: Path):
    pid = "00000000-0000-4000-8000-000000000011"
    data = make_folder(
        {
            "patients": [base_patient(pid)],
            "conditions": [base_condition(pid)],
            "medications": [base_medication(pid)],
            "observations": [base_observation(pid)],
        },
        drop_cols={"observations": ("UNITS",)},
    )
    out = tmp_path / "out_badcol"
    result = runner.invoke(app, ["run", "--data-dir", str(data), "--out", str(out)])
    assert result.exit_code == 2
    assert "UNITS" in result.output
    assert not out.exists()


def test_zip_path_rejected_exit_2(tmp_path: Path):
    zpath = tmp_path / "fake.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("patients.csv", "Id,BIRTHDATE,DEATHDATE,GENDER\n")
    out = tmp_path / "out_zip"
    result = runner.invoke(app, ["run", "--data-dir", str(zpath), "--out", str(out)])
    assert result.exit_code == 2
    assert "zip archive" in result.output.lower()
    assert not out.exists()


def test_invalid_utf8_byte_rejected_exit_2(make_folder, tmp_path: Path):
    pid = "00000000-0000-4000-8000-000000000012"
    data = make_folder(
        {
            "patients": [base_patient(pid)],
            "conditions": [base_condition(pid)],
            "medications": [base_medication(pid)],
            "observations": [base_observation(pid)],
        }
    )
    # Inject raw Latin-1 byte 0xE9 ('é') into conditions.csv
    cond_path = data / "conditions.csv"
    cond_path.write_bytes(cond_path.read_bytes() + b"\n2020-01-01,,x,y,1,Diab\xe9tes\n")
    out = tmp_path / "out_utf8"
    result = runner.invoke(app, ["run", "--data-dir", str(data), "--out", str(out)])
    assert result.exit_code == 2
    assert "0xE9" in result.output
    assert not out.exists()


def test_bom_crlf_reordered_headers_and_extra_file(make_folder, tmp_path: Path):
    pid = "00000000-0000-4000-8000-000000000013"
    reversed_headers = {k: list(reversed(v)) for k, v in HEADERS.items()}
    data = make_folder(
        {
            "patients": [base_patient(pid)],
            "conditions": [base_condition(pid)],
            "medications": [base_medication(pid)],
            "observations": [
                base_observation(
                    pid,
                    DESCRIPTION="Hemoglobin A1c,\nquoted value",
                    VALUE="6.5",
                )
            ],
        },
        headers=reversed_headers,
        encoding="utf-8-sig",
        newline="\r\n",
        extra_files={"notes.txt": "ignore me"},
    )
    res = run_pipeline(data, tmp_path / "out_bom")
    assert res.manifest["files"]["patients"]["has_bom"] is True
    assert res.manifest["ignored_files"] == ["notes.txt"]
    assert res.manifest["reference_cohort"]["patients"] == 1
    assert res.manifest["invariants"]["conservation_passed"] is True
    assert res.manifest["zero_pii_gate"]["passed"] is True


def test_header_only_observations_file_handled(make_folder, tmp_path: Path):
    pid = "00000000-0000-4000-8000-000000000014"
    data = make_folder(
        {
            "patients": [base_patient(pid)],
            "conditions": [base_condition(pid)],
            "medications": [base_medication(pid)],
            "observations": [],
        }
    )
    res = run_pipeline(data, tmp_path / "out_hdr_only")
    assert res.manifest["files"]["observations"]["is_header_only"] is True
    assert res.manifest["conservation"]["observations"]["physical_records"] == 0
    assert res.manifest["reference_cohort"]["patients"] == 0
    assert res.manifest["invariants"]["conservation_passed"] is True


def test_repeated_header_mid_file_and_csv_parse_error_conserved(make_folder, tmp_path: Path):
    pid = "00000000-0000-4000-8000-000000000015"
    data = make_folder(
        {
            "patients": [base_patient(pid)],
            "conditions": [base_condition(pid)],
            "medications": [base_medication(pid)],
            "observations": [
                base_observation(pid, DATE="2020-06-01T09:00:00Z", VALUE="6.1"),
                {"__HEADER__": "1"},
                base_observation(pid, DATE="2020-07-01T09:00:00Z", VALUE="6.3"),
            ],
        }
    )
    # Append a malformed ragged CSV row (too many columns)
    with (data / "observations.csv").open("a", encoding="utf-8") as fh:
        fh.write("2020-08-01T09:00:00Z,x,y,4548-4,bad,6.5,%,numeric,EXTRA1,EXTRA2\n")

    res = run_pipeline(data, tmp_path / "out_ragged")
    obs_cons = res.manifest["conservation"]["observations"]
    assert obs_cons["balanced"] is True
    assert obs_cons["physical_records"] == 4
    assert obs_cons["silver_kept"] == 2
    assert obs_cons["csv_parse_rejects"] + obs_cons["pipeline_rejects"] == 2
    rej_codes = {r["rule_code"] for r in res.manifest["rejection_summary"]}
    assert "HEADER_REPEAT" in rej_codes
    assert res.manifest["reference_cohort"]["patients"] == 1
    assert res.manifest["reference_cohort"]["qualifying_observation_rows"] == 2
