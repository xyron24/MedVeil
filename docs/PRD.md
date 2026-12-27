# Product Requirements Document (PRD) — MedVeil

**Repository:** `https://github.com/xyron24/MedVeil`
**Problem:** Dumroo Hackathon 2026 · Problem 3 — *Mini Clinical Data Platform*
**Submission Deadline:** 28 December 2026, 7:00 PM IST

---

## 1. Product Vision & Goals

**MedVeil** is an offline, deterministic, single-command clinical data platform that converts raw multi-table patient CSVs into a normalized, de-identified analytical store (`DuckDB`) with zero silent drops, auditable rejection provenance, a composable privacy-enforcing Query API, and reproducible adversarial tests.

### Rubric Traceability
| Rubric Bucket | Weight | MedVeil Target |
| :--- | :---: | :--- |
| Data Correctness | 25 | Verified reference answer (**66 patients**, **658 qualifying HbA1c rows**), 100% row conservation, dual-implementation cross-check, offline generic drug & single-unit-per-lab normalization with exact row counts, arbitrary folder reusability. |
| Privacy & Safety + Bad Inputs | 25 | Fail-closed HIPAA Safe Harbor allowlist + India DPDP Act 2023 alignment (explicitly *not* claiming Expert Determination), `:memory:`→`ATTACH` disk isolation, secret-free domain-separated `HMAC-SHA256`, measured *k*-anonymity ladder, uniform `0..9` refusal (`< 10`), complementary suppression, Zero-PII binary scan, 12 adversarial tests. |
| Code Quality | 20 | Modular `src/medveil/` layout, ≤ 6 runtime dependencies, one-command CLI (`medveil run --data-dir ...`), deterministic manifest diff test, Ruff + Pytest CI. |
| Original Thinking (+ Bonuses) | 15 + tie-breakers | **(1) Bonus:** Leap-year-safe per-patient date shifting (`--date-shift` + `Δ = 0` invariance proof); **(2) Original Feature:** Privacy-Safe Cohort Attrition Funnel with Step-Delta `< 10` Suppression (triggers live on real Step 5→6 drop of `9`); **(3) Empirical anomaly disclosures** (`10834-0` Globulin scale mismatch, Synthea HbA1c `< 3.0%` floor bug, `17/17` same-timestamp labs, `k=9` ZIP ceiling). |
| Demo, 1-Pager & AI Log | 15 | 2.5–3 min zero-PII demo, 1-page RFC Proposal PDF with authentic real-time AI log, declarative Query API ready for live 15-min round. |

### Explicit Non-Goals (Left Out & Justified)
- **No ML models** — unnecessary for deterministic cohort counting and clinical ETL.
- **No full OMOP CDM v5.4 claim** — borrows the person/domain-fact separation without false conformance claims.
- **No Microsoft Presidio NLP** — structured tabular CSVs only; NLP belongs on free-text notes.
- **No Differential Privacy noise on default exact counts** — Laplace noise at small *n*=66 distorts deterministic correctness checks; DP with Discrete Laplace + *ε*-budget is documented as the recommended layer for open untrusted query surfaces.
- **No Postgres/Docker daemon requirement** — single-file DuckDB keeps setup under 60s offline.
- **No raw data in git or public hosts** — hackathon CSVs remain strictly outside the repository.

---

## 2. Verified Dataset Baselines (MITRE Coherent Data Set, CC BY 4.0)

All values below were measured directly from `coherent-clinical-data-csv.zip` (~341 MB uncompressed, **1,891,032 rows**):

