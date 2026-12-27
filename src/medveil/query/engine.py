"""Read-only DuckDB query engine, safe catalogs, funnel, divergence table, and dual verifier."""

from __future__ import annotations

import csv
import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

import duckdb

from medveil.config import PipelineConfig
from medveil.etl.dates import exact_age_years
from medveil.query.compiler import QueryValidationError, compile_cohort_query
from medveil.query.privacy_gate import (
    apply_funnel_privacy,
    enforce_cohort_count,
    enforce_stratified_breakdown,
)
from medveil.query.schema import (
    AgeConstraint,
    CohortCriterion,
    CohortQuery,
    DemographicsFilter,
    FunnelQuery,
    TemporalConstraint,
    build_reference_research_query,
)


class QueryEngine:
    """Thread-safe read-only query engine opening a fresh DuckDB connection per call."""

    def __init__(self, db_path: Path | str, config: PipelineConfig | None = None) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        if not self.db_path.exists():
            raise FileNotFoundError(f"Warehouse database not found: {self.db_path}")
        self.config = config or PipelineConfig()

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(str(self.db_path), read_only=True)

    def _lab_canonical_units(self, con: duckdb.DuckDBPyConnection) -> dict[str, str]:
        rows = con.execute(
            """
            SELECT code, canonical_unit
            FROM dim_lab_units_norm
            WHERE value_type = 'numeric' AND canonical_unit IS NOT NULL
            GROUP BY 1, 2
            """
        ).fetchall()
        return {str(r[0]): str(r[1]) for r in rows}

    def count_cohort(self, query: CohortQuery) -> dict:
        """Execute a privacy-enforced aggregate CohortQuery."""
        con = self._connect()
        try:
            units_map = self._lab_canonical_units(con)
            compiled = compile_cohort_query(query, units_map)

            if query.stratify_by is not None:
                assert compiled.total_sql is not None and compiled.total_params is not None
                total_count = int(
                    con.execute(compiled.total_sql, compiled.total_params).fetchone()[0]
                )
                strata_rows = [
                    (str(r[0]), int(r[1]))
                    for r in con.execute(compiled.sql, compiled.params).fetchall()
                ]
                return enforce_stratified_breakdown(
                    total_count=total_count,
                    raw_strata=strata_rows,
                    stratify_by=query.stratify_by,
                    min_cohort_size=self.config.min_cohort_size,
                )

            patient_count = int(con.execute(compiled.sql, compiled.params).fetchone()[0])
            qual_rows: int | None = None
            if (
                compiled.qualifying_rows_sql is not None
                and compiled.qualifying_rows_params is not None
                and patient_count >= self.config.min_cohort_size
            ):
                qual_rows = int(
                    con.execute(
                        compiled.qualifying_rows_sql,
                        compiled.qualifying_rows_params,
                    ).fetchone()[0]
                )
            return enforce_cohort_count(
                patient_count=patient_count,
                qualifying_rows=qual_rows,
                min_cohort_size=self.config.min_cohort_size,
            )
        finally:
            con.close()

    def run_funnel(self, query: FunnelQuery) -> dict:
        """Evaluate sequential cohort steps cumulatively with Step-Delta < k suppression."""
        con = self._connect()
        try:
            units_map = self._lab_canonical_units(con)
            criteria: list[CohortCriterion] = []
            temporals: list[TemporalConstraint] = []
            ages: list[AgeConstraint] = []
            demographics: DemographicsFilter | None = None
            raw_steps: list[dict] = []
            final_qual_rows: int | None = None

            for idx, step in enumerate(query.steps):
                if step.criterion is not None:
                    criteria.append(step.criterion)
                if step.demographics is not None:
                    demographics = step.demographics
                temporals.extend(step.temporal_constraints)
                ages.extend(step.age_constraints)

                is_last = idx == len(query.steps) - 1
                try:
                    step_q = CohortQuery(
                        demographics=demographics,
                        criteria=list(criteria),
                        temporal_constraints=list(temporals),
                        age_constraints=list(ages),
                        qualifying_event_id=(query.qualifying_event_id if is_last else None),
                    )
                except ValueError as exc:
                    raise QueryValidationError(str(exc)) from exc

                compiled = compile_cohort_query(step_q, units_map)
                n_pts = int(con.execute(compiled.sql, compiled.params).fetchone()[0])
                raw_steps.append({"step": idx, "label": step.label, "raw_patients": n_pts})

                if (
                    is_last
                    and compiled.qualifying_rows_sql is not None
                    and compiled.qualifying_rows_params is not None
                    and n_pts >= self.config.min_cohort_size
                ):
                    final_qual_rows = int(
                        con.execute(
                            compiled.qualifying_rows_sql,
                            compiled.qualifying_rows_params,
                        ).fetchone()[0]
                    )

            result = apply_funnel_privacy(raw_steps, min_cohort_size=self.config.min_cohort_size)
            last_step = result["steps"][-1]
            result["qualifying_rows"] = (
                final_qual_rows if (not last_step["suppressed"]) else None
            )
            return result
        finally:
            con.close()

    def list_catalog(
        self,
        domain: Literal["conditions", "medications", "labs"],
        search: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """List available codes/generics with strict `HAVING COUNT(DISTINCT patient_id) >= k`."""
        k = int(self.config.min_cohort_size)
        lim = max(1, min(int(limit), 200))
        q = f"%{search.strip().lower()}%" if search and search.strip() else None

        con = self._connect()
        try:
            if domain == "conditions":
                if q:
                    rows = con.execute(
                        """
                        SELECT code, any_value(description) AS description,
                               count(DISTINCT patient_id) AS patient_count
                        FROM fact_condition
                        WHERE lower(code) LIKE ? OR lower(coalesce(description, '')) LIKE ?
                        GROUP BY code
                        HAVING count(DISTINCT patient_id) >= ?
                        ORDER BY patient_count DESC, code ASC
                        LIMIT ?
                        """,
                        [q, q, k, lim],
                    ).fetchall()
                else:
                    rows = con.execute(
                        """
                        SELECT code, any_value(description) AS description,
                               count(DISTINCT patient_id) AS patient_count
                        FROM fact_condition
                        GROUP BY code
                        HAVING count(DISTINCT patient_id) >= ?
                        ORDER BY patient_count DESC, code ASC
                        LIMIT ?
                        """,
                        [k, lim],
                    ).fetchall()
                return [
                    {"code": r[0], "description": r[1], "patient_count": int(r[2])}
                    for r in rows
                ]

            if domain == "medications":
                if q:
                    rows = con.execute(
                        """
                        SELECT generic_name,
                               list_sort(list_distinct(list(code))) AS codes,
                               count(DISTINCT patient_id) AS patient_count
                        FROM fact_medication
                        WHERE lower(generic_name) LIKE ?
                           OR lower(coalesce(raw_description, '')) LIKE ?
                           OR lower(code) LIKE ?
                        GROUP BY generic_name
                        HAVING count(DISTINCT patient_id) >= ?
                        ORDER BY patient_count DESC, generic_name ASC
                        LIMIT ?
                        """,
                        [q, q, q, k, lim],
                    ).fetchall()
                else:
                    rows = con.execute(
                        """
                        SELECT generic_name,
                               list_sort(list_distinct(list(code))) AS codes,
                               count(DISTINCT patient_id) AS patient_count
                        FROM fact_medication
                        GROUP BY generic_name
                        HAVING count(DISTINCT patient_id) >= ?
                        ORDER BY patient_count DESC, generic_name ASC
                        LIMIT ?
                        """,
                        [k, lim],
                    ).fetchall()
                return [
                    {"generic_name": r[0], "codes": list(r[1]), "patient_count": int(r[2])}
                    for r in rows
                ]

            if domain == "labs":
                if q:
                    rows = con.execute(
                        """
                        SELECT code, any_value(description) AS description,
                               any_value(canonical_unit) AS canonical_unit,
                               value_type,
                               count(DISTINCT patient_id) AS patient_count
                        FROM fact_observation
                        WHERE lower(code) LIKE ? OR lower(coalesce(description, '')) LIKE ?
                        GROUP BY code, value_type
                        HAVING count(DISTINCT patient_id) >= ?
                        ORDER BY patient_count DESC, code ASC
                        LIMIT ?
                        """,
                        [q, q, k, lim],
                    ).fetchall()
                else:
                    rows = con.execute(
                        """
                        SELECT code, any_value(description) AS description,
                               any_value(canonical_unit) AS canonical_unit,
                               value_type,
                               count(DISTINCT patient_id) AS patient_count
                        FROM fact_observation
                        GROUP BY code, value_type
                        HAVING count(DISTINCT patient_id) >= ?
                        ORDER BY patient_count DESC, code ASC
                        LIMIT ?
                        """,
                        [k, lim],
                    ).fetchall()
                return [
                    {
                        "code": r[0],
                        "description": r[1],
                        "canonical_unit": r[2],
                        "value_type": r[3],
                        "patient_count": int(r[4]),
                    }
                    for r in rows
                ]

            raise QueryValidationError(f"Unsupported catalog domain: {domain}")
        finally:
            con.close()

    def audit_summary(self) -> dict:
        """Return sanitized ETL, normalization, rejection, and privacy gate summaries."""
        con = self._connect()
        try:
            run_row = con.execute(
                """
                SELECT run_id, timestamp_utc, source_dir_hash, date_shifted, salt_source,
                       conservation_passed, unit_uniqueness_passed, referential_integrity_passed
                FROM audit_pipeline_runs
                ORDER BY timestamp_utc DESC
                LIMIT 1
                """
            ).fetchone()
            rej_rows = con.execute(
                """
                SELECT source_table, rule_code, count(*)
                FROM audit_rejections
                GROUP BY 1, 2
                ORDER BY 1, 2
                """
            ).fetchall()
            unit_rows = con.execute(
                """
                SELECT code, raw_unit, canonical_unit, conversion_rule, status, row_count
                FROM dim_lab_units_norm
                WHERE status IN ('CONVERTED', 'ALIAS', 'INCOMPATIBLE')
                ORDER BY code, status
                """
            ).fetchall()
        finally:
            con.close()

        manifest_extra: dict = {}
        manifest_path = self.db_path.parent / "manifest.json"
        if manifest_path.exists():
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_extra = {
                "k_anonymity_ladder": m.get("privacy", {}).get("k_anonymity_ladder", []),
                "zero_pii_gate": m.get("zero_pii_gate", {}),
                "quality_warnings": m.get("quality_warnings", []),
                "conservation": m.get("conservation", {}),
            }

        return {
            "latest_run": (
                {
                    "run_id": run_row[0],
                    "timestamp_utc": run_row[1],
                    "source_dir_hash": run_row[2],
                    "date_shifted": bool(run_row[3]),
                    "salt_source": run_row[4],
                    "conservation_passed": bool(run_row[5]),
                    "unit_uniqueness_passed": bool(run_row[6]),
                    "referential_integrity_passed": bool(run_row[7]),
                }
                if run_row
                else None
            ),
            "rejection_summary": [
                {"source_table": r[0], "rule_code": r[1], "count": int(r[2])}
                for r in rej_rows
            ],
            "unit_normalization_changes": [
                {
                    "code": r[0],
                    "raw_unit": r[1],
                    "canonical_unit": r[2],
                    "conversion_rule": r[3],
                    "status": r[4],
                    "row_count": int(r[5]),
                }
                for r in unit_rows
            ],
            **manifest_extra,
        }

    def compute_divergence_table(self) -> list[dict]:
        """Quantify how alternative rule interpretations move the cohort answer."""
        c = self.config
        k = int(c.min_cohort_size)
        con = self._connect()
        try:
            row = con.execute(
                """
                WITH t2dm_code AS (
                    SELECT DISTINCT patient_id FROM fact_condition WHERE code = ?
                ),
                t2dm_desc AS (
                    SELECT DISTINCT patient_id FROM fact_condition
                    WHERE lower(coalesce(description, '')) LIKE '%type 2%'
                       OR lower(coalesce(description, '')) LIKE '%type ii%'
                ),
                met_first AS (
                    SELECT
                        patient_id,
                        min(start_date) AS first_d,
                        arg_min(age_at_event_years, start_date) AS age_first
                    FROM fact_medication
                    WHERE code = ? OR list_contains(ingredients, ?)
                    GROUP BY patient_id
                ),
                met_prefix AS (
                    SELECT patient_id, min(start_date) AS first_d
                    FROM fact_medication
                    WHERE lower(coalesce(raw_description, '')) LIKE 'metformin%'
                    GROUP BY patient_id
                ),
                a1c AS (
                    SELECT patient_id, obs_date, obs_ts, value_num
                    FROM fact_observation
                    WHERE code = ? AND value_type = 'numeric'
                      AND canonical_unit = ? AND value_num IS NOT NULL
                ),
                a1c_latest AS (
                    SELECT patient_id, max(obs_date) AS latest_d,
                           arg_max(value_num, obs_date) AS latest_v
                    FROM a1c
                    GROUP BY patient_id
                ),
                ref_pts AS (
                    SELECT DISTINCT p.patient_id, p.is_deceased
                    FROM dim_patient p
                    JOIN t2dm_code USING (patient_id)
                    JOIN met_first m USING (patient_id)
                    JOIN a1c o USING (patient_id)
                    WHERE m.age_first >= ? AND o.obs_date > m.first_d AND o.value_num > ?
                )
                SELECT
                    (SELECT count(*) FROM ref_pts) AS v_ref,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_code JOIN met_first m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE m.age_first >= ? AND o.obs_date >= m.first_d AND o.value_num > ?) AS v_same_day,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_code JOIN met_first m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE m.age_first >= ? AND o.obs_date > m.first_d AND o.value_num >= ?) AS v_ge_57,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_code JOIN met_first m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE m.age_first >= ? AND o.obs_date >= m.first_d AND o.value_num >= ?) AS v_both_relaxed,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_code JOIN met_first m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE m.age_first >= ? AND o.value_num > ?) AS v_no_date_rule,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_code JOIN met_first m USING (patient_id) JOIN a1c_latest l USING (patient_id)
                     WHERE m.age_first >= ? AND l.latest_d > m.first_d AND l.latest_v > ?) AS v_latest_only,
                    (SELECT count(*)
                     FROM ref_pts JOIN met_first m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE o.obs_date > m.first_d AND o.value_num > ?) AS v_obs_rows,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_desc JOIN met_first m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE m.age_first >= ? AND o.obs_date > m.first_d AND o.value_num > ?) AS v_diab_desc,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_code JOIN met_prefix m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE o.obs_date > m.first_d AND o.value_num > ?) AS v_met_prefix,
                    (SELECT count(*) FROM ref_pts WHERE NOT is_deceased) AS v_alive_only,
                    (SELECT count(DISTINCT m.patient_id)
                     FROM t2dm_code JOIN met_first m USING (patient_id) JOIN a1c o USING (patient_id)
                     WHERE m.age_first >= ? AND o.obs_date > m.first_d AND o.value_num > 6.5) AS v_ada_65
                """,
                [
                    c.t2dm_snomed_code,
                    c.metformin_rxnorm_code,
                    c.metformin_generic_name.lower(),
                    c.hba1c_loinc_code,
                    c.hba1c_canonical_unit,
                    c.min_adult_age, c.hba1c_threshold,
                    c.min_adult_age, c.hba1c_threshold,
                    c.min_adult_age, c.hba1c_threshold,
                    c.min_adult_age, c.hba1c_threshold,
                    c.min_adult_age, c.hba1c_threshold,
                    c.min_adult_age, c.hba1c_threshold,
                    c.hba1c_threshold,
                    c.min_adult_age, c.hba1c_threshold,
                    c.hba1c_threshold,
                    c.min_adult_age,
                ],
            ).fetchone()
        finally:
            con.close()

        ref_val = int(row[0])
        specs = [
            ("Reference: strict later day, > 5.7%, distinct patients", row[0], "Canonical spec"),
            ("Allow same-day HbA1c (>= first metformin date)", row[1], "Includes baseline same-encounter labs"),
            ("Inclusive threshold (>= 5.7%)", row[2], "Includes readings at exact 5.7%"),
            ("Both relaxed (same day AND >= 5.7%)", row[3], "Combined boundary drift"),
            ("No date ordering rule at all", row[4], "Any HbA1c > 5.7% regardless of metformin date"),
            ("Latest HbA1c only (instead of 'at least one')", row[5], "Misses patients whose A1c later improved"),
            ("Count observation rows instead of patients", row[6], "Classic row-vs-patient error"),
            ("Diabetes by description ('%type 2%' / '%type ii%')", row[7], "Misses primary 'Diabetes' label"),
            ("Metformin by description prefix ('metformin%')", row[8], "Fails on '24 HR Metformin...' prefix"),
            ("Exclude deceased patients", row[9], "Introduces survivorship bias"),
            ("Footnote: ADA diagnostic threshold (> 6.5%)", row[10], "Reference clinical cutoff (not asked)"),
        ]

        out: list[dict] = []
        for label, raw_v, note in specs:
            val = int(raw_v)
            suppressed = val < k
            out.append(
                {
                    "variant": label,
                    "count": None if suppressed else val,
                    "delta_vs_ref": None if suppressed else (val - ref_val),
                    "suppressed": suppressed,
                    "note": note,
                }
            )
        return out


def verify_dual_implementation(
    data_dir: Path | str,
    db_path: Path | str,
    cfg: PipelineConfig | None = None,
) -> dict:
    """Cross-check DuckDB QueryEngine against an independent pure-Python CSV implementation."""
    c = cfg or PipelineConfig()
    root = Path(data_dir).expanduser().resolve()

    def _parse_iso_day(raw: str) -> date | None:
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", (raw or "").strip())
        if not m:
            return None
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    # 1. Pure Python pass over raw CSVs (zero shared SQL or DuckDB code)
    births: dict[str, date] = {}
    with (root / "patients.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            bd = _parse_iso_day(row["BIRTHDATE"])
            if bd is not None:
                births[row["Id"].strip()] = bd

    t2dm: set[str] = set()
    with (root / "conditions.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            if row["CODE"].strip() == c.t2dm_snomed_code:
                t2dm.add(row["PATIENT"].strip())

    met_first: dict[str, date] = {}
    with (root / "medications.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            sd = _parse_iso_day(row["START"])
            ed = _parse_iso_day(row["STOP"])
            if sd is None or (ed is not None and ed < sd):
                continue
            code = row["CODE"].strip()
            desc = row["DESCRIPTION"].lower()
            if code == c.metformin_rxnorm_code or c.metformin_generic_name.lower() in desc:
                pid = row["PATIENT"].strip()
                if pid in births and (pid not in met_first or sd < met_first[pid]):
                    met_first[pid] = sd

    adult_t2dm_met = {
        p
        for p in (t2dm & set(met_first.keys()))
        if exact_age_years(births[p], met_first[p]) >= c.min_adult_age
    }

    seen_obs: set[tuple[str, ...]] = set()
    post_any: set[str] = set()
    qual_pts: set[str] = set()
    qual_rows = 0
    thr_dec = Decimal(str(c.hba1c_threshold))
    with (root / "observations.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        rdr = csv.reader(fh)
        hdr = [h.strip().upper() for h in next(rdr)]
        i_date = hdr.index("DATE")
        i_pat = hdr.index("PATIENT")
        i_code = hdr.index("CODE")
        i_val = hdr.index("VALUE")
        i_unit = hdr.index("UNITS")
        for r in rdr:
            t = tuple(r)
            if t in seen_obs:
                continue
            seen_obs.add(t)
            if r[i_code].strip() != c.hba1c_loinc_code:
                continue
            if r[i_unit].strip() != c.hba1c_canonical_unit:
                continue
            pid = r[i_pat].strip()
            if pid not in adult_t2dm_met:
                continue
            od = _parse_iso_day(r[i_date])
            if od is None or od <= met_first[pid]:
                continue
            try:
                val = Decimal(r[i_val].strip())
            except Exception:
                continue
            post_any.add(pid)
            if val > thr_dec:
                qual_pts.add(pid)
                qual_rows += 1

    py_funnel = [
        len(births),
        len(t2dm & set(births.keys())),
        len(adult_t2dm_met),  # T2DM & met & adult (matches steps below)
        len(post_any),
        len(qual_pts),
    ]

    # 2. DuckDB QueryEngine pass over Silver warehouse
    engine = QueryEngine(db_path, c)
    db_res = engine.count_cohort(build_reference_research_query(c))
    con = engine._connect()
    try:
        db_all = int(con.execute("SELECT count(*) FROM dim_patient").fetchone()[0])
        db_t2dm = int(
            con.execute(
                "SELECT count(DISTINCT patient_id) FROM fact_condition WHERE code = ?",
                [c.t2dm_snomed_code],
            ).fetchone()[0]
        )
        db_adult_tm = int(
            con.execute(
                """
                WITH t AS (SELECT DISTINCT patient_id FROM fact_condition WHERE code = ?),
                m AS (
                    SELECT patient_id, arg_min(age_at_event_years, start_date) AS age_f
                    FROM fact_medication
                    WHERE code = ? OR list_contains(ingredients, ?)
                    GROUP BY patient_id
                )
                SELECT count(*) FROM t JOIN m USING (patient_id) WHERE m.age_f >= ?
                """,
                [c.t2dm_snomed_code, c.metformin_rxnorm_code, c.metformin_generic_name.lower(), c.min_adult_age],
            ).fetchone()[0]
        )
        db_post_any = int(
            con.execute(
                """
                WITH t AS (SELECT DISTINCT patient_id FROM fact_condition WHERE code = ?),
                m AS (
                    SELECT patient_id, min(start_date) AS fd, arg_min(age_at_event_years, start_date) AS age_f
                    FROM fact_medication
                    WHERE code = ? OR list_contains(ingredients, ?)
                    GROUP BY patient_id
                )
                SELECT count(DISTINCT m.patient_id)
                FROM t JOIN m USING (patient_id)
                JOIN fact_observation o USING (patient_id)
                WHERE m.age_f >= ? AND o.code = ? AND o.canonical_unit = ?
                  AND o.value_type = 'numeric' AND o.value_num IS NOT NULL
                  AND o.obs_date > m.fd
                """,
                [
                    c.t2dm_snomed_code,
                    c.metformin_rxnorm_code,
                    c.metformin_generic_name.lower(),
                    c.min_adult_age,
                    c.hba1c_loinc_code,
                    c.hba1c_canonical_unit,
                ],
            ).fetchone()[0]
        )
    finally:
        con.close()

    db_funnel = [db_all, db_t2dm, db_adult_tm, db_post_any, db_res["patient_count"]]
    match = (
        py_funnel == db_funnel
        and qual_rows == db_res["qualifying_observation_rows" if "qualifying_observation_rows" in db_res else "qualifying_rows"]
    )
    return {
        "matched": match,
        "python_csv": {
            "patients": len(qual_pts),
            "qualifying_rows": qual_rows,
            "steps": py_funnel,
        },
        "duckdb_engine": {
            "patients": db_res["patient_count"],
            "qualifying_rows": db_res["qualifying_rows"],
            "steps": db_funnel,
        },
    }
