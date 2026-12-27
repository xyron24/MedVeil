"""Non-bypassable statistical disclosure control gate for MedVeil outputs.

Enforces:
- Uniform opaque refusal for ALL counts strictly below `min_cohort_size` (0..9 identical).
- Primary + complementary (secondary) suppression on stratified breakdowns.
- Step-Delta `< min_cohort_size` suppression on Cohort Attrition Funnels so adjacent
  steps (e.g. 215 -> 206, delta = 9) cannot leak excluded small subgroups.
"""

from __future__ import annotations


class CohortRefusedError(Exception):
    """Raised when a query result violates the minimum cohort privacy threshold."""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        super().__init__(payload["detail"])


def build_uniform_refusal(min_cohort_size: int = 10) -> dict:
    """Return a byte-for-byte identical refusal payload for every count in 0..k-1."""
    return {
        "status": "refused",
        "suppressed": True,
        "patient_count": None,
        "qualifying_rows": None,
        "min_cohort_size": min_cohort_size,
        "reason": "COHORT_BELOW_PRIVACY_THRESHOLD",
        "detail": (
            f"Cohort count is below the privacy threshold (k < {min_cohort_size}) "
            "and cannot be disclosed."
        ),
    }


def enforce_cohort_count(
    patient_count: int,
    qualifying_rows: int | None = None,
    min_cohort_size: int = 10,
) -> dict:
    """Enforce primary suppression on a single aggregate cohort count."""
    if patient_count < min_cohort_size:
        raise CohortRefusedError(build_uniform_refusal(min_cohort_size))
    return {
        "status": "ok",
        "suppressed": False,
        "patient_count": int(patient_count),
        "qualifying_rows": int(qualifying_rows) if qualifying_rows is not None else None,
        "min_cohort_size": min_cohort_size,
    }


def enforce_stratified_breakdown(
    total_count: int,
    raw_strata: list[tuple[str, int]],
    stratify_by: str,
    min_cohort_size: int = 10,
) -> dict:
    """Apply primary + complementary suppression to a stratified cohort breakdown."""
    if total_count < min_cohort_size:
        raise CohortRefusedError(build_uniform_refusal(min_cohort_size))

    cells: list[dict] = []
    for label, count in raw_strata:
        is_primary = count < min_cohort_size
        cells.append(
            {
                "value": label,
                "_raw": int(count),
                "patient_count": None if is_primary else int(count),
                "suppressed": is_primary,
                "suppression_type": "PRIMARY" if is_primary else None,
            }
        )

    # Complementary (secondary) suppression: prevent total - sum(visible) recovery!
    suppressed_idxs = [i for i, c in enumerate(cells) if c["suppressed"]]
    if suppressed_idxs:
        while True:
            suppressed_sum = sum(cells[i]["_raw"] for i in suppressed_idxs)
            visible_idxs = [i for i, c in enumerate(cells) if not c["suppressed"]]
            if not visible_idxs:
                break
            if len(suppressed_idxs) == 1 or suppressed_sum < min_cohort_size:
                # Suppress the smallest remaining visible cell
                smallest = min(visible_idxs, key=lambda i: (cells[i]["_raw"], cells[i]["value"]))
                cells[smallest]["suppressed"] = True
                cells[smallest]["patient_count"] = None
                cells[smallest]["suppression_type"] = "COMPLEMENTARY"
                suppressed_idxs.append(smallest)
            else:
                break

    sanitized_strata = [
        {
            "value": c["value"],
            "patient_count": c["patient_count"],
            "suppressed": c["suppressed"],
            "suppression_type": c["suppression_type"],
        }
        for c in cells
    ]
    return {
        "status": "ok",
        "suppressed": False,
        "patient_count": int(total_count),
        "stratify_by": stratify_by,
        "min_cohort_size": min_cohort_size,
        "strata": sanitized_strata,
    }


def apply_funnel_privacy(
    raw_steps: list[dict],
    min_cohort_size: int = 10,
) -> dict:
    """Apply monotonicity assertion, <k halting, and Step-Delta <k suppression to a funnel.

    Each item in `raw_steps` must contain `{"step": int, "label": str, "raw_patients": int}`.
    If 0 < (last_disclosed - current) < min_cohort_size, the step's surviving and excluded
    counts are masked (`STEP_DELTA_BELOW_THRESHOLD`) while keeping `last_disclosed` unchanged
    so a subsequent step with cumulative drop >= min_cohort_size can still safely disclose.
    """
    prev_raw: int | None = None
    last_disclosed: int | None = None
    halted = False
    out_steps: list[dict] = []

    for item in raw_steps:
        raw_n = int(item["raw_patients"])
        if prev_raw is not None and raw_n > prev_raw:
            raise ValueError(
                f"Funnel monotonicity violated at step {item['step']}: {raw_n} > {prev_raw}."
            )
        prev_raw = raw_n

        if halted or raw_n < min_cohort_size:
            halted = True
            out_steps.append(
                {
                    "step": int(item["step"]),
                    "label": str(item["label"]),
                    "patient_count": None,
                    "excluded_count": None,
                    "suppressed": True,
                    "suppression_reason": "BELOW_THRESHOLD",
                }
            )
            continue

        if last_disclosed is not None:
            delta = last_disclosed - raw_n
            if 0 < delta < min_cohort_size:
                out_steps.append(
                    {
                        "step": int(item["step"]),
                        "label": str(item["label"]),
                        "patient_count": None,
                        "excluded_count": None,
                        "suppressed": True,
                        "suppression_reason": "STEP_DELTA_BELOW_THRESHOLD",
                    }
                )
                continue
            excluded: int | None = delta
        else:
            excluded = None

        last_disclosed = raw_n
        out_steps.append(
            {
                "step": int(item["step"]),
                "label": str(item["label"]),
                "patient_count": raw_n,
                "excluded_count": excluded,
                "suppressed": False,
                "suppression_reason": None,
            }
        )

    return {
        "status": "ok",
        "min_cohort_size": min_cohort_size,
        "steps": out_steps,
    }
