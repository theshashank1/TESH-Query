from __future__ import annotations

import time
from typing import TYPE_CHECKING, List, Optional
import warnings
from pathlib import Path

import typer
from sqlalchemy.exc import SQLAlchemyError

if TYPE_CHECKING:
    import pandas as pd

from teshq.cli.logging import CLILogger
from teshq.cli.ui import (
    Colors, error, handle_error, info, print_metrics,
    print_sql_card, status, success, tip, warning,
)
from teshq.config.loader import get_database_url as get_db_url
from teshq.config.paths import get_schema_path
from teshq.core.engine import TeshEngine
from teshq.core.exceptions import TeshqConfigurationError
from teshq.core.query import execute_sql_query
from teshq.core.validation import CLIValidator, ValidationError
from teshq.telemetry.events import track_command, track_error, track_feature
from teshq.utils.output import QueryResult
from teshq.utils.save import resolve_output_path, save_to_csv, save_to_excel, save_to_parquet, save_to_sqlite

# Suppress annoying Pydantic/LangChain warnings that interfere with the rich console UI
warnings.filterwarnings("ignore", category=UserWarning)

app = typer.Typer()


# Schema path constants - resolved lazily at runtime by TeshEngine
# (kept for --schema-preview feature only)
def _get_schema_path(filename: str):
    """Lazily resolve schema path to avoid import-time failures."""
    return get_schema_path(filename)


def save_results(
    df: pd.DataFrame,
    csv_path: str = None,
    excel_path: str = None,
    sqlite_path: str = None,
    parquet_path: str = None,
    sqlite_table: str = "results",
    query_text: str = None,
) -> dict:
    """Saves the query results to the specified formats.

    Returns a dict mapping format names to their resolved display paths.
    """
    saved = {}
    if csv_path:
        resolved, display = resolve_output_path(query_text=query_text, ext="csv", custom_path=csv_path)
        resolved_str = str(resolved)
        if not resolved_str.endswith(".csv"):
            resolved_str += ".csv"
        save_to_csv(df, resolved_str)
        saved["csv"] = display
    if excel_path:
        resolved, display = resolve_output_path(query_text=query_text, ext="xlsx", custom_path=excel_path)
        resolved_str = str(resolved)
        if not resolved_str.endswith((".xlsx", ".xls")):
            resolved_str += ".xlsx"
        save_to_excel(df, resolved_str)
        saved["excel"] = display
    if sqlite_path:
        resolved, display = resolve_output_path(query_text=query_text, ext="db", custom_path=sqlite_path)
        resolved_str = str(resolved)
        if not resolved_str.endswith((".db", ".sqlite", ".sqlite3")):
            resolved_str += ".db"
        save_to_sqlite(df, resolved_str, sqlite_table)
        saved["sqlite"] = display
    if parquet_path:
        resolved, display = resolve_output_path(query_text=query_text, ext="parquet", custom_path=parquet_path)
        resolved_str = str(resolved)
        if not resolved_str.endswith((".parquet", ".pq")):
            resolved_str += ".parquet"
        save_to_parquet(df, resolved_str)
        saved["parquet"] = display
    return saved


PANEL_EXPORT = "📤 Export & Output Files"
PANEL_EXECUTION = "⚡ Execution & Query Controls"
PANEL_ROUTING = "🤖 Model & Inference Routing"
PANEL_DIAGNOSTICS = "⚙️ Diagnostics & Logging"


def _make_progress_callback(status_obj):
    """Build a progress callback that updates a Rich status spinner safely."""
    def _on_progress(_idx, name, detail=None):
        detail_str = f" [dim italic]({detail})[/dim italic]" if detail else ""
        msg = f"[{Colors.PRIMARY}]{name}[/{Colors.PRIMARY}]{detail_str}"
        if hasattr(status_obj, "update"):
            status_obj.update(msg)

    return _on_progress


def _resolve_target_execution_url(engine: TeshEngine, connection: Optional[str], fallback_url: Optional[str]) -> str:
    """Resolve the effective database URL for executing confirmed SQL."""
    if connection:
        from teshq.core.connection import connection_manager
        return connection_manager.get_named_connection(connection).db_url
    return getattr(engine, "db_url", None) or getattr(engine, "_db_url", None) or fallback_url or ""


