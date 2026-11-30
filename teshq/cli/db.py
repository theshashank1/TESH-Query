import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import typer
from dotenv import load_dotenv
from sqlalchemy.engine import make_url

from teshq.cli.config import _format_remote_db_uri
from teshq.cli.logging import CLILogger
from teshq.cli.ui import (
    error,
    handle_error,
    info,
    print_header,
    print_results_table,
    status,
    success,
    tip,
    warning,
)
from teshq.cli.ui.theme import ROUNDED_BOX, Colors, Icons, console
from teshq.config.loader import get_database_url as get_configured_database_url
from teshq.config.paths import SCHEMA_DIR, get_db_schema_path
from teshq.core.connection import connection_manager, mask_database_url
from teshq.core.connectors import SQLiteConnector
from teshq.core.dialect import SQLDialect, detect_dialect
from teshq.core.introspect import introspect_db

app = typer.Typer(
    name="db",
    help="Manage database connections, schema introspection, and table previews.",
    invoke_without_command=True,
)
load_dotenv()

PANEL_DB = "🗄️ Database Connection"
PANEL_INTROSPECT = "🔍 Introspection Controls"
PANEL_PREVIEW = "📑 Preview Options"
PANEL_DIAGNOSTICS = "⚙️ Diagnostics"


def _format_display_path(path: Path) -> str:
    """Format a filesystem path compactly relative to $HOME when possible."""
    try:
        rel = path.relative_to(Path.home())
        return f"~/{rel}"
    except ValueError:
        return str(path)


def _format_target_status(db_url: str) -> Tuple[str, str, bool]:
    """Return (display_uri, status_markup, is_accessible) for a database URL."""
    try:
        url_obj = make_url(db_url)
        backend = (url_obj.get_backend_name() or "database").lower()
        if backend == "sqlite":
            masked, is_accessible = SQLiteConnector.inspect_display_status(db_url)
            badge = (
                f"[bold {Colors.SUCCESS}]● Connected[/bold {Colors.SUCCESS}]"
                if is_accessible
                else f"[bold {Colors.ERROR}]● File Not Found[/bold {Colors.ERROR}]"
            )
            return masked, badge, is_accessible
        masked = _format_remote_db_uri(url_obj, backend)
        return masked, f"[bold {Colors.SUCCESS}]● Connected[/bold {Colors.SUCCESS}]", True
    except Exception:
        return mask_database_url(db_url), f"[bold {Colors.WARNING}]● Configured[/bold {Colors.WARNING}]", True


def _resolve_introspect_target(
    db_url: Optional[str],
    connection: Optional[str],
) -> Tuple[str, str]:
    """Resolve the database URL and source description for introspection."""
    if connection and db_url:
        raise ValueError("Pass either --connection or --db-url, not both.")
    if connection:
        named = connection_manager.get_named_connection(connection)
        return named.db_url, f"connection '{connection}'"
    if db_url:
        resolved = db_url
        if "://" not in db_url and (os.path.exists(db_url) or db_url.endswith((".db", ".sqlite", ".sqlite3"))):
            resolved = SQLiteConnector.build_url(db_url)
        return resolved, "CLI --db-url"

    configured = get_configured_database_url()
    if configured:
        return configured, "configured DATABASE_URL"
    if connection_manager._connections:
        try:
            default_conn = connection_manager.get_named_connection(None)
            return default_conn.db_url, f"default connection '{default_conn.name}'"
        except Exception:
            pass
    raise ValueError("No database URL configured. Run 'teshq config --db' or pass '--db-url' / '--connection'.")


