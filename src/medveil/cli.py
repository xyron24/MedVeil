"""MedVeil CLI: ETL, privacy verification, cohort queries, adversarial suite, and API."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from medveil.config import PipelineConfig, resolve_pseudo_key
from medveil.etl.contract import ContractError
from medveil.etl.pipeline import run_pipeline
from medveil.query.compiler import QueryValidationError
from medveil.query.engine import QueryEngine, verify_dual_implementation
from medveil.query.privacy_gate import CohortRefusedError
from medveil.query.schema import (
    CohortQuery,
    FunnelQuery,
    build_reference_research_funnel,
    build_reference_research_query,
)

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


@app.command()
def query(
    db: Path = typer.Option(..., "--db", help="Path to clinical.duckdb warehouse."),
    reference: bool = typer.Option(
        False, "--reference", help="Run the reference research question."
    ),
    query_file: Path | None = typer.Option(
        None, "--query-file", help="Path to JSON file matching CohortQuery schema."
    ),
) -> None:
    """Run a declarative privacy-enforced CohortQuery against the Silver warehouse."""
    if not db.exists():
        err_console.print(f"[bold red]ERROR:[/bold red] database not found: {db}")
        raise typer.Exit(code=2)
    if reference == (query_file is not None):
        err_console.print(
            "[bold red]ERROR:[/bold red] specify exactly one of --reference or --query-file."
        )
        raise typer.Exit(code=2)

    cfg = PipelineConfig()
    engine = QueryEngine(db_path=db, config=cfg)
    try:
        if reference:
            cq = build_reference_research_query(cfg)
        else:
            assert query_file is not None
            raw = json.loads(query_file.read_text(encoding="utf-8"))
            cq = CohortQuery.model_validate(raw)
        res = engine.count_cohort(cq)
    except CohortRefusedError as exc:
        err_console.print(json.dumps(exc.payload, indent=2))
        raise typer.Exit(code=3) from exc
    except (QueryValidationError, ValueError) as exc:
        err_console.print(f"[bold red]QUERY ERROR:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    if "strata" in res:
        tbl = Table(
            title=f"Stratified Cohort Breakdown (total={res['patient_count']}, by={res['stratify_by']})"
        )
        tbl.add_column("Stratum")
        tbl.add_column("Patients", justify="right")
        tbl.add_column("Status")
        for s in res["strata"]:
            val_str = f"<{res['min_cohort_size']}" if s["suppressed"] else f"{s['patient_count']:,}"
            status = s["suppression_type"] or "DISCLOSED"
            tbl.add_row(escape(str(s["value"])), escape(val_str), escape(status))
        console.print(tbl)
    else:
        rows_txt = (
            f" ({res['qualifying_rows']:,} qualifying rows)"
            if res.get("qualifying_rows") is not None
            else ""
        )
        console.print(
            f"[bold green]Answer:[/bold green] {res['patient_count']:,} patients{rows_txt} "
            f"[dim](k >= {res['min_cohort_size']})[/dim]"
        )


@app.command()
def funnel(
    db: Path = typer.Option(..., "--db", help="Path to clinical.duckdb warehouse."),
    reference: bool = typer.Option(
        False, "--reference", help="Run the reference Privacy-Safe Cohort Attrition Funnel."
    ),
    funnel_file: Path | None = typer.Option(
        None, "--funnel-file", help="Path to JSON file matching FunnelQuery schema."
    ),
) -> None:
    """Run a Privacy-Safe Cohort Attrition Funnel with Step-Delta < k suppression."""
    if not db.exists():
        err_console.print(f"[bold red]ERROR:[/bold red] database not found: {db}")
        raise typer.Exit(code=2)
    if reference == (funnel_file is not None):
        err_console.print(
            "[bold red]ERROR:[/bold red] specify exactly one of --reference or --funnel-file."
        )
        raise typer.Exit(code=2)

    cfg = PipelineConfig()
    engine = QueryEngine(db_path=db, config=cfg)
    try:
        if reference:
            fq = build_reference_research_funnel(cfg)
        else:
            assert funnel_file is not None
            raw = json.loads(funnel_file.read_text(encoding="utf-8"))
            fq = FunnelQuery.model_validate(raw)
        res = engine.run_funnel(fq)
    except (QueryValidationError, ValueError) as exc:
        err_console.print(f"[bold red]FUNNEL ERROR:[/bold red] {exc}")
        raise typer.Exit(code=2) from exc

    k = res["min_cohort_size"]
    tbl = Table(title=f"Privacy-Safe Cohort Attrition Funnel (k >= {k}, Step-Delta Guard)")
    tbl.add_column("Step", justify="right")
    tbl.add_column("Criterion")
    tbl.add_column("Patients", justify="right")
    tbl.add_column("Excluded", justify="right")
    tbl.add_column("Privacy Status")
    for s in res["steps"]:
        pts_txt = "MASKED" if s["suppressed"] else f"{s['patient_count']:,}"
        if s["suppressed"]:
            excl_txt = f"<{k}" if s["suppression_reason"] == "STEP_DELTA_BELOW_THRESHOLD" else "—"
            status_txt = f"[yellow]{s['suppression_reason']}[/yellow]"
        else:
            excl_txt = "—" if s["excluded_count"] is None else f"-{s['excluded_count']:,}"
            status_txt = "[green]DISCLOSED[/green]"
        tbl.add_row(str(s["step"]), escape(s["label"]), pts_txt, escape(excl_txt), status_txt)
    console.print(tbl)
    if res.get("qualifying_rows") is not None:
        console.print(
            f"[dim]Final qualifying observation rows: {res['qualifying_rows']:,}[/dim]"
        )


@app.command()
def divergence(
    db: Path = typer.Option(..., "--db", help="Path to clinical.duckdb warehouse."),
    data_dir: Path | None = typer.Option(
        None, "--data-dir", help="Optional raw CSV folder to run dual-implementation cross-check."
    ),
) -> None:
    """Print sensitivity divergence table and optional independent Python cross-check."""
    if not db.exists():
        err_console.print(f"[bold red]ERROR:[/bold red] database not found: {db}")
        raise typer.Exit(code=2)

    cfg = PipelineConfig()
    engine = QueryEngine(db_path=db, config=cfg)
    rows = engine.compute_divergence_table()
    tbl = Table(title="Cohort Rule Sensitivity / Divergence Table")
    tbl.add_column("Interpretation Variant")
    tbl.add_column("Count", justify="right")
    tbl.add_column("Delta", justify="right")
    tbl.add_column("Note")
    for r in rows:
        cnt_txt = f"<{cfg.min_cohort_size}" if r["suppressed"] else f"{r['count']:,}"
        delta_txt = "—" if r["suppressed"] else f"{r['delta_vs_ref']:+d}"
        tbl.add_row(escape(r["variant"]), escape(cnt_txt), delta_txt, escape(r["note"]))
    console.print(tbl)

    if data_dir is not None:
        check = verify_dual_implementation(data_dir=data_dir, db_path=db, cfg=cfg)
        if check["matched"]:
            console.print(
                "[bold green]Dual-Implementation Cross-Check: PASSED (100% exact match)[/bold green] "
                f"[dim]steps={check['python_csv']['steps']} rows={check['python_csv']['qualifying_rows']}[/dim]"
            )
        else:
            err_console.print(
                f"[bold red]Dual-Implementation Cross-Check: FAILED[/bold red] {check}"
            )
            raise typer.Exit(code=1)


@app.command()
def adversarial(
    json_out: Path | None = typer.Option(
        None, "--json-out", help="Optional path to write full JSON results matrix."
    ),
) -> None:
    """Run the 12-scenario break-your-own-pipeline adversarial verification matrix."""
    from medveil.testing.adversarial import results_to_json, run_adversarial_suite

    results = run_adversarial_suite()
    tbl = Table(title="MedVeil Adversarial Verification Matrix (12 Scenarios)")
    tbl.add_column("ID")
    tbl.add_column("Layer")
    tbl.add_column("Attack")
    tbl.add_column("Outcome")
    tbl.add_column("Status")
    tbl.add_column("ms", justify="right")
    for r in results:
        status = "[green]PASS[/green]" if r.passed else "[red]FAIL[/red]"
        tbl.add_row(
            r.scenario_id,
            escape(r.layer),
            escape(r.attack),
            escape(r.actual_outcome),
            status,
            f"{r.duration_ms:.1f}",
        )
    console.print(tbl)

    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(results_to_json(results), encoding="utf-8")
        console.print(f"[dim]JSON matrix written to {json_out}[/dim]")

    passed_n = sum(1 for r in results if r.passed)
    total_n = len(results)
    if passed_n != total_n:
        err_console.print(
            f"[bold red]Adversarial Suite: FAILED ({passed_n}/{total_n} passed)[/bold red]"
        )
        raise typer.Exit(code=1)
    console.print(f"[bold green]Adversarial Suite: PASSED ({passed_n}/{total_n})[/bold green]")


@app.command("demo-data")
def demo_data(
    out: Path = typer.Option(..., "--out", help="Destination directory for synthetic 4-CSV folder."),
    patients: int = typer.Option(
        60, "--patients", min=35, max=5000, help="Number of synthetic patients to generate."
    ),
    seed: int = typer.Option(42, "--seed", help="Deterministic PRNG seed."),
) -> None:
    """Generate a 100%-synthetic 4-CSV clinical folder for demos, CI, and testing."""
    from medveil.testing.fixtures import generate_demo_dataset

    summary = generate_demo_dataset(out_dir=out, n_patients=patients, seed=seed)
    console.print(
        f"[bold green]Synthetic demo dataset written to {summary['out_dir']}[/bold green] "
        f"[dim](patients={summary['patients']}, seed={summary['seed']}, "
        f"post_a1c_step_delta={summary['expected_step_delta_post_a1c']}, "
        f"qualifying={summary['expected_qualifying']}, "
        f"rare_dx_patients={summary['rare_condition_patients']})[/dim]"
    )


@app.command()
def serve(
    db: Path = typer.Option(Path("./out/clinical.duckdb"), "--db", help="Path to clinical.duckdb."),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host."),
    port: int = typer.Option(8000, "--port", help="Bind port."),
    synthetic_demo: bool = typer.Option(
        False,
        "--synthetic-demo",
        help="Serve a deterministic 100%-synthetic 240-patient sandbox instead of --db.",
    ),
) -> None:
    """Start the MedVeil Clinical Console & hardened FastAPI Query API server."""
    import uvicorn

    from medveil.api.app import create_app

    if synthetic_demo:
        from medveil.api.asgi import build_sandbox_db

        target_db = build_sandbox_db()
        mode = "synthetic_sandbox"
    else:
        if not db.exists():
            err_console.print(f"[bold red]ERROR:[/bold red] database not found: {db}")
            raise typer.Exit(code=2)
        target_db = db
        mode = "warehouse"

    console.print(f"[bold green]MedVeil Console:[/bold green] http://{host}:{port}/")
    console.print(f"[dim]OpenAPI Docs:    http://{host}:{port}/docs | mode={mode}[/dim]")
    fastapi_app = create_app(db_path=target_db, dataset_mode=mode)
    uvicorn.run(fastapi_app, host=host, port=port)


if __name__ == "__main__":
    app()
