"""Strict Pydantic v2 declarative CohortQuery and FunnelQuery DSL.

Every model enforces `extra="forbid"` so unknown fields (e.g., `zip`, `ssn`,
`patient_id`, `raw_sql`) are rejected before any SQL compilation occurs.
"""

from __future__ import annotations

from collections import deque
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from medveil.config import PipelineConfig

CriterionDomain = Literal["condition", "medication", "observation"]
NumericOp = Literal[">", ">=", "<", "<=", "==", "between"]
OccurrenceMode = Literal["earliest", "latest", "any"]
TemporalRelation = Literal[
    "strictly_after",
    "on_or_after",
    "strictly_before",
    "on_or_before",
    "same_day",
]
StratifyField = Literal[
    "gender",
    "age_band_5",
    "age_band_10",
    "race",
    "ethnicity",
    "state",
    "is_deceased",
]


class ValueFilter(BaseModel):
    """Numeric threshold filter for observation criteria (auto-converts units)."""

    model_config = ConfigDict(extra="forbid")

    op: NumericOp
    value: float
    value_max: float | None = None
    unit: str | None = None

    @model_validator(mode="after")
    def _validate_bounds(self) -> ValueFilter:
        if self.op == "between":
            if self.value_max is None:
                raise ValueError("value_max is required when op='between'.")
            if self.value_max < self.value:
                raise ValueError("value_max must be >= value when op='between'.")
        elif self.value_max is not None:
            raise ValueError("value_max is only valid when op='between'.")
        return self


class DemographicsFilter(BaseModel):
    """Allowlisted non-identifying demographic filters on `dim_patient`."""

    model_config = ConfigDict(extra="forbid")

    gender: Literal["M", "F"] | None = None
    race: str | None = Field(default=None, min_length=1, max_length=64)
    ethnicity: str | None = Field(default=None, min_length=1, max_length=64)
    state: str | None = Field(default=None, min_length=1, max_length=64)
    age_band_5: str | None = Field(default=None, min_length=1, max_length=16)
    age_band_10: str | None = Field(default=None, min_length=1, max_length=16)
    alive_only: bool | None = None