def _print_schema_previews(
    target_names: List[str],
    natural_language_request: str,
    provider_override: Optional[str],
) -> None:
    """Print compressed schema previews for one or multiple target connections."""
    from rich.console import Console

    rich_console = Console()
    if len(target_names) <= 1:
        single_conn = target_names[0] if target_names else None
        engine = TeshEngine(provider=provider_override, connection_name=single_conn)
        preview = engine.get_schema_preview(natural_language_request, connection=single_conn)
        info("📋 Compressed schema sent to LLM:")
        rich_console.print(preview)
        return

    engine = TeshEngine(provider=provider_override, connection_name=target_names[0])
    info(f"📋 Compressed schemas across {len(target_names)} connections:")
    for name in target_names:
        preview = engine.get_schema_preview(natural_language_request, connection=name)
        rich_console.print(f"\n[bold {Colors.PRIMARY}]── Connection: {name} ──[/bold {Colors.PRIMARY}]")
        rich_console.print(preview)


def _run_cross_database_query(
    natural_language_request: str,
    effective_request: str,
    target_names: List[str],
    provider_override: Optional[str],
    join_keys: Optional[List[str]],
    join_type: str,
    limit: Optional[int],
    dry_run: bool,
    confirm_run: bool,
    explain: bool,
    full_schema: bool,
) -> QueryResult:
    """Synthesize and execute a federated cross-database query across multiple connections."""
    from teshq.core.connection import connection_manager
    from teshq.core.federation import CrossDatabaseOrchestrator

    with status("Initializing multi-database federation engine..."):
        engine = TeshEngine(db_url=None, provider=provider_override, connection_name=target_names[0])

    orchestrator = CrossDatabaseOrchestrator(connection_manager)
    status_label = f"Planning federated SQL across {len(target_names)} databases..."
    with status(status_label) as st:
        plan = orchestrator.synthesize_plan(
            nl_query=effective_request,
            engine=engine,
            target_connections=target_names,
            join_keys=join_keys,
            join_type=join_type,
            full_schema=full_schema,
            on_progress=_make_progress_callback(st),
        )

    for sq in plan.subqueries:
        conn_obj = connection_manager.get_named_connection(sq.database)
        dialect_str = getattr(conn_obj.dialect, "value", conn_obj.dialect) or "SQL"
        print_sql_card(sq.sql, dialect=str(dialect_str), parameters=sq.parameters, title=f"SQL ({sq.database})")

    if explain:
        info(
            f"📊 Federation Plan:\n  Connections: {', '.join(target_names)}\n"
            f"  Join Keys: {plan.join_keys or ['(concat/summary)']}\n"
            f"  Join Type: {plan.join_type}"
        )

    if dry_run:
        success("Federated SQL generated. Dry-run complete — queries were NOT executed.")
        raise typer.Exit(code=0)

    if confirm_run:
        from rich.prompt import Confirm
        try:
            prompt_msg = (
                f"[bold {Colors.WARNING}]Execute federated query across "
                f"{len(plan.subqueries)} databases?[/bold {Colors.WARNING}]"
            )
            should_run = Confirm.ask(prompt_msg, default=True)
        except KeyboardInterrupt:
            warning("\nExecution cancelled.")
            raise typer.Exit(code=0)
        if not should_run:
            warning("Execution cancelled by user.")
            raise typer.Exit(code=0)

    with status(f"Executing subqueries across {', '.join(target_names)}..."):
        fed_res = orchestrator.execute_plan(plan, dry_run=False)

    if not fed_res.success:
        raise RuntimeError(fed_res.error or "Cross-database execution failed.")
    if fed_res.partial_failure and fed_res.error:
        warning(f"Partial execution warning: {fed_res.error}")

    rows = fed_res.rows[: int(limit)] if limit is not None else fed_res.rows
    combined_sql = "\n\n".join(f"-- [{sq.database}]\n{sq.sql}" for sq in plan.subqueries)
    result = QueryResult(
        results=rows,
        query=combined_sql,
        parameters={},
        natural_language_query=natural_language_request,
    )
    result.print_query_table()
    print_metrics(
        plan_latency_ms=0,
        sql_latency_ms=0,
        exec_latency_ms=fed_res.total_latency_ms,
        total_tokens=0,
        cost_estimate_usd=0.0,
        row_count=len(result),
    )
    return result