def _render_introspection_tables(tables: Dict[str, Any]) -> None:
    """Render a compact summary table of introspected database tables."""
    from rich.table import Table

    max_rows = 25
    table = Table(
        box=ROUNDED_BOX,
        border_style=Colors.BORDER_DEFAULT,
        header_style=f"bold {Colors.PRIMARY}",
        padding=(0, 1),
        expand=False,
    )
    table.add_column("Table", style=f"bold {Colors.TEXT_PRIMARY}")
    table.add_column("Cols", justify="right", style=Colors.PRIMARY)
    table.add_column("PKs", justify="right", style=Colors.TEXT_SECONDARY)
    table.add_column("FKs", justify="right", style=Colors.AI_ACCENT)
    table.add_column("Rows", justify="right", style=Colors.TEXT_MUTED)

    sorted_names = sorted(tables.keys())
    for name in sorted_names[:max_rows]:
        meta = tables[name]
        row_val = meta.get("row_count", "Unknown")
        row_str = f"{row_val:,}" if isinstance(row_val, int) else str(row_val)
        table.add_row(
            name,
            str(len(meta.get("columns", []))),
            str(len(meta.get("primary_keys", []))),
            str(len(meta.get("foreign_keys", []))),
            row_str,
        )

    console.print(table)
    if len(sorted_names) > max_rows:
        console.print(
            f"  [{Colors.TEXT_MUTED}]Showing first {max_rows} of {len(sorted_names)} tables "
            f"— run 'teshq db explore' for full tree[/{Colors.TEXT_MUTED}]"
        )


def _render_introspection_summary(
    result: Dict[str, Any],
    target_url: str,
    source_label: str,
    elapsed_ms: int,
    full_schema: bool,
) -> None:
    """Print detailed metrics, discovered tables table, and exact saved schema paths."""
    tables = result.get("tables", {})
    rels = result.get("relationships", {})
    explicit_count = len(rels.get("explicit", []))
    implicit_count = len(rels.get("implicit", []))
    total_cols = sum(len(meta.get("columns", [])) for meta in tables.values())
    dialect = result.get("dialect", str(detect_dialect(target_url)))
    display_url, _, _ = _format_target_status(target_url)

    console.print(
        f"  [{Colors.TEXT_TERTIARY}]Target:[/{Colors.TEXT_TERTIARY}]  "
        f"[{Colors.TEXT_PRIMARY}]{display_url}[/{Colors.TEXT_PRIMARY}] "
        f"[dim]({dialect} via {source_label})[/dim]"
    )

    if not tables:
        console.print()
        warning("No tables or views found in this database/schema.")
        return

    summary_line = (
        f"[bold {Colors.TEXT_PRIMARY}]{len(tables)}[/bold {Colors.TEXT_PRIMARY}] tables · "
        f"[{Colors.TEXT_SECONDARY}]{total_cols}[/{Colors.TEXT_SECONDARY}] columns · "
        f"[{Colors.TEXT_SECONDARY}]{explicit_count}[/{Colors.TEXT_SECONDARY}] explicit FKs · "
        f"[{Colors.TEXT_SECONDARY}]{implicit_count}[/{Colors.TEXT_SECONDARY}] implicit links · "
        f"[dim]{elapsed_ms}ms[/dim]"
    )
    console.print(f"  [{Colors.TEXT_TERTIARY}]Summary:[/{Colors.TEXT_TERTIARY}] {summary_line}\n")
    _render_introspection_tables(tables)
    console.print()
    console.print(_build_introspected_schema_tree(tables))
    implicit_rels = rels.get("implicit", [])
    if implicit_rels:
        console.print(f"\n  [{Colors.TEXT_TERTIARY}]Implicit Relationships:[/{Colors.TEXT_TERTIARY}]")
        for rel in implicit_rels[:15]:
            src = f"{rel.get('from_table', '')}.{rel.get('from_column', '')}"
            dst = f"{rel.get('to_table', '')}.{rel.get('to_column', '')}"
            console.print(f"    [{Colors.AI_ACCENT}]{Icons.link()}[/{Colors.AI_ACCENT}] {src} ➔ {dst}")
        if len(implicit_rels) > 15:
            console.print(f"    [{Colors.TEXT_MUTED}]... and {len(implicit_rels) - 15} more[/{Colors.TEXT_MUTED}]")
    console.print()

    schema_dir = get_db_schema_path(target_url).parent
    files_saved = "schema.txt, schema_full.txt, schema.json" if full_schema else "schema.txt, schema.json"
    info(f"Saved ({files_saved}) in {_format_display_path(schema_dir)}/")
    configured_url = get_configured_database_url()
    if configured_url:
        norm_cfg = (
            SQLiteConnector().normalize_url(configured_url)
            if detect_dialect(configured_url) == SQLDialect.SQLITE
            else configured_url
        )
        norm_tgt = (
            SQLiteConnector().normalize_url(target_url)
            if detect_dialect(target_url) == SQLDialect.SQLITE
            else target_url
        )
        if norm_cfg == norm_tgt:
            info(f"Updated default cache in {_format_display_path(SCHEMA_DIR)}/")
    tip("Run a natural language query with 'teshq query \"...\"'")