class CohortCriterion(BaseModel):
    """Single typed clinical criterion (condition, medication, or observation)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,31}$")
    domain: CriterionDomain
    codes: list[str] | None = Field(default=None, max_length=50)
    generic_names: list[str] | None = Field(default=None, max_length=50)
    match_combo_ingredients: bool = True
    description_contains: str | None = Field(default=None, min_length=1, max_length=100)
    value_filter: ValueFilter | None = None
    occurrence: OccurrenceMode = "any"
    min_occurrences: int = Field(default=1, ge=1, le=1000)
    negate: bool = False

    @field_validator("codes", "generic_names")
    @classmethod
    def _strip_nonempty(cls, vals: list[str] | None) -> list[str] | None:
        if vals is None:
            return None
        cleaned = [v.strip() for v in vals if v and v.strip()]
        if not cleaned:
            raise ValueError("Selector list cannot be empty.")
        return cleaned

    @model_validator(mode="after")
    def _validate_domain_selectors(self) -> CohortCriterion:
        has_selector = bool(self.codes or self.generic_names or self.description_contains)
        if not has_selector:
            raise ValueError(
                f"Criterion '{self.id}' must specify at least one of codes, generic_names, "
                "or description_contains."
            )
        if self.generic_names and self.domain != "medication":
            raise ValueError(
                f"Criterion '{self.id}': generic_names is only valid for domain='medication'."
            )
        if self.value_filter is not None and self.domain != "observation":
            raise ValueError(
                f"Criterion '{self.id}': value_filter is only valid for domain='observation'."
            )
        return self


class TemporalConstraint(BaseModel):
    """Relative calendar-day constraint between two criterion events."""

    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,31}$")
    reference_event_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,31}$")
    relation: TemporalRelation
    min_days: int | None = Field(default=None, ge=0, le=36500)
    max_days: int | None = Field(default=None, ge=0, le=36500)

    @model_validator(mode="after")
    def _validate_temporal(self) -> TemporalConstraint:
        if self.event_id == self.reference_event_id:
            raise ValueError("event_id and reference_event_id must differ.")
        if (
            self.min_days is not None
            and self.max_days is not None
            and self.max_days < self.min_days
        ):
            raise ValueError("max_days must be >= min_days.")
        return self


class AgeConstraint(BaseModel):
    """Age constraint evaluated on pre-shift exact completed-birthday `age_at_event_years`."""

    model_config = ConfigDict(extra="forbid")

    at_event_id: str = Field(..., pattern=r"^[a-z][a-z0-9_]{0,31}$")
    op: NumericOp
    years: int = Field(..., ge=0, le=90)
    years_max: int | None = Field(default=None, ge=0, le=90)

    @model_validator(mode="after")
    def _validate_age_bounds(self) -> AgeConstraint:
        if self.op == "between":
            if self.years_max is None:
                raise ValueError("years_max is required when op='between'.")
            if self.years_max < self.years:
                raise ValueError("years_max must be >= years when op='between'.")
        elif self.years_max is not None:
            raise ValueError("years_max is only valid when op='between'.")
        return self


def topological_order_criteria(
    criterion_ids: list[str],
    temporal_constraints: list[TemporalConstraint],
) -> list[str]:
    """Topologically sort criteria by temporal dependencies; raise ValueError on cycles."""
    indeg: dict[str, int] = {cid: 0 for cid in criterion_ids}
    adj: dict[str, list[str]] = {cid: [] for cid in criterion_ids}
    for tc in temporal_constraints:
        adj[tc.reference_event_id].append(tc.event_id)
        indeg[tc.event_id] += 1

    queue = deque(cid for cid in criterion_ids if indeg[cid] == 0)
    ordered: list[str] = []
    while queue:
        cur = queue.popleft()
        ordered.append(cur)
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(criterion_ids):
        raise ValueError("temporal_constraints contain a dependency cycle.")
    return ordered


class CohortQuery(BaseModel):
    """Composable privacy-safe aggregate cohort query."""

    model_config = ConfigDict(extra="forbid")

    demographics: DemographicsFilter | None = None
    criteria: list[CohortCriterion] = Field(default_factory=list, max_length=12)
    temporal_constraints: list[TemporalConstraint] = Field(default_factory=list, max_length=20)
    age_constraints: list[AgeConstraint] = Field(default_factory=list, max_length=12)
    logic: Literal["AND", "OR"] = "AND"
    stratify_by: StratifyField | None = None
    qualifying_event_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,31}$")

    @model_validator(mode="after")
    def _validate_references_and_dag(self) -> CohortQuery:
        ids = [c.id for c in self.criteria]
        if len(ids) != len(set(ids)):
            raise ValueError("Criterion IDs must be unique.")
        by_id = {c.id: c for c in self.criteria}

        for tc in self.temporal_constraints:
            if tc.event_id not in by_id or tc.reference_event_id not in by_id:
                raise ValueError(
                    f"Temporal constraint references unknown criterion ID "
                    f"({tc.event_id!r} -> {tc.reference_event_id!r})."
                )
            if by_id[tc.event_id].negate or by_id[tc.reference_event_id].negate:
                raise ValueError("Negated criteria cannot participate in temporal_constraints.")

        for ac in self.age_constraints:
            if ac.at_event_id not in by_id:
                raise ValueError(f"Age constraint references unknown criterion '{ac.at_event_id}'.")
            if by_id[ac.at_event_id].negate:
                raise ValueError("Negated criteria cannot participate in age_constraints.")

        if self.qualifying_event_id is not None:
            if self.qualifying_event_id not in by_id:
                raise ValueError(
                    f"qualifying_event_id '{self.qualifying_event_id}' not found in criteria."
                )
            if by_id[self.qualifying_event_id].negate:
                raise ValueError("qualifying_event_id cannot reference a negated criterion.")

        topological_order_criteria(ids, self.temporal_constraints)
        return self


class FunnelStep(BaseModel):
    """One sequential step in a Privacy-Safe Cohort Attrition Funnel."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(..., min_length=1, max_length=160)
    criterion: CohortCriterion | None = None
    demographics: DemographicsFilter | None = None
    temporal_constraints: list[TemporalConstraint] = Field(default_factory=list, max_length=10)
    age_constraints: list[AgeConstraint] = Field(default_factory=list, max_length=10)