def _persist_query_outputs(
    result: QueryResult,
    save_csv: Optional[str],
    save_excel: Optional[str],
    save_sqlite: Optional[str],
    save_parquet: Optional[str],
    natural_language_request: str,
    cli_logger: CLILogger,
    logging_active: bool,
) -> None:
    """Save QueryResult rows to requested export formats and log artifact sizes."""
    if result is None or not any([save_csv, save_excel, save_sqlite, save_parquet]):
        return
    if len(result) == 0:
        warning("⚠️  Query returned 0 rows — saving empty result set.")
    saved_paths = save_results(
        result.dataframe, save_csv, save_excel, save_sqlite, save_parquet,
        query_text=natural_language_request,
    )
    for fmt_key in ("csv", "excel", "sqlite", "parquet"):
        if fmt_key in saved_paths:
            track_feature(f"save_{fmt_key}")
    for fmt_key, display in saved_paths.items():
        success(f"  Saved {fmt_key.upper()} → {display}")
    if logging_active:
        for fmt_key, display in saved_paths.items():
            try:
                file_size = Path(display).stat().st_size if Path(display).exists() else None
                cli_logger.log_file_operation(f"Save {fmt_key.upper()}", display, True, file_size)
            except Exception:
                cli_logger.log_file_operation(f"Save {fmt_key.upper()}", display, False)


def _resolve_nl_request_input(natural_language_request: Optional[str]) -> str:
    """Return NL request or prompt interactively when running attached to a TTY."""
    import sys
    from teshq.utils.ui import prompt

    if natural_language_request:
        return natural_language_request
    if not sys.stdin.isatty():
        error("Missing argument 'NATURAL_LANGUAGE_REQUEST'.")
        tip("Usage: teshq query \"your question\"")
        raise typer.Exit(1)
    try:
        entered = prompt("What would you like to know from your database?")
    except (KeyboardInterrupt, typer.Abort):
        raise typer.Exit(0)
    if not entered or not entered.strip():
        tip("No query provided. Run 'teshq query \"your question\"' or 'teshq ui' for interactive mode.")
        raise typer.Exit(0)
    return entered


def _resolve_provider_override(local: bool, cloud: bool) -> Optional[str]:
    """Resolve optional --local / --cloud routing override after mutual-exclusion check."""
    if local and cloud:
        error("Cannot use both --local and --cloud simultaneously.")
        raise typer.Exit(1)
    if local:
        return "local"
    if not cloud:
        return None
    from teshq.config.loader import get_settings
    s = get_settings()
    return "azure" if s.azure_openai_api_key and s.llm_provider.lower() == "azure" else "google"


def _resolve_query_connections(
    connection: Optional[List[str]],
    all_connections: bool,
    join_type: str,
    join_on: Optional[str],
) -> tuple:
    """Resolve target named connections and normalized federation join options."""
    from teshq.core.connection import parse_connection_names

    try:
        target_names = parse_connection_names(connection, all_connections=all_connections)
    except KeyError as exc:
        handle_error(
            exc,
            "Connection Error",
            suggest_action="Add a connection with 'teshq db connection add <name> <db_url>'",
        )
        raise typer.Exit(1)

    normalized_join_type = (join_type or "outer").strip().lower()
    if normalized_join_type not in ("outer", "inner", "left", "full"):
        error(f"Invalid --join-type '{join_type}'. Choose: outer, inner, or left.")
        raise typer.Exit(1)
    parsed_join_keys = [k.strip() for k in join_on.split(",") if k.strip()] if join_on else None
    return target_names, normalized_join_type, parsed_join_keys


