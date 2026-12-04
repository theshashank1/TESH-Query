"""Unified Interactive Terminal Studio GUI for TESH-Query.

Follows Google Material Design surface clarity + Apple HIG simplicity
("Simplicity is the ultimate sophistication"):
  - Clear spatial hierarchy (Top Status Strip, Nav Rail / Tabs, Action Canvas, Hint Footer)
  - Progressive disclosure across Ask/Query, Databases, Schema Explorer, Setup/Health,
    Insights/Benchmarks, and a Spotlight Command Hub
  - Zero-dependency keyboard navigation (Rich + stdlib termios/tty) with safe
    non-TTY line-input fallback for automation and cross-platform support
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import shutil
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from rich.columns import Columns
from rich.console import Group, RenderableType
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
import typer

from teshq.cli.ui import (
    ROUNDED_BOX,
    Colors,
    Icons,
    Spacing,
    console,
    render_error_card,
    render_results_table,
    render_sql_card,
)
from teshq.cli.ui.banner import build_contextual_prompts
from teshq.cli.ui.palette import fuzzy_match
from teshq.cli.ui.theme import status_dot

app = typer.Typer(
    name="ui",
    help="Launch the interactive TESH-Query Terminal Studio GUI.",
    invoke_without_command=True,
)

NAV_VIEWS: Tuple[Tuple[str, str, str], ...] = (
    ("ask", "1", "Ask & Query"),
    ("databases", "2", "Databases"),
    ("schema", "3", "Schema"),
    ("setup", "4", "Setup & Doctor"),
    ("insights", "5", "Insights & Bench"),
    ("hub", "6", "Command Hub"),
)

_VIEW_BY_KEY = {key: vid for vid, key, _ in NAV_VIEWS}


@dataclass
class StudioState:
    """Mutable session state for the interactive Terminal Studio."""

    active_view: str = "ask"
    active_connection: Optional[str] = None
    dry_run: bool = False
    route_mode: str = "auto"  # "auto" | "cloud" | "local"
    table_cursor: int = 0
    conn_cursor: int = 0
    hub_cursor: int = 0
    schema_filter: str = ""
    hub_filter: str = ""
    last_nl_query: Optional[str] = None
    last_sql: Optional[str] = None
    last_dialect: str = "SQL"
    last_parameters: Dict[str, Any] = field(default_factory=dict)
    last_rows: List[Dict[str, Any]] = field(default_factory=list)
    last_latency_ms: int = 0
    last_error: Optional[Exception] = None
    preview_table: Optional[str] = None
    preview_rows: List[Dict[str, Any]] = field(default_factory=list)
    bench_summary: Optional[Dict[str, Any]] = None
    toast: str = ""
    toast_kind: str = "info"  # "ok" | "warn" | "error" | "info"
    running: bool = True

    def set_toast(self, message: str, kind: str = "info") -> None:
        """Set a single-line feedback notification in the Studio footer."""
        self.toast = message
        self.toast_kind = kind


def _read_raw_tty_key() -> str:
    """Read one normalized key token using POSIX termios raw input."""
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1).decode("utf-8", errors="ignore")
        if ch in ("\x03", "\x04"):
            return "QUIT"
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == "\t":
            return "TAB"
        if ch in ("\x7f", "\x08"):
            return "BACKSPACE"
        if ch == "\x1b":
            if select.select([fd], [], [], 0.06)[0]:
                seq = os.read(fd, 2).decode("utf-8", errors="ignore")
                mapping = {"[A": "UP", "[B": "DOWN", "[C": "RIGHT", "[D": "LEFT"}
                return mapping.get(seq, "ESC")
            return "ESC"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _read_key_safe(input_reader: Optional[Callable[[], str]] = None) -> str:
    """Read key token safely across interactive POSIX TTY, Windows, or test fallback."""
    if input_reader is not None:
        return input_reader()
    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            return _read_raw_tty_key()
        except Exception:
            pass
    try:
        line = input("Studio › ").strip()
    except (EOFError, KeyboardInterrupt):
        return "QUIT"
    return line or "ENTER"


def _prompt_line(label: str, default: str = "", secret: bool = False) -> Optional[str]:
    """Prompt cleanly in normal cooked mode, returning None if cancelled."""
    try:
        if secret:
            from getpass import getpass
            val = getpass(f"  {label}: ")
            return val if val else (default or None)
        suffix = f" [{default}]" if default else ""
        raw = console.input(f"  [bold {Colors.PRIMARY}]{label}{suffix}:[/bold {Colors.PRIMARY}] ").strip()
        if raw == "" and default:
            return default
        return raw if raw else None
    except (KeyboardInterrupt, EOFError):
        return None


def _pause_return() -> None:
    """Pause after full-screen subcommands before returning to the Studio canvas."""
    try:
        console.input(f"\n  [{Colors.TEXT_MUTED}]Press Enter to return to Studio...[/{Colors.TEXT_MUTED}]")
    except (KeyboardInterrupt, EOFError):
        pass


def _resolve_studio_env(state: StudioState) -> Tuple[str, str, str, int, List[str]]:
    """Gather lightweight environment status & cached table names cleanly."""
    from teshq.cli.chat import _get_env_summary
    from teshq.config.loader import get_database_url
    from teshq.core.connection import connection_manager, resolve_effective_database_url
    from teshq.core.schema_graph import SchemaGraph
    from teshq.config.paths import get_db_schema_path

    override = None if state.route_mode == "auto" else state.route_mode
    db_status, db_type, llm_name, table_count = _get_env_summary(
        connection=state.active_connection,
        provider_override=override,
    )

    tables: List[str] = []
    try:
        if state.active_connection:
            t_url = connection_manager.get_named_connection(state.active_connection).db_url
        else:
            t_url = resolve_effective_database_url(get_database_url(), manager=connection_manager)
        schema_file = get_db_schema_path(t_url).parent / "schema.json" if t_url else None
        if schema_file and schema_file.exists():
            tables = sorted(SchemaGraph.from_schema_file(str(schema_file)).get_all_tables())
        elif not state.active_connection:
            tables = sorted(SchemaGraph.from_schema_file().get_all_tables())
    except Exception:
        tables = []
    return db_status, db_type, llm_name, max(table_count, len(tables)), tables


def _render_top_bar(state: StudioState, db_status: str, db_type: str, llm_name: str, table_count: int) -> Panel:
    """Build the clean Material top status bar."""
    is_err = "error" in db_status.lower() or "not" in db_status.lower()
    db_badge_dot = status_dot("error" if is_err else "ok")
    conn_label = state.active_connection or "default"

    left = Text()
    left.append("◆ ", style=f"bold {Colors.PRIMARY_HOVER}")
    left.append("TESH", style=f"bold {Colors.TEXT_PRIMARY}")
    left.append("·", style=f"bold {Colors.PRIMARY}")
    left.append("Query Studio", style=f"bold {Colors.TEXT_PRIMARY}")
    sep = f" {Icons.separator()} "
    left.append(sep, style=Colors.TEXT_GHOST)
    left.append_text(Text.from_markup(db_badge_dot))
    left.append(f" {db_type} ({conn_label})", style=f"bold {Colors.TEXT_SECONDARY}")
    left.append(sep, style=Colors.TEXT_GHOST)
    left.append_text(Text.from_markup(status_dot("ai")))
    left.append(f" {llm_name}", style=Colors.TEXT_SECONDARY)
    left.append(sep, style=Colors.TEXT_GHOST)
    left.append(f"{table_count} tbls", style=Colors.TEXT_TERTIARY)
    left.append(sep, style=Colors.TEXT_GHOST)
    left.append(f"{Icons.shield()} Read-Only", style=f"bold {Colors.SUCCESS}")

    return Panel(
        left,
        border_style=Colors.BORDER_FOCUS,
        box=ROUNDED_BOX,
        padding=(0, 1),
    )


def _render_nav_rail(state: StudioState) -> Panel:
    """Build compact vertical navigation sidebar (wide terminals)."""
    lines = Text()
    lines.append(" WORKSPACES\n", style=f"bold {Colors.TEXT_MUTED}")
    for vid, hotkey, title in NAV_VIEWS:
        is_active = state.active_view == vid
        marker = f"{Icons.block()} " if is_active else "  "
        lines.append("\n")
        if is_active:
            lines.append(marker, style=f"bold {Colors.PRIMARY}")
            lines.append(f"[{hotkey}] {title}", style=f"bold {Colors.PRIMARY_HOVER}")
        else:
            lines.append(marker, style=Colors.TEXT_GHOST)
            lines.append(f"[{hotkey}] ", style=Colors.TEXT_MUTED)
            lines.append(title, style=Colors.TEXT_TERTIARY)

    lines.append("\n\n SHORTCUTS\n", style=f"bold {Colors.TEXT_MUTED}")
    for key_lbl, desc in (("Tab", "Next DB"), ("/", "Hub"), ("q", "Quit")):
        lines.append(f"  {key_lbl:<5}", style=f"bold {Colors.AI_ACCENT}")
        lines.append(f"{desc}\n", style=Colors.TEXT_MUTED)

    return Panel(
        lines,
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=Spacing.COMPACT,
    )


def _render_tab_strip(state: StudioState) -> Text:
    """Build compact single-row segmented view selector for narrow terminals."""
    bar = Text("  ")
    for idx, (vid, hotkey, title) in enumerate(NAV_VIEWS):
        if idx > 0:
            bar.append("  ", style="")
        if state.active_view == vid:
            bar.append(f" [{hotkey} {title}] ", style=f"bold {Colors.BG_VOID} on {Colors.PRIMARY}")
        else:
            bar.append(f"[{hotkey} {title}]", style=Colors.TEXT_TERTIARY)
    return bar


def _render_ask_view(state: StudioState, table_names: List[str]) -> Panel:
    """Render the primary Ask & Query workspace (SQL + live results or contextual prompts)."""
    header = Text()
    dry_style = f"bold {Colors.WARNING}" if state.dry_run else Colors.TEXT_MUTED
    header.append("Dry-Run: ", style=Colors.TEXT_TERTIARY)
    header.append("ON" if state.dry_run else "OFF", style=dry_style)
    header.append(f"   {Icons.separator()}   Route: ", style=Colors.TEXT_TERTIARY)
    header.append(state.route_mode.upper(), style=f"bold {Colors.AI_ACCENT}")
    if state.active_connection:
        header.append(f"   {Icons.separator()}   Target: ", style=Colors.TEXT_TERTIARY)
        header.append(state.active_connection, style=f"bold {Colors.PRIMARY}")

    parts: List[RenderableType] = [header, Text("")]
    if state.last_error is not None:
        parts.append(render_error_card(state.last_error, context="Query"))
    elif state.last_sql:
        if state.last_nl_query:
            q_line = Text()
            q_line.append(f"{Icons.prompt()} ", style=f"bold {Colors.PRIMARY}")
            q_line.append(state.last_nl_query, style=f"bold {Colors.TEXT_PRIMARY}")
            parts.append(q_line)
        parts.append(render_sql_card(state.last_sql, dialect=state.last_dialect, parameters=state.last_parameters))
        if state.last_rows:
            headers = list(state.last_rows[0].keys())
            rows = [[r.get(h) for h in headers] for r in state.last_rows]
            parts.append(
                render_results_table(
                    headers=headers,
                    rows=rows,
                    title="Query Results",
                    summary=f"{len(state.last_rows):,} row(s) · {state.last_latency_ms}ms",
                    max_display=10,
                )
            )
        elif not state.dry_run:
            parts.append(Text(f"  {Icons.info()} Query executed cleanly (0 rows).", style=Colors.TEXT_TERTIARY))
    else:
        intro = Text("  Ask anything in plain English — or launch multi-turn Chat.\n\n", style=Colors.TEXT_TERTIARY)
        intro.append("  Suggested questions for your database:\n", style=f"bold {Colors.TEXT_SECONDARY}")
        for idx, suggestion in enumerate(build_contextual_prompts(table_names), 1):
            intro.append(f"    {idx}. ", style=f"bold {Colors.PRIMARY}")
            intro.append(f'"{suggestion}"\n', style=Colors.TEXT_PRIMARY)
        parts.append(intro)

    return Panel(
        Group(*parts),
        title=f"[bold {Colors.PRIMARY}]{Icons.bolt()} Ask & Explore[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=Spacing.NORMAL,
    )


def _render_databases_view(state: StudioState) -> Panel:
    """Render interactive multi-database connections manager."""
    from teshq.core.connection import connection_manager

    conns = connection_manager.list_connections()
    if not conns:
        empty = Text()
        empty.append(f"  {Icons.database()} No named database connections configured yet.\n\n", style=Colors.TEXT_PRIMARY)
        empty.append("  Press [a] to add your first database connection (SQLite, PostgreSQL, MySQL, DuckDB, etc.).",
                     style=Colors.TEXT_TERTIARY)
        return Panel(
            empty,
            title=f"[bold {Colors.PRIMARY}]{Icons.database()} Database Connections[/bold {Colors.PRIMARY}]",
            title_align="left",
            border_style=Colors.BORDER_DEFAULT,
            box=ROUNDED_BOX,
            padding=Spacing.NORMAL,
        )

    state.conn_cursor = max(0, min(state.conn_cursor, len(conns) - 1))
    tbl = Table(box=None, header_style=f"bold {Colors.PRIMARY}", padding=(0, 1), expand=True)
    tbl.add_column("", width=2)
    tbl.add_column("Name", style=f"bold {Colors.TEXT_PRIMARY}")
    tbl.add_column("Dialect", style=Colors.TEXT_SECONDARY)
    tbl.add_column("Default", justify="center")
    tbl.add_column("Active", justify="center")
    tbl.add_column("Target URI", style=Colors.TEXT_TERTIARY)

    for idx, conn in enumerate(conns):
        sel = f"[bold {Colors.PRIMARY_HOVER}]▸[/bold {Colors.PRIMARY_HOVER}]" if idx == state.conn_cursor else " "
        is_def = f"[bold {Colors.SUCCESS}]★[/bold {Colors.SUCCESS}]" if conn.get("is_default") else "[dim]—[/dim]"
        is_act = (
            f"[bold {Colors.AI_ACCENT}]●[/bold {Colors.AI_ACCENT}]"
            if state.active_connection == conn["name"]
            else "[dim]○[/dim]"
        )
        dialect_str = getattr(conn.get("dialect"), "value", conn.get("dialect", "SQL"))
        tbl.add_row(sel, conn["name"], str(dialect_str), is_def, is_act, conn.get("masked_url", "—"))

    return Panel(
        tbl,
        title=f"[bold {Colors.PRIMARY}]{Icons.database()} Database Connections ({len(conns)})[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=Spacing.NORMAL,
    )


def _load_active_schema_graph(state: StudioState):
    """Load SchemaGraph for active connection or configured default database."""
    from teshq.config.loader import get_database_url
    from teshq.config.paths import get_db_schema_path
    from teshq.core.connection import connection_manager, resolve_effective_database_url
    from teshq.core.schema_graph import SchemaGraph

    if state.active_connection:
        t_url = connection_manager.get_named_connection(state.active_connection).db_url
    else:
        t_url = resolve_effective_database_url(get_database_url(), manager=connection_manager)
    if t_url:
        schema_file = get_db_schema_path(t_url).parent / "schema.json"
        if schema_file.exists():
            return SchemaGraph.from_schema_file(str(schema_file))
    return SchemaGraph.from_schema_file()


def _render_schema_table_detail(graph: Any, table_name: str, state: StudioState) -> RenderableType:
    """Build right-hand column & live preview detail card for *table_name*."""
    cols = graph.get_columns_for_table(table_name) if graph else []
    if not cols:
        return Text("  Select a table to inspect columns.", style=Colors.TEXT_MUTED)

    fk_map = {
        fk.get("constrained_column"): fk.get("referred_table")
        for fk in graph.get_foreign_keys_for_table(table_name)
    }

    col_tbl = Table(box=None, header_style=f"bold {Colors.PRIMARY}", padding=(0, 1))
    col_tbl.add_column("Column", style=f"bold {Colors.TEXT_PRIMARY}")
    col_tbl.add_column("Type", style=Colors.TEXT_SECONDARY)
    col_tbl.add_column("Key / Rel", style=Colors.AI_ACCENT)

    for col in cols[:18]:
        c_name = col.get("name", "")
        flags = []
        if col.get("primary_key"):
            flags.append(f"{Icons.key()} PK")
        if c_name in fk_map:
            flags.append(f"{Icons.link()} {fk_map[c_name]}")
        col_tbl.add_row(c_name, str(col.get("type", "")), " ".join(flags) or "[dim]—[/dim]")

    blocks: List[RenderableType] = [col_tbl]
    if state.preview_table == table_name and state.preview_rows:
        headers = list(state.preview_rows[0].keys())
        rows = [[r.get(h) for h in headers] for r in state.preview_rows]
        blocks.append(render_results_table(headers=headers, rows=rows, title=f"Preview: {table_name}", max_display=6))
    return Group(*blocks)


def _render_schema_view(state: StudioState) -> Panel:
    """Render Finder-style master-detail Schema Explorer."""
    try:
        graph = _load_active_schema_graph(state)
        all_tables = sorted(graph.get_all_tables())
    except Exception:
        all_tables = []
        graph = None

    filtered = [t for t in all_tables if not state.schema_filter or fuzzy_match(state.schema_filter, t)]
    if not all_tables:
        empty = Text()
        empty.append(f"  {Icons.table()} No cached schema found for current database.\n\n", style=Colors.TEXT_PRIMARY)
        empty.append("  Press [i] to introspect tables, columns, and foreign keys right now.", style=Colors.TEXT_TERTIARY)
        return Panel(
            empty,
            title=f"[bold {Colors.PRIMARY}]{Icons.table()} Schema Explorer[/bold {Colors.PRIMARY}]",
            title_align="left",
            border_style=Colors.BORDER_DEFAULT,
            box=ROUNDED_BOX,
            padding=Spacing.NORMAL,
        )

    if not filtered:
        return Panel(
            Text(f"  No tables match filter '{state.schema_filter}'. Press [f] to clear filter.", style=Colors.WARNING),
            title=f"[bold {Colors.PRIMARY}]{Icons.table()} Schema Explorer[/bold {Colors.PRIMARY}]",
            title_align="left",
            border_style=Colors.BORDER_DEFAULT,
            box=ROUNDED_BOX,
            padding=Spacing.NORMAL,
        )

    state.table_cursor = max(0, min(state.table_cursor, len(filtered) - 1))
    selected_name = filtered[state.table_cursor]

    list_lines = Text()
    if state.schema_filter:
        list_lines.append(f"Filter: {state.schema_filter}\n\n", style=f"bold {Colors.AI_ACCENT}")
    start_idx = max(0, state.table_cursor - 7)
    for offset, tbl_name in enumerate(filtered[start_idx:start_idx + 16]):
        real_idx = start_idx + offset
        col_cnt = len(graph.get_columns_for_table(tbl_name)) if graph else 0
        cnt_lbl = f" ({col_cnt})" if col_cnt else ""
        if real_idx == state.table_cursor:
            list_lines.append(f"{Icons.block()} {tbl_name}{cnt_lbl}\n", style=f"bold {Colors.PRIMARY_HOVER}")
        else:
            list_lines.append(f"  {tbl_name}{cnt_lbl}\n", style=Colors.TEXT_TERTIARY)

    detail = _render_schema_table_detail(graph, selected_name, state)
    content = Columns([list_lines, detail], expand=True, equal=False)
    return Panel(
        content,
        title=(
            f"[bold {Colors.PRIMARY}]{Icons.table()} "
            f"Schema Explorer ({len(filtered)}/{len(all_tables)})[/bold {Colors.PRIMARY}]"
        ),
        title_align="left",
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=Spacing.NORMAL,
    )


def _render_setup_view() -> Panel:
    """Render unified Configuration, AI Routing, and Local Engine status panel."""
    from teshq.config.loader import get_config_with_source
    from teshq.core.connection import connection_manager, mask_database_url
    from teshq.core.inference import is_llama_cpp_installed
    from teshq.core.model_manager import ModelManager
    from teshq.core.validation import resolve_llm_provider

    config_map, _ = get_config_with_source()
    provider = resolve_llm_provider(config_map)
    db_url = config_map.get("DATABASE_URL") or "Not configured"
    if db_url != "Not configured":
        db_url = mask_database_url(str(db_url))

    local_ok = is_llama_cpp_installed()
    installed_models = len(ModelManager().get_installed_models())
    named_count = len(connection_manager.list_connections())

    tbl = Table(box=None, show_header=False, padding=(0, 2))
    tbl.add_column("Setting", style=f"bold {Colors.TEXT_TERTIARY}", width=22)
    tbl.add_column("Value", style=Colors.TEXT_PRIMARY)

    tbl.add_row("Default Database URL", str(db_url))
    tbl.add_row("Named Connections", f"{named_count} configured")
    tbl.add_row("Active AI Provider", provider.upper())
    if provider == "azure":
        tbl.add_row("Azure Endpoint", str(config_map.get("AZURE_OPENAI_ENDPOINT") or "Missing"))
        tbl.add_row("Azure Deployment", str(config_map.get("AZURE_OPENAI_DEPLOYMENT") or "Missing"))
    elif provider == "local":
        tbl.add_row("Local GGUF Model", str(config_map.get("LOCAL_MODEL_PATH") or "Auto-detect ~/.teshq/models"))
    else:
        key_state = f"[{Colors.SUCCESS}]Configured[/{Colors.SUCCESS}]" if config_map.get("GEMINI_API_KEY") else (
            f"[{Colors.ERROR}]Missing[/{Colors.ERROR}]"
        )
        tbl.add_row("Gemini API Key", key_state)
        tbl.add_row("Gemini Model", str(config_map.get("GEMINI_MODEL") or "gemini-2.0-flash-lite"))
    tbl.add_row("llama-cpp Runtime", f"[{Colors.SUCCESS}]Installed[/{Colors.SUCCESS}]" if local_ok else "Not installed")
    tbl.add_row("Local GGUF Models", f"{installed_models} downloaded")

    return Panel(
        tbl,
        title=f"[bold {Colors.PRIMARY}]{Icons.gear()} Setup, Providers & Health Doctor[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=Spacing.NORMAL,
    )


def _render_insights_view(state: StudioState) -> Panel:
    """Render local usage telemetry, costs, and benchmark results."""
    from teshq.telemetry.analytics import get_summary

    summary = get_summary()
    kpi = Table(box=None, padding=(0, 2), header_style=f"bold {Colors.PRIMARY}")
    kpi.add_column("Queries", justify="right")
    kpi.add_column("Success Rate", justify="right")
    kpi.add_column("Tokens", justify="right", style=Colors.AI_ACCENT)
    kpi.add_column("Est. Cost", justify="right", style=Colors.WARNING)
    kpi.add_column("Avg Latency", justify="right", style=Colors.PRIMARY)

    total_q = summary.get("total_queries", 0)
    ok_q = summary.get("successful_queries", 0)
    pct = (ok_q / total_q * 100.0) if total_q > 0 else 0.0
    kpi.add_row(
        f"{total_q:,}",
        f"{pct:.1f}%",
        f"{summary.get('total_tokens', 0):,}",
        f"${summary.get('estimated_cost_usd', 0.0):.4f}",
        f"{summary.get('avg_latency_ms', 0.0):.1f} ms",
    )

    items: List[RenderableType] = [kpi]
    if state.bench_summary:
        b = state.bench_summary
        b_txt = Text()
        b_txt.append("\n  Last Benchmark: ", style=f"bold {Colors.TEXT_PRIMARY}")
        b_txt.append(
            f"{b.get('passed', 0)}/{b.get('total', 0)} passed · avg {b.get('avg_latency_ms', 0.0):.1f} ms\n",
            style=Colors.PRIMARY_HOVER,
        )
        items.append(b_txt)
    else:
        items.append(
            Text("\n  Press [b] to run SQL benchmark suite or [p] for LLM token pricing.", style=Colors.TEXT_TERTIARY)
        )

    return Panel(
        Group(*items),
        title=f"[bold {Colors.PRIMARY}]{Icons.token()} Usage Insights & Benchmarks[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=Spacing.NORMAL,
    )


def _hub_actions() -> List[Tuple[str, str, str]]:
    """Canonical catalog of interactive Studio actions for Spotlight Command Hub."""
    return [
        ("ask_query", "Ask Natural Language Question", "Generate SQL and query active database"),
        ("cross_query", "Cross-Database Federated Query", "Query & join across multiple named connections"),
        ("open_chat", "Launch Interactive Chat REPL", "Multi-turn conversational SQL session"),
        ("add_db", "Add Named Database Connection", "Connect SQLite, PostgreSQL, MySQL, DuckDB, etc."),
        ("test_dbs", "Test All Database Connections", "Run live health connectivity across connections"),
        ("introspect_db", "Introspect Active Database Schema", "Extract tables, keys, and relationships"),
        ("run_wizard", "Run 30s Guided Setup Wizard", "Configure database and AI provider interactively"),
        ("run_health", "Run System Health Doctor", "Verify DB, LLM credentials, and config"),
        ("local_status", "Local GGUF Runtime Diagnostics", "Inspect hardware & llama-cpp inference engine"),
        ("manage_models", "Browse & Pull Local GGUF Models", "List installed & registry GGUF models"),
        ("run_bench", "Run Text-to-SQL Benchmark", "Evaluate accuracy and latency on active backend"),
        ("show_pricing", "View LLM Token Pricing Table", "Compare provider input/output pricing"),
    ]


def _render_hub_view(state: StudioState) -> Panel:
    """Render Spotlight fuzzy command launcher."""
    actions = _hub_actions()
    matched = [a for a in actions if not state.hub_filter or fuzzy_match(state.hub_filter, f"{a[1]} {a[2]}")]
    state.hub_cursor = max(0, min(state.hub_cursor, max(0, len(matched) - 1)))

    lines = Text()
    filter_label = state.hub_filter or "type [/] to filter commands"
    lines.append("  Spotlight Filter: ", style=Colors.TEXT_TERTIARY)
    lines.append(f"{filter_label}\n\n", style=f"bold {Colors.AI_ACCENT}")
    if not matched:
        lines.append("  No matching commands. Press [/] with empty text to reset filter.", style=Colors.WARNING)
    else:
        for idx, (_aid, label, desc) in enumerate(matched):
            if idx == state.hub_cursor:
                lines.append(f"  {Icons.block()} ", style=f"bold {Colors.PRIMARY}")
                lines.append(f"{label:<36s}", style=f"bold {Colors.PRIMARY_HOVER}")
                lines.append(f"{desc}\n", style=Colors.TEXT_SECONDARY)
            else:
                lines.append("    ", style="")
                lines.append(f"{label:<36s}", style=Colors.TEXT_PRIMARY)
                lines.append(f"{desc}\n", style=Colors.TEXT_MUTED)

    return Panel(
        lines,
        title=f"[bold {Colors.PRIMARY}]{Icons.search()} Command Hub[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=Spacing.NORMAL,
    )


_VIEW_HINTS: Dict[str, str] = {
    "ask": "[e] Ask Question  [x] Cross-DB  [c] Chat  [d] Dry-Run  [l] Route  [s] Export  [y] Copy  [r] Rerun",
    "databases": "[↑/↓] Select  [a] Add DB  [u] Use  [f] Set Default  [t] Test All  [i] Introspect  [D] Remove",
    "schema": "[↑/↓] Table  [f] Filter  [p] Preview Rows  [i] Introspect  [e] Query Table",
    "setup": "[w] Setup Wizard  [b] Config DB  [m] Config AI  [h] Health Doctor  [o] Local Info  [g] Models",
    "insights": "[b] Run Benchmark  [p] Pricing  [R] Reset Metrics",
    "hub": "[↑/↓] Select  [Enter] Run Action  [/] Filter",
}


def _render_footer(state: StudioState) -> Text:
    """Build toast notification + context-sensitive keybind strip."""
    footer = Text()
    if state.toast:
        dot = status_dot(state.toast_kind)
        footer.append("  ")
        footer.append_text(Text.from_markup(dot))
        footer.append(f" {state.toast}\n", style=f"bold {Colors.TEXT_PRIMARY}")
    hint = _VIEW_HINTS.get(state.active_view, "")
    footer.append(f"  {hint}", style=Colors.TEXT_TERTIARY)
    footer.append(f"  {Icons.separator()}  [1-6] Views  [Tab] Next DB  [/] Hub  [q] Quit", style=Colors.TEXT_MUTED)
    return footer


def render_studio_screen(state: StudioState) -> RenderableType:
    """Compose the full Studio frame responsively for current terminal size."""
    db_status, db_type, llm_name, table_count, table_names = _resolve_studio_env(state)
    width = shutil.get_terminal_size((110, 32)).columns

    view_map = {
        "ask": lambda: _render_ask_view(state, table_names),
        "databases": lambda: _render_databases_view(state),
        "schema": lambda: _render_schema_view(state),
        "setup": _render_setup_view,
        "insights": lambda: _render_insights_view(state),
        "hub": lambda: _render_hub_view(state),
    }
    main_panel = view_map.get(state.active_view, view_map["ask"])()
    top_bar = _render_top_bar(state, db_status, db_type, llm_name, table_count)
    footer = _render_footer(state)

    if width >= 96:
        body = Layout()
        body.split_row(
            Layout(_render_nav_rail(state), name="nav", size=27),
            Layout(main_panel, name="canvas", ratio=1),
        )
        return Group(top_bar, body, footer)
    return Group(top_bar, _render_tab_strip(state), main_panel, footer)


class TerminalStudio:
    """Interactive Terminal Studio orchestrating TESH-Query features."""

    def __init__(self, initial_view: str = "ask", input_reader: Optional[Callable[[], str]] = None) -> None:
        valid_views = {v[0] for v in NAV_VIEWS}
        resolved_view = initial_view if initial_view in valid_views else "ask"
        self.state = StudioState(active_view=resolved_view)
        self._input_reader = input_reader

    def _cycle_active_connection(self) -> None:
        """Cycle Studio active connection across named connections via Tab."""
        from teshq.core.connection import connection_manager

        names = [c["name"] for c in connection_manager.list_connections()]
        if not names:
            self.state.set_toast("No named connections configured; press [a] in Databases to add one.", "warn")
            return
        if self.state.active_connection not in names:
            self.state.active_connection = names[0]
        else:
            next_idx = (names.index(self.state.active_connection) + 1) % len(names)
            self.state.active_connection = names[next_idx]
        self.state.preview_table = None
        self.state.preview_rows = []
        self.state.table_cursor = 0
        self.state.set_toast(f"Active database switched to '{self.state.active_connection}'.", "ok")

    def _run_ask_question(self, preset: Optional[str] = None) -> None:
        """Execute a natural-language question inside the Studio Ask view."""
        question = preset or _prompt_line("Ask your question")
        if not question:
            self.state.set_toast("Query cancelled.", "info")
            return

        from teshq.core.engine import TeshEngine

        override = None if self.state.route_mode == "auto" else self.state.route_mode
        t0 = time.time()
        try:
            with console.status(f"[{Colors.PRIMARY}]Generating & running SQL...[/{Colors.PRIMARY}]"):
                eng = TeshEngine(provider=override, connection_name=self.state.active_connection)
                res = eng.query(question, dry_run=self.state.dry_run)
            self.state.last_nl_query = question
            self.state.last_sql = res.sql
            self.state.last_dialect = str(getattr(eng, "_dialect", "SQL"))
            self.state.last_parameters = getattr(res, "parameters", None) or {}
            self.state.last_rows = res.rows or []
            self.state.last_latency_ms = int((time.time() - t0) * 1000)
            self.state.last_error = None
            self.state.active_view = "ask"
            label = "Dry-run SQL ready." if self.state.dry_run else f"Returned {len(self.state.last_rows):,} row(s)."
            self.state.set_toast(label, "ok")
        except Exception as exc:
            self.state.last_nl_query = question
            self.state.last_error = exc
            self.state.set_toast("Query encountered an error (see details card).", "error")

    def _run_cross_query(self) -> None:
        """Prompt and run a cross-database federated query."""
        from teshq.core.connection import connection_manager, parse_connection_names
        from teshq.core.engine import TeshEngine
        from teshq.core.federation import CrossDatabaseOrchestrator

        conns = [c["name"] for c in connection_manager.list_connections()]
        if len(conns) < 2:
            self.state.set_toast("Add at least 2 named connections first to run cross-database queries.", "warn")
            return
        question = _prompt_line(f"Cross-DB question ({', '.join(conns)})")
        if not question:
            return
        target_spec = _prompt_line("Connections (comma-separated or 'all')", default="all") or "all"
        names = parse_connection_names(None, all_connections=True) if target_spec.lower() == "all" else (
            parse_connection_names(target_spec)
        )
        t0 = time.time()
        try:
            with console.status(f"[{Colors.PRIMARY}]Federating across {len(names)} DBs...[/{Colors.PRIMARY}]"):
                eng = TeshEngine(connection_name=names[0])
                orch = CrossDatabaseOrchestrator(connection_manager)
                plan = orch.synthesize_plan(nl_query=question, engine=eng, target_connections=names)
                fed_res = orch.execute_plan(plan, dry_run=self.state.dry_run)
            if not fed_res.success:
                raise RuntimeError(fed_res.error or "Federation failed")
            self.state.last_nl_query = question
            self.state.last_sql = "\n\n".join(f"-- [{sq.database}]\n{sq.sql}" for sq in plan.subqueries)
            self.state.last_dialect = "Multi-DB"
            self.state.last_parameters = {}
            self.state.last_rows = fed_res.rows or []
            self.state.last_latency_ms = int((time.time() - t0) * 1000)
            self.state.last_error = None
            self.state.active_view = "ask"
            self.state.set_toast(f"Federated {len(self.state.last_rows):,} row(s) across {', '.join(names)}.", "ok")
        except Exception as exc:
            self.state.last_error = exc
            self.state.set_toast("Cross-database query failed.", "error")

    def _export_last_results(self) -> None:
        """Export current Studio result rows into CSV, Excel, SQLite, or Parquet."""
        if not self.state.last_rows:
            self.state.set_toast("Run a query with rows before exporting.", "warn")
            return
        fmt = (_prompt_line("Export format (csv / excel / sqlite / parquet)", default="csv") or "csv").lower()
        import pandas as pd
        from teshq.cli.query import save_results

        df = pd.DataFrame(self.state.last_rows)
        key_map = {"csv": "csv_path", "excel": "excel_path", "xlsx": "excel_path",
                   "sqlite": "sqlite_path", "db": "sqlite_path", "parquet": "parquet_path"}
        kw_name = key_map.get(fmt)
        if not kw_name:
            self.state.set_toast(f"Unsupported export format '{fmt}'.", "error")
            return
        custom = _prompt_line("Output filename or Enter for auto-slug", default="auto") or "auto"
        target = "results" if custom == "auto" else custom
        saved = save_results(df, **{kw_name: target}, query_text=self.state.last_nl_query)
        path_shown = next(iter(saved.values()), target)
        self.state.set_toast(f"Exported to {path_shown}", "ok")

    def _copy_last_sql(self) -> None:
        """Copy last generated SQL to clipboard cleanly."""
        if not self.state.last_sql:
            self.state.set_toast("No generated SQL to copy yet.", "warn")
            return
        from teshq.cli.chat import copy_to_clipboard

        if copy_to_clipboard(self.state.last_sql):
            self.state.set_toast("SQL copied to clipboard.", "ok")
        else:
            self.state.set_toast("Clipboard utility unavailable on this terminal.", "warn")

    def _add_connection_flow(self) -> None:
        """Interactive Material-guided prompt to register a new named connection."""
        from teshq.cli.config import configure_database_interactive
        from teshq.core.connection import connection_manager

        name = _prompt_line("Connection name (e.g. prod, analytics)")
        if not name:
            return
        db_url = configure_database_interactive()
        make_def = (_prompt_line("Set as default connection? (y/n)", default="n") or "n").lower().startswith("y")
        desc = _prompt_line("Description (optional)", default="") or ""
        try:
            conn = connection_manager.add_connection(
                name=name,
                db_url=db_url,
                is_default=make_def,
                description=desc,
                overwrite=True,
                persist=True,
            )
            ok, msg = connection_manager.test_named_connection(conn.name)
            self.state.active_connection = conn.name
            self.state.set_toast(
                f"Saved '{conn.name}' ({'connected' if ok else msg}).",
                "ok" if ok else "warn",
            )
        except Exception as exc:
            self.state.set_toast(f"Failed to add connection: {exc}", "error")

    def _selected_connection_name(self) -> Optional[str]:
        """Return currently highlighted named connection in Databases view."""
        from teshq.core.connection import connection_manager

        conns = connection_manager.list_connections()
        if not conns:
            return self.state.active_connection
        idx = max(0, min(self.state.conn_cursor, len(conns) - 1))
        return conns[idx]["name"]

    def _introspect_active(self, target_conn: Optional[str] = None) -> None:
        """Introspect active or chosen connection and refresh Studio caches."""
        from teshq.core.connection import connection_manager
        from teshq.config.loader import get_database_url
        from teshq.core.introspect import introspect_db

        conn_name = target_conn or self.state.active_connection
        try:
            url = connection_manager.get_named_connection(conn_name).db_url if conn_name else get_database_url()
            if not url:
                self.state.set_toast("No database configured to introspect.", "warn")
                return
            with console.status(f"[{Colors.PRIMARY}]Introspecting schema...[/{Colors.PRIMARY}]"):
                res = introspect_db(db_url=url, include_sample_data=True)
            cnt = len(res.get("tables", {}))
            self.state.table_cursor = 0
            self.state.set_toast(f"Introspected {cnt} table(s)/view(s) into cache.", "ok")
        except Exception as exc:
            self.state.set_toast(f"Introspection failed: {exc}", "error")

    def _preview_selected_table(self) -> None:
        """Fetch top 10 sample rows for currently focused table in Schema view."""
        from teshq.cli.db import _build_preview_query, _resolve_introspect_target
        from teshq.core.connection import connection_manager

        graph = _load_active_schema_graph(self.state)
        all_tables = sorted(graph.get_all_tables())
        filtered = [t for t in all_tables if not self.state.schema_filter or fuzzy_match(self.state.schema_filter, t)]
        if not filtered:
            return
        tbl_name = filtered[max(0, min(self.state.table_cursor, len(filtered) - 1))]
        try:
            url, _ = _resolve_introspect_target(None, self.state.active_connection)
            sql = _build_preview_query(tbl_name, 10, url)
            rows = connection_manager.execute_query_with_timeout(
                url,
                sql,
                engine_name=self.state.active_connection or "default",
            )
            self.state.preview_table = tbl_name
            self.state.preview_rows = rows
            self.state.set_toast(f"Previewed {len(rows)} row(s) from '{tbl_name}'.", "ok")
        except Exception as exc:
            self.state.set_toast(f"Preview failed: {exc}", "error")

    def _run_wizard_or_setup(self, mode: str) -> None:
        """Run Setup Wizard, DB config, AI config, or Health Doctor interactively."""
        from teshq.cli.config import (
            configure_ai_interactive,
            configure_database_interactive,
            run_quick_wizard,
        )
        from teshq.config.loader import save_config
        from teshq.utils.health import HealthChecker

        console.clear()
        if mode == "wizard":
            cfg = run_quick_wizard()
            if cfg:
                save_config(cfg)
                self.state.set_toast("Setup wizard configuration saved.", "ok")
        elif mode == "db":
            db_url = configure_database_interactive()
            save_config({"DATABASE_URL": db_url})
            self.state.set_toast("Default database URL updated.", "ok")
        elif mode == "ai":
            cfg = configure_ai_interactive()
            if cfg:
                save_config(cfg)
                self.state.set_toast(f"AI provider updated to {cfg.get('LLM_PROVIDER', 'configured')}.", "ok")
        elif mode == "health":
            from teshq.cli.health import _render_health_checks_table

            with console.status("Running live health checks..."):
                checker = (
                    HealthChecker(connection_name=self.state.active_connection)
                    if self.state.active_connection
                    else HealthChecker()
                )
                report = checker.run_all_checks()
            _render_health_checks_table(report.get("checks", []))
            self.state.set_toast(f"Health check: {report.get('status', 'unknown').upper()}", "info")
            _pause_return()

    def _run_benchmark_in_studio(self) -> None:
        """Run benchmark queries in Studio and summarize pass rate & latency."""
        from pathlib import Path
        from teshq.cli.bench import _compute_bench_stats
        from teshq.config.loader import get_database_url
        from teshq.core.benchmark import BenchmarkRunner
        from teshq.core.connection import connection_manager

        default_q = "benchmarks/questions.yaml"
        q_path = _prompt_line("Benchmark questions YAML path", default=default_q) or default_q
        if not Path(q_path).exists():
            self.state.set_toast(f"Benchmark file not found: {q_path}", "warn")
            return
        try:
            url = (
                connection_manager.get_named_connection(self.state.active_connection).db_url
                if self.state.active_connection
                else get_database_url()
            )
            override = None if self.state.route_mode == "auto" else self.state.route_mode
            with console.status(f"[{Colors.PRIMARY}]Running Text-to-SQL benchmark...[/{Colors.PRIMARY}]"):
                runner = BenchmarkRunner(
                    questions_path=q_path,
                    db_url=url,
                    provider=override,
                    connection_name=self.state.active_connection,
                )
                results = runner.run()
            total, exec_ok, _exact_ok, _errs, avg_lat = _compute_bench_stats(results)
            self.state.bench_summary = {
                "passed": exec_ok,
                "total": total,
                "avg_latency_ms": avg_lat,
            }
            self.state.set_toast(f"Benchmark finished: {exec_ok}/{total} execution matches.", "ok")
        except Exception as exc:
            self.state.set_toast(f"Benchmark error: {exc}", "error")

    def _execute_hub_action(self, action_id: str) -> None:
        """Dispatch an action selected from Spotlight Command Hub."""
        handlers: Dict[str, Callable[[], None]] = {
            "ask_query": self._run_ask_question,
            "cross_query": self._run_cross_query,
            "open_chat": self._launch_chat_repl,
            "add_db": self._add_connection_flow,
            "test_dbs": self._test_all_connections,
            "introspect_db": self._introspect_active,
            "run_wizard": lambda: self._run_wizard_or_setup("wizard"),
            "run_health": lambda: self._run_wizard_or_setup("health"),
            "local_status": self._show_local_subscreen,
            "manage_models": self._show_models_subscreen,
            "run_bench": self._run_benchmark_in_studio,
            "show_pricing": self._show_pricing_subscreen,
        }
        fn = handlers.get(action_id)
        if fn:
            fn()

    def _launch_chat_repl(self) -> None:
        """Launch full multi-turn Chat REPL and return smoothly to Studio."""
        from teshq.cli.chat import interactive_chat

        interactive_chat(
            typer.Context,  # type: ignore[arg-type]
            connection=self.state.active_connection,
            local=(self.state.route_mode == "local"),
            cloud=(self.state.route_mode == "cloud"),
        )
        self.state.set_toast("Returned from Chat REPL.", "info")

    def _test_all_connections(self) -> None:
        """Run connectivity checks across named connections."""
        from teshq.core.connection import connection_manager

        conns = connection_manager.list_connections()
        if not conns:
            self.state.set_toast("No named connections to test.", "warn")
            return
        ok_cnt = sum(1 for c in conns if connection_manager.test_named_connection(c["name"])[0])
        kind = "ok" if ok_cnt == len(conns) else "warn"
        self.state.set_toast(f"Tested {len(conns)} connection(s): {ok_cnt} healthy.", kind)

    def _show_local_subscreen(self) -> None:
        from teshq.cli.local import local_status

        console.clear()
        local_status(as_json=False)
        _pause_return()

    def _show_models_subscreen(self) -> None:
        from teshq.cli.model import list_models

        console.clear()
        list_models(as_json=False)
        _pause_return()

    def _show_pricing_subscreen(self) -> None:
        from teshq.cli.analytics import show_pricing_info

        console.clear()
        show_pricing_info()
        _pause_return()

    def _handle_ask_key(self, key: str) -> bool:
        """Handle Ask & Query view hotkeys."""
        if key == "e":
            self._run_ask_question()
            return True
        if key == "x":
            self._run_cross_query()
            return True
        if key == "c":
            self._launch_chat_repl()
            return True
        if key == "d":
            self.state.dry_run = not self.state.dry_run
            self.state.set_toast(f"Dry-run {'enabled' if self.state.dry_run else 'disabled'}.", "info")
            return True
        if key == "l":
            order = ("auto", "cloud", "local")
            self.state.route_mode = order[(order.index(self.state.route_mode) + 1) % len(order)]
            self.state.set_toast(f"Provider route: {self.state.route_mode.upper()}.", "info")
            return True
        if key == "s":
            self._export_last_results()
            return True
        if key == "y":
            self._copy_last_sql()
            return True
        if key == "r" and self.state.last_nl_query:
            self._run_ask_question(preset=self.state.last_nl_query)
            return True
        return False

    def _handle_databases_key(self, key: str) -> bool:
        """Handle Databases view navigation and connection actions."""
        from teshq.core.connection import connection_manager

        conns = connection_manager.list_connections()
        if key in ("UP", "k") and conns:
            self.state.conn_cursor = (self.state.conn_cursor - 1) % len(conns)
            return True
        if key in ("DOWN", "j") and conns:
            self.state.conn_cursor = (self.state.conn_cursor + 1) % len(conns)
            return True
        if key == "a":
            self._add_connection_flow()
            return True
        if key == "t":
            self._test_all_connections()
            return True
        sel = self._selected_connection_name()
        if key in ("u", "ENTER") and sel:
            self.state.active_connection = sel
            self.state.set_toast(f"Switched active database to '{sel}'.", "ok")
            return True
        if key == "f" and sel:
            connection_manager.set_default_connection(sel, persist=True)
            self.state.set_toast(f"Default connection set to '{sel}'.", "ok")
            return True
        if key == "i" and sel:
            self._introspect_active(sel)
            return True
        if key == "D" and sel:
            connection_manager.remove_connection(sel, persist=True)
            if self.state.active_connection == sel:
                self.state.active_connection = None
            self.state.set_toast(f"Removed connection '{sel}'.", "info")
            return True
        return False

    def _handle_schema_key(self, key: str) -> bool:
        """Handle Schema Explorer navigation and inspection keys."""
        if key in ("UP", "k"):
            self.state.table_cursor = max(0, self.state.table_cursor - 1)
            return True
        if key in ("DOWN", "j"):
            self.state.table_cursor += 1
            return True
        if key == "f":
            filt = _prompt_line("Filter table name (empty clears)", default="")
            self.state.schema_filter = filt or ""
            self.state.table_cursor = 0
            return True
        if key in ("p", "ENTER"):
            self._preview_selected_table()
            return True
        if key == "i":
            self._introspect_active()
            return True
        if key == "e":
            self._run_ask_question()
            return True
        return False

    def _handle_setup_key(self, key: str) -> bool:
        """Handle Setup & Config workspace hotkeys."""
        actions: Dict[str, Callable[[], None]] = {
            "w": lambda: self._run_wizard_or_setup("wizard"),
            "b": lambda: self._run_wizard_or_setup("db"),
            "m": lambda: self._run_wizard_or_setup("ai"),
            "h": lambda: self._run_wizard_or_setup("health"),
            "o": self._show_local_subscreen,
            "g": self._show_models_subscreen,
        }
        fn = actions.get(key)
        if fn:
            fn()
            return True
        return False

    def _handle_insights_key(self, key: str) -> bool:
        """Handle Insights & Benchmark workspace hotkeys."""
        if key == "b":
            self._run_benchmark_in_studio()
            return True
        if key == "p":
            self._show_pricing_subscreen()
            return True
        if key == "R":
            from teshq.telemetry.analytics import reset_metrics

            ans = (_prompt_line("Reset local metrics? (y/n)", default="n") or "n").lower()
            if ans.startswith("y"):
                reset_metrics()
                self.state.set_toast("Local metrics reset.", "ok")
            return True
        return False

    def _handle_hub_key(self, key: str) -> bool:
        """Handle Spotlight Command Hub selection & filtering."""
        actions = _hub_actions()
        matched = [a for a in actions if not self.state.hub_filter or fuzzy_match(self.state.hub_filter, f"{a[1]} {a[2]}")]
        if key in ("UP", "k") and matched:
            self.state.hub_cursor = (self.state.hub_cursor - 1) % len(matched)
            return True
        if key in ("DOWN", "j") and matched:
            self.state.hub_cursor = (self.state.hub_cursor + 1) % len(matched)
            return True
        if key == "ENTER" and matched:
            chosen = matched[max(0, min(self.state.hub_cursor, len(matched) - 1))][0]
            self._execute_hub_action(chosen)
            return True
        if key == "/":
            self.state.hub_filter = _prompt_line("Filter commands (empty clears)", default="") or ""
            self.state.hub_cursor = 0
            return True
        return False

    def handle_key(self, key: str) -> None:
        """Route one normalized keypress through global and active-view handlers."""
        if key in ("QUIT", "q", "ESC") and not (key == "ESC" and self.state.active_view != "ask"):
            self.state.running = False
            return
        if key == "ESC":
            self.state.active_view = "ask"
            return
        if key in _VIEW_BY_KEY:
            self.state.active_view = _VIEW_BY_KEY[key]
            self.state.toast = ""
            return
        if key == "/":
            self.state.active_view = "hub"
            return
        if key == "TAB":
            self._cycle_active_connection()
            return

        dispatch = {
            "ask": self._handle_ask_key,
            "databases": self._handle_databases_key,
            "schema": self._handle_schema_key,
            "setup": self._handle_setup_key,
            "insights": self._handle_insights_key,
            "hub": self._handle_hub_key,
        }
        handler = dispatch.get(self.state.active_view)
        if handler:
            handler(key)

    def run(self) -> None:
        """Run the interactive Terminal Studio render/input loop safely."""
        while self.state.running:
            if sys.stdout.isatty():
                console.clear()
            console.print(render_studio_screen(self.state))
            key = _read_key_safe(self._input_reader)
            self.handle_key(key)


@app.callback(invoke_without_command=True)
def launch_studio(
    ctx: typer.Context,
    view: str = typer.Option(
        "ask",
        "--view",
        "-V",
        help="Initial Studio view: ask, databases, schema, setup, insights, or hub.",
    ),
    connection: Optional[str] = typer.Option(
        None,
        "--connection",
        "-c",
        help="Initial active named database connection.",
    ),
) -> None:
    """Launch the TESH-Query interactive Terminal Studio GUI."""
    if ctx.invoked_subcommand is not None:
        return
    studio = TerminalStudio(initial_view=view)
    if connection:
        studio.state.active_connection = connection
    studio.run()
