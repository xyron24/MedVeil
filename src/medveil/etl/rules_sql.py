"""DuckDB SQL DDL and single-pass tagged staging rules for all four clinical tables.

All Bronze/Staging tables live strictly in `:memory:`. Only de-identified Silver tables,
reference normalization tables, and PII-free audit/quarantine tables are written to
the attached `warehouse` database.
"""

from __future__ import annotations

import duckdb

SENTINEL_NULL_SQL = "('null', 'na', 'n/a', 'none', 'nan', 'unknown', 'nil', '-')"


def init_warehouse_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Create Silver, reference, and PII-free audit tables inside `warehouse`."""
    con.execute(
        """
        CREATE TABLE warehouse.dim_patient (
            patient_id VARCHAR PRIMARY KEY,
            birth_year_safe INTEGER,
            is_age_90_plus BOOLEAN NOT NULL,
            is_deceased BOOLEAN NOT NULL,
            gender VARCHAR,
            race VARCHAR,
            ethnicity VARCHAR,
            state VARCHAR,
            age_band_5 VARCHAR,
            age_band_10 VARCHAR,
            first_event_date DATE,
            last_event_date DATE,
            date_shifted BOOLEAN NOT NULL
        );

        CREATE TABLE warehouse.fact_condition (
            condition_pk VARCHAR NOT NULL,
            patient_id VARCHAR NOT NULL,
            encounter_id VARCHAR,
            start_date DATE NOT NULL,
            stop_date DATE,
            age_at_event_years INTEGER NOT NULL,
            code VARCHAR NOT NULL,
            description VARCHAR
        );

        CREATE TABLE warehouse.fact_medication (
            medication_pk VARCHAR NOT NULL,
            patient_id VARCHAR NOT NULL,
            encounter_id VARCHAR,
            payer_id VARCHAR,
            start_date DATE NOT NULL,
            start_ts TIMESTAMP,
            stop_date DATE,
            stop_ts TIMESTAMP,
            age_at_event_years INTEGER NOT NULL,
            code VARCHAR NOT NULL,
            raw_description VARCHAR,
            generic_name VARCHAR NOT NULL,
            ingredients VARCHAR[] NOT NULL,
            dispenses INTEGER,
            reason_code VARCHAR,
            reason_description VARCHAR
        );

        CREATE TABLE warehouse.fact_observation (
            observation_pk VARCHAR NOT NULL,
            patient_id VARCHAR NOT NULL,
            encounter_id VARCHAR,
            obs_date DATE NOT NULL,
            obs_ts TIMESTAMP,
            age_at_event_years INTEGER NOT NULL,
            code VARCHAR NOT NULL,
            description VARCHAR,
            value_num DOUBLE,
            value_text VARCHAR,
            value_type VARCHAR NOT NULL,
            canonical_unit VARCHAR,
            was_unit_converted BOOLEAN NOT NULL
        );

        CREATE TABLE warehouse.dim_medications_norm (
            code VARCHAR NOT NULL,
            raw_description VARCHAR NOT NULL,
            generic_name VARCHAR NOT NULL,
            ingredients VARCHAR[] NOT NULL,
            norm_method VARCHAR NOT NULL,
            row_count BIGINT NOT NULL
        );

        CREATE TABLE warehouse.dim_lab_units_norm (
            code VARCHAR NOT NULL,
            description VARCHAR,
            raw_unit VARCHAR,
            value_type VARCHAR NOT NULL,
            normalized_raw_unit VARCHAR,
            canonical_unit VARCHAR,
            conversion_rule VARCHAR NOT NULL,
            status VARCHAR NOT NULL,
            row_count BIGINT NOT NULL
        );

        -- PII-free rejection ledger: NEVER stores raw CSV lines or raw offending cell values.
        CREATE TABLE warehouse.audit_rejections (
            rejection_id BIGINT NOT NULL,
            source_table VARCHAR NOT NULL,
            source_row_num BIGINT,
            stage VARCHAR NOT NULL,
            rule_code VARCHAR NOT NULL,
            field_name VARCHAR,
            disposition VARCHAR NOT NULL,
            patient_pseudo_id VARCHAR,
            row_fingerprint VARCHAR NOT NULL
        );

        CREATE TABLE warehouse.audit_transform_metrics (
            stage VARCHAR NOT NULL,
            source_table VARCHAR NOT NULL,
            rule_name VARCHAR NOT NULL,
            action_type VARCHAR NOT NULL,
            rows_affected BIGINT NOT NULL,
            detail VARCHAR
        );

        CREATE TABLE warehouse.audit_pipeline_runs (
            run_id VARCHAR PRIMARY KEY,
            timestamp_utc VARCHAR NOT NULL,
            source_dir_hash VARCHAR NOT NULL,
            date_shifted BOOLEAN NOT NULL,
            salt_source VARCHAR NOT NULL,
            conservation_passed BOOLEAN NOT NULL,
            unit_uniqueness_passed BOOLEAN NOT NULL,
            referential_integrity_passed BOOLEAN NOT NULL
        );
        """
    )


def sql_quote_str(value: str) -> str:
    """Safely single-quote a literal string for internal DuckDB SQL statements."""
    return "'" + value.replace("'", "''") + "'"


def normalize_column_blanks(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    columns: list[str],
    skip_sentinel_cols: set[str],
    source_table_label: str,
    metrics: list[tuple[str, str, str, str, int, str]],
) -> None:
    """Trim whitespace and convert blanks/sentinels to NULL with exact row counts.

    `skip_sentinel_cols` keeps legitimate text values (such as observation `VALUE='None'`)
    while still trimming whitespace and turning empty `''` strings into NULL.
    """
    for col in columns:
        ident = f'"{col}"'
        if col in skip_sentinel_cols:
            cnt = con.execute(
                f"""
                SELECT count(*) FROM {table_name}
                WHERE {ident} IS NOT NULL AND trim({ident}) = ''
                """
            ).fetchone()[0]
            con.execute(
                f"""
                UPDATE {table_name}
                SET {ident} = CASE
                    WHEN {ident} IS NULL OR trim({ident}) = '' THEN NULL
                    ELSE trim({ident})
                END
                """
            )
            if cnt > 0:
                metrics.append(
                    (
                        "normalization",
                        source_table_label,
                        f"blank_to_null.{col}",
                        "NORMALIZED",
                        int(cnt),
                        "Trimmed empty/whitespace-only string to SQL NULL.",
                    )
                )
        else:
            blank_cnt, sentinel_cnt = con.execute(
                f"""
                SELECT
                    count(*) FILTER (WHERE {ident} IS NOT NULL AND trim({ident}) = ''),
                    count(*) FILTER (
                        WHERE {ident} IS NOT NULL
                          AND trim({ident}) <> ''
                          AND lower(trim({ident})) IN {SENTINEL_NULL_SQL}
                    )
                FROM {table_name}
                """
            ).fetchone()
            con.execute(
                f"""
                UPDATE {table_name}
                SET {ident} = CASE
                    WHEN {ident} IS NULL OR trim({ident}) = '' THEN NULL
                    WHEN lower(trim({ident})) IN {SENTINEL_NULL_SQL} THEN NULL
                    ELSE trim({ident})
                END
                """
            )
            if blank_cnt > 0:
                metrics.append(
                    (
                        "normalization",
                        source_table_label,
                        f"blank_to_null.{col}",
                        "NORMALIZED",
                        int(blank_cnt),
                        "Trimmed empty/whitespace-only string to SQL NULL.",
                    )
                )
            if sentinel_cnt > 0:
                metrics.append(
                    (
                        "normalization",
                        source_table_label,
                        f"sentinel_to_null.{col}",
                        "NORMALIZED",
                        int(sentinel_cnt),
                        "Converted literal sentinel string (e.g. 'null', 'NA', 'N/A') to SQL NULL.",
                    )
                )


def record_date_format_metrics(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    col_name: str,
    source_table_label: str,
    metrics: list[tuple[str, str, str, str, int, str]],
) -> None:
    """Record exact counts per detected date/timestamp format string."""
    rows = con.execute(
        f"""
        SELECT mv_date_fmt("{col_name}") AS fmt, count(*) AS n
        FROM {table_name}
        WHERE "{col_name}" IS NOT NULL
        GROUP BY 1
        ORDER BY 1
        """
    ).fetchall()
    for fmt, cnt in rows:
        metrics.append(
            (
                "normalization",
                source_table_label,
                f"date_format.{col_name}.{fmt}",
                "DETECTED",
                int(cnt),
                "Literal date parsed without timezone conversion."
                if fmt != "INVALID_FORMAT"
                else "Flagged for rejection (INVALID_DATE_FORMAT).",
            )
        )