def display_db_dashboard() -> None:
    """Render a clean database connection and schema status HUD."""
    from rich.panel import Panel

    from teshq.core.schema_graph import SchemaGraph

    db_url = get_configured_database_url()
    if db_url:
        masked, db_status, _ = _format_target_status(db_url)
        db_detail = f"[{Colors.TEXT_PRIMARY}]{masked}[/{Colors.TEXT_PRIMARY}]"
    else:
        db_status = f"[bold {Colors.ERROR}]● Not Configured[/bold {Colors.ERROR}]"
        db_detail = f"[{Colors.TEXT_MUTED}]Run 'teshq config --db' to connect[/{Colors.TEXT_MUTED}]"

    try:
        graph = SchemaGraph.from_schema_file()
        tables = graph.get_all_tables()
        table_count = len(tables)
        if table_count > 0:
            schema_info = f"[bold {Colors.SUCCESS}]{table_count} tables[/bold {Colors.SUCCESS}] cached and ready"
        else:
            schema_info = f"[{Colors.WARNING}]No cached schema found (run 'teshq db introspect')[/{Colors.WARNING}]"
    except Exception:
        schema_info = f"[{Colors.WARNING}]No cached schema found (run 'teshq db introspect')[/{Colors.WARNING}]"

    named_conns = connection_manager.list_connections()
    if named_conns:
        named_info = f"[bold {Colors.SUCCESS}]{len(named_conns)} connection(s)[/bold {Colors.SUCCESS}] configured"
    else:
        named_info = f"[{Colors.TEXT_MUTED}]0 configured (use 'teshq db connection add')[/{Colors.TEXT_MUTED}]"

    p = Colors.PRIMARY
    sec = Colors.TEXT_SECONDARY
    tert = Colors.TEXT_TERTIARY
    cmd_conn = f"  [{p}]teshq db connection list[/{p}]   [{sec}]List configured named connections[/{sec}]"
    cmd_exp = f"  [{p}]teshq db explore[/{p}]           [{sec}]Display visual interactive schema tree[/{sec}]"
    cmd_int = f"  [{p}]teshq db introspect[/{p}]        [{sec}]Re-run schema introspection & relationships[/{sec}]"
    cmd_prv = f"  [{p}]teshq db preview <table-name>[/{p}]  [{sec}]Preview sample records from any table[/{sec}]"
    cmd_cfg = f"  [{p}]teshq config --db[/{p}]          [{sec}]Configure or switch database URL[/{sec}]"

    hud_text = (
        f"[{tert}]Connection Status:[/{tert}] {db_status}\n"
        f"[{tert}]Database URL:[/{tert}]      {db_detail}\n"
        f"[{tert}]Named Connections:[/{tert}] {named_info}\n"
        f"[{tert}]Introspected Schema:[/{tert}] {schema_info}\n\n"
        f"[{tert}]Available Commands:[/{tert}]\n"
        f"{cmd_conn}\n{cmd_exp}\n{cmd_int}\n{cmd_prv}\n{cmd_cfg}"
    )

    console.print(
        Panel(
            hud_text,
            title=f"[bold {Colors.PRIMARY}]{Icons.database()} Database Management HUD[/bold {Colors.PRIMARY}]",
            box=ROUNDED_BOX,
            border_style=Colors.BORDER_DEFAULT,
            expand=False,
        )
    )


@app.callback(invoke_without_command=True)
def db_default(ctx: typer.Context):
    """Database management and schema exploration HUD."""
    if ctx.invoked_subcommand is None:
        display_db_dashboard()


