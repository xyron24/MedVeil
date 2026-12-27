"""Stage 0: Input contract validator for any four-CSV clinical dataset folder.

Validates directory existence, file presence (case-insensitive), UTF-8 encoding
(tolerating BOM), non-empty headers, required columns (order-independent, CRLF-safe),
header-only 0-row files, and computes streaming SHA-256 digests.
Raises ContractError on violation (mapped to CLI exit code 2 with zero partial outputs).
"""

from __future__ import annotations

import codecs
import csv
import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path

REQUIRED_FILES: tuple[str, ...] = ("patients", "conditions", "medications", "observations")

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "patients": ("Id", "BIRTHDATE", "DEATHDATE", "GENDER"),
    "conditions": ("START", "STOP", "PATIENT", "CODE", "DESCRIPTION"),
    "medications": ("START", "STOP", "PATIENT", "CODE", "DESCRIPTION"),
    "observations": ("DATE", "PATIENT", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"),
}

# Known optional columns inspected when present (PII columns used ONLY in memory for
# k-anonymity stats and post-build leak verification, never written to disk).
OPTIONAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "patients": (
        "SSN",
        "DRIVERS",
        "PASSPORT",
        "PREFIX",
        "FIRST",
        "MIDDLE",
        "LAST",
        "SUFFIX",
        "MAIDEN",
        "MARITAL",
        "RACE",
        "ETHNICITY",
        "BIRTHPLACE",
        "ADDRESS",
        "CITY",
        "STATE",
        "COUNTY",
        "FIPS",
        "ZIP",
        "LAT",
        "LON",
        "HEALTHCARE_EXPENSES",
        "HEALTHCARE_COVERAGE",
        "INCOME",
    ),
    "conditions": ("ENCOUNTER", "SYSTEM"),
    "medications": (
        "PAYER",
        "ENCOUNTER",
        "BASE_COST",
        "PAYER_COVERAGE",
        "DISPENSES",
        "TOTALCOST",
        "REASONCODE",
        "REASONDESCRIPTION",
    ),
    "observations": ("ENCOUNTER", "CATEGORY"),
}

ZIP_MAGIC = b"PK\x03\x04"
STREAM_CHUNK_BYTES = 64 * 1024


class ContractError(Exception):
    """Raised when an input folder violates the Stage 0 clinical CSV contract."""


@dataclass(frozen=True)
class FileContract:
    """Validated metadata for one required CSV file."""

    logical_name: str
    path: Path
    sha256: str
    byte_size: int
    has_bom: bool
    headers: tuple[str, ...]
    # Maps UPPERCASE canonical header name -> exact raw header name in file
    column_map: dict[str, str]
    is_header_only: bool
    physical_data_records: int


@dataclass(frozen=True)
class InputContract:
    """Validated contract for the complete input directory."""

    data_dir: Path
    files: dict[str, FileContract]
    ignored_files: tuple[str, ...] = field(default_factory=tuple)


def _stream_utf8_and_sha256(path: Path) -> tuple[str, int, bool]:
    """Validate strict UTF-8 (tolerating leading BOM) and compute SHA-256 in one pass."""
    hasher = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    total_bytes = 0
    has_bom = False
    checked_magic = False

    with path.open("rb") as fh:
        while True:
            chunk = fh.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            if not checked_magic:
                checked_magic = True
                if chunk.startswith(ZIP_MAGIC):
                    raise ContractError(
                        f"{path.name} is a zip archive; unzip before running MedVeil."
                    )
                if chunk.startswith(codecs.BOM_UTF8):
                    has_bom = True
            hasher.update(chunk)
            try:
                decoder.decode(chunk, final=False)
            except UnicodeDecodeError as exc:
                offset = total_bytes + exc.start
                bad_byte = chunk[exc.start]
                raise ContractError(
                    f"{path.name} is not valid UTF-8 (byte 0x{bad_byte:02X} at offset {offset})."
                ) from exc
            total_bytes += len(chunk)

        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            offset = total_bytes + exc.start
            raise ContractError(
                f"{path.name} has truncated UTF-8 sequence at offset {offset}."
            ) from exc

    return hasher.hexdigest(), total_bytes, has_bom


