"""LOINC-aware and dimensional UCUM unit normalization for clinical observations.

Guarantees at most ONE canonical unit per numeric lab `CODE`:
- Canonicalizes UCUM aliases (`[iU]/L` -> `U/L`, `K/uL` -> `10*3/uL`, `ng/dl` -> `ng/dL`).
- Applies exact analyte equations (e.g. HbA1c `mmol/mol` -> `%` via IFCC-NGSP formula,
  Glucose/Lipids/Creatinine molar-to-mass) and general dimensional conversions (`g/dL` <-> `g/L`).
- For unseen numeric lab codes in hidden folders, picks the modal non-null normalized unit.
- Flags dimensionally incompatible units as `status='INCOMPATIBLE'` for quarantine.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DATA_PATH = Path(__file__).parent / "data" / "lab_units.json"


@dataclass(frozen=True)
class NormalizedUnitRule:
    """Conversion rule for one distinct (code, description, raw_unit, value_type) tuple."""

    code: str
    description: str
    raw_unit: str | None
    value_type: str
    normalized_raw_unit: str | None
    canonical_unit: str | None
    scale: float
    offset: float
    conversion_rule: str
    status: str  # 'EXACT' | 'ALIAS' | 'CONVERTED' | 'TEXT_NO_UNIT' | 'INCOMPATIBLE'
    row_count: int


@lru_cache(maxsize=1)
def _load_registry() -> dict:
    with DATA_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def canonicalize_ucum_alias(raw_unit: str | None) -> str | None:
    """Canonicalize whitespace, Unicode micro signs, and UCUM case/alias variants."""
    if raw_unit is None:
        return None
    s = raw_unit.strip()
    if s == "":
        return None
    # Replace MICRO SIGN (U+00B5) and Greek mu (U+03BC) with ASCII 'u'
    s_norm = s.replace("\u00b5", "u").replace("\u03bc", "u")
    reg = _load_registry()
    aliases: dict[str, str] = reg["ucum_aliases"]
    return aliases.get(s_norm.lower(), s_norm)


def get_non_negative_units() -> set[str]:
    """Return canonical units that cannot physically take negative numeric values."""
    return set(_load_registry()["non_negative_units"])


def convert_value(
    code: str,
    value: float,
    from_unit: str,
    to_unit: str | None = None,
) -> tuple[float, str]:
    """Convert a numeric lab value into the canonical unit for `code` (used by Query API too)."""
    reg = _load_registry()
    src = canonicalize_ucum_alias(from_unit)
    if src is None:
        raise ValueError(f"Empty unit provided for lab code {code}.")
    dst = (
        canonicalize_ucum_alias(to_unit)
        if to_unit is not None
        else reg["loinc_canonical_units"].get(code)
    )
    if dst is None:
        return value, src
    if src == dst:
        return value, dst

    conv_key = f"{src}->{dst}"
    loinc_convs = reg["loinc_conversions"].get(code, {})
    if conv_key in loinc_convs:
        spec = loinc_convs[conv_key]
        return value * spec["scale"] + spec["offset"], dst

    gen_convs = reg["general_conversions"]
    if conv_key in gen_convs:
        spec = gen_convs[conv_key]
        return value * spec["scale"] + spec["offset"], dst

    raise ValueError(f"Incompatible unit '{from_unit}' for lab code {code} (expected '{dst}').")


def build_lab_unit_rules(
    tuples: list[tuple[str, str, str | None, str, int]],
) -> tuple[list[NormalizedUnitRule], list[str]]:
    """Build deterministic unit normalization rules from distinct observation tuples.

    Each tuple is `(code, description, raw_unit_or_none, value_type, row_count)`.
    Returns `(rules, quality_warnings)`.
    """
    reg = _load_registry()
    loinc_canonical: dict[str, str] = reg["loinc_canonical_units"]
    loinc_convs: dict[str, dict] = reg["loinc_conversions"]
    gen_convs: dict[str, dict] = reg["general_conversions"]

    # Determine canonical unit per numeric code (registry first, else modal non-null unit).
    unit_counts_by_code: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    desc_by_code: dict[str, str] = {}
    for code, desc, raw_unit, vtype, cnt in tuples:
        desc_by_code.setdefault(code, desc or "")
        if (vtype or "").lower() == "numeric":
            norm_u = canonicalize_ucum_alias(raw_unit)
            if norm_u is not None:
                unit_counts_by_code[code][norm_u] += cnt

    canonical_for_code: dict[str, str | None] = {}
    for code, counts in unit_counts_by_code.items():
        if code in loinc_canonical:
            canonical_for_code[code] = loinc_canonical[code]
        elif counts:
            # Deterministic modal pick: highest count, tie-break alphabetically
            canonical_for_code[code] = sorted(
                counts.items(), key=lambda kv: (-kv[1], kv[0])
            )[0][0]
        else:
            canonical_for_code[code] = None

    rules: list[NormalizedUnitRule] = []
    warnings: list[str] = []

    for code, desc, raw_unit, vtype, cnt in sorted(
        tuples, key=lambda t: (t[0], t[3] or "", t[2] or "", t[1] or "")
    ):
        vtype_l = (vtype or "").lower()
        norm_u = canonicalize_ucum_alias(raw_unit)

        if vtype_l != "numeric":
            rules.append(
                NormalizedUnitRule(
                    code=code,
                    description=desc or "",
                    raw_unit=raw_unit,
                    value_type=vtype or "text",
                    normalized_raw_unit=norm_u,
                    canonical_unit=norm_u,
                    scale=1.0,
                    offset=0.0,
                    conversion_rule="text_passthrough",
                    status="TEXT_NO_UNIT" if norm_u is None else "EXACT",
                    row_count=cnt,
                )
            )
            continue

        target = canonical_for_code.get(code)
        if target is None:
            # Numeric observation with no non-null unit anywhere for that code
            rules.append(
                NormalizedUnitRule(
                    code=code,
                    description=desc or "",
                    raw_unit=raw_unit,
                    value_type=vtype,
                    normalized_raw_unit=None,
                    canonical_unit=None,
                    scale=1.0,
                    offset=0.0,
                    conversion_rule="unitless_numeric",
                    status="EXACT",
                    row_count=cnt,
                )
            )
            continue

        if norm_u is None:
            rules.append(
                NormalizedUnitRule(
                    code=code,
                    description=desc or "",
                    raw_unit=raw_unit,
                    value_type=vtype,
                    normalized_raw_unit=None,
                    canonical_unit=target,
                    scale=1.0,
                    offset=0.0,
                    conversion_rule="missing_unit_for_numeric_lab",
                    status="INCOMPATIBLE",
                    row_count=cnt,
                )
            )
            continue

        if norm_u == target:
            raw_stripped = (raw_unit or "").strip()
            is_alias = raw_stripped != norm_u
            rules.append(
                NormalizedUnitRule(
                    code=code,
                    description=desc or "",
                    raw_unit=raw_unit,
                    value_type=vtype,
                    normalized_raw_unit=norm_u,
                    canonical_unit=target,
                    scale=1.0,
                    offset=0.0,
                    conversion_rule="ucum_alias" if is_alias else "identity",
                    status="ALIAS" if is_alias else "EXACT",
                    row_count=cnt,
                )
            )
            continue

        conv_key = f"{norm_u}->{target}"
        spec = loinc_convs.get(code, {}).get(conv_key) or gen_convs.get(conv_key)
        if spec is not None:
            rules.append(
                NormalizedUnitRule(
                    code=code,
                    description=desc or "",
                    raw_unit=raw_unit,
                    value_type=vtype,
                    normalized_raw_unit=norm_u,
                    canonical_unit=target,
                    scale=float(spec["scale"]),
                    offset=float(spec["offset"]),
                    conversion_rule=str(spec["rule"]),
                    status="CONVERTED",
                    row_count=cnt,
                )
            )
            continue

        rules.append(
            NormalizedUnitRule(
                code=code,
                description=desc or "",
                raw_unit=raw_unit,
                value_type=vtype,
                normalized_raw_unit=norm_u,
                canonical_unit=target,
                scale=1.0,
                offset=0.0,
                conversion_rule="incompatible_unit",
                status="INCOMPATIBLE",
                row_count=cnt,
            )
        )

    return rules, warnings