def _run_introspect_and_render(
    target_url: str,
    source_label: str,
    detect_relationships: bool,
    full_schema: bool,
    include_samples: bool,
    schema_name: Optional[str],
    as_json: bool,
    start_time: float,
) -> int:
    """Execute introspection and emit JSON or Rich summary, returning table count."""
    schema_mode = "full" if full_schema else "minimal"
    if as_json:
        result = introspect_db(
            db_url=target_url,
            detect_relationships=detect_relationships,
            include_indexes=full_schema,
            include_sample_data=include_samples,
            schema_mode=schema_mode,
            schema_name=schema_name,
        )
        print(json.dumps(result, indent=2, default=str))
        return len(result.get("tables", {})) if result else 0

    with status(
        f"Introspecting {source_label}...",
        success_message="Introspection complete.",
    ):
        result = introspect_db(
            db_url=target_url,
            detect_relationships=detect_relationships,
            include_indexes=full_schema,
            include_sample_data=include_samples,
            schema_mode=schema_mode,
            schema_name=schema_name,
        )

    elapsed_ms = int((time.time() - start_time) * 1000)
    _render_introspection_summary(result, target_url, source_label, elapsed_ms, full_schema)
    return len(result.get("tables", {})) if result else 0


@app.command()
def introspect(
    db_url: Optional[str] = typer.Option(
        None,
        "--db-url",
        help="Full database URL (e.g. postgresql://user:pass@host:port/dbname).",
        rich_help_panel=PANEL_DB,
    ),
    connection: Optional[str] = typer.Option(
        None,
        "--connection",
        "-c",
        help="Named database connection to introspect.",
        rich_help_panel=PANEL_DB,
    ),
    schema_name: Optional[str] = typer.Option(
        None,
        "--schema",
        "-s",
        help="Specific database schema to introspect (e.g. public, dbo, hr).",
        rich_help_panel=PANEL_INTROSPECT,
    ),
    detect_relationships: bool = typer.Option(
        True,
        "--detect-relationships",
        "-r",
        help="Detect implicit relationships from naming conventions and foreign keys.",
        rich_help_panel=PANEL_INTROSPECT,
    ),
    no_detect_relationships: bool = typer.Option(
        False,
        "--no-detect-relationships",
        help="Disable implicit relationship detection.",
        rich_help_panel=PANEL_INTROSPECT,
    ),
    full_schema: bool = typer.Option(
        False,
        "--all",
        help="Also save full verbose schema (schema_full.txt) with row counts, indexes, and inferred relationships.",
        rich_help_panel=PANEL_INTROSPECT,
    ),
    include_samples: bool = typer.Option(
        False,
        "--samples",
        help="Collect masked sample rows from each table during introspection.",
        rich_help_panel=PANEL_INTROSPECT,
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output introspected schema metadata as JSON.",
        rich_help_panel=PANEL_DIAGNOSTICS,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Enable verbose logging and diagnostics.",
        rich_help_panel=PANEL_DIAGNOSTICS,
    ),
):
    """
    Perform database schema introspection optimized for LLM query generation.
    """
    cli_logger = CLILogger("introspect")
    logging_active = cli_logger.setup_file_logging(verbose)
    start_time = time.time()

    try:
        effective_detect = detect_relationships and not no_detect_relationships
        target_url, source_label = _resolve_introspect_target(db_url, connection)
        if not as_json:
            print_header("Database Schema Introspection", level=2)

        if logging_active:
            cli_logger.log_command_start({
                "db_url": mask_database_url(target_url),
                "connection": connection,
                "schema_name": schema_name,
                "detect_relationships": effective_detect,
                "include_samples": include_samples,
                "verbose": verbose,
            })

        tables_count = _run_introspect_and_render(
            target_url,
            source_label,
            effective_detect,
            full_schema,
            include_samples,
            schema_name,
            as_json,
            start_time,
        )

        if logging_active:
            cli_logger.log_info(
                "Database introspection completed",
                tables_count=tables_count,
                detect_relationships=effective_detect,
            )
            cli_logger.log_command_end(True, time.time() - start_time, tables_count=tables_count)

    except typer.Exit:
        raise
    except KeyboardInterrupt:
        if logging_active:
            cli_logger.log_command_end(
                False,
                time.time() - start_time,
                error="Cancelled by user",
                error_type="KeyboardInterrupt",
            )
        console.print(f"\n[{Colors.TEXT_MUTED}]Operation cancelled.[/{Colors.TEXT_MUTED}]")
        raise typer.Exit(0)
    except Exception as e:
        if logging_active:
            cli_logger.log_command_end(
                False,
                time.time() - start_time,
                error=str(e),
                error_type=type(e).__name__,
            )

        suggest = (
            "Check that the SQLite database file exists or reconfigure with 'teshq config --db'."
            if isinstance(e, FileNotFoundError)
            else "Ensure the database is accessible and the credentials/URL are valid."
        )
        handle_error(e, "Database Introspection", suggest_action=suggest)
        raise typer.Exit(code=1)
    finally:
        if logging_active:
            cli_logger.cleanup()


