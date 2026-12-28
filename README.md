<div align="center">
  <h1>MedVeil</h1>
  <p><strong>Offline, Deterministic, Privacy-Preserving Clinical Data Platform</strong></p>
  <p>Pure DuckDB <code>:memory:</code> to Silver warehouse, RFC-2104 HMAC pseudonymization, and enforced <code>k &gt;= 10</code> cohort analytics.</p>
  <p>
    <a href="https://github.com/xyron24/MedVeil/actions/workflows/ci.yml"><img src="https://github.com/xyron24/MedVeil/actions/workflows/ci.yml/badge.svg" alt="CI Status" /></a>
    <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/DuckDB-1.5-FFF000?style=flat&logo=duckdb&logoColor=black" alt="DuckDB 1.5" />
    <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?style=flat&logo=fastapi&logoColor=white" alt="FastAPI" />
    <img src="https://img.shields.io/badge/Pydantic-v2-E92063?style=flat&logo=pydantic&logoColor=white" alt="Pydantic v2" />
    <img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="MIT License" />
  </p>
</div>

---

## Reference Research Answer

> *"How many patients aged 18 or over when they started metformin, with type 2 diabetes, had at least one HbA1c above 5.7% after their first metformin date?"*

**Answer: `66` distinct adult patients** (`658` qualifying observation rows; `33` deceased, `33` living) across the 341 MB four-CSV Coherent dataset (`1,891,032` physical records).

> Raw clinical CSVs, derived `.duckdb` warehouses, and `manifest.json` outputs are excluded from git. Everything below runs on any folder with the same four-CSV layout (`patients`, `conditions`, `medications`, `observations`), or offline on synthetic data via `medveil demo-data`.

---

## Benchmarks and Verification

| Metric | Verified Result |
| :--- | :--- |
| Cold end-to-end ingest (`341 MB` / `1,891,032` rows) | `15.51s` (`15.59s` on a separate cold folder) |
| Row conservation (zero silent drops, all 4 tables) | `100% PASS` (`3,539`, `35,874`, `371,140 + 70`, `1,479,160 + 1,249`) |
| Referential integrity & numeric lab unit uniqueness | `0` orphan FKs / `0` multi-unit numeric labs |
| Stage 7 Zero-PII Gate (`9` tables, `59` VARCHAR cols, `104.1 MB` binary) | `PASSED (0 hits)` |
| Date-shift invariance (`medveil verify-date-shift`) | `VERIFIED (delta = 0)` (`66` vs `66`, `658` vs `658`, exact funnel match) |
| Dual-implementation cross-check (pure-Python CSV vs DuckDB engine) | `PASSED (100% exact match)` |
| Adversarial bad-input matrix (`medveil adversarial`) | `12 / 12 PASS` |
| Automated test suite (`pytest` + Hypothesis + full 341 MB regression) | `37 / 37 PASS` (`36` fast + `1` slow), `ruff` clean |

---

## System Architecture

![MedVeil System Architecture](docs/images/architecture.svg)

### Architectural Highlights

