"""Strict date/timestamp parsing and exact completed-birthday age utilities.

Critical design decisions:
- Only unambiguous ISO-8601 date/timestamp formats are accepted; slash dates like
  '04/27/2003' are rejected as INVALID_DATE_FORMAT rather than silently guessed.
- Calendar dates are sliced directly from the literal YYYY-MM-DD prefix with ZERO
  timezone conversion ("use the calendar dates as written in the files").
- Completed-birthday age avoids DuckDB's `date_diff('year', b, d)` calendar-year
  boundary bug (which returns 20 for 2000-12-31 -> 2020-01-01 instead of 19).
"""

from __future__ import annotations

from datetime import date

import duckdb

# Regex patterns (re2 / DuckDB compatible)
ISO_DATE_RE = r"^\d{4}-\d{2}-\d{2}$"
ISO_TS_RE = r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$"
ISO_DATE_PREFIX_RE = r"^\d{4}-\d{2}-\d{2}"


def exact_age_years(birth: date, anchor: date) -> int:
    """Return completed calendar years between birth and anchor."""
    return (anchor.year - birth.year) - int(
        (anchor.month, anchor.day) < (birth.month, birth.day)
    )


def age_band_5(age: int) -> str:
    """Format 5-year age band with HIPAA Safe Harbor 90+ top-coding."""
    if age >= 90:
        return "90+"
    if age < 0:
        return "invalid"
    low = (age // 5) * 5
    return f"{low}-{low + 4}"


def age_band_10(age: int) -> str:
    """Format 10-year age band with HIPAA Safe Harbor 90+ top-coding."""
    if age >= 90:
        return "90+"
    if age < 0:
        return "invalid"
    low = (age // 10) * 10
    return f"{low}-{low + 9}"


def register_duckdb_date_macros(con: duckdb.DuckDBPyConnection) -> None:
    """Register reusable, timezone-free date/age SQL macros on a DuckDB connection."""
    con.execute(
        f"""
        CREATE OR REPLACE MACRO mv_date_fmt(val) AS (
            CASE
                WHEN val IS NULL OR trim(val) = '' THEN 'NULL'
                WHEN regexp_matches(trim(val), '{ISO_DATE_RE}') THEN 'YYYY-MM-DD'
                WHEN regexp_matches(trim(val), '^\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}Z$')
                    THEN 'ISO-UTC-Z'
                WHEN regexp_matches(trim(val), '^\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}\\.\\d+Z$')
                    THEN 'ISO-UTC-MS-Z'
                WHEN regexp_matches(trim(val), '^\\d{{4}}-\\d{{2}}-\\d{{2}}T\\d{{2}}:\\d{{2}}:\\d{{2}}[+-]\\d{{2}}:?\\d{{2}}$')
                    THEN 'ISO-OFFSET'
                WHEN regexp_matches(trim(val), '^\\d{{4}}-\\d{{2}}-\\d{{2}} \\d{{2}}:\\d{{2}}:\\d{{2}}$')
                    THEN 'ISO-SPACE'
                ELSE 'INVALID_FORMAT'
            END
        );

        -- Parse literal calendar date YYYY-MM-DD as written (no timezone shift).
        CREATE OR REPLACE MACRO mv_parse_date(val) AS (
            CASE
                WHEN val IS NULL OR trim(val) = '' THEN NULL
                WHEN regexp_matches(trim(val), '{ISO_DATE_RE}')
                     OR regexp_matches(trim(val), '{ISO_TS_RE}')
                THEN CAST(try_strptime(substr(trim(val), 1, 10), '%Y-%m-%d') AS DATE)
                ELSE NULL
            END
        );

        -- Parse naive UTC-like timestamp preserving written date and clock time.
        CREATE OR REPLACE MACRO mv_parse_ts(val) AS (
            CASE
                WHEN val IS NULL OR trim(val) = '' THEN NULL
                WHEN regexp_matches(trim(val), '{ISO_DATE_RE}')
                THEN CAST(try_strptime(trim(val), '%Y-%m-%d') AS TIMESTAMP)
                WHEN regexp_matches(trim(val), '{ISO_TS_RE}')
                     AND try_strptime(substr(trim(val), 1, 10), '%Y-%m-%d') IS NOT NULL
                THEN try_strptime(
                    replace(substr(trim(val), 1, 19), 'T', ' '),
                    '%Y-%m-%d %H:%M:%S'
                )
                ELSE NULL
            END
        );

        -- Classify a non-null raw date string: 'OK', 'INVALID_DATE_FORMAT', or 'IMPOSSIBLE_DATE'.
        CREATE OR REPLACE MACRO mv_date_status(val, min_d, max_d) AS (
            CASE
                WHEN val IS NULL OR trim(val) = '' THEN 'NULL'
                WHEN NOT (
                    regexp_matches(trim(val), '{ISO_DATE_RE}')
                    OR regexp_matches(trim(val), '{ISO_TS_RE}')
                ) THEN 'INVALID_DATE_FORMAT'
                WHEN CAST(try_strptime(substr(trim(val), 1, 10), '%Y-%m-%d') AS DATE) IS NULL
                    THEN 'IMPOSSIBLE_DATE'
                WHEN CAST(try_strptime(substr(trim(val), 1, 10), '%Y-%m-%d') AS DATE) < min_d
                     OR CAST(try_strptime(substr(trim(val), 1, 10), '%Y-%m-%d') AS DATE) > max_d
                    THEN 'IMPOSSIBLE_DATE'
                WHEN regexp_matches(trim(val), '{ISO_TS_RE}')
                     AND try_strptime(
                         replace(substr(trim(val), 1, 19), 'T', ' '),
                         '%Y-%m-%d %H:%M:%S'
                     ) IS NULL
                    THEN 'IMPOSSIBLE_DATE'
                ELSE 'OK'
            END
        );

        -- Exact completed-birthday age (fixes DuckDB date_diff('year', ...) boundary bug).
        CREATE OR REPLACE MACRO mv_exact_age_years(b, d) AS (
            date_diff('year', b, d)
            - CASE
                WHEN (month(d), day(d)) < (month(b), day(b)) THEN 1
                ELSE 0
              END
        );

        -- Top-coded HIPAA Safe Harbor age bands.
        CREATE OR REPLACE MACRO mv_age_band_5(age) AS (
            CASE
                WHEN age IS NULL THEN NULL
                WHEN age >= 90 THEN '90+'
                WHEN age < 0 THEN 'invalid'
                ELSE CAST((age // 5) * 5 AS VARCHAR) || '-' || CAST((age // 5) * 5 + 4 AS VARCHAR)
            END
        );

        CREATE OR REPLACE MACRO mv_age_band_10(age) AS (
            CASE
                WHEN age IS NULL THEN NULL
                WHEN age >= 90 THEN '90+'
                WHEN age < 0 THEN 'invalid'
                ELSE CAST((age // 10) * 10 AS VARCHAR) || '-' || CAST((age // 10) * 10 + 9 AS VARCHAR)
            END
        );
        """
    )