def _format_column_label(col: Dict[str, Any], fk_map: Dict[str, Any]) -> str:
    """Render a column line with PK/FK badges for the Rich schema tree."""
    name = col.get("name", "")
    ctype = col.get("type", "")
    badges = []
    if col.get("primary_key", col.get("is_primary_key", False)):
        badges.append(f"[bold {Colors.WARNING}]{Icons.key()} PK[/bold {Colors.WARNING}]")
    if name in fk_map:
        badges.append(f"[bold {Colors.AI_ACCENT}]{Icons.link()} FK ➔ {fk_map[name]}[/bold {Colors.AI_ACCENT}]")
    badge_str = f"  {' '.join(badges)}" if badges else ""
    return f"[dim {Colors.TEXT_TERTIARY}]{name}[/dim {Colors.TEXT_TERTIARY}] [dim]({ctype})[/dim]{badge_str}"


def _extract_fk_map(meta: Dict[str, Any]) -> Dict[str, str]:
    """Map source column name -> referenced 'table.col' from introspected FK entries."""
    fk_map: Dict[str, str] = {}
    for fk in meta.get("foreign_keys", []):
        ref_tbl = fk.get("referred_table", "")
        ref_cols = fk.get("referred_columns", [])
        for idx, src_col in enumerate(fk.get("constrained_columns", [])):
            ref_col = ref_cols[idx] if idx < len(ref_cols) else (ref_cols[0] if ref_cols else "")
            fk_map[src_col] = f"{ref_tbl}.{ref_col}" if ref_col else ref_tbl
    return fk_map


def _build_introspected_schema_tree(tables: Dict[str, Any]) -> Any:
    """Build a Rich Tree directly from introspect_db() table metadata."""
    from rich.tree import Tree

    root = Tree(
        f"[bold {Colors.PRIMARY}]{Icons.database()} Database Schema[/bold {Colors.PRIMARY}] "
        f"[dim]({len(tables)} tables)[/dim]",
        guide_style=Colors.BORDER_DEFAULT,
    )
    for tbl in sorted(tables.keys()):
        meta = tables[tbl]
        cols = meta.get("columns", [])
        fk_map = _extract_fk_map(meta)
        tbl_node = root.add(
            f"[bold {Colors.TEXT_PRIMARY}]{Icons.table()} {tbl}[/bold {Colors.TEXT_PRIMARY}] "
            f"[dim]({len(cols)} columns)[/dim]"
        )
        for col in cols:
            tbl_node.add(_format_column_label(col, fk_map))
    return root


def _build_schema_tree(graph: Any, tables: list) -> Any:
    """Build a Rich Tree displaying tables, columns, primary keys, and foreign keys."""
    from rich.tree import Tree

    root = Tree(
        f"[bold {Colors.PRIMARY}]{Icons.database()} Introspected Database Schema[/bold {Colors.PRIMARY}] "
        f"[dim]({len(tables)} tables)[/dim]",
        guide_style=Colors.BORDER_DEFAULT,
    )
    for tbl in sorted(tables):
        cols = graph.get_columns_for_table(tbl)
        fks = graph.get_foreign_keys_for_table(tbl)
        fk_map = {fk.get("constrained_column"): fk.get("referred_table") for fk in fks}
        tbl_node = root.add(
            f"[bold {Colors.TEXT_PRIMARY}]{Icons.table()} {tbl}[/bold {Colors.TEXT_PRIMARY}] "
            f"[dim]({len(cols)} columns)[/dim]"
        )
        for col in cols:
            tbl_node.add(_format_column_label(col, fk_map))
    return root


