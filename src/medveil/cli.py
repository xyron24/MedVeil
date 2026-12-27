"""MedVeil CLI (Phase 1): run, verify-date-shift, and audit."""

from __future__ import annotations

from pathlib import Path

import duckdb
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from medveil.config import PipelineConfig, resolve_pseudo_key
from medveil.etl.contract import ContractError
from medveil.etl.pipeline import run_pipeline

app = typer.Typer(
    name="medveil",
    help="Offline, deterministic, privacy-preserving clinical data platform.",
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)


@app.command()
def run(
    data_dir: Path = typer.Option(..., "--data-dir", help="Folder containing the 4 clinical CSVs."),
    out: Path = typer.Option(Path("./out"), "--out", help="Output directory for clinical.duckdb and manifest.json."),
    date_shift: bool = typer.Option(
        False,
        "--date-shift/--no-date-shift",
        help="Apply deterministic per-patient backward date shifting post-validation (bonus).",
    ),
    date_shift_max_days: int = typer.Option(
        365, "--date-shift-max-days", min=1, max=3650, help="Max backward date shift in days."
    ),
) -> None:
    """Validate, ingest, normalize, de-identify, and verify a clinical CSV folder."""
    cfg = PipelineConfig(date_shift=date_shift, date_shift_max_days=date_shift_max_days)
    try:
        res = run_pipeline(data_dir=data_dir, out_dir=out, config=cfg)
    except ContractError as exc:
        err_console.print(f"[bold red]CONTRACT ERROR:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc
    except Exception as exc:
        err_console.print(f"[bold red]PIPELINE ERROR:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    m = res.manifest
    cons_table = Table(title="MedVeil Row Conservation (Zero Silent Drops)")
    cons_table.add_column("Table")
    cons_table.add_column("Physical", justify="right")
    cons_table.add_column("CSV Rejects", justify="right")
    cons_table.add_column("Silver Kept", justify="right")
    cons_table.add_column("Pipeline Rejects", justify="right")
    cons_table.add_column("OK")
    for name, stats in m["conservation"].items():
        cons_table.add_row(
            name,
            f"{stats['physical_records']:,}",
            f"{stats['csv_parse_rejects']:,}",
            f"{stats['silver_kept']:,}",
            f"{stats['pipeline_rejects']:,}",
            "[green]PASS[/green]" if stats["balanced"] else "[red]FAIL[/red]",
        )
    console.print(cons_table)

    cohort = m["reference_cohort"]
    funnel_table = Table(title="Reference Cohort Attrition Funnel")
    funnel_table.add_column("Step", justify="right")
    funnel_table.add_column("Criterion")
    funnel_table.add_column("Patients", justify="right")
    for s in cohort["funnel"]:
        funnel_table.add_row(str(s["step"]), s["label"], f"{s['patients']:,}")
    console.print(funnel_table)

    console.print(
        f"[bold green]Answer:[/bold green] {cohort['patients']} patients "
        f"({cohort['qualifying_observation_rows']} qualifying observation rows; "
        f"{cohort['deceased_in_final_cohort']} deceased, {cohort['living_in_final_cohort']} living)"
    )
    console.print(
        f"[bold]Privacy:[/bold] date_shifted={m['privacy']['date_shifted']} | "
        f"salt_source={m['privacy']['salt_source']} | "
        f"Zero-PII Gate={'[green]PASSED (0 hits)[/green]' if m['zero_pii_gate']['passed'] else '[red]FAILED[/red]'}"
    )
    console.print(
        f"[bold]Invariants:[/bold] conservation={m['invariants']['conservation_passed']} | "
        f"RI={m['invariants']['referential_integrity_passed']} | "
        f"single_unit_per_numeric_lab={m['invariants']['unit_uniqueness_passed']} | "
        f"metformin_crosscheck_agree={cohort['metformin_crosscheck']['codes_and_names_agree']}"
    )
    if m["quality_warnings"]:
        for w in m["quality_warnings"]:
            console.print(f"[yellow]Warning:[/yellow] {w}")
    console.print(
        f"[dim]Output: {res.db_path} | Manifest: {res.manifest_path} | "
        f"Elapsed: {m['durations_ms']['total'] / 1000:.2f}s[/dim]"
    )


@app.command("verify-date-shift")
def verify_date_shift(
    data_dir: Path = typer.Option(..., "--data-dir", help="Folder containing the 4 clinical CSVs."),
    out: Path = typer.Option(
        Path("./out_verify"),
        "--out",
        help="Working directory for unshifted vs shifted verification builds.",
    ),
) -> None:
    """Prove exact cohort & funnel invariance (delta = 0) under per-patient date shifting."""
    key, _ = resolve_pseudo_key()
    try:
        unshifted = run_pipeline(
            data_dir=data_dir,
            out_dir=out / "unshifted",
            config=PipelineConfig(date_shift=False),
            key_override=key,
        )
        shifted = run_pipeline(
            data_dir=data_dir,
            out_dir=out / "shifted",
            config=PipelineConfig(date_shift=True),
            key_override=key,
        )
    except ContractError as exc:
        err_console.print(f"[bold red]CONTRACT ERROR:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    c_a = unshifted.manifest["reference_cohort"]
    c_b = shifted.manifest["reference_cohort"]

    delta_pts = c_b["patients"] - c_a["patients"]
    delta_rows = c_b["qualifying_observation_rows"] - c_a["qualifying_observation_rows"]
    funnel_match = c_a["funnel"] == c_b["funnel"]

    tbl = Table(title="Date-Shift Invariance Verification")
    tbl.add_column("Metric")
    tbl.add_column("Unshifted", justify="right")
    tbl.add_column("Date-Shifted", justify="right")
    tbl.add_column("Delta", justify="right")
    tbl.add_row("Final patients", str(c_a["patients"]), str(c_b["patients"]), str(delta_pts))
    tbl.add_row(
        "Qualifying rows",
        str(c_a["qualifying_observation_rows"]),
        str(c_b["qualifying_observation_rows"]),
        str(delta_rows),
    )
    tbl.add_row("Full funnel match", "—", "—", "YES" if funnel_match else "NO")
    console.print(tbl)

    if delta_pts != 0 or delta_rows != 0 or not funnel_match:
        err_console.print("[bold red]Date-Shift Invariance: FAILED[/bold red]")
        raise typer.Exit(code=1)

    console.print("[bold green]Date-Shift Invariance: VERIFIED (Δ = 0)[/bold green]")


@app.command()
def audit(
    db: Path = typer.Option(..., "--db", help="Path to clinical.duckdb warehouse."),
) -> None:
    """Print sanitized rejection counts, transformation metrics, and normalization tables."""
    if not db.exists():
        err_console.print(f"[bold red]ERROR:[/bold red] database not found: {db}")
        raise typer.Exit(code=2)

    con = duckdb.connect(str(db), read_only=True)
    try:
        rej_tbl = Table(title="Quarantine / Rejection Summary (PII-Free)")
        rej_tbl.add_column("Table")
        rej_tbl.add_column("Rule Code")
        rej_tbl.add_column("Count", justify="right")
        for r in con.execute(
            "SELECT source_table, rule_code, count(*) FROM audit_rejections GROUP BY 1, 2 ORDER BY 1, 2"
        ).fetchall():
            rej_tbl.add_row(r[0], r[1], f"{r[2]:,}")
        console.print(rej_tbl)

        unit_tbl = Table(title="Unit Normalizations & Conversions")
        unit_tbl.add_column("Code")
        unit_tbl.add_column("Raw Unit")
        unit_tbl.add_column("Canonical Unit")
        unit_tbl.add_column("Rule")
        unit_tbl.add_column("Status")
        unit_tbl.add_column("Rows", justify="right")
        for r in con.execute(
            """
            SELECT code, coalesce(raw_unit, '<null>'), coalesce(canonical_unit, '<none>'),
                   conversion_rule, status, row_count
            FROM dim_lab_units_norm
            WHERE status IN ('CONVERTED', 'ALIAS', 'INCOMPATIBLE')
            ORDER BY code, status
            """
        ).fetchall():
            unit_tbl.add_row(
                escape(r[0]),
                escape(r[1]),
                escape(r[2]),
                escape(r[3]),
                escape(r[4]),
                f"{r[5]:,}",
            )
        console.print(unit_tbl)

        drug_tbl = Table(title="Normalized Generic Drugs (Sample, Top 15 by Volume)")
        drug_tbl.add_column("RxNorm")
        drug_tbl.add_column("Generic Name")
        drug_tbl.add_column("Method")
        drug_tbl.add_column("Rows", justify="right")
        for r in con.execute(
            """
            SELECT code, generic_name, norm_method, sum(row_count) AS n
            FROM dim_medications_norm
            GROUP BY 1, 2, 3
            ORDER BY n DESC
            LIMIT 15
            """
        ).fetchall():
            drug_tbl.add_row(r[0], r[1], r[2], f"{r[3]:,}")
        console.print(drug_tbl)
    finally:
        con.close()


if __name__ == "__main__":
    app()
