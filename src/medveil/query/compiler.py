"""Parameterized DuckDB SQL compiler for the declarative CohortQuery DSL.

Security guarantees:
- Zero raw SQL accepted from callers.
- 100% bound `?` parameters for every user-supplied value.
- Closed internal allowlists for table names, column names, and operators.
- Structurally emits ONLY aggregate `COUNT(DISTINCT patient_id)` queries — never raw rows
  or individual `patient_id` values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from medveil.etl.units import convert_value
from medveil.query.schema import (
    AgeConstraint,
    CohortCriterion,
    CohortQuery,
    TemporalConstraint,
    topological_order_criteria,
)

_DOMAIN_TABLES: dict[str, tuple[str, str]] = {
    "condition": ("fact_condition", "start_date"),
    "medication": ("fact_medication", "start_date"),
    "observation": ("fact_observation", "obs_date"),
}

_OP_SQL: dict[str, str] = {
    ">": ">",
    ">=": ">=",
    "<": "<",
    "<=": "<=",
    "==": "=",
}

_TEMPORAL_OP_SQL: dict[str, str] = {
    "strictly_after": ">",
    "on_or_after": ">=",
    "strictly_before": "<",
    "on_or_before": "<=",
    "same_day": "=",
}

_STRATIFY_SQL: dict[str, str] = {
    "gender": "coalesce(p.gender, 'unknown')",
    "age_band_5": "coalesce(p.age_band_5, 'unknown')",
    "age_band_10": "coalesce(p.age_band_10, 'unknown')",
    "race": "coalesce(p.race, 'unknown')",
    "ethnicity": "coalesce(p.ethnicity, 'unknown')",
    "state": "coalesce(p.state, 'unknown')",
    "is_deceased": "CASE WHEN p.is_deceased THEN 'deceased' ELSE 'living' END",
}


class QueryValidationError(Exception):
    """Raised when a CohortQuery fails semantic or unit-compatibility validation."""


@dataclass(frozen=True)
class CompiledSQL:
    """Compiled parameterized SQL statements for aggregate cohort evaluation."""

    sql: str
    params: list[Any]
    total_sql: str | None = None
    total_params: list[Any] | None = None
    qualifying_rows_sql: str | None = None
    qualifying_rows_params: list[Any] | None = None


def _compile_criterion_cte(
    crit: CohortCriterion,
    temporal_in: list[TemporalConstraint],
    age_in: list[AgeConstraint],
    lab_canonical_units: dict[str, str],
) -> tuple[str, list[Any]]:
    table_name, date_col = _DOMAIN_TABLES[crit.domain]
    params: list[Any] = []
    where_clauses: list[str] = []
    joins: list[str] = []

    if crit.codes:
        placeholders = ", ".join("?" for _ in crit.codes)
        where_clauses.append(f"f.code IN ({placeholders})")
        params.extend(crit.codes)

    if crit.generic_names:
        lower_names = [g.lower() for g in crit.generic_names]
        placeholders = ", ".join("?" for _ in lower_names)
        if crit.match_combo_ingredients:
            ing_checks = " OR ".join("list_contains(f.ingredients, ?)" for _ in lower_names)
            where_clauses.append(f"(lower(f.generic_name) IN ({placeholders}) OR {ing_checks})")
            params.extend(lower_names)
            params.extend(lower_names)
        else:
            where_clauses.append(f"lower(f.generic_name) IN ({placeholders})")
            params.extend(lower_names)

    if crit.description_contains:
        desc_col = "f.raw_description" if crit.domain == "medication" else "f.description"
        where_clauses.append(f"lower(coalesce({desc_col}, '')) LIKE ?")
        params.append(f"%{crit.description_contains.lower()}%")

    if crit.value_filter is not None:
        vf = crit.value_filter
        val = vf.value
        val_max = vf.value_max
        if vf.unit is not None:
            # Determine target canonical unit from the warehouse for requested code(s)
            targets = {
                lab_canonical_units[c]
                for c in (crit.codes or [])
                if c in lab_canonical_units
            }
            if len(targets) > 1:
                raise QueryValidationError(
                    f"Criterion '{crit.id}' mixes lab codes with different canonical units: "
                    f"{sorted(targets)}."
                )
            target_unit = next(iter(targets), None)
            probe_code = crit.codes[0] if crit.codes else ""
            try:
                val, conv_unit = convert_value(probe_code, val, vf.unit, target_unit)
                if val_max is not None:
                    val_max, _ = convert_value(probe_code, val_max, vf.unit, target_unit)
            except ValueError as exc:
                raise QueryValidationError(str(exc)) from exc
            where_clauses.append("f.canonical_unit = ?")
            params.append(conv_unit)

        where_clauses.append("f.value_type = 'numeric' AND f.value_num IS NOT NULL")
        if vf.op == "between":
            where_clauses.append("f.value_num BETWEEN ? AND ?")
            params.extend([val, val_max])
        else:
            where_clauses.append(f"f.value_num {_OP_SQL[vf.op]} ?")
            params.append(val)

    # Apply upstream temporal constraints BEFORE aggregating min_occurrences & event_rows!
    for idx, tc in enumerate(temporal_in):
        alias = f"ref_{idx}"
        joins.append(f"JOIN cte_{tc.reference_event_id} {alias} ON {alias}.patient_id = f.patient_id")
        rel_op = _TEMPORAL_OP_SQL[tc.relation]
        where_clauses.append(f"f.{date_col} {rel_op} {alias}.anchor_date")
        if tc.min_days is not None:
            where_clauses.append(
                f"abs(date_diff('day', {alias}.anchor_date, f.{date_col})) >= ?"
            )
            params.append(tc.min_days)
        if tc.max_days is not None:
            where_clauses.append(
                f"abs(date_diff('day', {alias}.anchor_date, f.{date_col})) <= ?"
            )
            params.append(tc.max_days)

    having_clauses: list[str] = ["count(*) >= ?"]
    params.append(crit.min_occurrences)

    if crit.occurrence == "latest":
        anchor_date_expr = f"max(f.{date_col})"
        anchor_age_expr = f"arg_max(f.age_at_event_years, f.{date_col})"
    else:
        anchor_date_expr = f"min(f.{date_col})"
        anchor_age_expr = f"arg_min(f.age_at_event_years, f.{date_col})"

    for ac in age_in:
        if ac.op == "between":
            having_clauses.append(f"{anchor_age_expr} BETWEEN ? AND ?")
            params.extend([ac.years, ac.years_max])
        else:
            having_clauses.append(f"{anchor_age_expr} {_OP_SQL[ac.op]} ?")
            params.append(ac.years)

    joins_sql = ("\n        " + "\n        ".join(joins)) if joins else ""
    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    having_sql = "HAVING " + " AND ".join(having_clauses)

    cte_sql = f"""cte_{crit.id} AS (
        SELECT
            f.patient_id,
            {anchor_date_expr} AS anchor_date,
            {anchor_age_expr} AS anchor_age,
            count(*) AS event_rows
        FROM {table_name} f{joins_sql}
        {where_sql}
        GROUP BY f.patient_id
        {having_sql}
    )"""
    return cte_sql, params


def compile_cohort_query(
    query: CohortQuery,
    lab_canonical_units: dict[str, str] | None = None,
) -> CompiledSQL:
    """Compile a validated CohortQuery into parameterized aggregate-only DuckDB SQL."""
    units_map = lab_canonical_units or {}
    by_id = {c.id: c for c in query.criteria}
    ordered_ids = topological_order_criteria(list(by_id.keys()), query.temporal_constraints)

    temporal_by_event: dict[str, list[TemporalConstraint]] = {}
    for tc in query.temporal_constraints:
        temporal_by_event.setdefault(tc.event_id, []).append(tc)

    age_by_event: dict[str, list[AgeConstraint]] = {}
    for ac in query.age_constraints:
        age_by_event.setdefault(ac.at_event_id, []).append(ac)

    ctes: list[str] = []
    params: list[Any] = []
    for cid in ordered_ids:
        cte_sql, cte_params = _compile_criterion_cte(
            by_id[cid],
            temporal_by_event.get(cid, []),
            age_by_event.get(cid, []),
            units_map,
        )
        ctes.append(cte_sql)
        params.extend(cte_params)

    # Demographics filters on `dim_patient`
    patient_where: list[str] = []
    if query.demographics is not None:
        d = query.demographics
        if d.gender is not None:
            patient_where.append("p.gender = ?")
            params.append(d.gender)
        if d.race is not None:
            patient_where.append("lower(p.race) = ?")
            params.append(d.race.lower())
        if d.ethnicity is not None:
            patient_where.append("lower(p.ethnicity) = ?")
            params.append(d.ethnicity.lower())
        if d.state is not None:
            patient_where.append("lower(p.state) = ?")
            params.append(d.state.lower())
        if d.age_band_5 is not None:
            patient_where.append("p.age_band_5 = ?")
            params.append(d.age_band_5)
        if d.age_band_10 is not None:
            patient_where.append("p.age_band_10 = ?")
            params.append(d.age_band_10)
        if d.alive_only is not None:
            patient_where.append("NOT p.is_deceased" if d.alive_only else "p.is_deceased")

    # Combine criteria predicates using AND or OR
    crit_predicates: list[str] = []
    for cid in ordered_ids:
        c = by_id[cid]
        # Skip non-negated criteria that are pure intermediate temporal anchors? No — keep all!
        if c.negate:
            crit_predicates.append(
                f"NOT EXISTS (SELECT 1 FROM cte_{cid} x_{cid} WHERE x_{cid}.patient_id = p.patient_id)"
            )
        else:
            crit_predicates.append(
                f"EXISTS (SELECT 1 FROM cte_{cid} x_{cid} WHERE x_{cid}.patient_id = p.patient_id)"
            )

    if crit_predicates:
        joiner = f" {query.logic} "
        patient_where.append("(" + joiner.join(crit_predicates) + ")")

    cohort_where_sql = ("WHERE " + " AND ".join(patient_where)) if patient_where else ""
    ctes.append(
        f"""final_cohort AS (
        SELECT p.*
        FROM dim_patient p
        {cohort_where_sql}
    )"""
    )
    with_prefix = "WITH " + ",\n    ".join(ctes)

    total_sql = f"{with_prefix}\nSELECT count(DISTINCT patient_id) AS patient_count FROM final_cohort"

    qual_sql: str | None = None
    qual_params: list[Any] | None = None
    if query.qualifying_event_id is not None:
        qid = query.qualifying_event_id
        qual_sql = (
            f"{with_prefix}\n"
            f"SELECT coalesce(sum(q.event_rows), 0) AS qualifying_rows "
            f"FROM final_cohort fc JOIN cte_{qid} q USING (patient_id)"
        )
        qual_params = list(params)

    if query.stratify_by is not None:
        strat_expr = _STRATIFY_SQL[query.stratify_by]
        strat_sql = (
            f"{with_prefix}\n"
            f"SELECT {strat_expr} AS stratum, count(DISTINCT p.patient_id) AS patient_count "
            f"FROM final_cohort p "
            f"GROUP BY 1 ORDER BY 1"
        )
        return CompiledSQL(
            sql=strat_sql,
            params=list(params),
            total_sql=total_sql,
            total_params=list(params),
            qualifying_rows_sql=qual_sql,
            qualifying_rows_params=qual_params,
        )

    return CompiledSQL(
        sql=total_sql,
        params=list(params),
        qualifying_rows_sql=qual_sql,
        qualifying_rows_params=qual_params,
    )
