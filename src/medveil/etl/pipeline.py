"""Core MedVeil Phase 1 ETL pipeline: `:memory:` Bronze -> `ATTACH` Silver warehouse.

Guarantees:
- Raw CSV data and PII NEVER touch the persistent `.duckdb` file or WAL blocks.
- Atomic promotion (`.clinical.tmp.duckdb` -> `clinical.duckdb`).
- Zero silent drops enforced by hard row conservation across all 4 tables.
- Pre-shift exact completed-birthday age guarantees leap-year invariance under `--date-shift`.
- Post-build Zero-PII gate scans tables, values, manifest, AND raw `.duckdb` binary bytes.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from medveil import __version__
from medveil.config import PipelineConfig, resolve_pseudo_key
from medveil.etl.contract import FileContract, InputContract, validate_input_dir
from medveil.etl.dates import register_duckdb_date_macros
from medveil.etl.drugs import normalize_medications
from medveil.etl.privacy import (
    collect_pii_canary_tokens,
    compute_k_anonymity_ladder,
    register_duckdb_hmac_macros,
    run_zero_pii_gate,
)
from medveil.etl.rules_sql import (
    init_warehouse_schema,
    normalize_column_blanks,
    record_date_format_metrics,
    sql_quote_str,
)
from medveil.etl.units import build_lab_unit_rules, get_non_negative_units


@dataclass(frozen=True)
class PipelineResult:
    """Summary returned by `run_pipeline` for CLI reporting and tests."""

    run_id: str
    db_path: Path
    manifest_path: Path
    manifest: dict


def _git_code_version() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        return out or __version__
    except Exception:
        return f"v{__version__}"


def _source_dir_hash(contract: InputContract) -> str:
    h = hashlib.sha256()
    for name in sorted(contract.files):
        h.update(f"{name}:{contract.files[name].sha256}|".encode())
    return h.hexdigest()[:16]


def _load_bronze_csv(
    con: duckdb.DuckDBPyConnection,
    fc: FileContract,
    bronze_table: str,
    rejects_table: str,
    scans_table: str,
) -> tuple[int, int]:
    """Load one CSV into `:memory:` Bronze table with all_varchar=true & store_rejects=true.

    Returns `(loaded_rows, csv_parse_rejects)`.
    """
    lower_headers = [h.lower() for h in fc.headers]
    if fc.is_header_only:
        cols_ddl = ", ".join(f'"{c}" VARCHAR' for c in lower_headers)
        con.execute(f"CREATE TEMP TABLE {bronze_table} (_ingest_seq BIGINT, {cols_ddl})")
        return 0, 0

    path_sql = sql_quote_str(str(fc.path))
    con.execute(
        f"""
        CREATE TEMP TABLE _raw_load_{bronze_table} AS
        SELECT * FROM read_csv(
            {path_sql},
            header = true,
            all_varchar = true,
            strict_mode = true,
            ignore_errors = true,
            store_rejects = true,
            rejects_table = {sql_quote_str(rejects_table)},
            rejects_scan = {sql_quote_str(scans_table)},
            nullstr = '',
            auto_detect = true,
            sample_size = -1
        );
        """
    )

    # Rename columns cleanly to lowercase stripped identifiers matching contract headers
    raw_cols = [
        row[0] for row in con.execute(f"DESCRIBE _raw_load_{bronze_table}").fetchall()
    ]
    select_exprs = [
        f'"{orig}" AS "{orig.strip().rstrip(chr(13)).lower()}"' for orig in raw_cols
    ]
    con.execute(
        f"""
        CREATE TEMP TABLE {bronze_table} AS
        SELECT ROW_NUMBER() OVER () AS _ingest_seq, {", ".join(select_exprs)}
        FROM _raw_load_{bronze_table};
        DROP TABLE _raw_load_{bronze_table};
        """
    )

    loaded_rows = int(con.execute(f"SELECT count(*) FROM {bronze_table}").fetchone()[0])
    csv_rejects = 0
    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE temporary = true AND table_name = ?",
        [rejects_table],
    ).fetchone()[0]
    if exists:
        csv_rejects = int(
            con.execute(f"SELECT count(DISTINCT line) FROM {rejects_table}").fetchone()[0]
        )
    return loaded_rows, csv_rejects


def _insert_csv_parse_rejects(
    con: duckdb.DuckDBPyConnection,
    rejects_table: str,
    source_table: str,
    next_rej_id: int,
) -> int:
    """Copy ONLY redacted metadata + sha256(csv_line) from DuckDB reject_errors.

    Deduplicates by `line` because DuckDB emits one reject row per offending extra
    column on a ragged CSV line (which would otherwise double-count dropped rows).
    """
    exists = con.execute(
        "SELECT count(*) FROM duckdb_tables() WHERE temporary = true AND table_name = ?",
        [rejects_table],
    ).fetchone()[0]
    if not exists:
        return next_rej_id
    cnt = int(
        con.execute(f"SELECT count(DISTINCT line) FROM {rejects_table}").fetchone()[0]
    )
    if cnt == 0:
        return next_rej_id

    con.execute(
        f"""
        INSERT INTO warehouse.audit_rejections
        WITH per_line AS (
            SELECT
                line,
                any_value(column_name) AS column_name,
                any_value(csv_line) AS csv_line
            FROM {rejects_table}
            GROUP BY line
        )
        SELECT
            {next_rej_id} + ROW_NUMBER() OVER (ORDER BY line) AS rejection_id,
            {sql_quote_str(source_table)} AS source_table,
            CAST(line AS BIGINT) AS source_row_num,
            'ingestion' AS stage,
            'CSV_PARSE_ERROR' AS rule_code,
            coalesce(CAST(column_name AS VARCHAR), '') AS field_name,
            'DROPPED' AS disposition,
            NULL AS patient_pseudo_id,
            sha256(coalesce(CAST(csv_line AS VARCHAR), '')) AS row_fingerprint
        FROM per_line
        """
    )
    return next_rej_id + cnt


def _ensure_optional_col_expr(cols_lower: set[str], col: str, default_sql: str = "NULL") -> str:
    return f'"{col}"' if col in cols_lower else default_sql


def _normalize_code_expr(col_expr: str) -> str:
    """Normalize string codes (trim whitespace, strip trailing '.0' from numeric-like codes)."""
    return (
        f"CASE "
        f"WHEN {col_expr} IS NULL THEN NULL "
        f"WHEN regexp_matches(trim({col_expr}), '^\\d+\\.0$') "
        f"THEN substr(trim({col_expr}), 1, length(trim({col_expr})) - 2) "
        f"ELSE trim({col_expr}) END"
    )


def _compute_reference_cohort(
    con: duckdb.DuckDBPyConnection,
    cfg: PipelineConfig,
) -> dict:
    """Compute the parameterized research cohort summary & funnel strictly from Silver tables."""
    t2dm = sql_quote_str(cfg.t2dm_snomed_code)
    met_code = sql_quote_str(cfg.metformin_rxnorm_code)
    met_gen = sql_quote_str(cfg.metformin_generic_name.lower())
    a1c_code = sql_quote_str(cfg.hba1c_loinc_code)
    a1c_unit = sql_quote_str(cfg.hba1c_canonical_unit)
    min_age = int(cfg.min_adult_age)
    thr = float(cfg.hba1c_threshold)

    # Vocabulary drift cross-check: RxNorm code vs generic ingredient name
    met_by_code, met_by_name, met_union = con.execute(
        f"""
        SELECT
            count(*) FILTER (WHERE code = {met_code}),
            count(*) FILTER (WHERE list_contains(ingredients, {met_gen})),
            count(*) FILTER (WHERE code = {met_code} OR list_contains(ingredients, {met_gen}))
        FROM warehouse.fact_medication
        """
    ).fetchone()

    row = con.execute(
        f"""
        WITH all_pts AS (
            SELECT patient_id, is_deceased FROM warehouse.dim_patient
        ),
        t2dm_pts AS (
            SELECT DISTINCT patient_id FROM warehouse.fact_condition WHERE code = {t2dm}
        ),
        met_first AS (
            SELECT
                patient_id,
                min(start_date) AS first_metformin_date,
                arg_min(age_at_event_years, start_date) AS age_at_first_metformin
            FROM warehouse.fact_medication
            WHERE code = {met_code} OR list_contains(ingredients, {met_gen})
            GROUP BY patient_id
        ),
        a1c_obs AS (
            SELECT patient_id, obs_date, value_num
            FROM warehouse.fact_observation
            WHERE code = {a1c_code}
              AND value_type = 'numeric'
              AND value_num IS NOT NULL
              AND canonical_unit = {a1c_unit}
        ),
        post_a1c AS (
            SELECT m.patient_id, o.obs_date, o.value_num
            FROM met_first m
            JOIN a1c_obs o ON o.patient_id = m.patient_id
            WHERE o.obs_date > m.first_metformin_date
        ),
        qual_pts AS (
            SELECT DISTINCT patient_id
            FROM t2dm_pts
            JOIN met_first USING (patient_id)
            JOIN post_a1c USING (patient_id)
            WHERE age_at_first_metformin >= {min_age}
              AND value_num > {thr}
        )
        SELECT
            (SELECT count(*) FROM all_pts) AS step0_all_patients,
            (SELECT count(*) FROM t2dm_pts) AS step1_t2dm,
            (SELECT count(*) FROM met_first) AS step2_any_metformin,
            (SELECT count(*) FROM t2dm_pts JOIN met_first USING (patient_id)) AS step3_t2dm_and_met,
            (
                SELECT count(*)
                FROM t2dm_pts JOIN met_first USING (patient_id)
                WHERE age_at_first_metformin >= {min_age}
            ) AS step4_adult_at_first_met,
            (
                SELECT count(DISTINCT patient_id)
                FROM t2dm_pts
                JOIN met_first USING (patient_id)
                JOIN post_a1c USING (patient_id)
                WHERE age_at_first_metformin >= {min_age}
            ) AS step5_has_post_met_hba1c,
            (SELECT count(*) FROM qual_pts) AS step6_final_patients,
            (
                SELECT count(*)
                FROM qual_pts q
                JOIN post_a1c p USING (patient_id)
                WHERE p.value_num > {thr}
            ) AS qualifying_observation_rows,
            (
                SELECT count(*)
                FROM qual_pts q
                JOIN all_pts a USING (patient_id)
                WHERE a.is_deceased
            ) AS final_deceased_patients
        """
    ).fetchone()

    funnel = [
        {"step": 0, "label": "All valid patients", "patients": int(row[0])},
        {"step": 1, "label": f"Type 2 diabetes (SNOMED {cfg.t2dm_snomed_code}, any date)", "patients": int(row[1])},
        {"step": 2, "label": f"Any metformin (RxNorm {cfg.metformin_rxnorm_code} or generic '{cfg.metformin_generic_name}')", "patients": int(row[2])},
        {"step": 3, "label": "T2DM AND metformin", "patients": int(row[3])},
        {"step": 4, "label": f"Exact age >= {min_age} at first metformin date", "patients": int(row[4])},
        {"step": 5, "label": f">= 1 HbA1c ({cfg.hba1c_loinc_code}, {cfg.hba1c_canonical_unit}) on strictly later day", "patients": int(row[5])},
        {"step": 6, "label": f">= 1 post-metformin HbA1c > {thr}%", "patients": int(row[6])},
    ]

    # Sensitivity stats for transparency (strictly aggregate)
    hba1c_lt_3 = int(
        con.execute(
            f"""
            SELECT count(*) FROM warehouse.fact_observation
            WHERE code = {a1c_code} AND canonical_unit = {a1c_unit}
              AND value_num IS NOT NULL AND value_num < 3.0
            """
        ).fetchone()[0]
    )

    return {
        "patients": int(row[6]),
        "qualifying_observation_rows": int(row[7]),
        "deceased_in_final_cohort": int(row[8]),
        "living_in_final_cohort": int(row[6]) - int(row[8]),
        "hba1c_rows_below_3_pct": hba1c_lt_3,
        "funnel": funnel,
        "metformin_crosscheck": {
            "rows_by_rxnorm_code": int(met_by_code),
            "rows_by_generic_name": int(met_by_name),
            "rows_union": int(met_union),
            "codes_and_names_agree": (int(met_by_code) == int(met_by_name)),
        },
        "params": {
            "t2dm_snomed_code": cfg.t2dm_snomed_code,
            "metformin_rxnorm_code": cfg.metformin_rxnorm_code,
            "metformin_generic_name": cfg.metformin_generic_name,
            "hba1c_loinc_code": cfg.hba1c_loinc_code,
            "hba1c_canonical_unit": cfg.hba1c_canonical_unit,
            "hba1c_threshold": cfg.hba1c_threshold,
            "min_adult_age": cfg.min_adult_age,
        },
    }


def run_pipeline(
    data_dir: Path | str,
    out_dir: Path | str,
    config: PipelineConfig | None = None,
    key_override: bytes | None = None,
    extra_canary_tokens: set[str] | None = None,
) -> PipelineResult:
    """Execute the full Phase 1 MedVeil pipeline from raw CSV folder to de-identified DuckDB."""
    t_total = time.perf_counter()
    cfg = config or PipelineConfig()
    timings_ms: dict[str, float] = {}

    # Stage 0: Input contract validation (creates ZERO output files on failure!)
    t0 = time.perf_counter()
    contract = validate_input_dir(data_dir)
    timings_ms["stage0_contract"] = round((time.perf_counter() - t0) * 1000, 1)

    master_key, salt_source = resolve_pseudo_key(
        env_var=cfg.pseudo_key_env_var,
        key_override=key_override,
    )

    out_path = Path(out_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    tmp_db_path = out_path / ".clinical.tmp.duckdb"
    final_db_path = out_path / "clinical.duckdb"
    manifest_path = out_path / "manifest.json"
    if tmp_db_path.exists():
        tmp_db_path.unlink()

    run_id = f"run-{uuid.uuid4().hex[:12]}"
    timestamp_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    metrics: list[tuple[str, str, str, str, int, str]] = []
    quality_warnings: list[str] = []
    next_rej_id = 0
    csv_reject_counts: dict[str, int] = {}
    bronze_loaded_counts: dict[str, int] = {}

    # Memory-isolated Dual-Catalog pattern: raw CSVs NEVER enter the persistent DB file!
    con = duckdb.connect(":memory:")
    try:
        con.execute("PRAGMA threads = 4;")
        register_duckdb_date_macros(con)
        register_duckdb_hmac_macros(con, master_key)
        con.execute(f"ATTACH {sql_quote_str(str(tmp_db_path))} AS warehouse;")
        init_warehouse_schema(con)

        # Stage 1: Load all 4 CSVs strictly into :memory: Bronze tables
        t1 = time.perf_counter()
        for logical in ("patients", "conditions", "medications", "observations"):
            fc = contract.files[logical]
            loaded, c_rej = _load_bronze_csv(
                con,
                fc,
                f"bronze_{logical}",
                f"rej_csv_{logical}",
                f"scan_csv_{logical}",
            )
            bronze_loaded_counts[logical] = loaded
            csv_reject_counts[logical] = c_rej
            next_rej_id = _insert_csv_parse_rejects(con, f"rej_csv_{logical}", logical, next_rej_id)
            if fc.is_header_only:
                metrics.append(
                    ("ingestion", logical, "header_only_file", "INFO", 0, "File has header row only (0 data rows).")
                )
        timings_ms["stage1_bronze_load"] = round((time.perf_counter() - t1) * 1000, 1)

        # Stage 2: Explicit blank/sentinel normalization + format metrics (in :memory:)
        t2 = time.perf_counter()
        p_cols = [c.lower() for c in contract.files["patients"].headers]
        c_cols = [c.lower() for c in contract.files["conditions"].headers]
        m_cols = [c.lower() for c in contract.files["medications"].headers]
        o_cols = [c.lower() for c in contract.files["observations"].headers]
        p_cols_u = {c.upper() for c in p_cols}
        c_cols_l = set(c_cols)
        m_cols_l = set(m_cols)
        o_cols_l = set(o_cols)

        normalize_column_blanks(con, "bronze_patients", p_cols, set(), "patients", metrics)
        normalize_column_blanks(con, "bronze_conditions", c_cols, {"description"}, "conditions", metrics)
        normalize_column_blanks(con, "bronze_medications", m_cols, {"description", "reasondescription"}, "medications", metrics)
        normalize_column_blanks(con, "bronze_observations", o_cols, {"description", "value"}, "observations", metrics)

        # Measure k-anonymity ladder & collect PII canary sample strictly in memory BEFORE dropping PII
        k_anonymity_ladder = compute_k_anonymity_ladder(con, p_cols_u)
        forbidden_tokens = collect_pii_canary_tokens(con, p_cols_u)
        if extra_canary_tokens:
            forbidden_tokens.update(extra_canary_tokens)

        record_date_format_metrics(con, "bronze_patients", "birthdate", "patients", metrics)
        record_date_format_metrics(con, "bronze_patients", "deathdate", "patients", metrics)
        record_date_format_metrics(con, "bronze_conditions", "start", "conditions", metrics)
        record_date_format_metrics(con, "bronze_conditions", "stop", "conditions", metrics)
        record_date_format_metrics(con, "bronze_medications", "start", "medications", metrics)
        record_date_format_metrics(con, "bronze_medications", "stop", "medications", metrics)
        record_date_format_metrics(con, "bronze_observations", "date", "observations", metrics)
        timings_ms["stage2_blanks_and_formats"] = round((time.perf_counter() - t2) * 1000, 1)

        # Stage 3: Vectorized HMAC lookup tables + tiny Python drug/unit lookups
        t3 = time.perf_counter()
        # 3a. Pseudonymize all distinct patient IDs across all 4 tables (including orphans!)
        shift_expr = (
            f"mv_shift_days(pid, {int(cfg.date_shift_max_days)})"
            if cfg.date_shift
            else "0::INTEGER"
        )
        con.execute(
            f"""
            CREATE TEMP TABLE temp_id_map_patient AS
            WITH dist_p AS (
                SELECT DISTINCT pid FROM (
                    SELECT trim("id") AS pid FROM bronze_patients WHERE "id" IS NOT NULL
                    UNION ALL
                    SELECT trim("patient") AS pid FROM bronze_conditions WHERE "patient" IS NOT NULL
                    UNION ALL
                    SELECT trim("patient") AS pid FROM bronze_medications WHERE "patient" IS NOT NULL
                    UNION ALL
                    SELECT trim("patient") AS pid FROM bronze_observations WHERE "patient" IS NOT NULL
                )
            )
            SELECT
                pid AS raw_id,
                mv_pseudo_id('patient', 'PAT', pid) AS pseudo_id,
                {shift_expr} AS shift_days
            FROM dist_p;
            """
        )

        # 3b. Pseudonymize distinct encounter IDs if present
        enc_unions = []
        if "encounter" in c_cols_l:
            enc_unions.append('SELECT trim("encounter") AS eid FROM bronze_conditions WHERE "encounter" IS NOT NULL')
        if "encounter" in m_cols_l:
            enc_unions.append('SELECT trim("encounter") AS eid FROM bronze_medications WHERE "encounter" IS NOT NULL')
        if "encounter" in o_cols_l:
            enc_unions.append('SELECT trim("encounter") AS eid FROM bronze_observations WHERE "encounter" IS NOT NULL')
        if enc_unions:
            con.execute(
                f"""
                CREATE TEMP TABLE temp_id_map_encounter AS
                SELECT DISTINCT eid AS raw_id, mv_pseudo_id('encounter', 'ENC', eid) AS pseudo_id
                FROM ({' UNION ALL '.join(enc_unions)});
                """
            )
        else:
            con.execute("CREATE TEMP TABLE temp_id_map_encounter (raw_id VARCHAR, pseudo_id VARCHAR);")

        # 3c. Pseudonymize distinct payer IDs if present
        if "payer" in m_cols_l:
            con.execute(
                """
                CREATE TEMP TABLE temp_id_map_payer AS
                SELECT DISTINCT trim("payer") AS raw_id, mv_pseudo_id('payer', 'PAY', trim("payer")) AS pseudo_id
                FROM bronze_medications
                WHERE "payer" IS NOT NULL;
                """
            )
        else:
            con.execute("CREATE TEMP TABLE temp_id_map_payer (raw_id VARCHAR, pseudo_id VARCHAR);")

        # 3d. Offline 3-tier generic drug normalization
        med_pairs_rows = con.execute(
            f"""
            SELECT
                coalesce({_normalize_code_expr('"code"')}, '') AS c,
                coalesce("description", '') AS d,
                count(*) AS n
            FROM bronze_medications
            GROUP BY 1, 2
            ORDER BY 1, 2
            """
        ).fetchall()
        med_counts = {(r[0], r[1]): int(r[2]) for r in med_pairs_rows}
        norm_drugs = normalize_medications([(r[0], r[1]) for r in med_pairs_rows])
        con.execute(
            """
            CREATE TEMP TABLE temp_med_norm (
                code VARCHAR NOT NULL,
                raw_description VARCHAR NOT NULL,
                generic_name VARCHAR NOT NULL,
                ingredients VARCHAR[] NOT NULL,
                norm_method VARCHAR NOT NULL
            );
            """
        )
        if norm_drugs:
            con.executemany(
                "INSERT INTO temp_med_norm VALUES (?, ?, ?, ?, ?)",
                [
                    (d.code, d.raw_description, d.generic_name, list(d.ingredients), d.norm_method)
                    for d in norm_drugs
                ],
            )
            con.executemany(
                "INSERT INTO warehouse.dim_medications_norm VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        d.code,
                        d.raw_description,
                        d.generic_name,
                        list(d.ingredients),
                        d.norm_method,
                        med_counts.get((d.code, d.raw_description), 0),
                    )
                    for d in norm_drugs
                ],
            )
        method_totals: dict[str, int] = {}
        for d in norm_drugs:
            method_totals[d.norm_method] = method_totals.get(d.norm_method, 0) + med_counts.get(
                (d.code, d.raw_description), 0
            )
        for method, total in sorted(method_totals.items()):
            metrics.append(
                ("normalization", "medications", f"generic_drug.{method}", "NORMALIZED", total, "Mapped drug string to generic name + ingredients[].")
            )

        # 3e. Offline LOINC-aware & dimensional lab unit normalization
        obs_unit_rows = con.execute(
            f"""
            SELECT
                coalesce({_normalize_code_expr('"code"')}, '') AS c,
                coalesce("description", '') AS d,
                "units" AS u,
                coalesce(lower("type"), '') AS t,
                count(*) AS n
            FROM bronze_observations
            GROUP BY 1, 2, 3, 4
            ORDER BY 1, 4, 3 NULLS FIRST, 2
            """
        ).fetchall()
        unit_rules, unit_warnings = build_lab_unit_rules(
            [(r[0], r[1], r[2], r[3], int(r[4])) for r in obs_unit_rows]
        )
        quality_warnings.extend(unit_warnings)
        con.execute(
            """
            CREATE TEMP TABLE temp_lab_unit_norm (
                code VARCHAR NOT NULL,
                description VARCHAR NOT NULL,
                raw_unit_key VARCHAR NOT NULL,
                value_type VARCHAR NOT NULL,
                canonical_unit VARCHAR,
                scale DOUBLE NOT NULL,
                offset_val DOUBLE NOT NULL,
                conversion_rule VARCHAR NOT NULL,
                status VARCHAR NOT NULL
            );
            """
        )
        if unit_rules:
            con.executemany(
                "INSERT INTO temp_lab_unit_norm VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        r.code,
                        r.description,
                        r.raw_unit if r.raw_unit is not None else "",
                        r.value_type,
                        r.canonical_unit,
                        r.scale,
                        r.offset,
                        r.conversion_rule,
                        r.status,
                    )
                    for r in unit_rules
                ],
            )
            con.executemany(
                "INSERT INTO warehouse.dim_lab_units_norm VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        r.code,
                        r.description,
                        r.raw_unit,
                        r.value_type,
                        r.normalized_raw_unit,
                        r.canonical_unit,
                        r.conversion_rule,
                        r.status,
                        r.row_count,
                    )
                    for r in unit_rules
                ],
            )
        for status_key in ("CONVERTED", "ALIAS", "INCOMPATIBLE"):
            tot = sum(r.row_count for r in unit_rules if r.status == status_key)
            if tot > 0:
                metrics.append(
                    (
                        "normalization",
                        "observations",
                        f"unit_norm.{status_key.lower()}",
                        "CONVERTED" if status_key in ("CONVERTED", "ALIAS") else "QUARANTINED",
                        tot,
                        "UCUM alias or dimensional/LOINC unit standardization."
                        if status_key != "INCOMPATIBLE"
                        else "Flagged for quarantine (INCOMPATIBLE_LAB_UNIT).",
                    )
                )
        timings_ms["stage3_lookup_tables"] = round((time.perf_counter() - t3) * 1000, 1)

        # Stage 4: Single-pass tagged staging for all 4 tables (ZERO silent drops!)
        t4 = time.perf_counter()
        min_d_sql = f"DATE '{cfg.min_valid_date.isoformat()}'"
        max_d_sql = f"DATE '{cfg.as_of_date.isoformat()}'"
        grace_days = int(cfg.death_utc_grace_days)
        pm_codes_sql = "(" + ", ".join(sql_quote_str(c) for c in sorted(cfg.allowed_post_mortem_obs_codes)) + ")"
        non_neg_sql = "(" + ", ".join(sql_quote_str(u) for u in sorted(get_non_negative_units())) + ")"

        # 4a. Patients staging
        p_all_hash_expr = "sha256(" + " || '|' || ".join(f'coalesce("{c}", \'\')' for c in p_cols) + ")"
        p_id_norm = _normalize_code_expr('"id"')
        con.execute(
            f"""
            CREATE TEMP TABLE stg_patients AS
            WITH base AS (
                SELECT
                    b._ingest_seq,
                    {p_id_norm} AS raw_patient_id,
                    pm.pseudo_id AS patient_id,
                    pm.shift_days,
                    mv_parse_date(b."birthdate") AS birth_date,
                    mv_date_status(b."birthdate", {min_d_sql}, {max_d_sql}) AS birth_status,
                    mv_parse_date(b."deathdate") AS death_date,
                    mv_date_status(b."deathdate", {min_d_sql}, {max_d_sql}) AS death_status,
                    upper({_ensure_optional_col_expr(set(p_cols), 'gender')}) AS gender,
                    lower({_ensure_optional_col_expr(set(p_cols), 'race')}) AS race,
                    lower({_ensure_optional_col_expr(set(p_cols), 'ethnicity')}) AS ethnicity,
                    {_ensure_optional_col_expr(set(p_cols), 'state')} AS state,
                    {p_all_hash_expr} AS row_fp,
                    (upper(coalesce(b."id", '')) = 'ID' AND upper(coalesce(b."birthdate", '')) = 'BIRTHDATE') AS is_hdr_repeat,
                    ROW_NUMBER() OVER (PARTITION BY {p_id_norm} ORDER BY b._ingest_seq) AS id_rn,
                    ROW_NUMBER() OVER (PARTITION BY {p_all_hash_expr} ORDER BY b._ingest_seq) AS exact_rn
                FROM bronze_patients b
                LEFT JOIN temp_id_map_patient pm ON pm.raw_id = trim(b."id")
            )
            SELECT
                *,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER_REPEAT'
                    WHEN raw_patient_id IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN birth_status = 'NULL' THEN 'MISSING_REQUIRED_FIELD'
                    WHEN birth_status = 'INVALID_DATE_FORMAT' THEN 'INVALID_DATE_FORMAT'
                    WHEN birth_status = 'IMPOSSIBLE_DATE' THEN 'IMPOSSIBLE_DATE'
                    WHEN death_status = 'INVALID_DATE_FORMAT' THEN 'INVALID_DATE_FORMAT'
                    WHEN death_status = 'IMPOSSIBLE_DATE' THEN 'IMPOSSIBLE_DATE'
                    WHEN death_date IS NOT NULL AND death_date < birth_date THEN 'IMPOSSIBLE_DATE'
                    WHEN exact_rn > 1 THEN 'EXACT_DUPLICATE'
                    WHEN id_rn > 1 THEN 'DUPLICATE_PATIENT_ID_CONFLICT'
                    ELSE NULL
                END AS reject_rule,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER'
                    WHEN raw_patient_id IS NULL THEN 'Id'
                    WHEN birth_status <> 'OK' THEN 'BIRTHDATE'
                    WHEN death_status NOT IN ('NULL', 'OK') OR (death_date IS NOT NULL AND death_date < birth_date) THEN 'DEATHDATE'
                    ELSE 'Id'
                END AS reject_field
            FROM base;
            """
        )

        # Insert patient rejections (PII-free!)
        p_rej_cnt = int(con.execute("SELECT count(*) FROM stg_patients WHERE reject_rule IS NOT NULL").fetchone()[0])
        if p_rej_cnt > 0:
            con.execute(
                f"""
                INSERT INTO warehouse.audit_rejections
                SELECT
                    {next_rej_id} + ROW_NUMBER() OVER (ORDER BY _ingest_seq),
                    'patients',
                    _ingest_seq,
                    'staging',
                    reject_rule,
                    reject_field,
                    'DROPPED',
                    CASE WHEN reject_rule = 'HEADER_REPEAT' THEN NULL ELSE patient_id END,
                    row_fp
                FROM stg_patients
                WHERE reject_rule IS NOT NULL
                """
            )
            next_rej_id += p_rej_cnt

        # Valid patient lookup strictly for RI & pre-shift age computation (in :memory: only!)
        con.execute(
            """
            CREATE TEMP TABLE valid_patients_mem AS
            SELECT patient_id, shift_days, birth_date, death_date, gender, race, ethnicity, state
            FROM stg_patients
            WHERE reject_rule IS NULL;
            """
        )

        # 4b. Conditions staging
        c_all_hash_expr = "sha256(" + " || '|' || ".join(f'coalesce(b."{c}", \'\')' for c in c_cols) + ")"
        c_code_norm = _normalize_code_expr('b."code"')
        c_enc_join = (
            'LEFT JOIN temp_id_map_encounter em ON em.raw_id = trim(b."encounter")'
            if "encounter" in c_cols_l
            else ""
        )
        c_enc_col = "em.pseudo_id" if "encounter" in c_cols_l else "NULL::VARCHAR"
        con.execute(
            f"""
            CREATE TEMP TABLE stg_conditions AS
            WITH base AS (
                SELECT
                    b._ingest_seq,
                    pm.pseudo_id AS patient_id,
                    vp.patient_id AS known_patient_id,
                    vp.birth_date,
                    vp.death_date,
                    vp.shift_days,
                    {c_enc_col} AS encounter_id,
                    {c_code_norm} AS code,
                    b."description" AS description,
                    mv_parse_date(b."start") AS start_date,
                    mv_date_status(b."start", {min_d_sql}, {max_d_sql}) AS start_status,
                    mv_parse_date(b."stop") AS stop_date,
                    mv_date_status(b."stop", {min_d_sql}, {max_d_sql}) AS stop_status,
                    {c_all_hash_expr} AS row_fp,
                    (upper(coalesce(b."patient", '')) = 'PATIENT' AND upper(coalesce(b."code", '')) = 'CODE') AS is_hdr_repeat
                FROM bronze_conditions b
                LEFT JOIN temp_id_map_patient pm ON pm.raw_id = trim(b."patient")
                LEFT JOIN valid_patients_mem vp ON vp.patient_id = pm.pseudo_id
                {c_enc_join}
            )
            SELECT
                *,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER_REPEAT'
                    WHEN patient_id IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN start_status = 'NULL' THEN 'MISSING_REQUIRED_FIELD'
                    WHEN code IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN known_patient_id IS NULL THEN 'ORPHAN_PATIENT_FK'
                    WHEN start_status = 'INVALID_DATE_FORMAT' THEN 'INVALID_DATE_FORMAT'
                    WHEN start_status = 'IMPOSSIBLE_DATE' THEN 'IMPOSSIBLE_DATE'
                    WHEN stop_status = 'INVALID_DATE_FORMAT' THEN 'INVALID_DATE_FORMAT'
                    WHEN stop_status = 'IMPOSSIBLE_DATE' THEN 'IMPOSSIBLE_DATE'
                    WHEN stop_date IS NOT NULL AND stop_date < start_date THEN 'STOP_BEFORE_START'
                    WHEN start_date < birth_date THEN 'EVENT_BEFORE_BIRTH'
                    WHEN death_date IS NOT NULL AND start_date > death_date + INTERVAL '{grace_days} day' THEN 'EVENT_AFTER_DEATH'
                    ELSE NULL
                END AS reject_rule,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER'
                    WHEN patient_id IS NULL OR known_patient_id IS NULL THEN 'PATIENT'
                    WHEN start_status <> 'OK' OR start_date < birth_date OR (death_date IS NOT NULL AND start_date > death_date + INTERVAL '{grace_days} day') THEN 'START'
                    WHEN code IS NULL THEN 'CODE'
                    ELSE 'STOP'
                END AS reject_field
            FROM base;
            """
        )
        c_rej_cnt = int(con.execute("SELECT count(*) FROM stg_conditions WHERE reject_rule IS NOT NULL").fetchone()[0])
        if c_rej_cnt > 0:
            con.execute(
                f"""
                INSERT INTO warehouse.audit_rejections
                SELECT
                    {next_rej_id} + ROW_NUMBER() OVER (ORDER BY _ingest_seq),
                    'conditions',
                    _ingest_seq,
                    'staging',
                    reject_rule,
                    reject_field,
                    'DROPPED',
                    CASE WHEN reject_rule = 'HEADER_REPEAT' THEN NULL ELSE patient_id END,
                    row_fp
                FROM stg_conditions
                WHERE reject_rule IS NOT NULL
                """
            )
            next_rej_id += c_rej_cnt

        # 4c. Medications staging (ZERO natural-key dedup — refills/same-day scripts preserved!)
        m_all_hash_expr = "sha256(" + " || '|' || ".join(f'coalesce(b."{c}", \'\')' for c in m_cols) + ")"
        m_code_norm = _normalize_code_expr('b."code"')
        m_enc_join = (
            'LEFT JOIN temp_id_map_encounter em ON em.raw_id = trim(b."encounter")'
            if "encounter" in m_cols_l
            else ""
        )
        m_enc_col = "em.pseudo_id" if "encounter" in m_cols_l else "NULL::VARCHAR"
        m_pay_join = (
            'LEFT JOIN temp_id_map_payer pym ON pym.raw_id = trim(b."payer")'
            if "payer" in m_cols_l
            else ""
        )
        m_pay_col = "pym.pseudo_id" if "payer" in m_cols_l else "NULL::VARCHAR"
        m_disp_expr = (
            'TRY_CAST(b."dispenses" AS INTEGER)' if "dispenses" in m_cols_l else "NULL::INTEGER"
        )
        m_rc_expr = (
            _normalize_code_expr('b."reasoncode"') if "reasoncode" in m_cols_l else "NULL::VARCHAR"
        )
        m_rd_expr = 'b."reasondescription"' if "reasondescription" in m_cols_l else "NULL::VARCHAR"

        con.execute(
            f"""
            CREATE TEMP TABLE stg_medications AS
            WITH base AS (
                SELECT
                    b._ingest_seq,
                    pm.pseudo_id AS patient_id,
                    vp.patient_id AS known_patient_id,
                    vp.birth_date,
                    vp.death_date,
                    vp.shift_days,
                    {m_enc_col} AS encounter_id,
                    {m_pay_col} AS payer_id,
                    {m_code_norm} AS code,
                    b."description" AS raw_description,
                    coalesce(dn.generic_name, 'unknown') AS generic_name,
                    coalesce(dn.ingredients, ['unknown']) AS ingredients,
                    mv_parse_date(b."start") AS start_date,
                    mv_parse_ts(b."start") AS start_ts,
                    mv_date_status(b."start", {min_d_sql}, {max_d_sql}) AS start_status,
                    mv_parse_date(b."stop") AS stop_date,
                    mv_parse_ts(b."stop") AS stop_ts,
                    mv_date_status(b."stop", {min_d_sql}, {max_d_sql}) AS stop_status,
                    {m_disp_expr} AS dispenses,
                    {m_rc_expr} AS reason_code,
                    {m_rd_expr} AS reason_description,
                    {m_all_hash_expr} AS row_fp,
                    (upper(coalesce(b."patient", '')) = 'PATIENT' AND upper(coalesce(b."code", '')) = 'CODE') AS is_hdr_repeat
                FROM bronze_medications b
                LEFT JOIN temp_id_map_patient pm ON pm.raw_id = trim(b."patient")
                LEFT JOIN valid_patients_mem vp ON vp.patient_id = pm.pseudo_id
                {m_enc_join}
                {m_pay_join}
                LEFT JOIN temp_med_norm dn
                  ON dn.code = coalesce({m_code_norm}, '')
                 AND dn.raw_description = coalesce(b."description", '')
            )
            SELECT
                *,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER_REPEAT'
                    WHEN patient_id IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN start_status = 'NULL' THEN 'MISSING_REQUIRED_FIELD'
                    WHEN code IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN known_patient_id IS NULL THEN 'ORPHAN_PATIENT_FK'
                    WHEN start_status = 'INVALID_DATE_FORMAT' THEN 'INVALID_DATE_FORMAT'
                    WHEN start_status = 'IMPOSSIBLE_DATE' THEN 'IMPOSSIBLE_DATE'
                    WHEN stop_status = 'INVALID_DATE_FORMAT' THEN 'INVALID_DATE_FORMAT'
                    WHEN stop_status = 'IMPOSSIBLE_DATE' THEN 'IMPOSSIBLE_DATE'
                    WHEN stop_date IS NOT NULL AND stop_date < start_date THEN 'STOP_BEFORE_START'
                    WHEN start_date < birth_date THEN 'EVENT_BEFORE_BIRTH'
                    WHEN death_date IS NOT NULL AND start_date > death_date + INTERVAL '{grace_days} day' THEN 'EVENT_AFTER_DEATH'
                    ELSE NULL
                END AS reject_rule,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER'
                    WHEN patient_id IS NULL OR known_patient_id IS NULL THEN 'PATIENT'
                    WHEN start_status <> 'OK' OR start_date < birth_date OR (death_date IS NOT NULL AND start_date > death_date + INTERVAL '{grace_days} day') THEN 'START'
                    WHEN code IS NULL THEN 'CODE'
                    ELSE 'STOP'
                END AS reject_field
            FROM base;
            """
        )
        m_rej_cnt = int(con.execute("SELECT count(*) FROM stg_medications WHERE reject_rule IS NOT NULL").fetchone()[0])
        if m_rej_cnt > 0:
            con.execute(
                f"""
                INSERT INTO warehouse.audit_rejections
                SELECT
                    {next_rej_id} + ROW_NUMBER() OVER (ORDER BY _ingest_seq),
                    'medications',
                    _ingest_seq,
                    'staging',
                    reject_rule,
                    reject_field,
                    'DROPPED',
                    CASE WHEN reject_rule = 'HEADER_REPEAT' THEN NULL ELSE patient_id END,
                    row_fp
                FROM stg_medications
                WHERE reject_rule IS NOT NULL
                """
            )
            next_rej_id += m_rej_cnt

        m_grace_cnt = int(
            con.execute(
                f"""
                SELECT count(*) FROM stg_medications
                WHERE reject_rule IS NULL
                  AND death_date IS NOT NULL
                  AND start_date > death_date
                  AND start_date <= death_date + INTERVAL '{grace_days} day'
                """
            ).fetchone()[0]
        )
        if m_grace_cnt > 0:
            metrics.append(
                (
                    "chronology",
                    "medications",
                    "utc_midnight_death_grace",
                    "KEPT_DISCLOSED",
                    m_grace_cnt,
                    f"Clinical medication rows within +{grace_days}d of DEATHDATE retained (UTC midnight artifact).",
                )
            )

        # 4d. Observations staging (exact whole-row dedup + unit conversion + bounds)
        o_all_hash_expr = "sha256(" + " || '|' || ".join(f'coalesce(b."{c}", \'\')' for c in o_cols) + ")"
        o_code_norm = _normalize_code_expr('b."code"')
        o_enc_join = (
            'LEFT JOIN temp_id_map_encounter em ON em.raw_id = trim(b."encounter")'
            if "encounter" in o_cols_l
            else ""
        )
        o_enc_col = "em.pseudo_id" if "encounter" in o_cols_l else "NULL::VARCHAR"

        con.execute(
            f"""
            CREATE TEMP TABLE stg_observations AS
            WITH base AS (
                SELECT
                    b._ingest_seq,
                    pm.pseudo_id AS patient_id,
                    vp.patient_id AS known_patient_id,
                    vp.birth_date,
                    vp.death_date,
                    vp.shift_days,
                    {o_enc_col} AS encounter_id,
                    {o_code_norm} AS code,
                    b."description" AS description,
                    mv_parse_date(b."date") AS obs_date,
                    mv_parse_ts(b."date") AS obs_ts,
                    mv_date_status(b."date", {min_d_sql}, {max_d_sql}) AS date_status,
                    coalesce(lower(b."type"), 'text') AS value_type,
                    b."value" AS raw_value,
                    TRY_CAST(b."value" AS DOUBLE) AS raw_value_num,
                    un.canonical_unit,
                    coalesce(un.scale, 1.0) AS unit_scale,
                    coalesce(un.offset_val, 0.0) AS unit_offset,
                    coalesce(un.status, 'EXACT') AS unit_status,
                    CASE
                        WHEN lower(coalesce(b."type", '')) = 'numeric' AND TRY_CAST(b."value" AS DOUBLE) IS NOT NULL
                        THEN TRY_CAST(b."value" AS DOUBLE) * coalesce(un.scale, 1.0) + coalesce(un.offset_val, 0.0)
                        ELSE NULL
                    END AS conv_value_num,
                    {o_all_hash_expr} AS row_fp,
                    ROW_NUMBER() OVER (PARTITION BY {o_all_hash_expr} ORDER BY b._ingest_seq) AS exact_rn,
                    (upper(coalesce(b."patient", '')) = 'PATIENT' AND upper(coalesce(b."code", '')) = 'CODE') AS is_hdr_repeat
                FROM bronze_observations b
                LEFT JOIN temp_id_map_patient pm ON pm.raw_id = trim(b."patient")
                LEFT JOIN valid_patients_mem vp ON vp.patient_id = pm.pseudo_id
                {o_enc_join}
                LEFT JOIN temp_lab_unit_norm un
                  ON un.code = coalesce({o_code_norm}, '')
                 AND un.description = coalesce(b."description", '')
                 AND un.raw_unit_key = coalesce(b."units", '')
                 AND un.value_type = coalesce(lower(b."type"), '')
            )
            SELECT
                *,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER_REPEAT'
                    WHEN patient_id IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN date_status = 'NULL' THEN 'MISSING_REQUIRED_FIELD'
                    WHEN code IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN raw_value IS NULL THEN 'MISSING_REQUIRED_FIELD'
                    WHEN known_patient_id IS NULL THEN 'ORPHAN_PATIENT_FK'
                    WHEN date_status = 'INVALID_DATE_FORMAT' THEN 'INVALID_DATE_FORMAT'
                    WHEN date_status = 'IMPOSSIBLE_DATE' THEN 'IMPOSSIBLE_DATE'
                    WHEN obs_date < birth_date THEN 'EVENT_BEFORE_BIRTH'
                    WHEN death_date IS NOT NULL
                         AND code NOT IN {pm_codes_sql}
                         AND obs_date > death_date + INTERVAL '{grace_days} day'
                        THEN 'EVENT_AFTER_DEATH'
                    WHEN value_type = 'numeric' AND (raw_value_num IS NULL OR isnan(raw_value_num) OR isinf(raw_value_num))
                        THEN 'NON_NUMERIC_VALUE'
                    WHEN value_type = 'numeric' AND unit_status = 'INCOMPATIBLE'
                        THEN 'INCOMPATIBLE_LAB_UNIT'
                    WHEN value_type = 'numeric' AND canonical_unit = '%' AND (conv_value_num < 0.0 OR conv_value_num > 100.0)
                        THEN 'IMPOSSIBLE_LAB_VALUE'
                    WHEN value_type = 'numeric' AND canonical_unit IN {non_neg_sql} AND conv_value_num < 0.0
                        THEN 'IMPOSSIBLE_LAB_VALUE'
                    WHEN exact_rn > 1 THEN 'EXACT_DUPLICATE'
                    ELSE NULL
                END AS reject_rule,
                CASE
                    WHEN is_hdr_repeat THEN 'HEADER'
                    WHEN patient_id IS NULL OR known_patient_id IS NULL THEN 'PATIENT'
                    WHEN date_status <> 'OK' OR obs_date < birth_date OR (death_date IS NOT NULL AND code NOT IN {pm_codes_sql} AND obs_date > death_date + INTERVAL '{grace_days} day') THEN 'DATE'
                    WHEN code IS NULL THEN 'CODE'
                    WHEN unit_status = 'INCOMPATIBLE' THEN 'UNITS'
                    WHEN exact_rn > 1 THEN 'ROW'
                    ELSE 'VALUE'
                END AS reject_field
            FROM base;
            """
        )
        o_rej_cnt = int(con.execute("SELECT count(*) FROM stg_observations WHERE reject_rule IS NOT NULL").fetchone()[0])
        if o_rej_cnt > 0:
            con.execute(
                f"""
                INSERT INTO warehouse.audit_rejections
                SELECT
                    {next_rej_id} + ROW_NUMBER() OVER (ORDER BY _ingest_seq),
                    'observations',
                    _ingest_seq,
                    'staging',
                    reject_rule,
                    reject_field,
                    'DROPPED',
                    CASE WHEN reject_rule = 'HEADER_REPEAT' THEN NULL ELSE patient_id END,
                    row_fp
                FROM stg_observations
                WHERE reject_rule IS NOT NULL
                """
            )
            next_rej_id += o_rej_cnt

        o_pm_cnt, o_grace_cnt = con.execute(
            f"""
            SELECT
                count(*) FILTER (WHERE reject_rule IS NULL AND death_date IS NOT NULL AND obs_date > death_date AND code IN {pm_codes_sql}),
                count(*) FILTER (WHERE reject_rule IS NULL AND death_date IS NOT NULL AND obs_date > death_date AND obs_date <= death_date + INTERVAL '{grace_days} day' AND code NOT IN {pm_codes_sql})
            FROM stg_observations
            """
        ).fetchone()
        if o_pm_cnt > 0:
            metrics.append(
                (
                    "chronology",
                    "observations",
                    "post_mortem_allowed_codes",
                    "KEPT_DISCLOSED",
                    int(o_pm_cnt),
                    "Allowed post-mortem records (69453-9 Cause of Death, QALY, DALY, QOLS) retained.",
                )
            )
        if o_grace_cnt > 0:
            metrics.append(
                (
                    "chronology",
                    "observations",
                    "utc_midnight_death_grace",
                    "KEPT_DISCLOSED",
                    int(o_grace_cnt),
                    f"Clinical observation rows within +{grace_days}d of DEATHDATE retained (UTC midnight artifact).",
                )
            )
        timings_ms["stage4_tagged_staging"] = round((time.perf_counter() - t4) * 1000, 1)

        # Stage 5: Compute pre-shift exact ages (90+ top-coded), apply optional date shift, write Silver
        t5 = time.perf_counter()
        # Global max observation date strictly for computing patient reference age band in memory
        max_obs_row = con.execute(
            "SELECT max(obs_date) FROM stg_observations WHERE reject_rule IS NULL"
        ).fetchone()
        ref_end_date = max_obs_row[0] if max_obs_row and max_obs_row[0] is not None else cfg.as_of_date
        ref_end_sql = f"DATE '{ref_end_date.isoformat()}'"

        # Populate Silver fact tables FIRST with pre-shift exact completed-birthday age_at_event_years
        # and post-validation constant per-patient date shift (shift_days = 0 when date_shift=False).
        con.execute(
            """
            INSERT INTO warehouse.fact_condition
            SELECT
                'CND-' || substr(sha256(CAST(_ingest_seq AS VARCHAR) || '|' || patient_id), 1, 20),
                patient_id,
                encounter_id,
                CAST(start_date + (shift_days * INTERVAL '1 day') AS DATE),
                CASE WHEN stop_date IS NOT NULL THEN CAST(stop_date + (shift_days * INTERVAL '1 day') AS DATE) ELSE NULL END,
                LEAST(mv_exact_age_years(birth_date, start_date), 90),
                code,
                description
            FROM stg_conditions
            WHERE reject_rule IS NULL
            ORDER BY _ingest_seq;

            INSERT INTO warehouse.fact_medication
            SELECT
                'MED-' || substr(sha256(CAST(_ingest_seq AS VARCHAR) || '|' || patient_id), 1, 20),
                patient_id,
                encounter_id,
                payer_id,
                CAST(start_date + (shift_days * INTERVAL '1 day') AS DATE),
                CASE WHEN start_ts IS NOT NULL THEN start_ts + (shift_days * INTERVAL '1 day') ELSE NULL END,
                CASE WHEN stop_date IS NOT NULL THEN CAST(stop_date + (shift_days * INTERVAL '1 day') AS DATE) ELSE NULL END,
                CASE WHEN stop_ts IS NOT NULL THEN stop_ts + (shift_days * INTERVAL '1 day') ELSE NULL END,
                LEAST(mv_exact_age_years(birth_date, start_date), 90),
                code,
                raw_description,
                generic_name,
                ingredients,
                dispenses,
                reason_code,
                reason_description
            FROM stg_medications
            WHERE reject_rule IS NULL
            ORDER BY _ingest_seq;

            INSERT INTO warehouse.fact_observation
            SELECT
                'OBS-' || substr(sha256(CAST(_ingest_seq AS VARCHAR) || '|' || patient_id), 1, 20),
                patient_id,
                encounter_id,
                CAST(obs_date + (shift_days * INTERVAL '1 day') AS DATE),
                CASE WHEN obs_ts IS NOT NULL THEN obs_ts + (shift_days * INTERVAL '1 day') ELSE NULL END,
                LEAST(mv_exact_age_years(birth_date, obs_date), 90),
                code,
                description,
                conv_value_num,
                CASE WHEN value_type = 'numeric' THEN NULL ELSE raw_value END,
                value_type,
                canonical_unit,
                (unit_status IN ('CONVERTED', 'ALIAS'))
            FROM stg_observations
            WHERE reject_rule IS NULL
            ORDER BY _ingest_seq;
            """
        )

        # Populate Silver dim_patient (NO BIRTHDATE, NO DEATHDATE, NO DIRECT PII!)
        date_shifted_bool = "TRUE" if cfg.date_shift else "FALSE"
        con.execute(
            f"""
            WITH ev_bounds AS (
                SELECT patient_id, min(d) AS first_ev, max(d) AS last_ev
                FROM (
                    SELECT patient_id, start_date AS d FROM warehouse.fact_condition
                    UNION ALL
                    SELECT patient_id, start_date AS d FROM warehouse.fact_medication
                    UNION ALL
                    SELECT patient_id, obs_date AS d FROM warehouse.fact_observation
                )
                GROUP BY patient_id
            )
            INSERT INTO warehouse.dim_patient
            SELECT
                p.patient_id,
                CASE
                    WHEN mv_exact_age_years(p.birth_date, coalesce(p.death_date, {ref_end_sql})) >= 90
                        THEN NULL
                    ELSE year(CAST(p.birth_date + (p.shift_days * INTERVAL '1 day') AS DATE))
                END AS birth_year_safe,
                (mv_exact_age_years(p.birth_date, coalesce(p.death_date, {ref_end_sql})) >= 90) AS is_age_90_plus,
                (p.death_date IS NOT NULL) AS is_deceased,
                p.gender,
                p.race,
                p.ethnicity,
                p.state,
                mv_age_band_5(mv_exact_age_years(p.birth_date, coalesce(p.death_date, {ref_end_sql}))),
                mv_age_band_10(mv_exact_age_years(p.birth_date, coalesce(p.death_date, {ref_end_sql}))),
                eb.first_ev,
                eb.last_ev,
                {date_shifted_bool}
            FROM valid_patients_mem p
            LEFT JOIN ev_bounds eb USING (patient_id)
            ORDER BY p.patient_id;
            """
        )

        # Detect Synthea Globulin (10834-0) g/L vs g/dL scale anomaly dynamically
        glob_row = con.execute(
            """
            SELECT
                count(*) FILTER (WHERE raw_unit = 'g/L'),
                count(*) FILTER (WHERE raw_unit = 'g/dL')
            FROM warehouse.dim_lab_units_norm
            WHERE code = '10834-0'
            """
        ).fetchone()
        if glob_row and glob_row[0] > 0 and glob_row[1] > 0:
            unconv_med = con.execute(
                """
                SELECT median(value_num)
                FROM warehouse.fact_observation
                WHERE code = '10834-0' AND NOT was_unit_converted AND value_num IS NOT NULL
                """
            ).fetchone()[0]
            if unconv_med is not None and unconv_med < 10.0:
                msg = (
                    "Synthea source-data anomaly detected for LOINC 10834-0 (Globulin): "
                    f"rows labeled 'g/L' have median {unconv_med:.2f} (physiological g/dL scale). "
                    "Principled dimensional conversion (g/dL * 10 -> g/L) was applied without "
                    "dataset-specific hardcoding; see docs/PRD.md for disclosure."
                )
                quality_warnings.append(msg)
                metrics.append(("data_quality", "observations", "globulin_10834_0_scale_warning", "WARNING", 0, msg))

        if cfg.date_shift:
            shifted_cnt = int(
                con.execute("SELECT count(*) FROM warehouse.dim_patient WHERE date_shifted").fetchone()[0]
            )
            metrics.append(
                (
                    "privacy",
                    "all_tables",
                    "per_patient_date_shift",
                    "APPLIED",
                    shifted_cnt,
                    f"Constant backward shift in [-{cfg.date_shift_max_days}, -1] days applied post-validation & post-age-computation.",
                )
            )

        # Persist transformation metrics
        if metrics:
            con.executemany(
                "INSERT INTO warehouse.audit_transform_metrics VALUES (?, ?, ?, ?, ?, ?)",
                metrics,
            )

        timings_ms["stage5_write_silver"] = round((time.perf_counter() - t5) * 1000, 1)

        # Stage 6: Hard Post-ETL Invariant Assertions
        t6 = time.perf_counter()
        silver_table_map = {
            "patients": "dim_patient",
            "conditions": "fact_condition",
            "medications": "fact_medication",
            "observations": "fact_observation",
        }
        conservation: dict[str, dict] = {}
        conservation_passed = True
        for logical, silver_tbl in silver_table_map.items():
            physical = contract.files[logical].physical_data_records
            csv_rej = csv_reject_counts[logical]
            kept = int(con.execute(f"SELECT count(*) FROM warehouse.{silver_tbl}").fetchone()[0])
            pipe_rej = int(
                con.execute(
                    "SELECT count(*) FROM warehouse.audit_rejections WHERE source_table = ? AND stage = 'staging'",
                    [logical],
                ).fetchone()[0]
            )
            ok = (physical == csv_rej + kept + pipe_rej)
            if not ok:
                conservation_passed = False
            conservation[logical] = {
                "physical_records": physical,
                "csv_parse_rejects": csv_rej,
                "silver_kept": kept,
                "pipeline_rejects": pipe_rej,
                "balanced": ok,
            }
        if not conservation_passed:
            raise RuntimeError(f"Row conservation invariant violated: {conservation}")

        # Referential integrity check on Silver warehouse
        orphan_checks = {}
        ri_passed = True
        for logical in ("conditions", "medications", "observations"):
            tbl = silver_table_map[logical]
            orphans = int(
                con.execute(
                    f"""
                    SELECT count(*) FROM warehouse.{tbl} f
                    WHERE NOT EXISTS (
                        SELECT 1 FROM warehouse.dim_patient p WHERE p.patient_id = f.patient_id
                    )
                    """
                ).fetchone()[0]
            )
            orphan_checks[logical] = orphans
            if orphans > 0:
                ri_passed = False
        if not ri_passed:
            raise RuntimeError(f"Silver referential integrity violated: {orphan_checks}")

        # Single canonical unit per numeric lab code check
        multi_unit_labs = int(
            con.execute(
                """
                SELECT count(*) FROM (
                    SELECT code
                    FROM warehouse.fact_observation
                    WHERE value_type = 'numeric' AND canonical_unit IS NOT NULL
                    GROUP BY code
                    HAVING count(DISTINCT canonical_unit) > 1
                )
                """
            ).fetchone()[0]
        )
        unit_uniqueness_passed = (multi_unit_labs == 0)
        if not unit_uniqueness_passed:
            raise RuntimeError(f"Found {multi_unit_labs} numeric lab codes with >1 canonical unit!")

        # Rejection breakdown summary (counts only, zero PII)
        rej_rows = con.execute(
            """
            SELECT source_table, rule_code, count(*) AS n
            FROM warehouse.audit_rejections
            GROUP BY 1, 2
            ORDER BY 1, 2
            """
        ).fetchall()
        rejection_summary = [
            {"source_table": r[0], "rule_code": r[1], "count": int(r[2])} for r in rej_rows
        ]

        # Multi-unit normalization summary
        conv_rows = con.execute(
            """
            SELECT code, description, raw_unit, canonical_unit, conversion_rule, status, row_count
            FROM warehouse.dim_lab_units_norm
            WHERE status IN ('CONVERTED', 'ALIAS', 'INCOMPATIBLE')
            ORDER BY code, status, raw_unit NULLS FIRST
            """
        ).fetchall()
        unit_normalization_changes = [
            {
                "code": r[0],
                "description": r[1],
                "raw_unit": r[2],
                "canonical_unit": r[3],
                "conversion_rule": r[4],
                "status": r[5],
                "row_count": int(r[6]),
            }
            for r in conv_rows
        ]

        # Parameterized reference cohort summary
        cohort_summary = _compute_reference_cohort(con, cfg)
        if cohort_summary["hba1c_rows_below_3_pct"] > 0:
            quality_warnings.append(
                f"Synthea Issue #1693 check: {cohort_summary['hba1c_rows_below_3_pct']} HbA1c "
                "rows are below 3.0% (preserved without silent dropping; disclosed honestly)."
            )

        dir_hash = _source_dir_hash(contract)
        con.execute(
            "INSERT INTO warehouse.audit_pipeline_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                run_id,
                timestamp_utc,
                dir_hash,
                cfg.date_shift,
                salt_source,
                conservation_passed,
                unit_uniqueness_passed,
                ri_passed,
            ],
        )
        con.execute("CHECKPOINT warehouse;")
        con.execute("DETACH warehouse;")
        timings_ms["stage6_invariants_and_cohort"] = round((time.perf_counter() - t6) * 1000, 1)
    except Exception:
        con.close()
        if tmp_db_path.exists():
            tmp_db_path.unlink()
        raise
    else:
        con.close()

    # Atomic promotion to final clinical.duckdb
    os.replace(tmp_db_path, final_db_path)

    # Write manifest.json (deterministic excluding run_id, timestamp_utc, durations_ms)
    manifest: dict = {
        "run_id": run_id,
        "timestamp_utc": timestamp_utc,
        "medveil_version": __version__,
        "code_version": _git_code_version(),
        "source_dir_hash": dir_hash,
        "ignored_files": list(contract.ignored_files),
        "files": {
            name: {
                "filename": fc.path.name,
                "sha256": fc.sha256,
                "byte_size": fc.byte_size,
                "has_bom": fc.has_bom,
                "is_header_only": fc.is_header_only,
                "physical_data_records": fc.physical_data_records,
            }
            for name, fc in sorted(contract.files.items())
        },
        "privacy": {
            "salt_source": salt_source,
            "date_shifted": cfg.date_shift,
            "date_shift_range": [-cfg.date_shift_max_days, -1] if cfg.date_shift else None,
            "min_cohort_size": cfg.min_cohort_size,
            "k_anonymity_ladder": k_anonymity_ladder,
        },
        "conservation": conservation,
        "invariants": {
            "conservation_passed": conservation_passed,
            "referential_integrity_passed": ri_passed,
            "unit_uniqueness_passed": unit_uniqueness_passed,
            "orphan_counts": orphan_checks,
            "multi_unit_numeric_labs": multi_unit_labs,
        },
        "rejection_summary": rejection_summary,
        "unit_normalization_changes": unit_normalization_changes,
        "drug_normalization_methods": dict(sorted(method_totals.items())),
        "quality_warnings": quality_warnings,
        "reference_cohort": cohort_summary,
        "zero_pii_gate": {},
        "durations_ms": timings_ms,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")

    # Stage 7: Post-Build Zero-PII Leak Gate (tables + values + manifest + raw binary bytes!)
    t7 = time.perf_counter()
    pii_gate = run_zero_pii_gate(
        final_db_path,
        manifest_path,
        forbidden_tokens,
        priority_tokens=extra_canary_tokens,
    )
    timings_ms["stage7_zero_pii_gate"] = round((time.perf_counter() - t7) * 1000, 1)
    timings_ms["total"] = round((time.perf_counter() - t_total) * 1000, 1)
    manifest["zero_pii_gate"] = pii_gate
    manifest["durations_ms"] = timings_ms
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")

    if not pii_gate["passed"]:
        raise RuntimeError(f"Zero-PII-Leak Gate FAILED: {pii_gate}")

    return PipelineResult(
        run_id=run_id,
        db_path=final_db_path,
        manifest_path=manifest_path,
        manifest=manifest,
    )