def _validate_nl_and_save_paths(
    natural_language_request: str,
    save_options: list,
    cli_logger: CLILogger,
    logging_active: bool,
) -> None:
    """Validate natural-language input and requested export paths."""
    is_valid, validation_message = CLIValidator.validate_natural_language_query(natural_language_request)
    if not is_valid:
        if logging_active:
            cli_logger.log_error("Query validation failed", validation_message)
        handle_error(
            ValidationError(validation_message, "natural_language_query"),
            "Query Validation",
            suggest_action="Please provide a valid natural language query (3-1000 characters)",
        )
        raise typer.Exit(1)

    for save_path, format_type, default_ext in save_options:
        if not save_path:
            continue
        path_to_validate = save_path if Path(save_path).suffix else f"{save_path}{default_ext}"
        ok, msg = CLIValidator.validate_save_path(path_to_validate, format_type)
        if not ok:
            if logging_active:
                cli_logger.log_error(f"Save path validation failed for {format_type}", msg)
            handle_error(
                ValidationError(msg, f"save_{format_type}"),
                "Save Path Validation",
                suggest_action=f"Please provide a valid {format_type} file path",
            )
            raise typer.Exit(1)


def _execute_confirmed_single_query(
    engine: TeshEngine,
    effective_request: str,
    single_conn: Optional[str],
    db_url_val: Optional[str],
    dialect_name: str,
    full_schema: bool,
):
    """Synthesize SQL first, display card, confirm with user, and run exact confirmed SQL."""
    from rich.prompt import Confirm

    with status("Synthesizing SQL query...") as s:
        engine_result = engine.query(
            effective_request,
            connection=single_conn,
            dry_run=True,
            full_schema=full_schema,
            on_progress=_make_progress_callback(s),
        )
    sql_query, parameters = engine_result.sql, engine_result.parameters
    print_sql_card(sql_query, dialect=dialect_name, parameters=parameters, title="SQL")
    try:
        should_run = Confirm.ask(
            f"[bold {Colors.WARNING}]Execute this query against your database?[/bold {Colors.WARNING}]",
            default=True,
        )
    except KeyboardInterrupt:
        warning("\nExecution cancelled.")
        raise typer.Exit(code=0)
    if not should_run:
        warning("Execution cancelled by user.")
        raise typer.Exit(code=0)

    target_url = _resolve_target_execution_url(engine, single_conn, db_url_val)
    with status("Executing query against database..."):
        exec_t0 = time.time()
        engine_result.rows = execute_sql_query(
            db_url=target_url,
            query=sql_query,
            parameters=parameters or {},
            engine_name=single_conn or "default",
        )
        engine_result.exec_latency_ms = int((time.time() - exec_t0) * 1000)
        engine_result.dry_run = False
    return engine_result


