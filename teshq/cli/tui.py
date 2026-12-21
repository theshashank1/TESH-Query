"""Unified OpenCode-style Terminal Studio UI for TESH-Query.

Implements the official OpenCode TUI format and dark charcoal/peach palette:
  - Matte dark charcoal background (#0a0a0a) and layered panels (#141414 / #1e1e1e)
  - Signature left-accent vertical bar blocks (┃) without bulky double-box clutter
  - Session-first layout with Right Context Sidebar (wide) and bottom live Composer
  - Effortless natural-language typing in Ask view plus slash commands (/dbs, /schema,
    /setup, /insights, /hub, /use, /export, /copy, /dry, /route, /clear, /quit)
    and Ctrl+P / F1-F6 workspace switching.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
import os
import shutil
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from rich.align import Align
from rich.columns import Columns
from rich.console import Group, RenderableType
from rich.layout import Layout
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
import typer

from teshq.cli.ui import (
    OPENCODE_LEFT_BOX,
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
    help="Launch the OpenCode-style TESH-Query interactive Terminal Studio GUI.",
    invoke_without_command=True,
)

NAV_VIEWS: Tuple[Tuple[str, str, str, str], ...] = (
    ("ask", "1", "Ask & Explore", "Ask"),
    ("databases", "2", "Databases", "DBs"),
    ("schema", "3", "Schema", "Schema"),
    ("setup", "4", "Setup & Doctor", "Setup"),
    ("insights", "5", "Insights & Bench", "Stats"),
    ("hub", "6", "Command Palette", "Hub"),
)

_VIEW_BY_KEY = {key: vid for vid, key, _, _ in NAV_VIEWS}
_VIEW_TITLE = {vid: title for vid, _, title, _ in NAV_VIEWS}

_ESC_KEY_MAP: Dict[str, str] = {
    "[A": "UP",
    "OA": "UP",
    "[B": "DOWN",
    "OB": "DOWN",
    "[C": "RIGHT",
    "OC": "RIGHT",
    "[D": "LEFT",
    "OD": "LEFT",
    "[Z": "SHIFT_TAB",
    "OP": "F1",
    "OQ": "F2",
    "OR": "F3",
    "OS": "F4",
    "[11~": "F1",
    "[12~": "F2",
    "[13~": "F3",
    "[14~": "F4",
    "[15~": "F5",
    "[17~": "F6",
    "[3~": "DELETE",
    "[5~": "PAGE_UP",
    "[6~": "PAGE_DOWN",
    "[H": "HOME",
    "OH": "HOME",
    "[1~": "HOME",
    "[F": "END",
    "OF": "END",
    "[4~": "END",
    "1": "1",
    "2": "2",
    "3": "3",
    "4": "4",
    "5": "5",
    "6": "6",
}

_FN_VIEW_MAP: Dict[str, str] = {
    "F1": "ask",
    "F2": "databases",
    "F3": "schema",
    "F4": "setup",
    "F5": "insights",
    "F6": "hub",
}

_SLASH_HINTS: Tuple[str, ...] = (
    "/dbs",
    "/schema",
    "/setup",
    "/insights",
    "/hub",
    "/use",
    "/add",
    "/introspect",
    "/preview",
    "/cross",
    "/export",
    "/copy",
    "/dry",
    "/route",
    "/health",
    "/bench",
    "/clear",
    "/help",
    "/quit",
)


@dataclass
class StudioState:
    """Mutable session state for the OpenCode-style Terminal Studio."""

    active_view: str = "ask"
    active_connection: Optional[str] = None
    dry_run: bool = False
    route_mode: str = "auto"  # "auto" | "cloud" | "local"
    table_cursor: int = 0
    conn_cursor: int = 0
    hub_cursor: int = 0
    schema_filter: str = ""
    hub_filter: str = ""
    composer_text: str = ""
    query_history: List[str] = field(default_factory=list)
    history_cursor: int = -1
    query_count: int = 0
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
    suggested_prompts: List[str] = field(default_factory=list)
    toast: str = ""
    toast_kind: str = "info"  # "ok" | "warn" | "error" | "info"
    running: bool = True
    env_epoch: int = 0
    _cache_enabled: bool = False
    _env_cache_key: Optional[Tuple[Optional[str], str, int]] = None
    _env_cache_val: Optional[Tuple[str, str, str, int, List[str]]] = None

    def set_toast(self, message: str, kind: str = "info") -> None:
        """Set a single-line status toast in the Studio chrome."""
        self.toast = " ".join(str(message).splitlines()).strip()
        self.toast_kind = kind

    def invalidate_env(self) -> None:
        """Invalidate cached environment summary after config/schema/DB mutations."""
        self.env_epoch += 1
        self._env_cache_val = None


_CTRL_KEY_MAP: Dict[bytes, str] = {
    b"\x03": "QUIT",
    b"\x04": "QUIT",
    b"\r": "ENTER",
    b"\n": "ENTER",
    b"\t": "TAB",
    b"\x7f": "BACKSPACE",
    b"\x08": "BACKSPACE",
    b"\x10": "CTRL_P",
    b"\x0b": "CTRL_P",
    b"\x15": "CTRL_U",
    b"\x17": "CTRL_W",
    b"\x0c": "CTRL_L",
}


def _parse_escape_sequence(fd: int) -> str:
    """Read remaining CSI/SS3/Alt escape bytes without leaving stale input."""
    import select

    seq_bytes = bytearray()
    while len(seq_bytes) < 16 and select.select([fd], [], [], 0.03)[0]:
        chunk = os.read(fd, 1)
        if not chunk:
            break
        seq_bytes.extend(chunk)
        if len(seq_bytes) == 1 and seq_bytes[0] in range(ord("1"), ord("7")):
            break
        last = chunk[0]
        if len(seq_bytes) >= 2 and (64 <= last <= 126):
            break

    seq = seq_bytes.decode("utf-8", errors="ignore")
    if not seq:
        return "ESC"
    if seq in ("1", "2", "3", "4", "5", "6"):
        return f"F{seq}"
    return _ESC_KEY_MAP.get(seq, "NOOP")


def _read_raw_tty_key() -> str:
    """Read one normalized key token using POSIX termios raw input."""
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch_b = os.read(fd, 1)
        if not ch_b:
            return "QUIT"
        if ch_b in _CTRL_KEY_MAP:
            return _CTRL_KEY_MAP[ch_b]
        if ch_b == b"\x1b":
            return _parse_escape_sequence(fd)
        while (ch_b[0] & 0x80) and len(ch_b) < 4 and select.select([fd], [], [], 0.01)[0]:
            ch_b += os.read(fd, 1)
        return ch_b.decode("utf-8", errors="ignore")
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
        line = input("› ").strip()
    except (EOFError, KeyboardInterrupt):
        return "QUIT"
    return line or "ENTER"


def _prompt_line(label: str, default: str = "", secret: bool = False) -> Optional[str]:
    """Prompt cleanly in normal cooked mode, returning None if cancelled."""
    try:
        if sys.stdout.isatty():
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
        if secret:
            from getpass import getpass
            val = getpass(f"  {label}: ")
            return val if val else (default or None)
        from rich.markup import escape as _escape_markup

        suffix = f" [{default}]" if default else ""
        prompt_lbl = _escape_markup(f"{label}{suffix}")
        raw = console.input(f"  [bold {Colors.PRIMARY}]{prompt_lbl}:[/bold {Colors.PRIMARY}] ").strip()
        if raw == "" and default:
            return default
        return raw if raw else None
    except (KeyboardInterrupt, EOFError):
        return None


def _pause_return() -> None:
    """Pause after full-screen subcommands before returning to the OpenCode canvas."""
    try:
        if sys.stdout.isatty():
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
        console.input(f"\n  [{Colors.TEXT_MUTED}]Press Enter to return to Studio...[/{Colors.TEXT_MUTED}]")
    except (KeyboardInterrupt, EOFError):
        pass


def _truncate_text(val: str, limit: int) -> str:
    """Shorten string cleanly with an ellipsis when exceeding *limit*."""
    if limit <= 1:
        return val[:max(0, limit)]
    return val if len(val) <= limit else val[: limit - 1] + "…"


def _resolve_studio_env(state: StudioState) -> Tuple[str, str, str, int, List[str]]:
    """Gather lightweight environment status & cached table names cleanly."""
    cache_key = (state.active_connection, state.route_mode, state.env_epoch)
    if state._cache_enabled and state._env_cache_val is not None and state._env_cache_key == cache_key:
        return state._env_cache_val

    from teshq.cli.ui.env import _get_env_summary
    from teshq.config.loader import get_database_url
    from teshq.config.paths import get_db_schema_path
    from teshq.core.connection import connection_manager, resolve_effective_database_url
    from teshq.core.schema_graph import SchemaGraph

    override = None if state.route_mode == "auto" else state.route_mode
    db_status, db_type, llm_name, table_count = _get_env_summary(
        connection=state.active_connection,
        provider_override=override,
    )

    tables: List[str] = []
    try:
        t_url = (
            connection_manager.get_named_connection(state.active_connection).db_url
            if state.active_connection
            else resolve_effective_database_url(get_database_url(), manager=connection_manager)
        )
        schema_file = get_db_schema_path(t_url).parent / "schema.json" if t_url else None
        if schema_file and schema_file.exists():
            tables = sorted(SchemaGraph.from_schema_file(str(schema_file)).get_all_tables())
        elif not state.active_connection:
            tables = sorted(SchemaGraph.from_schema_file().get_all_tables())
    except Exception:
        tables = []
    result = (db_status, db_type, llm_name, max(table_count or 0, len(tables)), tables)
    if state._cache_enabled:
        state._env_cache_key = cache_key
        state._env_cache_val = result
    return result


def _render_top_bar(
    state: StudioState,
    db_status: str,
    db_type: str,
    llm_name: str,
    table_count: int,
    width: int = 120,
) -> Panel:
    """Render sleek OpenCode-style single-row charcoal header bar."""
    compact = width < 102
    is_err = "error" in db_status.lower() or "not" in db_status.lower()
    view_label = _VIEW_TITLE.get(state.active_view, "Session")
    conn_label = state.active_connection or "default"

    left = Text(no_wrap=True, overflow="ellipsis")
    left.append("┃ ", style=f"bold {Colors.PRIMARY}")
    left.append("tesh·query", style=f"bold {Colors.TEXT_PRIMARY}")
    left.append("  # ", style=Colors.TEXT_GHOST)
    left.append(view_label, style=f"bold {Colors.TEXT_SECONDARY}")

    right = Text(no_wrap=True, overflow="ellipsis", justify="right")
    right.append_text(Text.from_markup(status_dot("ai")))
    right.append(f" {_truncate_text(llm_name, 14 if compact else 24)}", style=Colors.AI_ACCENT)
    right.append(f" {Icons.separator()} ", style=Colors.TEXT_GHOST)
    right.append_text(Text.from_markup(status_dot("error" if is_err else "ok")))
    db_str = f" {db_type}" if compact else f" {db_type} ({conn_label}) · {table_count}t"
    right.append(db_str, style=Colors.TEXT_TERTIARY)
    right.append(f" {Icons.separator()} ", style=Colors.TEXT_GHOST)
    right.append("RO" if compact else "Read-Only", style=f"bold {Colors.SUCCESS}")

    row = Table.grid(expand=True, padding=(0, 1))
    row.add_column(ratio=1, style=f"on {Colors.BG_BASE}")
    row.add_column(justify="right", style=f"on {Colors.BG_BASE}")
    row.add_row(left, right)

    return Group(row, Rule(characters="─", style=Colors.BORDER_SUBTLE))


def _render_sidebar(
    state: StudioState,
    db_status: str,
    db_type: str,
    llm_name: str,
    table_count: int,
    table_names: List[str],
    body_height: int = 24,
) -> Panel:
    """Render authentic OpenCode Right Context Sidebar."""
    is_err = "error" in db_status.lower() or "not" in db_status.lower()
    conn_label = state.active_connection or "default"
    body = Text(no_wrap=True, overflow="ellipsis")

    body.append("Context\n", style=f"bold {Colors.TEXT_PRIMARY}")
    body.append(f"  Queries     {state.query_count}\n", style=Colors.TEXT_TERTIARY)
    lat = f"{state.last_latency_ms}ms" if state.last_latency_ms else "—"
    body.append(f"  Latency     {lat}\n", style=Colors.TEXT_TERTIARY)
    dry_lbl = "ON" if state.dry_run else "OFF"
    dry_clr = Colors.WARNING if state.dry_run else Colors.TEXT_MUTED
    body.append("  Dry-Run     ", style=Colors.TEXT_TERTIARY)
    body.append(f"{dry_lbl}\n", style=f"bold {dry_clr}")
    body.append("  Route       ", style=Colors.TEXT_TERTIARY)
    body.append(f"{state.route_mode.upper()}\n\n", style=f"bold {Colors.SQL_ACCENT}")

    body.append("Provider\n", style=f"bold {Colors.TEXT_PRIMARY}")
    body.append("  ", style="")
    body.append_text(Text.from_markup(status_dot("ai")))
    body.append(f" {_truncate_text(llm_name, 22)}\n\n", style=Colors.AI_ACCENT)

    body.append("Database\n", style=f"bold {Colors.TEXT_PRIMARY}")
    body.append("  ", style="")
    body.append_text(Text.from_markup(status_dot("error" if is_err else "ok")))
    body.append(f" {db_type} ({_truncate_text(conn_label, 12)})\n", style=Colors.TEXT_SECONDARY)
    body.append(f"  {Icons.shield()} Engine Read-Only\n\n", style=Colors.SUCCESS)

    body.append(f"Schema ({table_count})\n", style=f"bold {Colors.TEXT_PRIMARY}")
    max_tbls = max(2, min(12, body_height - 19))
    if table_names:
        for t in table_names[:max_tbls]:
            body.append(f"  · {_truncate_text(t, 23)}\n", style=Colors.TEXT_TERTIARY)
        if len(table_names) > max_tbls:
            body.append(f"  · +{len(table_names) - max_tbls} more\n", style=Colors.TEXT_MUTED)
    else:
        body.append("  Run /introspect\n", style=Colors.TEXT_MUTED)

    if body_height >= 22:
        body.append("\nWorkspaces\n", style=f"bold {Colors.TEXT_PRIMARY}")
        body.append("  /dbs  /schema  /setup\n", style=Colors.TEXT_MUTED)
        body.append("  /stats  /hub   Ctrl+P\n", style=Colors.TEXT_MUTED)

    return Panel(
        body,
        box=OPENCODE_LEFT_BOX,
        border_style=Colors.BORDER_DEFAULT,
        style=f"on {Colors.BG_BASE}",
        padding=(0, 1),
    )


def _render_tab_strip(state: StudioState, width: int = 80) -> Text:
    """Build single-row OpenCode workspace strip for narrow screens."""
    compact = width < 92
    bar = Text(" ", no_wrap=True, overflow="ellipsis")
    for idx, (vid, hotkey, title, short_title) in enumerate(NAV_VIEWS):
        label = short_title if compact else title
        if idx > 0:
            bar.append(" ", style="")
        if state.active_view == vid:
            bar.append(f" {hotkey}:{label} ", style=f"bold {Colors.BG_VOID} on {Colors.PRIMARY}")
        else:
            bar.append(f" {hotkey}:{label} ", style=f"{Colors.TEXT_TERTIARY} on {Colors.BG_BASE}")
    return bar


def _render_opencode_splash(state: StudioState, table_names: List[str]) -> RenderableType:
    """Render minimal OpenCode-inspired centered welcome canvas."""
    prompts = build_contextual_prompts(table_names)
    state.suggested_prompts = list(prompts)

    logo = Text(justify="center")
    logo.append("\n")
    logo.append("tesh", style=f"bold {Colors.TEXT_PRIMARY}")
    logo.append(" · ", style=Colors.TEXT_GHOST)
    logo.append("query\n", style=f"bold {Colors.PRIMARY}")
    logo.append("Natural Language → Dialect SQL · Read-Only Harness\n", style=Colors.TEXT_MUTED)

    tips = Text()
    tips.append("  Quick Commands\n", style=f"bold {Colors.TEXT_SECONDARY}")
    cmds = (
        ("/dbs", "Manage connections"),
        ("/schema", "Explore tables & keys"),
        ("/setup", "Configure DB & AI"),
        ("/hub", "Open Command Palette"),
    )
    for cmd, desc in cmds:
        tips.append(f"    {cmd:<12s}", style=f"bold {Colors.PRIMARY}")
        tips.append(f"{desc}\n", style=Colors.TEXT_TERTIARY)

    tips.append("\n  Try asking:\n", style=f"bold {Colors.TEXT_SECONDARY}")
    for sample in prompts[:2]:
        tips.append(f"    {Icons.prompt()} ", style=Colors.PRIMARY)
        tips.append(f'"{sample}"\n', style=Colors.TEXT_TERTIARY)

    tips_panel = Panel(
        tips,
        box=OPENCODE_LEFT_BOX,
        border_style=Colors.BORDER_DEFAULT,
        style=f"on {Colors.BG_BASE}",
        padding=(0, 1),
    )
    return Group(Align.center(logo), Text(""), tips_panel)


def _truncate_sql_preview(sql: str, max_lines: int) -> Tuple[str, int]:
    """Keep multi-line SQL previews compact when sharing canvas space with results."""
    lines = sql.splitlines()
    if len(lines) <= max_lines:
        return sql, max(1, len(lines))
    shown = lines[:max(1, max_lines - 1)]
    shown.append(f"-- … ({len(lines) - len(shown)} more line(s); /copy for full SQL)")
    return "\n".join(shown), len(shown)


def _render_ask_canvas(state: StudioState, table_names: List[str], body_height: int = 24) -> RenderableType:
    """Render OpenCode conversation stream (user block, SQL block, results/error) or splash."""
    if state.last_error is None and not state.last_sql:
        return _render_opencode_splash(state, table_names)

    parts: List[RenderableType] = []
    if state.last_nl_query:
        prompt_text = Text(no_wrap=True, overflow="ellipsis")
        prompt_text.append("Ask  ", style=f"bold {Colors.PRIMARY}")
        prompt_text.append(state.last_nl_query, style=f"bold {Colors.TEXT_PRIMARY}")
        parts.append(
            Panel(
                prompt_text,
                box=OPENCODE_LEFT_BOX,
                border_style=Colors.PRIMARY,
                style=f"on {Colors.BG_BASE}",
                padding=(0, 1),
            )
        )

    if state.last_error is not None:
        parts.append(render_error_card(state.last_error, context="Query"))
    elif state.last_sql:
        has_rows = bool(state.last_rows)
        sql_text = state.last_sql
        sql_lines = max(1, sql_text.count("\n") + 1)
        if has_rows:
            max_sql_lines = max(3, min(10, body_height // 3))
            sql_text, sql_lines = _truncate_sql_preview(sql_text, max_sql_lines)
        parts.append(render_sql_card(sql_text, dialect=state.last_dialect, parameters=state.last_parameters))
        if has_rows:
            headers = list(state.last_rows[0].keys())
            rows = [[r.get(h) for h in headers] for r in state.last_rows]
            overhead = (10 if state.last_nl_query else 7) + sql_lines
            max_rows = max(2, body_height - overhead)
            parts.append(
                render_results_table(
                    headers=headers,
                    rows=rows,
                    title="Results",
                    summary=f"{len(state.last_rows):,} row(s) · {state.last_latency_ms}ms · /export · /copy",
                    max_display=max_rows,
                )
            )
        elif not state.dry_run:
            parts.append(Text(f"  {Icons.info()} Query executed cleanly (0 rows).", style=Colors.TEXT_TERTIARY))

    return Group(*parts)


def _render_composer(state: StudioState, width: int = 90) -> Panel:
    """Render authentic OpenCode bottom prompt composer box."""
    content = Text(no_wrap=True, overflow="ellipsis")
    if state.composer_text:
        avail = max(16, width - 8)
        visible_text = (
            state.composer_text
            if len(state.composer_text) <= avail
            else "…" + state.composer_text[-(avail - 1):]
        )
        content.append(f"{Icons.prompt()} ", style=f"bold {Colors.PRIMARY}")
        content.append(visible_text, style=f"bold {Colors.TEXT_PRIMARY}")
        content.append("█\n", style=f"bold {Colors.PRIMARY}")
    else:
        content.append(f"{Icons.prompt()} ", style=f"bold {Colors.PRIMARY}")
        content.append("Ask anything in plain English, or type /command...", style=Colors.TEXT_MUTED)
        content.append("\n")

    conn_lbl = state.active_connection or "default"
    content.append("Ask", style=f"bold {Colors.PRIMARY}")
    content.append(f"  ·  {state.route_mode.upper()}  ·  {conn_lbl}", style=Colors.TEXT_TERTIARY)
    if state.dry_run:
        content.append("  ·  DRY-RUN", style=f"bold {Colors.WARNING}")
    if width >= 72:
        content.append("    [Enter] Run  [Tab] DB  [Ctrl+P] Commands", style=Colors.TEXT_GHOST)

    return Panel(
        content,
        box=OPENCODE_LEFT_BOX,
        border_style=Colors.BORDER_FOCUS,
        style=f"on {Colors.BG_BASE}",
        padding=(0, 1),
    )


def _render_databases_view(state: StudioState) -> Panel:
    """Render interactive multi-database connections manager in OpenCode style."""
    from teshq.config.loader import get_database_url
    from teshq.core.connection import connection_manager, mask_database_url
    from teshq.core.dialect import SQLDialect, detect_dialect

    conns = connection_manager.list_connections()
    env_url = get_database_url()
    if not conns:
        empty = Text()
        if env_url:
            dialect = detect_dialect(env_url)
            d_lbl = dialect.value if dialect != SQLDialect.GENERIC else "SQL DB"
            empty.append("  Active Environment Database (.env / config):\n", style=f"bold {Colors.TEXT_SECONDARY}")
            empty.append(f"    ● {d_lbl}: ", style=f"bold {Colors.SUCCESS}")
            empty.append(f"{mask_database_url(env_url)}\n\n", style=Colors.TEXT_PRIMARY)
            empty.append("  Press [i] to introspect or [a] to add named multi-DB connections.", style=Colors.TEXT_TERTIARY)
        else:
            empty.append(f"  {Icons.database()} No database connections configured yet.\n\n", style=Colors.TEXT_PRIMARY)
            empty.append(
                "  Press [a] to add your first database (SQLite, PostgreSQL, MySQL, DuckDB).",
                style=Colors.TEXT_TERTIARY,
            )
        return Panel(
            empty,
            title=f"[bold {Colors.PRIMARY}]{Icons.database()} Databases[/bold {Colors.PRIMARY}]",
            title_align="left",
            border_style=Colors.BORDER_FOCUS,
            box=OPENCODE_LEFT_BOX,
            style=f"on {Colors.BG_BASE}",
            padding=Spacing.NORMAL,
        )

    state.conn_cursor = max(0, min(state.conn_cursor, len(conns) - 1))
    tbl = Table(box=None, header_style=f"bold {Colors.PRIMARY}", padding=(0, 1), expand=True)
    tbl.add_column("", width=2, no_wrap=True)
    tbl.add_column("Name", style=f"bold {Colors.TEXT_PRIMARY}", no_wrap=True)
    tbl.add_column("Dialect", style=Colors.TEXT_SECONDARY, no_wrap=True)
    tbl.add_column("Default", justify="center", no_wrap=True)
    tbl.add_column("Active", justify="center", no_wrap=True)
    tbl.add_column("Target URI", style=Colors.TEXT_TERTIARY, overflow="ellipsis")

    for idx, conn in enumerate(conns):
        sel = f"[bold {Colors.PRIMARY}]▌[/bold {Colors.PRIMARY}]" if idx == state.conn_cursor else " "
        is_def = f"[bold {Colors.SUCCESS}]★[/bold {Colors.SUCCESS}]" if conn.get("is_default") else "[dim]—[/dim]"
        is_act = (
            f"[bold {Colors.AI_ACCENT}]●[/bold {Colors.AI_ACCENT}]"
            if state.active_connection == conn["name"]
            else "[dim]○[/dim]"
        )
        dialect_str = getattr(conn.get("dialect"), "value", conn.get("dialect", "SQL"))
        tbl.add_row(
            sel,
            Text(str(conn["name"])),
            Text(str(dialect_str)),
            is_def,
            is_act,
            Text(str(conn.get("masked_url", "—"))),
        )

    return Panel(
        tbl,
        title=f"[bold {Colors.PRIMARY}]{Icons.database()} Databases ({len(conns)})[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_FOCUS,
        box=OPENCODE_LEFT_BOX,
        style=f"on {Colors.BG_BASE}",
        padding=Spacing.NORMAL,
    )


def _load_active_schema_graph(state: StudioState):
    """Load SchemaGraph for active connection or configured default database."""
    from teshq.config.loader import get_database_url
    from teshq.config.paths import get_db_schema_path
    from teshq.core.connection import connection_manager, resolve_effective_database_url
    from teshq.core.schema_graph import SchemaGraph

    t_url = None
    if state.active_connection:
        try:
            t_url = connection_manager.get_named_connection(state.active_connection).db_url
        except KeyError:
            t_url = None
    if not t_url:
        t_url = resolve_effective_database_url(get_database_url(), manager=connection_manager)
    if t_url:
        schema_file = get_db_schema_path(t_url).parent / "schema.json"
        if schema_file.exists():
            return SchemaGraph.from_schema_file(str(schema_file))
    return SchemaGraph.from_schema_file()


def _render_schema_table_detail(
    graph: Any,
    table_name: str,
    state: StudioState,
    body_height: int = 24,
) -> RenderableType:
    """Build right-hand column & live preview detail card for *table_name*."""
    cols = graph.get_columns_for_table(table_name) if graph else []
    if not cols:
        return Text("  Select a table to inspect columns.", style=Colors.TEXT_MUTED)

    fk_map = {
        fk.get("constrained_column"): fk.get("referred_table")
        for fk in graph.get_foreign_keys_for_table(table_name)
    }

    has_preview = state.preview_table == table_name and bool(state.preview_rows)
    max_cols = max(5, (body_height - (12 if has_preview else 6)))

    col_tbl = Table(box=None, header_style=f"bold {Colors.PRIMARY}", padding=(0, 1))
    col_tbl.add_column("Column", style=f"bold {Colors.TEXT_PRIMARY}")
    col_tbl.add_column("Type", style=Colors.TEXT_SECONDARY)
    col_tbl.add_column("Key / Rel", style=Colors.AI_ACCENT)

    for col in cols[:max_cols]:
        c_name = col.get("name", "")
        flags = []
        if col.get("primary_key"):
            flags.append(f"{Icons.key()} PK")
        if c_name in fk_map:
            flags.append(f"{Icons.link()} {fk_map[c_name]}")
        col_tbl.add_row(
            Text(str(c_name)),
            Text(str(col.get("type", ""))),
            Text(" ".join(flags)) if flags else Text("—", style="dim"),
        )

    blocks: List[RenderableType] = [col_tbl]
    if len(cols) > max_cols:
        blocks.append(Text(f"  … +{len(cols) - max_cols} more column(s)", style=Colors.TEXT_MUTED))
    if has_preview:
        headers = list(state.preview_rows[0].keys())
        rows = [[r.get(h) for h in headers] for r in state.preview_rows]
        blocks.append(
            render_results_table(
                headers=headers,
                rows=rows,
                title=f"Preview: {table_name}",
                max_display=max(3, body_height - max_cols - 8),
            )
        )
    return Group(*blocks)


def _render_schema_view(state: StudioState, body_height: int = 24) -> Panel:
    """Render Schema Explorer with OpenCode charcoal surface."""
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
            border_style=Colors.BORDER_FOCUS,
            box=OPENCODE_LEFT_BOX,
            style=f"on {Colors.BG_BASE}",
            padding=Spacing.NORMAL,
        )

    if not filtered:
        return Panel(
            Text(f"  No tables match filter '{state.schema_filter}'. Press [f] to clear filter.", style=Colors.WARNING),
            title=f"[bold {Colors.PRIMARY}]{Icons.table()} Schema Explorer[/bold {Colors.PRIMARY}]",
            title_align="left",
            border_style=Colors.BORDER_FOCUS,
            box=OPENCODE_LEFT_BOX,
            style=f"on {Colors.BG_BASE}",
            padding=Spacing.NORMAL,
        )

    state.table_cursor = max(0, min(state.table_cursor, len(filtered) - 1))
    selected_name = filtered[state.table_cursor]

    list_lines = Text()
    if state.schema_filter:
        list_lines.append(f"Filter: {state.schema_filter}\n\n", style=f"bold {Colors.AI_ACCENT}")
    visible_rows = max(6, body_height - (6 if state.schema_filter else 4))
    start_idx = max(0, min(state.table_cursor - visible_rows // 2, max(0, len(filtered) - visible_rows)))
    for offset, tbl_name in enumerate(filtered[start_idx:start_idx + visible_rows]):
        real_idx = start_idx + offset
        col_cnt = len(graph.get_columns_for_table(tbl_name)) if graph else 0
        cnt_lbl = f" ({col_cnt})" if col_cnt else ""
        if real_idx == state.table_cursor:
            list_lines.append(f"{Icons.block()} {tbl_name}{cnt_lbl}\n", style=f"bold {Colors.PRIMARY}")
        else:
            list_lines.append(f"  {tbl_name}{cnt_lbl}\n", style=Colors.TEXT_TERTIARY)

    detail = _render_schema_table_detail(graph, selected_name, state, body_height=body_height)
    content = Columns([list_lines, detail], expand=True, equal=False)
    return Panel(
        content,
        title=(
            f"[bold {Colors.PRIMARY}]{Icons.table()} "
            f"Schema Explorer ({len(filtered)}/{len(all_tables)})[/bold {Colors.PRIMARY}]"
        ),
        title_align="left",
        border_style=Colors.BORDER_FOCUS,
        box=OPENCODE_LEFT_BOX,
        style=f"on {Colors.BG_BASE}",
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

    tbl.add_row("Default Database URL", Text(str(db_url)))
    tbl.add_row("Named Connections", f"{named_count} configured")
    tbl.add_row("Active AI Provider", Text(provider.upper()))
    if provider == "azure":
        tbl.add_row("Azure Endpoint", Text(str(config_map.get("AZURE_OPENAI_ENDPOINT") or "Missing")))
        tbl.add_row("Azure Deployment", Text(str(config_map.get("AZURE_OPENAI_DEPLOYMENT") or "Missing")))
    elif provider == "local":
        tbl.add_row("Local GGUF Model", Text(str(config_map.get("LOCAL_MODEL_PATH") or "Auto-detect ~/.teshq/models")))
    else:
        key_state = (
            f"[{Colors.SUCCESS}]Configured[/{Colors.SUCCESS}]"
            if config_map.get("GEMINI_API_KEY")
            else f"[{Colors.ERROR}]Missing[/{Colors.ERROR}]"
        )
        tbl.add_row("Gemini API Key", key_state)
        tbl.add_row("Gemini Model", Text(str(config_map.get("GEMINI_MODEL") or "gemini-2.0-flash-lite")))
    tbl.add_row("llama-cpp Runtime", f"[{Colors.SUCCESS}]Installed[/{Colors.SUCCESS}]" if local_ok else "Not installed")
    tbl.add_row("Local GGUF Models", f"{installed_models} downloaded")

    return Panel(
        tbl,
        title=f"[bold {Colors.PRIMARY}]{Icons.gear()} Setup & Doctor[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_FOCUS,
        box=OPENCODE_LEFT_BOX,
        style=f"on {Colors.BG_BASE}",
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
            style=Colors.SUCCESS,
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
        border_style=Colors.BORDER_FOCUS,
        box=OPENCODE_LEFT_BOX,
        style=f"on {Colors.BG_BASE}",
        padding=Spacing.NORMAL,
    )


def _hub_actions() -> List[Tuple[str, str, str]]:
    """Canonical catalog of interactive Studio actions for OpenCode Command Palette."""
    return [
        ("ask_query", "Ask Natural Language Question", "Generate SQL and query active database"),
        ("cross_query", "Cross-Database Federated Query", "Query & join across multiple named connections"),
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


def _render_hub_view(state: StudioState, body_height: int = 24) -> Panel:
    """Render OpenCode Spotlight Command Palette."""
    actions = _hub_actions()
    matched = [a for a in actions if not state.hub_filter or fuzzy_match(state.hub_filter, f"{a[1]} {a[2]}")]
    state.hub_cursor = max(0, min(state.hub_cursor, max(0, len(matched) - 1)))

    filter_header = Text(no_wrap=True, overflow="ellipsis")
    filter_header.append("  Search: ", style=Colors.TEXT_TERTIARY)
    filter_header.append(state.hub_filter or "type [/] to filter commands", style=f"bold {Colors.PRIMARY}")

    parts: List[RenderableType] = [filter_header, Text("")]
    if not matched:
        parts.append(Text("  No matching commands. Press [/] to reset filter.", style=Colors.WARNING))
    else:
        max_items = max(5, body_height - 6)
        start = max(0, min(state.hub_cursor - max_items // 2, max(0, len(matched) - max_items)))
        visible = matched[start:start + max_items]

        tbl = Table(box=None, show_header=False, padding=(0, 1), expand=True)
        tbl.add_column("Marker", width=2, min_width=2, no_wrap=True)
        tbl.add_column("Action", ratio=1, no_wrap=True, overflow="ellipsis")
        tbl.add_column("Description", ratio=2, no_wrap=True, overflow="ellipsis")

        for offset, (_aid, label, desc) in enumerate(visible):
            real_idx = start + offset
            is_sel = real_idx == state.hub_cursor
            marker = f"[bold {Colors.PRIMARY}]{Icons.block()}[/bold {Colors.PRIMARY}]" if is_sel else " "
            lbl_style = f"bold {Colors.PRIMARY}" if is_sel else Colors.TEXT_PRIMARY
            desc_style = Colors.TEXT_SECONDARY if is_sel else Colors.TEXT_MUTED
            tbl.add_row(marker, Text(label, style=lbl_style), Text(desc, style=desc_style))
        parts.append(tbl)
        if len(matched) > max_items:
            parts.append(
                Text(f"\n  Showing {start + 1}-{start + len(visible)} of {len(matched)} actions", style=Colors.TEXT_MUTED)
            )

    return Panel(
        Group(*parts),
        title=f"[bold {Colors.PRIMARY}]{Icons.search()} Command Palette[/bold {Colors.PRIMARY}]",
        title_align="left",
        border_style=Colors.BORDER_FOCUS,
        box=OPENCODE_LEFT_BOX,
        style=f"on {Colors.BG_BASE}",
        padding=Spacing.NORMAL,
    )


_VIEW_HINTS: Dict[str, str] = {
    "ask": "Type query + Enter · /help Commands · Ctrl+P Palette · Tab DB · Ctrl+C Quit",
    "databases": "[↑/↓] Sel  [a] Add  [u/Enter] Use  [f] Default  [t] Test  [i] Introspect  [D] Del",
    "schema": "[↑/↓] Table  [f] Filter  [p/Enter] Preview  [i] Introspect  [e] Query",
    "setup": "[w] Wizard  [b] DB  [m] AI  [h] Health  [o] Local  [g] Models",
    "insights": "[b] Benchmark  [p] Pricing  [R] Reset Metrics",
    "hub": "[↑/↓] Select  [Enter] Run Action  [/] Filter",
}


def _render_footer(state: StudioState, width: int = 120) -> Text:
    """Build toast notification + OpenCode bottom keybind bar."""
    footer = Text(no_wrap=True, overflow="ellipsis")
    if state.toast:
        dot = status_dot(state.toast_kind)
        footer.append("  ")
        footer.append_text(Text.from_markup(dot))
        toast_msg = _truncate_text(state.toast, max(20, width - 8))
        footer.append(f" {toast_msg}\n", style=f"bold {Colors.TEXT_PRIMARY}")

    hint = _VIEW_HINTS.get(state.active_view, "")
    nav_tail = "" if state.active_view == "ask" else "  ·  [ESC] Back  [1-6] Views  [q] Quit"
    full_line = _truncate_text(f"  {hint}{nav_tail}", width - 2)
    footer.append(full_line, style=Colors.TEXT_MUTED)
    return footer


def render_studio_screen(state: StudioState) -> RenderableType:
    """Compose the full OpenCode TUI layout bounded strictly to terminal dimensions."""
    db_status, db_type, llm_name, table_count, table_names = _resolve_studio_env(state)
    term_size = shutil.get_terminal_size((110, 32))
    width = term_size.columns
    height = max(20, term_size.lines)

    top_bar = _render_top_bar(state, db_status, db_type, llm_name, table_count, width=width)
    footer = _render_footer(state, width=width)
    foot_size = 2 if state.toast else 1
    wide_mode = width >= 96
    is_ask = state.active_view == "ask"
    composer_size = 4 if is_ask else 0
    body_height = max(10, height - 2 - foot_size - (0 if wide_mode else 1))
    canvas_height = max(8, body_height - composer_size)

    view_map = {
        "ask": lambda: _render_ask_canvas(state, table_names, body_height=canvas_height),
        "databases": lambda: _render_databases_view(state),
        "schema": lambda: _render_schema_view(state, body_height=canvas_height),
        "setup": _render_setup_view,
        "insights": lambda: _render_insights_view(state),
        "hub": lambda: _render_hub_view(state, body_height=canvas_height),
    }
    main_content = view_map.get(state.active_view, view_map["ask"])()

    if is_ask:
        left_pane = Layout(name="left_pane")
        left_pane.split_column(
            Layout(main_content, name="stream", ratio=1),
            Layout(_render_composer(state, width=width - (30 if wide_mode else 0)), name="composer", size=4),
        )
    else:
        left_pane = Layout(main_content, name="left_pane")

    root = Layout()
    if wide_mode:
        sidebar = _render_sidebar(
            state, db_status, db_type, llm_name, table_count, table_names, body_height=body_height
        )
        body = Layout(name="body")
        body.split_row(
            Layout(left_pane, name="canvas", ratio=1),
            Layout(sidebar, name="sidebar", size=30),
        )
        root.split_column(
            Layout(top_bar, name="top", size=2),
            body,
            Layout(footer, name="footer", size=foot_size),
        )
        return root

    tabs = _render_tab_strip(state, width=width)
    root.split_column(
        Layout(top_bar, name="top", size=2),
        Layout(tabs, name="tabs", size=1),
        Layout(left_pane, name="canvas", ratio=1),
        Layout(footer, name="footer", size=foot_size),
    )
    return root


class TerminalStudio:
    """OpenCode-style Interactive Terminal Studio orchestrating TESH-Query."""

    def __init__(self, initial_view: str = "ask", input_reader: Optional[Callable[[], str]] = None) -> None:
        valid_views = {v[0] for v in NAV_VIEWS}
        resolved_view = initial_view if initial_view in valid_views else "ask"
        self.state = StudioState(active_view=resolved_view)
        self._input_reader = input_reader
        self._last_layout_key: Optional[Tuple[str, int, int]] = None

    def _cycle_active_connection(self) -> None:
        """Cycle Studio active connection across named connections via Tab."""
        from teshq.core.connection import connection_manager

        names = [c["name"] for c in connection_manager.list_connections()]
        if not names:
            self.state.set_toast("No named connections configured; run /add or press [2].", "warn")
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
        """Execute a natural-language question inside the OpenCode session canvas."""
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
            self.state.query_count += 1
            self.state.active_view = "ask"
            label = "Dry-run SQL ready." if self.state.dry_run else f"Returned {len(self.state.last_rows):,} row(s)."
            self.state.set_toast(label, "ok")
        except Exception as exc:
            self.state.last_nl_query = question
            self.state.last_error = exc
            self.state.set_toast("Query encountered an error (see details card).", "error")

    def _run_cross_query(self, preset: Optional[str] = None) -> None:
        """Prompt and run a cross-database federated query."""
        from teshq.core.connection import connection_manager, parse_connection_names
        from teshq.core.engine import TeshEngine
        from teshq.core.federation import CrossDatabaseOrchestrator

        conns = [c["name"] for c in connection_manager.list_connections()]
        if len(conns) < 2:
            self.state.set_toast("Add at least 2 named connections first to run cross-database queries.", "warn")
            return
        question = preset or _prompt_line(f"Cross-DB question ({', '.join(conns)})")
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
            self.state.query_count += 1
            self.state.active_view = "ask"
            self.state.set_toast(f"Federated {len(self.state.last_rows):,} row(s) across {', '.join(names)}.", "ok")
        except Exception as exc:
            self.state.last_error = exc
            self.state.set_toast("Cross-database query failed.", "error")

    def _export_last_results(self, fmt_arg: Optional[str] = None) -> None:
        """Export current Studio result rows into CSV, Excel, SQLite, Parquet, or JSONL."""
        if not self.state.last_rows:
            self.state.set_toast("Run a query with rows before exporting.", "warn")
            return
        chosen_fmt = fmt_arg or _prompt_line("Export format (csv / excel / sqlite / parquet / jsonl)", default="csv")
        fmt = (chosen_fmt or "csv").lower()
        from teshq.utils.save import (
            resolve_output_path, save_to_csv, save_to_excel, save_to_jsonl, save_to_parquet, save_to_sqlite,
        )

        writers = {
            "csv": ("csv", save_to_csv),
            "excel": ("xlsx", save_to_excel),
            "xlsx": ("xlsx", save_to_excel),
            "sqlite": ("db", lambda df, p: save_to_sqlite(df, p, table_name="results")),
            "db": ("db", lambda df, p: save_to_sqlite(df, p, table_name="results")),
            "parquet": ("parquet", save_to_parquet),
            "jsonl": ("jsonl", save_to_jsonl),
        }
        spec = writers.get(fmt)
        if not spec:
            self.state.set_toast(f"Unsupported export format '{fmt}'.", "error")
            return
        ext, writer_fn = spec
        custom = _prompt_line("Output filename or Enter for auto-slug", default="auto") or "auto"
        try:
            resolved, display = resolve_output_path(
                query_text=self.state.last_nl_query,
                ext=ext,
                custom_path=None if custom == "auto" else custom,
            )
            writer_fn(self.state.last_rows, str(resolved))
            self.state.set_toast(f"Exported to {display}", "ok")
        except Exception as exc:
            self.state.set_toast(f"Export failed: {exc}", "error")

    def _copy_last_sql(self) -> None:
        """Copy last generated SQL to clipboard cleanly."""
        if not self.state.last_sql:
            self.state.set_toast("No generated SQL to copy yet.", "warn")
            return
        from teshq.cli.ui.env import copy_to_clipboard

        if copy_to_clipboard(self.state.last_sql):
            self.state.set_toast("SQL copied to clipboard.", "ok")
        else:
            self.state.set_toast("Clipboard utility unavailable on this terminal.", "warn")

    def _add_connection_flow(self) -> None:
        """Interactive prompt to register a new named database connection."""
        from teshq.cli.config import configure_database_interactive
        from teshq.core.connection import connection_manager

        name = _prompt_line("Connection name (e.g. prod, analytics)")
        if not name:
            self.state.set_toast("Add connection cancelled.", "info")
            return
        try:
            db_url = configure_database_interactive()
            make_def = (_prompt_line("Set as default connection? (y/n)", default="n") or "n").lower().startswith("y")
            desc = _prompt_line("Description (optional)", default="") or ""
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
            self.state.preview_table = None
            self.state.preview_rows = []
            self.state.invalidate_env()
            self.state.set_toast(
                f"Saved '{conn.name}' ({'connected' if ok else msg}).",
                "ok" if ok else "warn",
            )
        except (KeyboardInterrupt, EOFError, typer.Abort, typer.Exit):
            self.state.set_toast("Add connection cancelled.", "info")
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
        from teshq.config.loader import get_database_url
        from teshq.core.connection import connection_manager, resolve_effective_database_url
        from teshq.core.introspect import introspect_db

        conn_name = target_conn or self.state.active_connection
        try:
            url = (
                connection_manager.get_named_connection(conn_name).db_url
                if conn_name
                else resolve_effective_database_url(get_database_url(), manager=connection_manager)
            )
            if not url:
                self.state.set_toast("No database configured to introspect.", "warn")
                return
            with console.status(f"[{Colors.PRIMARY}]Introspecting schema...[/{Colors.PRIMARY}]"):
                res = introspect_db(db_url=url, include_sample_data=True)
            cnt = len(res.get("tables", {}))
            self.state.table_cursor = 0
            self.state.invalidate_env()
            self.state.set_toast(f"Introspected {cnt} table(s)/view(s) into cache.", "ok")
        except Exception as exc:
            self.state.set_toast(f"Introspection failed: {exc}", "error")

    def _preview_selected_table(self, explicit_table: Optional[str] = None) -> None:
        """Fetch top 10 sample rows for currently focused or named table."""
        from teshq.cli.db import _build_preview_query, _resolve_introspect_target
        from teshq.core.connection import connection_manager

        try:
            tbl_name = explicit_table
            if not tbl_name:
                graph = _load_active_schema_graph(self.state)
                all_tables = sorted(graph.get_all_tables())
                filtered = [
                    t for t in all_tables
                    if not self.state.schema_filter or fuzzy_match(self.state.schema_filter, t)
                ]
                if not filtered:
                    return
                tbl_name = filtered[max(0, min(self.state.table_cursor, len(filtered) - 1))]
            url, _ = _resolve_introspect_target(None, self.state.active_connection)
            sql = _build_preview_query(tbl_name, 10, url)
            with console.status(f"[{Colors.PRIMARY}]Previewing '{tbl_name}'...[/{Colors.PRIMARY}]"):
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

    def _apply_config_mode(self, mode: str) -> None:
        """Execute one interactive configuration subflow and persist results."""
        from teshq.cli.config import (
            configure_ai_interactive,
            configure_database_interactive,
            run_quick_wizard,
        )
        from teshq.config.loader import save_config
        from teshq.config.settings import _invalidate_settings_cache

        if mode == "db":
            save_config({"DATABASE_URL": configure_database_interactive()})
            _invalidate_settings_cache()
            self.state.invalidate_env()
            self.state.set_toast("Default database URL updated.", "ok")
            return
        cfg = run_quick_wizard() if mode == "wizard" else configure_ai_interactive()
        if not cfg:
            return
        save_config(cfg)
        _invalidate_settings_cache()
        self.state.invalidate_env()
        msg = (
            "Setup wizard configuration saved."
            if mode == "wizard"
            else f"AI provider updated to {cfg.get('LLM_PROVIDER', 'configured')}."
        )
        self.state.set_toast(msg, "ok")

    def _run_wizard_or_setup(self, mode: str) -> None:
        """Run Setup Wizard, DB config, AI config, or Health Doctor interactively."""
        from teshq.utils.health import HealthChecker

        if sys.stdout.isatty():
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
        self._last_layout_key = None
        console.clear()
        try:
            if mode == "health":
                self._run_health_subscreen(HealthChecker)
            else:
                self._apply_config_mode(mode)
        except (KeyboardInterrupt, EOFError, typer.Abort, typer.Exit):
            self.state.set_toast("Setup cancelled.", "info")
        except Exception as exc:
            self.state.set_toast(f"Setup failed: {exc}", "error")
            _pause_return()

    def _run_health_subscreen(self, checker_cls: Any) -> None:
        """Render interactive health report panel and wait for user acknowledgment."""
        from teshq.cli.health import _render_health_checks_table

        with console.status("Running live health checks..."):
            checker = (
                checker_cls(connection_name=self.state.active_connection)
                if self.state.active_connection
                else checker_cls()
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
        from teshq.core.connection import connection_manager, resolve_effective_database_url

        default_q = "benchmarks/questions.yaml"
        q_path = _prompt_line("Benchmark questions YAML path", default=default_q) or default_q
        if not Path(q_path).exists():
            self.state.set_toast(f"Benchmark file not found: {q_path}", "warn")
            return
        try:
            url = (
                connection_manager.get_named_connection(self.state.active_connection).db_url
                if self.state.active_connection
                else resolve_effective_database_url(get_database_url(), manager=connection_manager)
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
        """Dispatch an action selected from Command Palette."""
        handlers: Dict[str, Callable[[], None]] = {
            "ask_query": self._run_ask_question,
            "cross_query": self._run_cross_query,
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

    def _test_all_connections(self) -> None:
        """Run connectivity checks across named connections or active .env database."""
        from teshq.config.loader import get_database_url
        from teshq.core.connection import connection_manager
        from teshq.core.connectors import UnifiedDatabaseConnector

        conns = connection_manager.list_connections()
        if not conns:
            env_url = get_database_url()
            if not env_url:
                self.state.set_toast("No database connections configured to test.", "warn")
                return
            ok, msg = UnifiedDatabaseConnector().test_connection(env_url)
            self.state.set_toast(
                "Default environment DB connected." if ok else f"Connection test failed: {msg}",
                "ok" if ok else "error",
            )
            return
        ok_cnt = sum(1 for c in conns if connection_manager.test_named_connection(c["name"])[0])
        kind = "ok" if ok_cnt == len(conns) else "warn"
        self.state.set_toast(f"Tested {len(conns)} connection(s): {ok_cnt} healthy.", kind)

    def _run_subscreen(self, fn: Callable[[], None], label: str) -> None:
        """Render a full-screen helper CLI view cleanly with cursor restore and pause."""
        if sys.stdout.isatty():
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
        self._last_layout_key = None
        console.clear()
        try:
            fn()
            _pause_return()
        except (KeyboardInterrupt, EOFError, typer.Abort):
            self.state.set_toast(f"{label} cancelled.", "info")
        except typer.Exit as exc:
            if getattr(exc, "exit_code", 0):
                self.state.set_toast(f"{label} exited with code {exc.exit_code}.", "error")
            _pause_return()
        except Exception as exc:
            self.state.set_toast(f"{label} failed: {exc}", "error")
            _pause_return()

    def _show_local_subscreen(self) -> None:
        from teshq.cli.local import local_status

        self._run_subscreen(lambda: local_status(as_json=False), "Local runtime diagnostics")

    def _show_models_subscreen(self) -> None:
        from teshq.cli.model import list_models

        self._run_subscreen(lambda: list_models(as_json=False), "Model listing")

    def _show_pricing_subscreen(self) -> None:
        from teshq.cli.analytics import show_pricing_info

        self._run_subscreen(show_pricing_info, "Pricing table")

    def _cycle_route(self, target: Optional[str] = None) -> None:
        order = ("auto", "cloud", "local")
        if target is not None:
            if target not in order:
                self.state.set_toast(f"Invalid route '{target}'. Choose auto, cloud, or local.", "warn")
                return
            self.state.route_mode = target
        else:
            self.state.route_mode = order[(order.index(self.state.route_mode) + 1) % len(order)]
        self.state.set_toast(f"Provider route: {self.state.route_mode.upper()}.", "info")

    def _handle_slash_utility(self, cmd: str, arg: str) -> bool:
        """Handle operational slash commands (/dry, /route, /export, /copy, /use, etc.)."""
        if cmd == "/use" and arg:
            self._select_active_db(arg)
            return True
        if cmd in ("/auto", "/cloud", "/local"):
            self._cycle_route(cmd[1:])
            return True
        if cmd == "/route":
            self._cycle_route(arg.lower() if arg else None)
            return True
        if cmd in ("/dry", "/dry-run"):
            self.state.dry_run = not self.state.dry_run
            self.state.set_toast(f"Dry-run {'enabled' if self.state.dry_run else 'disabled'}.", "info")
            return True
        if cmd == "/export":
            self._export_last_results(arg or None)
            return True
        if cmd == "/copy":
            self._copy_last_sql()
            return True
        if cmd == "/clear":
            self.state.last_sql = None
            self.state.last_nl_query = None
            self.state.last_rows = []
            self.state.last_error = None
            self.state.set_toast("Session output cleared.", "info")
            return True
        return False

    def _dispatch_slash_command(self, raw: str) -> None:
        """Parse and execute an OpenCode slash command entered in the composer."""
        parts = raw.strip().split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        view_cmds = {
            "/dbs": "databases",
            "/db": "databases",
            "/schema": "schema",
            "/tables": "schema",
            "/setup": "setup",
            "/config": "setup",
            "/insights": "insights",
            "/stats": "insights",
            "/hub": "hub",
            "/commands": "hub",
        }
        if cmd in ("/quit", "/exit", "/q"):
            self.state.running = False
            return
        if cmd in view_cmds:
            self.state.active_view = view_cmds[cmd]
            self.state.toast = ""
            return
        if self._handle_slash_utility(cmd, arg):
            return
        self._dispatch_action_slash(cmd, arg)

    def _dispatch_action_slash(self, cmd: str, arg: str) -> None:
        """Handle database/tool execution slash commands cleanly."""
        action_map: Dict[str, Callable[[], None]] = {
            "/add": self._add_connection_flow,
            "/introspect": self._introspect_active,
            "/test": self._test_all_connections,
            "/cross": lambda: self._run_cross_query(preset=arg or None),
            "/health": lambda: self._run_wizard_or_setup("health"),
            "/bench": self._run_benchmark_in_studio,
            "/help": lambda: setattr(self.state, "active_view", "hub"),
            "/preview": lambda: (
                self._preview_selected_table(explicit_table=arg) if arg else setattr(self.state, "active_view", "schema")
            ),
            "/rerun": lambda: (
                self._run_ask_question(preset=self.state.last_nl_query)
                if self.state.last_nl_query
                else self.state.set_toast("No previous query to rerun.", "warn")
            ),
        }
        fn = action_map.get(cmd)
        if fn:
            fn()
        else:
            self.state.set_toast(f"Unknown command '{cmd}'. Press Ctrl+P or type /hub.", "warn")

    def _submit_composer(self) -> None:
        """Submit non-empty composer text as NL SQL query or /command."""
        text = self.state.composer_text.strip()
        self.state.composer_text = ""
        self.state.history_cursor = -1
        if not text:
            self.state.set_toast("Type a natural language question or /help.", "info")
            return
        self.state.query_history.append(text)
        if text.startswith("/"):
            self._dispatch_slash_command(text)
            return
        self._run_ask_question(preset=text)

    def _autocomplete_composer(self) -> None:
        """Complete partial /command prefix inside composer cleanly."""
        prefix = self.state.composer_text.strip().lower()
        matches = [c for c in _SLASH_HINTS if c.startswith(prefix)]
        if len(matches) == 1:
            self.state.composer_text = matches[0] + " "
        elif matches:
            self.state.set_toast("  ".join(matches[:6]), "info")

    def _recall_composer_history(self, direction: int) -> None:
        """Navigate query history using Up (-1) or Down (+1) in Ask composer."""
        hist = self.state.query_history
        if not hist:
            return
        if self.state.history_cursor == -1:
            self.state.history_cursor = len(hist) - 1 if direction < 0 else -1
        else:
            self.state.history_cursor = self.state.history_cursor + direction
        if 0 <= self.state.history_cursor < len(hist):
            self.state.composer_text = hist[self.state.history_cursor]
        else:
            self.state.history_cursor = -1
            self.state.composer_text = ""

    def _handle_ask_key(self, key: str) -> bool:
        """Handle live OpenCode composer typing, history, and submission."""
        if key == "ENTER":
            self._submit_composer()
            return True
        if key == "BACKSPACE":
            self.state.composer_text = self.state.composer_text[:-1]
            return True
        if key == "CTRL_U":
            self.state.composer_text = ""
            return True
        if key == "CTRL_W":
            trimmed = self.state.composer_text.rstrip()
            cut = trimmed.rfind(" ")
            self.state.composer_text = trimmed[: cut + 1] if cut >= 0 else ""
            return True
        if key == "UP":
            self._recall_composer_history(-1)
            return True
        if key == "DOWN":
            self._recall_composer_history(1)
            return True
        if len(key) == 1 and key.isprintable():
            self.state.composer_text += key
            return True
        return False

    def _select_active_db(self, name: str) -> None:
        """Activate *name* and reset stale table/preview state."""
        self.state.active_connection = name
        self.state.preview_table = None
        self.state.preview_rows = []
        self.state.table_cursor = 0
        self.state.set_toast(f"Switched active database to '{name}'.", "ok")

    def _delete_selected_db(self, manager: Any, name: str) -> None:
        """Confirm and remove named connection *name*."""
        ans = (_prompt_line(f"Remove connection '{name}'? (y/n)", default="n") or "n").lower()
        if not ans.startswith("y"):
            self.state.set_toast("Removal cancelled.", "info")
            return
        manager.remove_connection(name, persist=True)
        if self.state.active_connection == name:
            self.state.active_connection = None
            self.state.preview_table = None
            self.state.preview_rows = []
            self.state.table_cursor = 0
        self.state.invalidate_env()
        self.state.set_toast(f"Removed connection '{name}'.", "info")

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
        if key == "i":
            self._introspect_active(sel)
            return True
        if not sel:
            return False
        if key in ("u", "ENTER"):
            self._select_active_db(sel)
            return True
        if key == "f":
            connection_manager.set_default_connection(sel, persist=True)
            self.state.set_toast(f"Default connection set to '{sel}'.", "ok")
            return True
        if key == "D":
            self._delete_selected_db(connection_manager, sel)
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
            self.state.active_view = "ask"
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
        """Handle Command Palette selection & filtering."""
        actions = _hub_actions()
        filt = self.state.hub_filter
        matched = [a for a in actions if not filt or fuzzy_match(filt, f"{a[1]} {a[2]}")]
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

    def _handle_global_shortcut(self, key: str) -> bool:
        """Handle cross-view shortcuts without hijacking live Ask composer typing."""
        if key == "QUIT":
            self.state.running = False
            return True
        if key == "CTRL_L":
            self._last_layout_key = None
            return True
        if key == "NOOP":
            return True
        if key == "CTRL_P":
            self.state.active_view = "hub" if self.state.active_view != "hub" else "ask"
            self.state.toast = ""
            return True
        if key in _FN_VIEW_MAP:
            self.state.active_view = _FN_VIEW_MAP[key]
            self.state.toast = ""
            return True
        if key == "ESC":
            self.state.toast = ""
            if self.state.active_view != "ask":
                self.state.active_view = "ask"
            else:
                self.state.composer_text = ""
                self.state.last_error = None
            return True
        if key == "TAB":
            if self.state.active_view == "ask" and self.state.composer_text.startswith("/"):
                self._autocomplete_composer()
            else:
                self._cycle_active_connection()
            return True
        return False

    def handle_key(self, key: str) -> None:
        """Route one normalized keypress through OpenCode composer or active subview."""
        if self._handle_global_shortcut(key):
            return
        if self.state.active_view != "ask":
            if key == "q":
                self.state.running = False
                return
            if key in _VIEW_BY_KEY:
                self.state.active_view = _VIEW_BY_KEY[key]
                self.state.toast = ""
                return
            if key == "/" and self.state.active_view != "hub":
                self.state.active_view = "hub"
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

    def _draw_frame(self, use_alt_screen: bool) -> None:
        """Render the current OpenCode Studio frame without flicker or scroll overflow."""
        frame = render_studio_screen(self.state)
        if use_alt_screen:
            dims = shutil.get_terminal_size((110, 32))
            layout_key = (self.state.active_view, dims.columns, dims.lines)
            seq = "\x1b[?25l\x1b[H\x1b[2J" if layout_key != self._last_layout_key else "\x1b[?25l\x1b[H"
            self._last_layout_key = layout_key
            with console.capture() as capture:
                console.print(frame, end="")
            # Strip final newline so a full-height Layout never scrolls row 0 off screen
            body = capture.get().rstrip("\r\n")
            sys.stdout.write(seq + body)
            sys.stdout.flush()
        else:
            if sys.stdout.isatty():
                console.clear()
            console.print(frame)

    def run(self) -> None:
        """Run the interactive OpenCode Terminal Studio render/input loop safely."""
        use_alt_screen = (
            self._input_reader is None
            and sys.stdin.isatty()
            and sys.stdout.isatty()
            and console.is_terminal
            and console.color_system is not None
        )
        self.state._cache_enabled = self._input_reader is None
        if use_alt_screen:
            sys.stdout.write("\x1b[?1049h\x1b[?25l")
            sys.stdout.flush()
        try:
            while self.state.running:
                self._draw_frame(use_alt_screen)
                key = _read_key_safe(self._input_reader)
                try:
                    self.handle_key(key)
                except (KeyboardInterrupt, EOFError):
                    self.state.running = False
                except Exception as exc:
                    self.state.set_toast(f"Action failed: {exc}", "error")
        finally:
            self.state._cache_enabled = False
            if use_alt_screen:
                sys.stdout.write("\x1b[?25h\x1b[?1049l")
                sys.stdout.flush()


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
    """Launch the TESH-Query interactive OpenCode-style Terminal Studio GUI."""
    if ctx.invoked_subcommand is not None:
        return
    with suppress(Exception):
        from dotenv import load_dotenv
        load_dotenv()
    studio = TerminalStudio(initial_view=view)
    if connection:
        studio.state.active_connection = connection
    studio.run()