#### 1. Memory-Isolated `:memory:` Bronze to Silver Warehouse & Zero-PII Binary Gate
Loading raw CSVs straight into a persistent database leaves deleted PII strings recoverable in WAL blocks and freed pages. MedVeil loads all four CSVs into an in-memory DuckDB instance, runs RFC-2104 `HMAC-SHA256` pseudonymization via pure vectorized SQL macros (no extensions, no temp files, exact parity with Python's `hmac.new`), and writes only de-identified star-schema rows to an `ATTACH`ed temp file promoted atomically with `os.replace`. Stage 7 then scans table schemas, distinct VARCHAR values, `manifest.json`, and **raw `.duckdb` binary bytes** for UUIDs, SSNs, driver's licenses, and sampled/canary PII tokens.

#### 2. Zero-Silent-Drop Conservation, Offline Drug Parsing & Single-Unit Labs
Every physical CSV record satisfies `physical_records == csv_parse_rejects + silver_kept + pipeline_rejects`. DuckDB's `reject_errors` table is deduplicated by `line` (ragged CSV rows emit one error row per extra column), and `audit_rejections` records only `sha256(csv_line)` fingerprints, never raw bad cell strings or PII.
- **3-tier generic drug normalization** (`src/medveil/etl/drugs.py` + `brand_to_generic.json`): maps RxNorm codes, brand-only packs, parenthetical generics, bracketed brands, combos (without splitting `MG/ML`), dosage forms, and salts into canonical `generic_name` and sorted `ingredients[]` (`rxnorm_dict: 71,994` rows; `rxnorm_parser: 299,216` rows).
- **LOINC-aware & dimensional unit standardization** (`src/medveil/etl/units.py` + `lab_units.json`): canonicalizes UCUM aliases (`[iU]/L -> U/L`, `K/uL -> 10*3/uL`, `ng/dl -> ng/dL`), applies analyte conversions (such as HbA1c `mmol/mol -> %` via IFCC-NGSP and `g/dL -> g/L`), and quarantines incompatible units (`INCOMPATIBLE_LAB_UNIT`).

#### 3. Leap-Year-Safe Deterministic Date Shifting (`--date-shift`)
Because `18 mod 4 == 2`, shifting both `BIRTHDATE` and medication `START` by a constant backward offset `k_p in [-365, -1]` crosses a 4- vs 5-leap-day boundary (`6,574` vs `6,575` days) on roughly 25% of `(BIRTHDATE, k_p)` pairs and flips Gregorian `calendar_age` between `17` and `18`. MedVeil avoids that by computing exact completed-birthday `age_at_event_years` (top-coded `90+`) in memory before shifting, then applying the per-patient offset consistently across all four files.

#### 4. Enforced `PrivacyGate` & Step-Delta `< 10` Cohort Attrition Funnel
Standard `k < 10` checks block small final counts but miss **sequential differencing**: showing `215 -> 206` immediately reveals the `9` excluded patients. The **Cohort Attrition Funnel** masks any step whose drop from the last disclosed step falls in `1..9` as `STEP_DELTA_BELOW_THRESHOLD`, while keeping `last_disclosed` so later steps with cumulative drop `>= 10` can resume safely:

```mermaid
flowchart LR
  S0["Step 0: All Valid<br/>3,539"] --> S1["Step 1: T2DM<br/>382 (-3,157)"]
  S1 --> S2["Step 2: Metformin<br/>215 (-167)"]
  S2 --> S3["Step 3: Age >= 18<br/>215 (-0)"]
  S3 -. "drop = 9 < 10" .-> S4["Step 4: Post-Met HbA1c<br/>MASKED (&lt;10)<br/>STEP_DELTA_BELOW_THRESHOLD"]
  S3 ==>|"cumulative drop = 149 >= 10"| S5["Step 5: HbA1c &gt; 5.7%<br/>66 (-149)"]
  style S4 fill:#FEF3C7,stroke:#D97706,stroke-width:2px,color:#92400E
  style S5 fill:#D1FAE5,stroke:#059669,stroke-width:2px,color:#065F46
```

#### 5. Read-Only FastAPI Server & Web Console
Queries pass through strict Pydantic v2 models (`extra="forbid"`), a topological DAG-ordered parameterized DuckDB SQL compiler (`?` bindings only, no string-interpolated user values), and the `PrivacyGate`. There are no raw SQL endpoints and no row-level endpoints. The API returns byte-for-byte identical HTTP `403` payloads for suppressed counts `0..9`, applies primary + complementary suppression on stratified breakdowns, hides `< 10` codes from catalogs, enforces a sliding-window per-client query budget (`HTTP 429`, keyed on the leftmost `X-Forwarded-For` IP behind proxies), strips raw inputs/SQL/tracebacks from `422`/`500` responses, and records SHA-256 query audit hashes.

---

## What Is Built

| Component | Module | Summary |
| :--- | :--- | :--- |
| Stage 0 Input Contract | `src/medveil/etl/contract.py` | Case-insensitive CSV check, strict UTF-8/BOM validation with byte offset, streaming SHA-256, header-only 0-row safety, exit `2` with zero partial files |
| Date & Exact Age Macros | `src/medveil/etl/dates.py` | Strict ISO-8601 parsing with literal calendar dates (no TZ shift), completed-birthday SQL macro (avoids DuckDB `date_diff('year')` boundary bug), `90+` top-coding |
| Drug & Lab Normalization | `src/medveil/etl/{drugs,units}.py` | Offline 3-tier generic drug parser + UCUM/LOINC single-unit converter backed by versioned JSON registries |
| Privacy & Zero-PII Gate | `src/medveil/etl/privacy.py` | Pure SQL RFC-2104 `HMAC-SHA256` macros, backward date shift, in-memory *k*-anonymity ladder, full-file binary `.duckdb` leak scanner |
| Warehouse ETL Pipeline | `src/medveil/etl/{pipeline,rules_sql}.py` | `:memory:` Bronze to `ATTACH` Silver atomic build, hard row-conservation & RI assertions, dynamic anomaly warnings |
| Composable Query Engine | `src/medveil/query/{schema,compiler,engine}.py` | Strict Pydantic v2 `CohortQuery`/`FunnelQuery` DSL, DAG compiler with auto unit conversion, safe catalogs, divergence table, dual-impl verifier |
| Disclosure Control Gate | `src/medveil/query/privacy_gate.py` | Uniform `k < 10` refusal, primary + complementary stratified suppression, Step-Delta `< 10` Attrition Funnel Guard |
| REST API & Web Console | `src/medveil/api/{app,asgi}.py`, `ui/` | Synchronous read-only DuckDB per request, dark control-plane console at `/`, Swagger UI at `/docs`, `HTTP 429` budget, sanitized errors |
| Synthetic & Adversarial Harness | `src/medveil/testing/{fixtures,adversarial}.py` | Deterministic synthetic 4-CSV generator (`demo-data`) and 12-scenario bad-input test matrix (`adversarial`) |
| CI & Deployment | `.github/workflows/ci.yml`, `render.yaml` | Runs `ruff`, `pytest -m "not slow"`, `medveil adversarial`, and a fixed-key determinism diff on every push/PR; Render Blueprint runs the synthetic sandbox |

---

## Data Handling Decisions

1. **Type 2 Diabetes (`SNOMED 44054006`, any date):** Matches the coded diagnosis (`382` patients, labeled `"Diabetes"` in `conditions.csv`) instead of substring matching `"%type 2%"` (which misses 18 qualifying patients).
2. **Temporal Ordering (`>` strictly later literal calendar day):** All 17 same-day HbA1c rows share identical UTC timestamps with first metformin prescriptions, so same-day labs represent baseline tests rather than post-treatment readings. Calendar dates are sliced literally as written with no timezone conversion.
3. **Completed-Birthday Exact Age (`>= 18` at earliest metformin `START`):** Exact anniversary comparison computed before optional date shifting.
4. **Retaining Deceased Patients (`33` of `66`):** Dropping deceased patients (`is_deceased = true`) halves the cohort (`33`) and introduces survivorship bias.
5. **Post-Mortem & UTC-Midnight Grace Policy:** Allows administrative/utility codes (`69453-9` Cause of Death, `QALY`, `DALY`, `QOLS`) after `DEATHDATE` and applies a disclosed `+1 day` UTC-midnight grace window for clinical rows (retaining `141` emergency resuscitation meds at `DEATHDATE + 1d`, `0` metformin). Clinical rows `> DEATHDATE + 1d` and all `STOP < START` rows (`70` meds) are quarantined.
6. **Source Data Anomalies (preserved and disclosed):**
   - `LOINC 10834-0` (Globulin): Synthea emitted `g/L`-labeled rows with median `2.70` (physiological `g/dL` scale). MedVeil applies dimensional conversion (`g/dL * 10 -> g/L`) and emits a warning in `manifest.json` and `audit_transform_metrics`.
   - `LOINC 4548-4` (HbA1c): `4,547` rows fall below `3.0%` (Synthea Issue #1693). Instead of dropping them silently, MedVeil enforces physical `[0, 100]%` bounds and logs the exact count.

### Sensitivity / Divergence Table (`medveil divergence`)

| Interpretation Variant | Patients / Rows | Delta vs Ref | Note |
| :--- | :---: | :---: | :--- |
| Reference: strict later day, `> 5.7%`, distinct patients | **66** | `+0` | Canonical spec |
| Allow same-day HbA1c (`>=` first metformin date) | 70 | `+4` | Includes baseline same-encounter labs |
| Inclusive threshold (`>= 5.7%`) | 68 | `+2` | Includes readings at exact `5.7%` |
| Both relaxed (same day AND `>= 5.7%`) | 72 | `+6` | Combined boundary drift |
| No date ordering rule at all | 70 | `+4` | Any HbA1c `> 5.7%` regardless of metformin date |
| Latest HbA1c only (instead of "at least one") | 35 | `-31` | Misses patients whose HbA1c later improved |
| Count observation rows instead of patients | 658 | `+592` | Classic row-vs-patient error |
| Diabetes by description (`'%type 2%'` / `'%type ii%'`) | 48 | `-18` | Misses primary `"Diabetes"` label |
| Metformin by description prefix (`'metformin%'`) | `<10` | `-` | Fails on `"24 HR Metformin..."` prefix (masked) |
| Exclude deceased patients | 33 | `-33` | Introduces survivorship bias |
| Footnote: ADA diagnostic threshold (`> 6.5%`) | `<10` | `-` | Reference clinical cutoff, not asked (masked) |

### Measured *k*-Anonymity Ladder (Why Geography Is Dropped)

| Quasi-Identifiers | Groups | Patients | Groups `< 10` | Singletons | Min | Max |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `ZIP + sex + 5y birth band` | 1,351 | 1,879 | 1,351 | 1,040 | 1 | 9 |
| `ZIP3 + sex + 5y birth band` | 479 | 1,879 | 435 | 163 | 1 | 40 |
| `County + sex + 5y birth band` | 414 | 3,539 | 289 | 49 | 1 | 93 |
| `County + sex + 10y birth band` | 235 | 3,539 | 114 | 17 | 1 | 124 |
| **`Sex + 5y birth band` (kept)** | **38** | **3,539** | **0** | **0** | **33** | **261** |
| **`Sex + 10y birth band` (kept)** | **20** | **3,539** | **0** | **0** | **33** | **459** |

Even `County + sex + 10y` leaves `114` groups below `k = 10` (and `17` singletons), so `dim_patient` retains only `state`, `gender`, `race`, `ethnicity`, `is_deceased`, `is_age_90_plus`, `birth_year_safe` (NULL for `90+`), and top-coded `5y`/`10y` age bands.

---

## Quickstart

### Install
```bash
git clone https://github.com/xyron24/MedVeil.git
cd MedVeil
python3.11 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

### Option A: Zero-Data Synthetic Demo
```bash
.venv/bin/medveil demo-data --out ./out_demo_data --patients 60 --seed 42
.venv/bin/medveil run --data-dir ./out_demo_data --out ./out_demo
.venv/bin/medveil funnel --db ./out_demo/clinical.duckdb --reference
.venv/bin/medveil adversarial
```

### Option B: Run on Any Four-CSV Clinical Folder
```bash
# 1. Ingest, normalize, de-identify, and run Stage 7 Zero-PII Gate
.venv/bin/medveil run --data-dir /path/to/clinical_csvs --out ./out

# 2. Prove exact invariance (delta = 0) under opt-in backward date shifting
.venv/bin/medveil verify-date-shift --data-dir /path/to/clinical_csvs --out ./out_verify

# 3. Query, inspect Step-Delta funnel, audit trail, and dual-impl cross-check
.venv/bin/medveil query --db ./out/clinical.duckdb --reference
.venv/bin/medveil funnel --db ./out/clinical.duckdb --reference
.venv/bin/medveil divergence --db ./out/clinical.duckdb --data-dir /path/to/clinical_csvs
.venv/bin/medveil audit --db ./out/clinical.duckdb

# 4. Launch the Clinical Console Web UI & hardened REST API
#    Console: http://127.0.0.1:8000/ | Swagger: http://127.0.0.1:8000/docs
.venv/bin/medveil serve --db ./out/clinical.duckdb --host 127.0.0.1 --port 8000

#    Or run the 240-patient synthetic sandbox with zero external CSVs
.venv/bin/medveil serve --synthetic-demo --host 127.0.0.1 --port 8000
```

> **Live Web Console & Render Blueprint:** `render.yaml` deploys the interactive **MedVeil Clinical Console** (KPI strip, square-root scaled Attrition Funnel with hatched Step-Delta `< 10` bar, *k*-Anonymity ladder, searchable Explorer, Cohort Builder with live unit conversion, 1-click Privacy Probes, and 4x3 Adversarial Matrix) strictly on the deterministic **240-patient synthetic sandbox** (`MEDVEIL_SYNTHETIC_DEMO=true`), never real or hackathon CSVs.

> **Pseudonymization Key (`MEDVEIL_PSEUDO_KEY`):** By default, each run generates an ephemeral 256-bit CSPRNG key (never logged or persisted). Set `MEDVEIL_PSEUDO_KEY` to a hex or base64 secret representing at least 32 bytes (256 bits) only when you need deterministic cross-run pseudonyms or manifest reproducibility. Weak secrets are rejected.

---

## CLI & REST API Reference

### CLI Commands (`medveil`)

| Command | Purpose |
| :--- | :--- |
| `medveil run --data-dir <DIR> --out <OUT> [--date-shift]` | Validate contract, ingest, normalize, de-identify, verify invariants & Zero-PII Gate |
| `medveil verify-date-shift --data-dir <DIR> --out <OUT>` | Run unshifted vs shifted builds and prove exact `delta = 0` cohort and funnel match |
| `medveil audit --db <DB>` | Print PII-free rejection summary, unit conversions, and top normalized drugs |
| `medveil query --db <DB> (--reference \| --query-file <JSON>)` | Execute a privacy-enforced declarative `CohortQuery` |
| `medveil funnel --db <DB> (--reference \| --funnel-file <JSON>)` | Execute a Cohort Attrition Funnel with Step-Delta `< 10` suppression |
| `medveil divergence --db <DB> [--data-dir <DIR>]` | Print sensitivity divergence table and optional independent Python CSV cross-check |
| `medveil adversarial [--json-out <PATH>]` | Run the 12-scenario bad-input verification matrix |
| `medveil demo-data --out <DIR> [--patients 60] [--seed 42]` | Generate a deterministic synthetic four-CSV folder |
| `medveil serve [--db <DB> \| --synthetic-demo] [--host 127.0.0.1] [--port 8000]` | Start the Clinical Console Web UI (`/`) and FastAPI server (`/docs`) |

### REST API Endpoints

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/` | Interactive MedVeil Clinical Console Web UI (strict CSP, zero external CDNs) |
| `GET` | `/health` | Service status, version, `min_cohort_size`, and `dataset_mode` (`warehouse` / `synthetic_sandbox`) |
| `GET` | `/api/v1/audit/summary` | Sanitized run metadata, rejections, unit changes, *k*-anonymity ladder, Zero-PII gate (rate-limited) |
| `GET` | `/api/v1/catalog/{domain}` | Searchable `conditions`, `medications`, or `labs` filtered by `HAVING count(DISTINCT patient_id) >= 10` |
| `POST` | `/api/v1/cohort/count` | Aggregate `CohortQuery` count (uniform HTTP `403` for `k < 10`, complementary suppression if stratified) |
| `POST` | `/api/v1/cohort/funnel` | Sequential `FunnelQuery` with Step-Delta `< 10` masking |
| `GET` | `/api/v1/research/reference` | Reference T2DM + adult metformin + post-metformin HbA1c `> 5.7%` count |
| `GET` | `/api/v1/research/funnel` | Reference sequential Cohort Attrition Funnel with Step-Delta `< 10` masking |
| `GET` | `/api/v1/research/divergence` | Live sensitivity / divergence variants (small variants masked `< 10`) |
| `POST` | `/api/v1/adversarial/run` | Execute the 12-scenario adversarial verification suite (serialized, 30s TTL cache) |

### Quick `curl` Examples

```bash
# Reference research cohort count
curl -s http://127.0.0.1:8000/api/v1/research/reference | python3 -m json.tool

# Custom cohort query with automatic unit conversion (42 mmol/mol -> ~6.0%) & stratification
curl -s -X POST http://127.0.0.1:8000/api/v1/cohort/count \
  -H "Content-Type: application/json" \
  -d '{
    "criteria": [
      {"id": "t2dm", "domain": "condition", "codes": ["44054006"]},
      {"id": "met", "domain": "medication", "generic_names": ["metformin"], "occurrence": "earliest"},
      {"id": "a1c", "domain": "observation", "codes": ["4548-4"], "value_filter": {"op": ">", "value": 42, "unit": "mmol/mol"}}
    ],
    "temporal_constraints": [{"event_id": "a1c", "reference_event_id": "met", "relation": "strictly_after"}],
    "age_constraints": [{"at_event_id": "met", "op": ">=", "years": 18}],
    "stratify_by": "gender"
  }' | python3 -m json.tool

# Sequential attrition funnel (Step-Delta < 10 automatically masked)
curl -s -X POST http://127.0.0.1:8000/api/v1/cohort/funnel \
  -H "Content-Type: application/json" \
  -d '{
    "steps": [
      {"label": "T2DM", "criterion": {"id": "t2dm", "domain": "condition", "codes": ["44054006"]}},
      {"label": "Metformin", "criterion": {"id": "met", "domain": "medication", "generic_names": ["metformin"], "occurrence": "earliest"}},
      {"label": "Post-metformin HbA1c", "criterion": {"id": "a1c_any", "domain": "observation", "codes": ["4548-4"]}, "temporal_constraints": [{"event_id": "a1c_any", "reference_event_id": "met", "relation": "strictly_after"}]}
    ]
  }' | python3 -m json.tool
```

---

## Adversarial Verification Matrix (`medveil adversarial`)

| ID | Layer | Attack / Bad Input | Verified Defense |
| :--- | :--- | :--- | :--- |
| `AT-01` | Stage 0 Contract | Missing `observations.csv` | `ContractError`, zero partial output files |
| `AT-02` | Stage 0 Contract | Missing `UNITS` column & Latin-1 byte `0xE9` | `ContractError` naming column & exact byte offset |
| `AT-03` | Ingestion | Mid-file `HEADER_REPEAT` & ragged extra-column line | Both quarantined; 100% row conservation |
| `AT-04` | Normalization | `48 mmol/mol` HbA1c vs `"kg"` unit & `-5.0%` value | Converts to `6.54%`; quarantines bad unit & bound |
| `AT-05` | Temporal Rules | Slash date, `2024-02-30`, `2099-01-01`, pre-birth, `STOP < START`, `+30d` post-death | All 6 invalid rows quarantined pre-shift |
| `AT-06` | Integrity | Orphan patient `P-GHOST-999` in meds & obs | `ORPHAN_PATIENT_FK` (hashed ID only); `0` Silver orphans |
| `AT-07` | Vocabulary | Metformin only under RxCUI `860974` (`[Glucophage]`) | Generic parser catches `metformin`; drift flagged |
| `AT-08` | Privacy Gate | Canary PII in valid `90+` row & rejected obs row | Zero-PII Gate `0` hits incl. raw binary `.duckdb` |
| `AT-09` | Date Shifting | Exact 18th birthday + leap-year boundary flip | Dates shifted backward; exact `delta = 0` |
| `AT-10` | Query API | SQLi string, extra `zip`/`patient_id`/`raw_sql`, `stratify_by=zip` | HTTP `403`/`422`; zero echoed payload, SQL, or `PAT-` |
| `AT-11` | Disclosure Control | `k=0,1,5,9` vs `k=10`; `25 -> (21, 4)` strata; rare catalog dx | Uniform `403`, complementary suppression, rare dx hidden |
| `AT-12` | Disclosure Control | Funnel Step-Delta attack (`25 -> 21` drop `4`, `25 -> 14` drop `11`) | Step 1 masked; Step 2 recovers & discloses `14` |

---

## Defending Against Multi-Query Re-Identification Attacks

A single minimum-cohort threshold (`k >= 10`) is not enough against an adaptive analyst running differencing queries (for example, `count(T2DM)` minus `count(T2DM AND age != 42)`). In production, aligned with **HIPAA Safe Harbor** concepts (without claiming formal Expert Determination) and **India's DPDP Act 2023 & Rules 2025**, MedVeil layers five defenses:

1. **Primary + Complementary Suppression & Step-Delta Guard (Implemented):** Uniform opaque `403` for `0..9`, secondary suppression whenever `total - sum(visible)` would recover a small cell, rare-code catalog filtering (`HAVING count(DISTINCT patient_id) >= 10`), and Step-Delta `< 10` masking on attrition funnels.
2. **Fixed Bins & Deterministic Rounding (Production Layer):** Restrict ad-hoc numeric/age cuts to coarse pre-approved bins and rounded outputs so narrow range slicing (`HbA1c in [6.31, 6.32]`) cannot isolate one patient.
3. **Differential Privacy + Cumulative Epsilon Budget (Production Layer):** Add calibrated Discrete Laplace noise to aggregate counts and track per-analyst cumulative privacy loss (`privacy_budget_remaining`) across queries to bound composition attacks.
4. **Asynchronous Query-Overlap Intrusion Detection (Production Layer):** Flag suspicious differencing patterns out-of-band rather than refusing dynamically based on past queries, since synchronous data-dependent refusal itself leaks a bit of membership information (Kenthapadi, Mishra & Nissim, 2005).
5. **RBAC, Rate Budgets & Immutable Audit Logs (Partially Implemented):** Sliding-window per-client query limits (`429`) and SHA-256-hashed query audit events are active today; production adds authenticated RBAC tiers and tamper-evident log shipping.

---

## Project Structure

```text
MedVeil/
├── .github/workflows/
│   └── ci.yml                       # Lint, tests, adversarial matrix, determinism diff
├── docs/
│   ├── images/architecture.svg      # System architecture diagram
│   ├── MedVeil_Proposal_One_Pager.pdf # Strictly 1-page engineering RFC proposal
│   ├── proposal_one_pager.html      # Print-ready HTML source for proposal PDF
│   ├── PRD.md                       # Detailed product & engineering specification
│   └── AI_LOG.md                    # Dated AI usage & catch log
├── src/medveil/
│   ├── api/
│   │   ├── app.py                   # Hardened FastAPI server & error sanitizers
│   │   ├── asgi.py                  # Zero-config ASGI synthetic sandbox entrypoint
│   │   └── ui/
│   │       ├── index.html           # Clinical Console markup (zero inline scripts)
│   │       ├── styles.css           # Dark control-plane design tokens & layout
│   │       └── app.js               # Live SVG charts, Cohort Builder, Privacy Probes
│   ├── etl/
│   │   ├── data/
│   │   │   ├── brand_to_generic.json
│   │   │   └── lab_units.json
│   │   ├── contract.py              # Stage 0 input contract validator
│   │   ├── dates.py                 # Literal ISO-8601 & exact-age SQL macros
│   │   ├── drugs.py                 # 3-tier offline generic drug parser
│   │   ├── pipeline.py              # :memory: Bronze -> ATTACH Silver ETL
│   │   ├── privacy.py               # RFC-2104 HMAC macros, k-ladder, Zero-PII gate
│   │   ├── rules_sql.py             # Silver DDL, blank handling, SQL helpers
│   │   └── units.py                 # UCUM/LOINC single-unit lab converter
│   ├── query/
│   │   ├── compiler.py              # DAG-ordered parameterized DuckDB SQL compiler
│   │   ├── engine.py                # Read-only QueryEngine, catalogs, dual verifier
│   │   ├── privacy_gate.py          # Uniform 403, complementary & Step-Delta guards
│   │   └── schema.py                # Strict Pydantic v2 CohortQuery / FunnelQuery DSL
│   ├── testing/
│   │   ├── adversarial.py           # 12-scenario bad-input test suite
│   │   └── fixtures.py              # Deterministic synthetic 4-CSV generator
│   ├── cli.py                       # Typer CLI entrypoint (medveil)
│   └── config.py                    # PipelineConfig & secret-free key resolution
├── tests/
│   ├── conftest.py
│   ├── test_api_adversarial.py
│   ├── test_contract_and_conservation.py
│   ├── test_normalization.py
│   ├── test_privacy_and_dateshift.py
│   ├── test_properties_and_reusability.py
│   ├── test_query_and_funnel.py
│   └── test_real_dataset.py
├── LICENSE
├── Makefile
├── pyproject.toml
└── render.yaml                      # Render Free Blueprint (100% synthetic sandbox)
```

---

## Limits and Trade-offs

- **Exact reference counts by default:** Differential Privacy noise is documented as a production layer rather than turned on by default, keeping the reference research answer (`66` patients / `658` rows) reproducible during review.
- **Single-node local architecture:** Runs offline in DuckDB with in-memory rate-limit/audit state in FastAPI, avoiding Postgres, Redis, Kafka, or FHIR server overhead for a batch clinical cohort platform.
- **De-identification scope:** Implements Safe-Harbor-aligned technical controls and empirical *k*-anonymity measurement; does not claim formal HIPAA Expert Determination certification.
- **Offline terminology coverage:** Uses curated JSON registries (`brand_to_generic.json`, `lab_units.json`) plus algorithmic RxNorm/UCUM parsing; unseen brand-only packs fall back to deterministic text cleaning.

---

## How AI Was Used

I used AI coding assistance during research, implementation, and review, then checked every SQL query, clinical edge case, and metric directly against the live CSVs and test suite. The full dated log of mistakes caught and rejected is in [`docs/AI_LOG.md`](docs/AI_LOG.md), including:
- Rejecting an LLM reference guide that leaked `"complement": 4` inside its own HTTP `403` refusal JSON and suppressed `1..10` instead of `0..9`.
- Catching the Gregorian leap-year age-flip bug under constant-day date shifting (`18 mod 4 == 2`).
- Catching DuckDB's `date_diff('year')` calendar-year boundary bug and `reject_errors` multi-column line double-counting.
- Profiling and cutting cold full-dataset ingest time from `>60s` to `15.5s` by replacing Python `executemany`/list `unnest` with pure RFC-2104 `HMAC-SHA256` DuckDB SQL macros and tuning the Stage 7 binary scanner.
- Fixing an unanchored `data/` `.gitignore` rule that silently hid `src/medveil/etl/data/*.json` before the first commit.

---

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.
