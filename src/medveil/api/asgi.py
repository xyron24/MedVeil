"""Zero-config ASGI entrypoint for Render Free and local synthetic sandbox hosting.

- If `MEDVEIL_DB_PATH` is set and exists (and `MEDVEIL_SYNTHETIC_DEMO` is not truthy),
  serves that read-only warehouse with `dataset_mode="warehouse"`.
- Otherwise generates a deterministic 100%-synthetic 240-patient clinical dataset into
  `/tmp/medveil_live_demo/` (never real/hackathon data) and serves it with
  `dataset_mode="synthetic_sandbox"`.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI

from medveil.api.app import create_app
from medveil.config import PipelineConfig
from medveil.etl.pipeline import run_pipeline
from medveil.testing.fixtures import generate_demo_dataset

_SYNTHETIC_DEMO_KEY = bytes.fromhex("0123456789abcdef" * 4)
_SYNTHETIC_ROOT = Path(os.environ.get("MEDVEIL_DEMO_DIR", "/tmp/medveil_live_demo"))
_SYNTHETIC_PATIENTS = 240
_SYNTHETIC_SEED = 42


def build_sandbox_db(root: Path = _SYNTHETIC_ROOT) -> Path:
    """Build or reuse the deterministic 100%-synthetic demo warehouse."""
    data_dir = root / "data"
    out_dir = root / "out"
    db_path = out_dir / "clinical.duckdb"
    manifest_path = out_dir / "manifest.json"
    if db_path.exists() and manifest_path.exists():
        return db_path
    generate_demo_dataset(out_dir=data_dir, n_patients=_SYNTHETIC_PATIENTS, seed=_SYNTHETIC_SEED)
    res = run_pipeline(
        data_dir=data_dir,
        out_dir=out_dir,
        config=PipelineConfig(date_shift=False),
        key_override=_SYNTHETIC_DEMO_KEY,
    )
    return res.db_path


def build_asgi_app() -> FastAPI:
    """Construct the FastAPI app from environment variables."""
    force_synthetic = os.environ.get("MEDVEIL_SYNTHETIC_DEMO", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    env_db = os.environ.get("MEDVEIL_DB_PATH", "").strip()
    if not force_synthetic and env_db:
        candidate = Path(env_db).expanduser().resolve()
        if candidate.exists():
            return create_app(db_path=candidate, dataset_mode="warehouse")

    sandbox_db = build_sandbox_db()
    return create_app(db_path=sandbox_db, rate_limit_max=600, dataset_mode="synthetic_sandbox")


app = build_asgi_app()