def _read_header_and_count_records(path: Path) -> tuple[tuple[str, ...], int]:
    """Parse CSV header (BOM-safe, CRLF-safe) and count exact logical CSV data records.

    Handles quoted fields containing embedded commas and newlines accurately.
    """
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        try:
            raw_header = next(reader)
        except StopIteration as exc:
            raise ContractError(f"empty file: {path.name} has no header row.") from exc

        cleaned_header = tuple(col.strip().rstrip("\r") for col in raw_header)
        if not any(cleaned_header):
            raise ContractError(f"empty file: {path.name} has a blank header row.")

        record_count = 0
        for _ in reader:
            record_count += 1

    return cleaned_header, record_count


def _validate_single_file(logical_name: str, path: Path) -> FileContract:
    """Validate one required CSV file against the Stage 0 contract."""
    if path.is_dir():
        raise ContractError(f"expected CSV file for {logical_name}.csv, found directory: {path}.")

    sha256, byte_size, has_bom = _stream_utf8_and_sha256(path)
    if byte_size == 0:
        raise ContractError(f"empty file: {path.name} has 0 bytes and no header row.")

    headers, physical_data_records = _read_header_and_count_records(path)

    upper_map: dict[str, str] = {}
    for col in headers:
        key = col.upper()
        if key in upper_map:
            raise ContractError(
                f"{path.name} contains duplicate column header '{col}' (case-insensitive)."
            )
        upper_map[key] = col

    required = REQUIRED_COLUMNS[logical_name]
    missing = [col for col in required if col.upper() not in upper_map]
    if missing:
        raise ContractError(
            f"{path.name} missing required column {missing[0]} "
            f"(missing: {', '.join(missing)}; found {len(headers)} columns, "
            f"need {len(required)} required)."
        )

    return FileContract(
        logical_name=logical_name,
        path=path,
        sha256=sha256,
        byte_size=byte_size,
        has_bom=has_bom,
        headers=headers,
        column_map=upper_map,
        is_header_only=(physical_data_records == 0),
        physical_data_records=physical_data_records,
    )


def validate_input_dir(data_dir: Path | str) -> InputContract:
    """Validate an input folder before any database or output file is created."""
    root = Path(data_dir).expanduser().resolve()
    if not root.exists():
        raise ContractError(f"input folder not found: {root}")
    if root.is_file():
        if root.suffix.lower() == ".zip":
            raise ContractError(f"input path is a zip archive; unzip first: {root}")
        raise ContractError(f"input path is not a directory: {root}")

    # Map lowercase filenames present at top level of data_dir
    entries_by_lower: dict[str, Path] = {}
    all_csv_names: list[str] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            continue
        entries_by_lower[entry.name.lower()] = entry
        if entry.suffix.lower() == ".csv":
            all_csv_names.append(entry.name)

    matched_lower: set[str] = set()
    validated: dict[str, FileContract] = {}

    for logical_name in REQUIRED_FILES:
        target_name = f"{logical_name}.csv"
        found_path = entries_by_lower.get(target_name)
        if found_path is None:
            found_desc = ", ".join(all_csv_names) if all_csv_names else "none"
            raise ContractError(
                f"missing required file: {target_name} (found: {found_desc})."
            )
        matched_lower.add(target_name)
        validated[logical_name] = _validate_single_file(logical_name, found_path)

    ignored = tuple(
        entry.name
        for name_lower, entry in sorted(entries_by_lower.items())
        if name_lower not in matched_lower
    )
    return InputContract(data_dir=root, files=validated, ignored_files=ignored)


def count_csv_records_fallback(path: Path) -> int:
    """Utility used in tests for verifying logical CSV record counts."""
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        raw = fh.read()
    reader = csv.reader(io.StringIO(raw))
    next(reader, None)
    return sum(1 for _ in reader)