class FunnelQuery(BaseModel):
    """Ordered cohort steps evaluated cumulatively with Step-Delta < 10 suppression."""

    model_config = ConfigDict(extra="forbid")

    steps: list[FunnelStep] = Field(..., min_length=1, max_length=12)
    qualifying_event_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,31}$")


def build_reference_research_query(cfg: PipelineConfig | None = None) -> CohortQuery:
    """Build the declarative CohortQuery for the hackathon research question."""
    c = cfg or PipelineConfig()
    return CohortQuery(
        criteria=[
            CohortCriterion(
                id="t2dm",
                domain="condition",
                codes=[c.t2dm_snomed_code],
            ),
            CohortCriterion(
                id="metformin",
                domain="medication",
                codes=[c.metformin_rxnorm_code],
                generic_names=[c.metformin_generic_name],
                match_combo_ingredients=True,
                occurrence="earliest",
            ),
            CohortCriterion(
                id="hba1c_post",
                domain="observation",
                codes=[c.hba1c_loinc_code],
                value_filter=ValueFilter(
                    op=">",
                    value=c.hba1c_threshold,
                    unit=c.hba1c_canonical_unit,
                ),
            ),
        ],
        temporal_constraints=[
            TemporalConstraint(
                event_id="hba1c_post",
                reference_event_id="metformin",
                relation="strictly_after",
            )
        ],
        age_constraints=[
            AgeConstraint(
                at_event_id="metformin",
                op=">=",
                years=c.min_adult_age,
            )
        ],
        qualifying_event_id="hba1c_post",
    )


def build_reference_research_funnel(cfg: PipelineConfig | None = None) -> FunnelQuery:
    """Build the sequential Privacy-Safe Attrition Funnel for the reference question."""
    c = cfg or PipelineConfig()
    return FunnelQuery(
        steps=[
            FunnelStep(label="All valid patients"),
            FunnelStep(
                label=f"Type 2 diabetes (SNOMED {c.t2dm_snomed_code}, any date)",
                criterion=CohortCriterion(
                    id="t2dm",
                    domain="condition",
                    codes=[c.t2dm_snomed_code],
                ),
            ),
            FunnelStep(
                label=(
                    f"Metformin (RxNorm {c.metformin_rxnorm_code} "
                    f"or generic '{c.metformin_generic_name}')"
                ),
                criterion=CohortCriterion(
                    id="metformin",
                    domain="medication",
                    codes=[c.metformin_rxnorm_code],
                    generic_names=[c.metformin_generic_name],
                    match_combo_ingredients=True,
                    occurrence="earliest",
                ),
            ),
            FunnelStep(
                label=f"Exact age >= {c.min_adult_age} at first metformin date",
                age_constraints=[
                    AgeConstraint(
                        at_event_id="metformin",
                        op=">=",
                        years=c.min_adult_age,
                    )
                ],
            ),
            FunnelStep(
                label=(
                    f">= 1 HbA1c ({c.hba1c_loinc_code}, {c.hba1c_canonical_unit}) "
                    "on strictly later calendar day"
                ),
                criterion=CohortCriterion(
                    id="hba1c_any",
                    domain="observation",
                    codes=[c.hba1c_loinc_code],
                ),
                temporal_constraints=[
                    TemporalConstraint(
                        event_id="hba1c_any",
                        reference_event_id="metformin",
                        relation="strictly_after",
                    )
                ],
            ),
            FunnelStep(
                label=f">= 1 post-metformin HbA1c > {c.hba1c_threshold}%",
                criterion=CohortCriterion(
                    id="hba1c_post",
                    domain="observation",
                    codes=[c.hba1c_loinc_code],
                    value_filter=ValueFilter(
                        op=">",
                        value=c.hba1c_threshold,
                        unit=c.hba1c_canonical_unit,
                    ),
                ),
                temporal_constraints=[
                    TemporalConstraint(
                        event_id="hba1c_post",
                        reference_event_id="metformin",
                        relation="strictly_after",
                    )
                ],
            ),
        ],
        qualifying_event_id="hba1c_post",
    )