| File | Rows | Cols | Date Format | Exact Dups | Orphans | Notable Quirks |
| :--- | ---: | ---: | :--- | ---: | ---: | :--- |
| `patients.csv` | 3,539 | 25 | `YYYY-MM-DD` | 0 | — | Mixed-case `Id`; `1,539` deceased; `521` aged ≥ 90 at death/end (`2021-07-24`); all 3,539 names end with digits; `1,660` blank `ZIP`; `STATE='Massachusetts'` for all 3,539. |
| `conditions.csv` | 35,874 | 6 | `YYYY-MM-DD` | 0 | 0 | No `SYSTEM` column; `22,007` blank `STOP` (chronic/ongoing); `44054006` labeled `"Diabetes"` (`382` patients, 1 row each); `15777000` `"Prediabetes"` (`1,516` rows). |
| `medications.csv` | 371,210 | 13 | `YYYY-MM-DDTHH:MM:SSZ` | 0 | 0 | `TOTALCOST` (no underscore); `8,548` non-exact `(PATIENT, START, CODE)` repeats (distinct prescriptions — do not dedupe); `70` `STOP < START` rows (0 metformin); `141` `START == DEATHDATE + 1 day` emergency meds (0 metformin); `164` distinct `(CODE, DESCRIPTION)` strings including brand-only packs and Synthea typo `Amiodarone hydrocholoride`; metformin = `860975` (`28,065` rows, `215` patients). |
| `observations.csv` | 1,480,409 | 8 | `YYYY-MM-DDTHH:MM:SSZ` | 1,249 | 0 | No `CATEGORY` column; `1,539` literal `"null"` strings in `UNITS` (`69453-9`); `51,831` blank `UNITS` (all `TYPE='text'`); `69,531` blank `ENCOUNTER`; `2,081` rows `> DEATHDATE` (`1,502` `69453-9`, `525` `QALY`/`DALY`/`QOLS`, `54` clinical, `0` HbA1c); **5 multi-unit labs** (`33914-3`, `10834-0`, `6768-6`, `1742-6`, `1920-8`); `4548-4` HbA1c = `31,234` rows (`%`, range `2.3–9.6`, `4,547` `< 3.0%` from Synthea Issue #1693, `168` `== 5.7%`). |

### Verified Reference Cohort Funnel
Research question: *"How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?"*

1. All valid patients: **3,539**
2. Type 2 Diabetes (`SNOMED 44054006`, any date): **382**
3. Any Metformin (`RxNorm 860975` / generic `metformin`): **215**
4. T2DM ∩ Metformin: **215**
5. Exact completed calendar age ≥ 18 at `first_metformin_date`: **215** (youngest is 22)
6. ≥ 1 HbA1c (`4548-4`, `%`) strictly after `first_metformin_date` (calendar day `>`): **206** *(step delta = **−9**, `< 10`!)*
7. ≥ 1 post-metformin HbA1c strictly `> 5.7%`: **66 patients** (**658 qualifying observation rows**; 33 deceased, 33 living)

### Verified Sensitivity Deltas
- Same-day `>=` instead of `>` (`17/17` same-day HbA1c rows share exact UTC timestamp with first metformin): **70** (`+4`)
- `>= 5.7` instead of `> 5.7`: **68** (`+2`)
- Excluding deceased patients: **33** (`−33`)
- Description match on `'%type 2%'` / `'%type ii%'`: **48** (`−18`)
- Prefix match `'metformin%'`: **0** (`−66`)

### Verified *k*-Anonymity Ladder (Measured In-Memory on `patients.csv`)
| Quasi-Identifier Set | Groups | Patients | Groups `< 10` | Singletons | Min | Max |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `ZIP + sex + 5y birth band` | 1,351 | 1,879 | 1,351 | 1,040 | 1 | **9** |
| `ZIP3 + sex + 5y birth band` | 479 | 1,879 | 435 | 163 | 1 | 40 |
| `County + sex + 5y birth band` | 414 | 3,539 | 289 | 49 | 1 | 93 |
| `County + sex + 10y birth band` | 235 | 3,539 | 114 | 17 | 1 | 124 |
| `Sex + 5y birth band` | 38 | 3,539 | **0** | 0 | **33** | 261 |
| `Sex + 10y birth band` | 20 | 3,539 | **0** | 0 | **33** | 459 |

---

## 3. Functional Requirements

### `FR-1`: Stage 0 — Input Contract Validator *(Phase 1)*
- Validates `--data-dir` path, rejects missing/non-directory/zip inputs, matches the 4 required CSVs case-insensitively, ignores unexpected extra files with a log entry, enforces strict UTF-8 (BOM tolerated, offset reported on invalid byte), streams SHA-256 checksums, validates required headers order-independently (CRLF stripped), tolerates header-only (0-row) CSVs, exits **`2`** with zero partial output on contract violation.

### `FR-2`: Memory-Isolated Ingestion & PII-Free Quarantine Ledger *(Phase 1)*
- Loads raw CSVs strictly in DuckDB `:memory:` (`all_varchar=true`, `strict_mode=true`, `ignore_errors=true`, `store_rejects=true`), `ATTACH`ing a temp `.duckdb` warehouse atomically promoted on success.
- Enforces hard row conservation per table: `physical_csv_records == csv_parse_rejects + silver_kept + pipeline_rejects`.
- Logs every rejected/removed row into `warehouse.audit_rejections` with **zero raw CSV lines or raw cell values** (stores only `sha256(raw_line)` fingerprint + `patient_pseudo_id` + typed `rule_code`).
- Records exact affected row counts for every normalization rule in `warehouse.audit_transform_metrics`.

### `FR-3`: Clinical Normalization *(Phase 1)*
- **Dates:** Strict ISO `YYYY-MM-DD` and `YYYY-MM-DDTHH:MM:SS[Z|±HH:MM]`, literal calendar date extraction (no timezone shift), rejects ambiguous slash formats (`INVALID_DATE_FORMAT`) and impossible/out-of-bounds/future dates (`IMPOSSIBLE_DATE`).
- **Generic Drugs (`dim_medications_norm`):** Offline 3-tier normalizer (brand dictionary + algorithmic RxNorm SCD/SBD parser + salt stripping with protected moieties + Synthea typo handling) outputting `generic_name` and `ingredients VARCHAR[]`. Cross-checks RxNorm `860975` vs generic `metformin` to detect vocabulary drift.
- **Single Unit Per Lab (`dim_lab_units_norm`):** UCUM alias canonicalization (`[iU]/L → U/L`, `K/uL → 10*3/uL`, `ng/dl → ng/dL`), LOINC analyte conversions (HbA1c `mmol/mol → %`, eGFR `mL/min → mL/min/{1.73_m2}`, `10834-0` `g/dL → g/L` with Synthea scale-mismatch warning), general dimensional conversions, modal fallback for unseen hidden-folder labs, quarantine for incompatible units (`INCOMPATIBLE_LAB_UNIT`) and impossible numeric values (`IMPOSSIBLE_LAB_VALUE`). Preserves Synthea HbA1c `< 3.0%` rows and discloses count. Hard post-ETL assertion: `MAX(distinct canonical_unit per numeric lab CODE) <= 1`.
- **Duplicates, Blanks & Chronology:** Exact whole-row dedup in `observations` only (`1,249` dropped); multi-prescription `medications` preserved; explicit sentinel-to-NULL normalization (`1,539` literal `"null"` strings caught); quarantines `ORPHAN_PATIENT_FK`, `STOP_BEFORE_START` (`70` med rows), `EVENT_BEFORE_BIRTH`, and clinical `EVENT_AFTER_DEATH` (`> DEATHDATE + 1 day`; allows post-mortem `69453-9`/`QALY`/`DALY`/`QOLS` and logs `+1 day` UTC-midnight grace transparently).

### `FR-4`: Privacy, De-Identification & Leap-Year-Safe Date Shifting *(Phase 1)*
- Fail-closed allowlist drops all 18 HIPAA Safe Harbor direct/sub-state identifiers plus financial fingerprints and raw `BIRTHDATE`/`DEATHDATE`.
- Domain-separated `HMAC-SHA256` (`PAT-`/`ENC-`/`PAY-` + 24 hex) keyed via `MEDVEIL_PSEUDO_KEY` (≥ 32 bytes) or ephemeral per-run `secrets.token_bytes(32)`. Zero hardcoded salts, zero mapping table persisted.
- **Pre-shift exact completed-birthday `age_at_event_years`** (top-coded `90+`) resolves the mathematical leap-year `18 ≡ 2 (mod 4)` flip where constant-day shifting changes `calendar_age >= 18` for ~25% of birthdates across `[-365, -1]`.
- Opt-in `--date-shift` applies deterministic per-patient backward shift `k_p ∈ [-365, -1]` across all 4 tables *after* validation and age computation; `medveil verify-date-shift` proves `Δ = 0`.
- Post-build **Zero-PII-Leak Gate** inspects all table schemas, all `VARCHAR` values (including `audit_rejections`), `manifest.json`, and **raw `.duckdb` binary bytes** (`0` hits required).

### `FR-5`: Composable Query API & Disclosure Control *(Phase 2)*
- FastAPI REST server + CLI with strict Pydantic v2 (`extra="forbid"`) declarative Cohort DSL (no raw SQL, no row-level endpoints), parameterized DuckDB SQL compiler, safe catalog endpoints (`HAVING COUNT(DISTINCT patient_id) >= 10`), uniform byte-for-byte identical HTTP `403` refusal for `0 <= count < 10`, complementary suppression on stratified breakdowns, rate budget, and sanitized error handlers.

### `FR-6`: Original Feature — Privacy-Safe Cohort Attrition Funnel *(Phase 2)*
- OHDSI ATLAS-inspired step-by-step cohort funnel enforcing monotonicity, `< 10` surviving suppression, and **Step-Delta `< 10` Suppression** (masking excluded counts `0 < Δ < 10` so adjacent steps cannot act as a differencing oracle).

### `FR-7`: Adversarial "Break Your Own Pipeline" Suite *(Phase 3)*
- 12 reproducible synthetic bad-input and attack scenarios covering contract errors, CSV corruption, bad dates/units, orphans, vocabulary drift, canary PII in quarantine/binary bytes, SQLi/row-extraction, `0..9` vs `10` suppression, complementary suppression, funnel step-delta masking, and leap-year date-shift invariance.

### `FR-8`: Submission Package & Reproducibility *(Phase 4)*
- Deterministic `manifest.json` (same folder + key → identical hash excluding timings/`run_id`), GitHub Actions CI, clean `README.md`, 1-page `Proposal.pdf` (including 5-layer multi-query written defense, DPDP 2023 + Safe Harbor statement, and real AI log), and 2.5–3 min zero-PII demo video.

---

## 4. Non-Functional Requirements
- **Performance:** End-to-end 341 MB / 1.89M-row build in `< 15s` (target 5–8s), queries `< 100 ms`.
- **Offline & Minimal:** Zero runtime network calls; 6 pinned runtime packages (`duckdb`, `fastapi`, `uvicorn`, `pydantic`, `typer`, `rich`); Python `3.11+`.
- **Determinism & Auditability:** Atomic temp-DB promotion, deterministic SQL ordering, serialized run manifest with SHA-256 input hashes and code version.