def _run_single_db_nl_query(
    natural_language_request: str,
    effective_request: str,
    single_conn: Optional[str],
    provider_override: Optional[str],
    full_schema: bool,
    dry_run: bool,
    confirm_run: bool,
    limit: Optional[int],
    explain: bool,
    save_csv: Optional[str],
    save_excel: Optional[str],
    save_sqlite: Optional[str],
    save_parquet: Optional[str],
    cli_logger: CLILogger,
    logging_active: bool,
) -> int:
    """Execute single-connection NL-to-SQL flow and display/save outputs."""
    with status("Initializing TESH Engine..."):
        db_url_val = None if single_conn else get_db_url()
        engine = TeshEngine(db_url=db_url_val, provider=provider_override, connection_name=single_conn)

    dialect_name = getattr(engine, "_dialect", "SQL") or "SQL"
    if single_conn:
        try:
            from teshq.core.connection import connection_manager
            dialect_name = connection_manager.get_named_connection(single_conn).dialect or dialect_name
        except Exception:
            pass

    if confirm_run and not dry_run:
        engine_result = _execute_confirmed_single_query(
            engine, effective_request, single_conn, db_url_val, dialect_name, full_schema
        )
    else:
        effective_db = getattr(engine, "_db_url", None) or db_url_val
        db_display = single_conn or (effective_db.split("@")[-1] if effective_db and "@" in effective_db else "database")
        status_msg = "Synthesizing SQL (dry-run)..." if dry_run else f"Processing query on {db_display}..."
        with status(status_msg) as s:
            engine_result = engine.query(
                effective_request,
                connection=single_conn,
                dry_run=dry_run,
                full_schema=full_schema,
                on_progress=_make_progress_callback(s),
            )
        print_sql_card(engine_result.sql, dialect=dialect_name, parameters=engine_result.parameters, title="SQL")

    sql_query, parameters = engine_result.sql, engine_result.parameters
    if limit is not None and not dry_run and engine_result.rows:
        engine_result.rows = engine_result.rows[: int(limit)]

    if dry_run:
        success("SQL generated. Dry-run complete — query was NOT executed.")
        if explain and engine_result.plan:
            info(
                f"📊 Explain:\n  Tables: {engine_result.plan.tables}\n"
                f"  Filters: {engine_result.plan.filters}\n  SQL: {sql_query}\n  Parameters: {parameters}"
            )
        raise typer.Exit(code=0)

    result = QueryResult(
        results=engine_result.rows,
        query=sql_query,
        parameters=parameters,
        natural_language_query=natural_language_request,
    )
    if explain:
        info(f"📊 Explain:\n  SQL: {sql_query}\n  Parameters: {parameters}")

    result.print_query_table()
    print_metrics(
        plan_latency_ms=engine_result.plan_latency_ms,
        sql_latency_ms=engine_result.sql_latency_ms,
        exec_latency_ms=engine_result.exec_latency_ms,
        total_tokens=engine_result.total_tokens,
        cost_estimate_usd=engine_result.cost_estimate_usd,
        row_count=len(result),
    )
    if logging_active:
        cli_logger.log_query_execution(
            query=sql_query,
            parameters=parameters,
            row_count=len(result),
            execution_time_ms=engine_result.exec_latency_ms,
        )
    _persist_query_outputs(
        result, save_csv, save_excel, save_sqlite, save_parquet,
        natural_language_request, cli_logger, logging_active,
    )
    return len(result) if result else 0


_QUERY_ERROR_SPECS = (
    (KeyError, "Connection Error", "Check available names with: teshq db connection list", False),
    (ValidationError, "Validation error", "Check your query text and save paths.", False),
    (SQLAlchemyError, "Database error", "Check your database connection and query syntax.", False),
    (
        ImportError,
        "Missing Dependencies",
        "To use the local GGUF backend, you must install the optional dependencies. Run: pip install teshq[local]",
        False,
    ),
    (
        TeshqConfigurationError,
        "Configuration Error",
        "Ensure your DATABASE_URL and other required settings are properly configured.",
        False,
    ),
)


def _handle_nl_query_error(
    exc: Exception,
    logging_active: bool,
    cli_logger: CLILogger,
    start_time: float,
) -> None:
    """Record telemetry/logs and render structured CLI error details consistently."""
    err_name = type(exc).__name__
    track_error("query", err_name)
    if logging_active:
        cli_logger.log_command_end(False, time.time() - start_time, error=str(exc), error_type=err_name)

    if isinstance(exc, FileNotFoundError):
        if "Local GGUF model not found" in str(exc):
            handle_error(
                exc,
                "Local model not found",
                suggest_action="Run 'teshq model pull' first, or configure a valid path.",
            )
        else:
            handle_error(
                exc,
                "Schema file not found",
                suggest_action=(
                    "Run 'teshq introspect' first, or ensure the schema file exists at "
                    "~/.teshq/schema/schema.txt"
                ),
            )
        return

    for exc_type, title, suggest_action, show_tb in _QUERY_ERROR_SPECS:
        if isinstance(exc, exc_type):
            handle_error(exc, title, suggest_action=suggest_action, show_traceback=show_tb)
            return

    handle_error(
        exc,
        "Query processing error",
        show_traceback=True,
        suggest_action="Please check your input and try again.",
    )


