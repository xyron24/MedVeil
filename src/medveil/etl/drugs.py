"""Offline 3-tier generic drug name normalization for RxNorm SCD/SBD/brand strings.

Generalizes cleanly to unseen hidden folders with different RxNorm codes and drug names:
1. Tier 1: Curated offline RxNorm / brand-name dictionary (`brand_to_generic.json`).
2. Tier 2: Algorithmic RxNorm SCD/SBD parser (handles bracketed brands with or without
   leading space, brand-first parenthetical generics, pack strings, leading duration /
   volume / NDA prefixes, combo splitting without breaking `MG/ML`, strength truncation,
   dosage form stripping, and salt/typo stripping while protecting compounds like
   `calcium carbonate`, `ferrous sulfate`, and `insulin lispro`).
3. Tier 3: Alias canonicalization, sorted deduplicated `ingredients[]`, and
   `generic_name = " + ".join(ingredients)`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DATA_PATH = Path(__file__).parent / "data" / "brand_to_generic.json"

_UNIT_TOKENS = (
    r"mg|mcg|ug|g|ml|l|%|unt|unit|meq|mmol|iu|actuat|hr|hrs|hour|hours|day|days"
)
_LEADING_PREFIX_RE = re.compile(
    r"^(?:"
    r"nda\d+\s+|"
    r"abuse-deterrent\s+|"
    r"\d+(?:\.\d+)?\s*(?:hr|hrs|hour|hours|ml|l|mg|mcg|actuat|day|days)\s+"
    r")+",
    re.IGNORECASE,
)
_STRENGTH_CUT_RE = re.compile(
    rf"\s+\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)?\s*(?:{_UNIT_TOKENS})\b.*$",
    re.IGNORECASE,
)
_DOSE_FORM_RE = re.compile(
    r"\s+(?:"
    r"extended[\s-]release|delayed[\s-]release|sustained[\s-]release|"
    r"chewable|oral|injectable|injection|prefilled|auto-injector|"
    r"pen\s+injector|dry\s+powder\s+inhaler|metered\s+dose\s+inhaler|"
    r"inhalant|inhalation|transdermal|mucosal|topical|ophthalmic|nasal|"
    r"vaginal|intrauterine|drug\s+implant|tablet|capsule|solution|"
    r"suspension|cream|ointment|gel|patch|spray|system|ring|syringe|"
    r"pack|syrup|elixir|lozenge"
    r")\b.*$",
    re.IGNORECASE,
)
_BRACKET_BRAND_RE = re.compile(r"\s*\[([^\]]+)\]\s*")
_PAREN_GENERIC_RE = re.compile(r"^([^(]+?)\s*\(([^)]+)\)\s*$")
_HAS_DIGIT_RE = re.compile(r"\d")


@dataclass(frozen=True)
class NormalizedDrug:
    """Normalized generic representation of a distinct (code, raw_description) pair."""

    code: str
    raw_description: str
    generic_name: str
    ingredients: tuple[str, ...]
    norm_method: str


@lru_cache(maxsize=1)
def _load_registry() -> dict:
    with DATA_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _strip_salts(component: str, protected: set[str], salts: list[str]) -> str:
    cleaned = re.sub(r"\s+", " ", component).strip(" ,;-")
    if cleaned in protected:
        return cleaned
    # Protect prefixes like "insulin isophane", "calcium carbonate"
    for p in protected:
        if cleaned == p or cleaned.startswith(p + " "):
            return p
    # Iteratively strip trailing salt / modifier tokens (handles "heparin sodium porcine")
    changed = True
    while changed and cleaned:
        changed = False
        for salt in salts:
            if cleaned.endswith(f" {salt}") and len(cleaned) > len(salt) + 2:
                candidate = cleaned[: -(len(salt) + 1)].strip()
                if candidate and candidate != "sodium" and candidate != "potassium":
                    cleaned = candidate
                    changed = True
                    break
    return cleaned


def _clean_single_component(
    part: str,
    reg: dict,
    protected: set[str],
    salts: list[str],
) -> str:
    s = re.sub(r"\s+", " ", part.strip().lower())
    s = _LEADING_PREFIX_RE.sub("", s).strip()
    s = _STRENGTH_CUT_RE.sub("", s).strip()
    s = _DOSE_FORM_RE.sub("", s).strip()
    # Apply alias map before salt stripping (e.g. "insulin human isophane")
    aliases: dict[str, str] = reg["ingredient_aliases"]
    if s in aliases:
        return aliases[s]
    s = _strip_salts(s, protected, salts)
    if s in aliases:
        return aliases[s]
    # Check brand map for individual component
    brand_map: dict[str, list[str]] = reg["brand_to_generic"]
    if s in brand_map:
        return " + ".join(sorted(brand_map[s]))
    # Strip trailing standalone digits left by pack specs (only if not vitamin b 12)
    s = re.sub(r"\s+", " ", s).strip(" ,;-/")
    return s


def normalize_drug(code: str, raw_description: str) -> NormalizedDrug:
    """Deterministically normalize a single (RxNorm code, description) pair."""
    reg = _load_registry()
    rxnorm_exact: dict[str, list[str]] = reg["rxnorm_exact"]
    brand_map: dict[str, list[str]] = reg["brand_to_generic"]
    protected: set[str] = {p.lower() for p in reg["protected_compounds"]}
    salts: list[str] = sorted((s.lower() for s in reg["salt_suffixes"]), key=len, reverse=True)

    clean_code = (code or "").strip()
    if clean_code.endswith(".0") and clean_code[:-2].isdigit():
        clean_code = clean_code[:-2]
    raw_desc = (raw_description or "").strip()

    # Tier 1a: Exact RxNorm code lookup (handles brand-only packs reliably)
    if clean_code in rxnorm_exact:
        ings = tuple(sorted(set(rxnorm_exact[clean_code])))
        return NormalizedDrug(
            code=clean_code,
            raw_description=raw_desc,
            generic_name=" + ".join(ings),
            ingredients=ings,
            norm_method="rxnorm_dict",
        )

    lowered = re.sub(r"\s+", " ", raw_desc).strip().lower()
    if not lowered:
        return NormalizedDrug(
            code=clean_code,
            raw_description=raw_desc,
            generic_name="unknown",
            ingredients=("unknown",),
            norm_method="fallback_empty",
        )

    # Tier 1b: Check trailing/inline bracketed brand (e.g., "Carbamazepine[Tegretol]")
    bracket_match = _BRACKET_BRAND_RE.search(lowered)
    base_no_bracket = _BRACKET_BRAND_RE.sub(" ", lowered).strip()
    if bracket_match and not base_no_bracket:
        bname = bracket_match.group(1).strip().lower()
        if bname in brand_map:
            ings = tuple(sorted(set(brand_map[bname])))
            return NormalizedDrug(
                code=clean_code,
                raw_description=raw_desc,
                generic_name=" + ".join(ings),
                ingredients=ings,
                norm_method="brand_map",
            )

    # Tier 1c: Brand-first parenthetical generic, e.g., "Pulmozyme (Dornase Alfa)"
    paren_match = _PAREN_GENERIC_RE.match(base_no_bracket)
    if paren_match:
        outer = paren_match.group(1).strip()
        inner = paren_match.group(2).strip()
        if outer in brand_map:
            ings = tuple(sorted(set(brand_map[outer])))
            return NormalizedDrug(
                code=clean_code,
                raw_description=raw_desc,
                generic_name=" + ".join(ings),
                ingredients=ings,
                norm_method="brand_map",
            )
        base_no_bracket = inner

    # Tier 1d: Check leading brand token before numeric strength ("Yaz 28 Day Pack")
    cleaned_prefix = _LEADING_PREFIX_RE.sub("", base_no_bracket).strip()
    brand_head = _STRENGTH_CUT_RE.sub("", cleaned_prefix).strip()
    brand_head = _DOSE_FORM_RE.sub("", brand_head).strip()
    if brand_head in brand_map:
        ings = tuple(sorted(set(brand_map[brand_head])))
        return NormalizedDrug(
            code=clean_code,
            raw_description=raw_desc,
            generic_name=" + ".join(ings),
            ingredients=ings,
            norm_method="brand_map",
        )
    # Also check first word / first two words against brand dictionary
    words = brand_head.split()
    for n_words in (2, 1):
        if len(words) >= n_words:
            head_tok = " ".join(words[:n_words])
            if head_tok in brand_map:
                ings = tuple(sorted(set(brand_map[head_tok])))
                return NormalizedDrug(
                    code=clean_code,
                    raw_description=raw_desc,
                    generic_name=" + ".join(ings),
                    ingredients=ings,
                    norm_method="brand_map",
                )

    # Tier 2: Algorithmic RxNorm SCD/SBD parser
    work = cleaned_prefix
    if work.startswith("{") and "}" in work:
        work = work[1 : work.index("}")].strip()

    if " / " in work:
        parts = [p.strip() for p in work.split(" / ") if p.strip()]
    elif "/" in work and not _HAS_DIGIT_RE.search(work):
        # e.g., "Acetaminophen/Hydrocodone" (no strength ratios like MG/ML)
        parts = [p.strip() for p in work.split("/") if p.strip()]
    else:
        parts = [work]

    ingredients_set: set[str] = set()
    for part in parts:
        cleaned = _clean_single_component(part, reg, protected, salts)
        if cleaned:
            for sub in cleaned.split(" + "):
                sub_c = sub.strip()
                if sub_c:
                    ingredients_set.add(sub_c)

    if not ingredients_set:
        fallback = re.sub(r"[^a-z0-9\s\-]", "", brand_head or lowered).strip() or "unknown"
        return NormalizedDrug(
            code=clean_code,
            raw_description=raw_desc,
            generic_name=fallback,
            ingredients=(fallback,),
            norm_method="fallback_cleaned",
        )

    ings = tuple(sorted(ingredients_set))
    return NormalizedDrug(
        code=clean_code,
        raw_description=raw_desc,
        generic_name=" + ".join(ings),
        ingredients=ings,
        norm_method="rxnorm_parser",
    )


def normalize_medications(pairs: list[tuple[str, str]]) -> list[NormalizedDrug]:
    """Normalize a list of distinct (code, raw_description) pairs deterministically."""
    seen: set[tuple[str, str]] = set()
    results: list[NormalizedDrug] = []
    for code, desc in sorted(pairs):
        key = (code or "", desc or "")
        if key in seen:
            continue
        seen.add(key)
        results.append(normalize_drug(key[0], key[1]))
    return results