@app.command(name="explore", help="Display visual schema tree of tables, columns, and foreign keys.")
def explore_schema(
    connection: str = typer.Option(
        None,
        "--connection",
        "-c",
        help="Target named database connection to explore.",
    ),
) -> None:
    """Explore introspected schema in an interactive visual tree."""
    from teshq.core.schema_graph import SchemaGraph

    print_header("Database Schema Explorer", level=2)

    try:
        if connection:
            conn_obj = connection_manager.get_named_connection(connection)
            schema_path = get_db_schema_path(conn_obj.db_url).parent / "schema.json"
            if not schema_path.exists():
                introspect_db(db_url=conn_obj.db_url)
            graph = SchemaGraph.from_schema_file(str(schema_path))
        else:
            graph = SchemaGraph.from_schema_file()
        tables = graph.get_all_tables()

        if not tables:
            tip("No cached schema found. Run 'teshq db introspect' first to introspect your database.")
            raise typer.Exit(0)

        console.print(_build_schema_tree(graph, tables))
        console.print()

    except typer.Exit:
        raise
    except KeyboardInterrupt:
        console.print(f"\n[{Colors.TEXT_MUTED}]Operation cancelled.[/{Colors.TEXT_MUTED}]")
        raise typer.Exit(0)
    except Exception as e:
        handle_error(e, "Schema Explorer", suggest_action="Run 'teshq db introspect' to refresh your schema.")
        raise typer.Exit(1)


def _build_preview_query(table_name: str, limit: int, db_url: str) -> str:
    """Validate table_name as an identifier and build a dialect-safe preview query."""
    import re
    from teshq.core.dialect import SQLDialect, detect_dialect

    if limit < 1:
        raise ValueError("Preview limit must be at least 1.")

    clean_name = table_name.strip()
    ident_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")
    if not ident_re.match(clean_name):
        raise ValueError(
            f"Invalid table identifier '{table_name}'. "
            "Use alphanumeric/underscore identifiers (optionally schema.table or catalog.schema.table)."
        )

    dialect = detect_dialect(db_url or "")
    row_limit = int(limit)
    if dialect == SQLDialect.MSSQL:
        return f"SELECT TOP {row_limit} * FROM {clean_name}"
    if dialect == SQLDialect.ORACLE:
        return f"SELECT * FROM {clean_name} FETCH FIRST {row_limit} ROWS ONLY"
    return f"SELECT * FROM {clean_name} LIMIT {row_limit}"


@app.command(name="preview", help="Preview sample rows from any table.")
def preview_table(
    table_name: str = typer.Argument(..., help="Name of the table to preview."),
    limit: int = typer.Option(
        5,
        "--limit",
        "-n",
        help="Number of rows to preview.",
        rich_help_panel=PANEL_PREVIEW,
    ),
    connection: str = typer.Option(
        None,
        "--connection",
        "-c",
        help="Target named database connection.",
        rich_help_panel=PANEL_DB,
    ),
) -> None:
    """Preview sample rows from a specific database table."""
    try:
        target_url, _ = _resolve_introspect_target(None, connection)
        query = _build_preview_query(table_name, limit, target_url)

        with status(f"Fetching sample data from {table_name}..."):
            rows = connection_manager.execute_query_with_timeout(target_url, query)

        if not rows:
            tip(f"Table '{table_name}' contains 0 rows.")
            raise typer.Exit(0)

        headers = list(rows[0].keys())
        data = [[row[h] for h in headers] for row in rows]

        print_results_table(
            headers=headers,
            rows=data,
            title=f"Sample Preview: {table_name}",
            summary=f"Showing {len(rows)} sample record(s)",
        )
    except typer.Exit:
        raise
    except KeyboardInterrupt:
        console.print(f"\n[{Colors.TEXT_MUTED}]Operation cancelled.[/{Colors.TEXT_MUTED}]")
        raise typer.Exit(0)
    except Exception as e:
        handle_error(
            e,
            f"Table Preview ({table_name})",
            suggest_action=f"Verify table '{table_name}' exists using 'teshq db explore'",
        )
        raise typer.Exit(1)