def _execute_nl_query_pipeline(
    natural_language_request: str,
    target_names: List[str],
    provider_override: Optional[str],
    normalized_join_type: str,
    parsed_join_keys: Optional[List[str]],
    limit: Optional[int],
    dry_run: bool,
    confirm_run: bool,
    explain: bool,
    full_schema: bool,
    save_csv: Optional[str],
    save_excel: Optional[str],
    save_sqlite: Optional[str],
    save_parquet: Optional[str],
    cli_logger: CLILogger,
    logging_active: bool,
) -> int:
    """Validate inputs and dispatch either single-DB or cross-DB NL query execution."""
    save_options = [
        (save_csv, "csv", ".csv"),
        (save_excel, "excel", ".xlsx"),
        (save_sqlite, "sqlite", ".db"),
        (save_parquet, "parquet", ".parquet"),
    ]
    _validate_nl_and_save_paths(natural_language_request, save_options, cli_logger, logging_active)
    effective_request = (
        f"{natural_language_request} (Limit results to at most {int(limit)} rows)"
        if limit is not None
        else natural_language_request
    )
    if len(target_names) >= 2:
        result = _run_cross_database_query(
            natural_language_request=natural_language_request,
            effective_request=effective_request,
            target_names=target_names,
            provider_override=provider_override,
            join_keys=parsed_join_keys,
            join_type=normalized_join_type,
            limit=limit,
            dry_run=dry_run,
            confirm_run=confirm_run,
            explain=explain,
            full_schema=full_schema,
        )
        _persist_query_outputs(
            result, save_csv, save_excel, save_sqlite, save_parquet,
            natural_language_request, cli_logger, logging_active,
        )
        return len(result)

    return _run_single_db_nl_query(
        natural_language_request,
        effective_request,
        target_names[0] if target_names else None,
        provider_override,
        full_schema,
        dry_run,
        confirm_run,
        limit,
        explain,
        save_csv,
        save_excel,
        save_sqlite,
        save_parquet,
        cli_logger,
        logging_active,
    )


def _run_pre_execution_checks(
    schema_preview: bool,
    limit: Optional[int],
    target_names: List[Optional[str]],
    natural_language_request: str,
    provider_override: Optional[str],
) -> None:
    """Handle early --schema-preview exit and --limit validation before execution."""
    if schema_preview:
        try:
            _print_schema_previews(target_names, natural_language_request, provider_override)
        except Exception as exc:
            handle_error(exc, "Schema Preview", show_traceback=True)
            raise typer.Exit(code=1)
        raise typer.Exit(code=0)

    if limit is not None and limit < 1:
        handle_error(
            ValidationError("Row limit must be at least 1.", "limit"),
            "Parameter Validation",
            suggest_action="Provide a positive integer for --limit / -n.",
        )
        raise typer.Exit(1)


