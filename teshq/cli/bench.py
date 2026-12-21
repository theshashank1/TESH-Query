"""
CLI Commands for running text-to-SQL benchmarks in TESH-Query.
"""

import os
import typer
from typing import Optional
from teshq.cli.ui import print_header, print_footer, status, error, warning, tip, success
from teshq.config.loader import get_settings
from teshq.core.benchmark import BenchmarkRunner


app = typer.Typer(help="Evaluate text-to-SQL accuracy, speed, and token cost.")


def _resolve_bench_target(connection: Optional[str], db_url: Optional[str]) -> Optional[str]:
    """Resolve target benchmark DB URL from --connection, --db-url, or configured defaults."""
    from teshq.core.connection import connection_manager, resolve_effective_database_url

    if connection and db_url:
        error("Pass either --connection or --db-url, not both.")
        raise typer.Exit(1)
    if connection:
        try:
            return connection_manager.get_named_connection(connection).db_url
        except KeyError as exc:
            error(str(exc))
            raise typer.Exit(1)
    if db_url:
        return db_url

    s = get_settings()
    resolved = resolve_effective_database_url(s.database_url)
    if not resolved:
        error("DATABASE_URL is not configured and no named connections exist. Cannot run benchmarks.")
        tip("Run: teshq config --db or teshq db connection add <name> <db_url>")
        raise typer.Exit(1)
    return resolved


_VALID_PROVIDERS = {"google", "azure", "local"}


def _validate_bench_provider(provider: Optional[str]) -> None:
    """Reject unknown --provider overrides before initializing engines."""
    if provider and provider not in _VALID_PROVIDERS:
        error(f"Invalid --provider '{provider}'. Choose one of: google, azure, local.")
        raise typer.Exit(1)


def _run_benchmark_suite(
    questions_path: str,
    db_url: Optional[str],
    provider: Optional[str],
    connection: Optional[str],
    phase_label: str,
) -> list:
    """Initialize and run a BenchmarkRunner with uniform CLI error handling."""
    try:
        runner = BenchmarkRunner(
            questions_path,
            db_url=db_url,
            provider=provider,
            connection_name=connection,
        )
    except Exception as exc:
        error(f"Failed to initialize {phase_label} benchmark runner: {exc}")
        raise typer.Exit(1)

    try:
        return runner.run()
    except Exception as exc:
        error(f"{phase_label.capitalize()} benchmark run failed: {exc}")
        raise typer.Exit(1)


@app.command(name="run")
def run_benchmark(
    questions: Optional[str] = typer.Option(
        None, "--questions", "-q",
        help="Path to questions YAML file. Defaults to benchmarks/questions.yaml"
    ),
    provider: Optional[str] = typer.Option(
        None, "--provider", "-p",
        help="Force provider override ('google', 'azure', or 'local')."
    ),
    connection: Optional[str] = typer.Option(
        None, "--connection", "-c",
        help="Target named database connection for benchmark execution."
    ),
    db_url: Optional[str] = typer.Option(
        None, "--db-url",
        help="Explicit database URL override for benchmark execution."
    ),
    export_path: Optional[str] = typer.Option(
        None, "--export", "-e",
        help="Export the markdown report to a file path."
    ),
):
    """
    Run the SQL compilation benchmark suite.
    """
    print_header("TESHQ BENCHMARK HARNESS", level=1)
    _validate_bench_provider(provider)

    abs_questions_path = os.path.abspath(questions or os.path.join("benchmarks", "questions.yaml"))
    target_db_url = _resolve_bench_target(connection, db_url)

    with status("Executing benchmark suite...", success_message="Benchmark run completed."):
        results = _run_benchmark_suite(abs_questions_path, target_db_url, provider, connection, "SQL")

    total, exec_matches, exact_matches, errors, avg_latency = _compute_bench_stats(results)
    if total == 0:
        warning("No benchmark questions loaded.")
        print_footer()
        return

    typer.echo("")
    typer.secho("📊 Summary Results:", bold=True)

    exec_match_pct = (exec_matches / total) * 100
    color = "green" if exec_match_pct >= 80 else "yellow" if exec_match_pct >= 50 else "red"

    typer.secho(f"  • Execution Match:  {exec_matches}/{total} ({exec_match_pct:.1f}%)", fg=color, bold=True)
    typer.echo(f"  • Exact SQL Match:  {exact_matches}/{total} ({(exact_matches / total) * 100:.1f}%)")
    typer.echo(f"  • Database Errors:  {errors}/{total} ({(errors / total) * 100:.1f}%)")
    typer.echo(f"  • Avg Latency:      {avg_latency:.2f} ms")

    report = BenchmarkRunner.generate_report(results)

    if export_path:
        try:
            abs_export_path = os.path.abspath(export_path)
            os.makedirs(os.path.dirname(abs_export_path), exist_ok=True)
            with open(abs_export_path, "w", encoding="utf-8") as fh:
                fh.write(report)
            try:
                os.chmod(abs_export_path, 0o600)
            except OSError:
                pass
            success(f"Report exported to: {abs_export_path}")
        except Exception as exc:
            warning(f"Failed to export report: {exc}")

    typer.echo("")
    typer.secho("📝 Detailed Results Report:", bold=True)
    typer.echo("--------------------------------------------------------------------------------")
    typer.echo(report)
    typer.echo("--------------------------------------------------------------------------------")

    print_footer()