# Register alias for explore
app.command(name="tree", help="Alias for 'teshq db explore'")(explore_schema)


conn_app = typer.Typer(
    name="connection",
    help="Manage named multi-database connections.",
    invoke_without_command=False,
)


@conn_app.command(name="add", help="Add or update a named database connection.")
def add_connection_cmd(
    name: str = typer.Argument(..., help="Unique identifier for this connection."),
    db_url: str = typer.Argument(..., help="Database connection URL."),
    default: bool = typer.Option(False, "--default", "-d", help="Set this connection as the default."),
    description: str = typer.Option(None, "--description", "--desc", help="Optional description."),
):
    try:
        connection_manager.add_connection(
            name=name,
            db_url=db_url,
            set_as_default=default,
            description=description or "",
            overwrite=True,
            persist=True,
        )
        success(f"Connection '{name}' registered successfully.")
        if default:
            info(f"Connection '{name}' set as active default.")
    except Exception as e:
        handle_error(e, "Add Connection")
        raise typer.Exit(1)


@conn_app.command(name="list", help="List all configured named connections.")
def list_connections_cmd():
    from rich.table import Table

    conns = connection_manager.list_connections()
    if not conns:
        tip("No named connections configured yet. Run 'teshq db connection add <name> <db_url>' to add one.")
        return

    table = Table(
        title="Configured Database Connections",
        box=ROUNDED_BOX,
        border_style=Colors.BORDER_DEFAULT,
    )
    table.add_column("Name", style=f"bold {Colors.PRIMARY}")
    table.add_column("Dialect", style=Colors.TEXT_SECONDARY)
    table.add_column("URL", style=Colors.TEXT_TERTIARY)
    table.add_column("Default", justify="center")
    table.add_column("Description", style=Colors.TEXT_MUTED)

    for c in conns:
        is_def = f"[bold {Colors.SUCCESS}]● Yes[/bold {Colors.SUCCESS}]" if c.get("is_default") else "[dim]No[/dim]"
        desc = c.get("description") or "—"
        masked = c.get("masked_url") or c.get("url") or c.get("db_url", "—")
        dialect_name = c.get("dialect", "unknown")
        if hasattr(dialect_name, "value"):
            dialect_name = dialect_name.value
        table.add_row(c["name"], str(dialect_name), masked, is_def, desc)

    console.print(table)


@conn_app.command(name="remove", help="Remove a named database connection.")
def remove_connection_cmd(
    name: str = typer.Argument(..., help="Name of connection to remove.")
):
    try:
        connection_manager.remove_connection(name, persist=True)
        success(f"Connection '{name}' removed successfully.")
    except KeyError:
        warning(f"Connection '{name}' was not found.")


@conn_app.command(name="test", help="Test connectivity to a named database connection.")
def test_connection_cmd(
    name: str = typer.Argument(..., help="Name of connection to test.")
):
    with status(f"Testing connectivity to '{name}'..."):
        ok, msg = connection_manager.test_named_connection(name)
    if ok:
        success(f"Connection '{name}' succeeded. ({msg})")
    else:
        error(f"Connection '{name}' failed: {msg}")
        raise typer.Exit(1)


@conn_app.command(name="default", help="Set the default named database connection.")
def default_connection_cmd(
    name: str = typer.Argument(..., help="Name of connection to set as default.")
):
    try:
        connection_manager.set_default_connection(name, persist=True)
        success(f"Default connection updated to '{name}'.")
    except Exception as e:
        handle_error(e, "Set Default Connection")
        raise typer.Exit(1)


app.add_typer(conn_app, name="connection", help="Manage named multi-database connections.")
app.add_typer(conn_app, name="connections", help="Manage named multi-database connections (alias).")


if __name__ == "__main__":
    app()
