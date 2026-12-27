"""Central declarative configuration and secret-free pseudonymization key resolution."""

from __future__ import annotations

import base64
import binascii
import os
import secrets
from datetime import date

from pydantic import BaseModel, ConfigDict, Field


class PipelineConfig(BaseModel):
    """All pipeline thresholds, clinical parameters, and privacy settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Privacy & disclosure control
    min_cohort_size: int = Field(default=10, ge=2)
    date_shift: bool = False
    date_shift_max_days: int = Field(default=365, ge=1, le=3650)
    pseudo_key_env_var: str = "MEDVEIL_PSEUDO_KEY"

    # Temporal validation bounds
    min_valid_date: date = date(1880, 1, 1)
    as_of_date: date = date(2026, 12, 28)
    death_utc_grace_days: int = Field(default=1, ge=0, le=7)
    allowed_post_mortem_obs_codes: frozenset[str] = frozenset(
        {"69453-9", "QALY", "DALY", "QOLS"}
    )

    # Reference cohort query parameters (configurable, never hardcoded in SQL)
    t2dm_snomed_code: str = "44054006"
    metformin_rxnorm_code: str = "860975"
    metformin_generic_name: str = "metformin"
    hba1c_loinc_code: str = "4548-4"
    hba1c_canonical_unit: str = "%"
    hba1c_threshold: float = 5.7
    min_adult_age: int = 18


MIN_KEY_BYTES = 32


def resolve_pseudo_key(
    env_var: str = "MEDVEIL_PSEUDO_KEY",
    key_override: bytes | None = None,
) -> tuple[bytes, str]:
    """Resolve a >=256-bit HMAC key without ever hardcoding a default secret.

    Returns (key_bytes, source_label). The key must never be logged or persisted.
    """
    if key_override is not None:
        if len(key_override) < MIN_KEY_BYTES:
            raise ValueError(
                f"Pseudonymization key override must be at least {MIN_KEY_BYTES} bytes "
                f"(got {len(key_override)})."
            )
        return key_override, "explicit_bytes"

    raw_env = os.environ.get(env_var)
    if raw_env is not None and raw_env.strip() != "":
        value = raw_env.strip()
        decoded: bytes | None = None
        # Try hex first (64+ hex chars = 32+ bytes)
        try:
            candidate = bytes.fromhex(value)
            if len(candidate) >= MIN_KEY_BYTES:
                decoded = candidate
        except ValueError:
            pass

        if decoded is None:
            try:
                candidate = base64.b64decode(value, validate=True)
                if len(candidate) >= MIN_KEY_BYTES:
                    decoded = candidate
            except (binascii.Error, ValueError):
                pass

        if decoded is None:
            raise ValueError(
                f"{env_var} must be a hex or base64-encoded secret representing at least "
                f"{MIN_KEY_BYTES} bytes (256 bits)."
            )
        return decoded, "env_var"

    return secrets.token_bytes(MIN_KEY_BYTES), "ephemeral_csprng"