def _compute_bench_stats(results: list) -> tuple:
    """Compute (total, exec_matches, exact_matches, errors, avg_latency_ms) for benchmark results."""
    total = len(results)
    exec_ok = sum(1 for r in results if r.execution_match)
    exact_ok = sum(1 for r in results if r.exact_match)
    errors = sum(1 for r in results if r.execution_error is not None)
    avg_lat = (sum(r.latency_ms for r in results) / total) if total else 0.0
    return total, exec_ok, exact_ok, errors, avg_lat


def _detect_local_and_cloud_backends(s) -> tuple:
    """Return ``(local_ready, local_skip_reason, cloud_provider)``."""
    from teshq.core.inference import is_llama_cpp_installed

    local_ready = is_llama_cpp_installed()
    local_skip_reason = (
        "" if local_ready else "llama-cpp-python is not installed. Run: pip install teshq\\[local]"
    )

    if s.azure_openai_api_key:
        cloud_provider = "azure"
    else:
        cloud_provider = "google"
        if not s.gemini_api_key:
            warning("Cloud API key not configured. Cloud run might fail.")
    return local_ready, local_skip_reason, cloud_provider


def _print_benchmark_comparison_table(local_results: list, cloud_results: list) -> None:
    """Render side-by-side markdown comparison metrics for local vs cloud benchmarks."""
    c_total, c_exec, c_exact, c_err, c_lat = _compute_bench_stats(cloud_results)
    if c_total == 0:
        return

    typer.echo("")
    typer.secho("📊 Comparison Metrics:", bold=True)
    typer.echo("| Metric | Local Backend | Cloud Backend |")
    typer.echo("| :--- | :---: | :---: |")

    if local_results:
        l_total, l_exec, l_exact, l_err, l_lat = _compute_bench_stats(local_results)
        l_exec_col = f"{l_exec / l_total * 100:.1f}% ({l_exec}/{l_total})"
        l_exact_col = f"{l_exact / l_total * 100:.1f}% ({l_exact}/{l_total})"
        l_err_col = f"{l_err}/{l_total}"
        l_lat_col = f"{l_lat:.2f} ms"
    else:
        l_exec_col = l_exact_col = l_err_col = l_lat_col = "⏭ Skipped"

    typer.echo(f"| **Execution Match %** | {l_exec_col} | {c_exec / c_total * 100:.1f}% ({c_exec}/{c_total}) |")
    typer.echo(f"| **Exact SQL Match %** | {l_exact_col} | {c_exact / c_total * 100:.1f}% ({c_exact}/{c_total}) |")
    typer.echo(f"| **Database Errors**   | {l_err_col} | {c_err}/{c_total} |")
    typer.echo(f"| **Avg Latency (ms)**  | {l_lat_col} | {c_lat:.2f} ms |")


@app.command(name="compare")
def compare_benchmarks(
    questions: Optional[str] = typer.Option(
        None, "--questions", "-q",
        help="Path to questions YAML file."
    ),
    connection: Optional[str] = typer.Option(
        None, "--connection", "-c",
        help="Target named database connection for benchmark comparison."
    ),
    db_url: Optional[str] = typer.Option(
        None, "--db-url",
        help="Explicit database URL override for benchmark comparison."
    ),
):
    """
    Compare local vs cloud backend accuracy and speed side-by-side.
    """
    print_header("TESHQ BENCHMARK COMPARISON", level=1)
    abs_questions_path = os.path.abspath(questions or os.path.join("benchmarks", "questions.yaml"))
    target_db_url = _resolve_bench_target(connection, db_url)
    local_ready, local_skip_reason, cloud_provider = _detect_local_and_cloud_backends(get_settings())

    local_results = []
    if local_ready:
        with status("Running local benchmarks...", success_message="Local benchmarks complete."):
            try:
                local_results = BenchmarkRunner(
                    abs_questions_path, db_url=target_db_url, provider="local", connection_name=connection
                ).run()
            except Exception as exc:
                error(f"Local benchmark failed: {exc}")
    else:
        warning(f"Local backend skipped: {local_skip_reason}")
        tip("Configure local models with: teshq config --local")

    with status(f"Running cloud benchmarks ({cloud_provider.upper()})...", success_message="Cloud benchmarks complete."):
        cloud_results = _run_benchmark_suite(abs_questions_path, target_db_url, cloud_provider, connection, "cloud")

    if not cloud_results:
        error("No benchmark items loaded.")
        raise typer.Exit(1)

    _print_benchmark_comparison_table(local_results, cloud_results)
    print_footer()