@app.command(
    name="query",
    help="Run a natural language query against your database.",
)
def process_nl_query(
    natural_language_request: str = typer.Argument(
        None,
        help="What you want to know, in plain English. (Prompts interactively if omitted)",
    ),
    save_csv: str = typer.Option(
        None, "--save-csv", metavar="FILE",
        help="Save results to CSV [default: .teshq/outputs/<query_slug>_<timestamp>.csv]",
        rich_help_panel=PANEL_EXPORT,
    ),
    save_excel: str = typer.Option(
        None, "--save-excel", metavar="FILE",
        help="Save results to an Excel spreadsheet (.xlsx)",
        rich_help_panel=PANEL_EXPORT,
    ),
    save_sqlite: str = typer.Option(
        None, "--save-sqlite", metavar="FILE",
        help="Save results to a SQLite database file",
        rich_help_panel=PANEL_EXPORT,
    ),
    save_parquet: str = typer.Option(
        None, "--save-parquet", metavar="FILE",
        help="Save results to a Parquet file (.parquet)",
        rich_help_panel=PANEL_EXPORT,
    ),
    limit: int = typer.Option(
        None, "--limit", "-n", metavar="N",
        help="Limit results to N rows (adds LIMIT to SQL)",
        rich_help_panel=PANEL_EXECUTION,
    ),
    confirm_run: bool = typer.Option(
        False, "--confirm", "-i",
        help="Interactively review and confirm generated SQL before running it",
        rich_help_panel=PANEL_EXECUTION,
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run",
        help="Generate and validate SQL without executing it against the database",
        rich_help_panel=PANEL_EXECUTION,
    ),
    explain: bool = typer.Option(
        False, "--explain",
        help="Print the query plan, selected tables, generated SQL, and execution time",
        rich_help_panel=PANEL_EXECUTION,
    ),
    schema_preview: bool = typer.Option(
        False, "--schema-preview",
        help="Print the compressed schema that will be sent to the LLM, then exit",
        rich_help_panel=PANEL_EXECUTION,
    ),
    full_schema: bool = typer.Option(
        False, "--full-schema",
        help="Use full schema (schema_full.txt) with row counts and indexes",
        rich_help_panel=PANEL_EXECUTION,
    ),
    local: bool = typer.Option(
        False, "--local",
        help="Force local GGUF model inference",
        rich_help_panel=PANEL_ROUTING,
    ),
    cloud: bool = typer.Option(
        False, "--cloud",
        help="Force cloud model inference (Gemini or Azure OpenAI)",
        rich_help_panel=PANEL_ROUTING,
    ),
    connection: Optional[List[str]] = typer.Option(
        None, "--connection", "-c", metavar="NAME",
        help="Target named database connection(s). Repeat -c or pass comma-separated names for cross-DB queries.",
        rich_help_panel=PANEL_EXECUTION,
    ),
    all_connections: bool = typer.Option(
        False, "--all-connections",
        help="Query and federate across all configured named connections.",
        rich_help_panel=PANEL_EXECUTION,
    ),
    join_on: Optional[str] = typer.Option(
        None, "--join-on", metavar="COLS",
        help="Join key column(s) for cross-database federation (comma-separated).",
        rich_help_panel=PANEL_EXECUTION,
    ),
    join_type: str = typer.Option(
        "outer", "--join-type", metavar="TYPE",
        help="Join method for cross-database results: outer, inner, left.",
        rich_help_panel=PANEL_EXECUTION,
    ),
    verbose: bool = typer.Option(
        None, "--verbose",
        help="Write detailed logs to ~/.teshq/logs/",
        rich_help_panel=PANEL_DIAGNOSTICS,
    ),
):
    """
    Convert a natural-language question into SQL and execute it.

    Beginners:
      • Run 'teshq query' for an interactive prompt.
      • Run 'teshq query -i "your question"' to review SQL before execution.

    Power Users & Scripting:
      • Pass direct questions and output flags:
        teshq query "top 10 customers by revenue" --save-csv top10.csv
        teshq query "orders placed last month" --dry-run
    """
    natural_language_request = _resolve_nl_request_input(natural_language_request)
    cli_logger = CLILogger("query")
    logging_active = cli_logger.setup_file_logging(verbose)

    provider_override = _resolve_provider_override(local, cloud)
    track_command(
        "query",
        save_csv=bool(save_csv),
        save_excel=bool(save_excel),
        save_sqlite=bool(save_sqlite),
        local=local,
    )
    target_names, normalized_join_type, parsed_join_keys = _resolve_query_connections(
        connection, all_connections, join_type, join_on
    )
    _run_pre_execution_checks(schema_preview, limit, target_names, natural_language_request, provider_override)

    start_time = time.time()
    try:
        if logging_active:
            cli_logger.log_command_start({
                "natural_language_request": natural_language_request,
                "save_csv": save_csv,
                "save_excel": save_excel,
                "save_sqlite": save_sqlite,
                "save_parquet": save_parquet,
                "connection": connection,
                "all_connections": all_connections,
                "join_on": join_on,
                "join_type": join_type,
                "dry_run": dry_run,
                "limit": limit,
                "local": local,
                "cloud": cloud,
                "verbose": verbose,
            })

        row_count = _execute_nl_query_pipeline(
            natural_language_request,
            target_names,
            provider_override,
            normalized_join_type,
            parsed_join_keys,
            limit,
            dry_run,
            confirm_run,
            explain,
            full_schema,
            save_csv,
            save_excel,
            save_sqlite,
            save_parquet,
            cli_logger,
            logging_active,
        )
        if logging_active:
            cli_logger.log_command_end(True, time.time() - start_time, row_count=row_count)
    except typer.Exit:
        raise
    except KeyboardInterrupt:
        warning("\nQuery cancelled.")
        raise typer.Exit(0)
    except Exception as exc:
        _handle_nl_query_error(exc, logging_active, cli_logger, start_time)
        raise typer.Exit(1)
    finally:
        if logging_active:
            cli_logger.cleanup()
