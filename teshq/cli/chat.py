"""
Interactive Chat / REPL Mode for TESH-Query (`teshq chat` / `teshq repl`).

Structured around clean REPL state, declarative slash-command dispatch,
cognitive progress tracking, and a unified Slate & Ocean Teal presentation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import typer
from rich.text import Text
from rich.tree import Tree

from teshq.cli.ui.banner import print_hero_banner, print_hud, print_suggested_prompts
from teshq.cli.ui.blocks import CommandBlock, QUERY_STAGES, StageTracker
from teshq.cli.ui.cards import print_error_card, print_sql_card
from teshq.cli.ui.palette import SLASH_COMMANDS, print_help_sheet
from teshq.cli.ui.status_bar import print_status_bar
from teshq.cli.ui.tables import render_results_table
from teshq.cli.ui.theme import Colors, Icons, console
from teshq.config.loader import get_database_url as get_db_url, get_settings
from teshq.core.engine import TeshEngine
from teshq.utils.output import QueryResult
from teshq.utils.save import (
    resolve_output_path,
    save_to_csv,
    save_to_excel,
    save_to_jsonl,
    save_to_parquet,
    save_to_sqlite,
)


app = typer.Typer(help="Interactive multi-turn SQL chat session.")

_LOCAL_MODEL_LABELS: Tuple[Tuple[str, str], ...] = (
    ("qwen2.5-coder-1.5b", "Qwen2.5-Coder 1.5B"),
    ("qwen2.5-coder-3b", "Qwen2.5-Coder 3B"),
    ("qwen2.5-coder-7b", "Qwen2.5-Coder 7B"),
)

_EXIT_COMMANDS = frozenset({"/exit", "/quit", "/q", "exit", "quit", ":q", "q"})

_NUMBERED_SUCCESS_ACTIONS: Dict[str, str] = {
    "1": "/copy sql",
    "2": "/copy results",
    "3": "/export csv",
    "4": "/explain",
    "5": "/rerun",
}

_NUMBERED_ERROR_ACTIONS: Dict[str, str] = {
    "1": "/rerun",
    "2": "/explain",
    "3": "/copy error",
}

_TEXT_COMMAND_ALIASES: Dict[str, str] = {
    "copy sql": "/copy sql",
    "copy": "/copy sql",
    "copy results": "/copy results",
    "copy data": "/copy results",
    "copy error": "/copy error",
    "rerun": "/rerun",
    "retry": "/rerun",
    "explain": "/explain",
    "export": "/export",
    "tables": "/tables",
    "schema": "/schema",
    "clear": "/clear",
    "cls": "/clear",
    "help": "/help",
    "?": "/help",
    "history": "/history",
    "hist": "/history",
}

_EXPORT_FORMAT_MAP: Dict[str, Tuple[str, Tuple[str, ...], Callable[..., Any]]] = {
    "excel": ("xlsx", (".xlsx", ".xls"), save_to_excel),
    "xlsx": ("xlsx", (".xlsx", ".xls"), save_to_excel),
    "xls": ("xlsx", (".xlsx", ".xls"), save_to_excel),
    "sqlite": ("db", (".db", ".sqlite", ".sqlite3"), lambda df, p: save_to_sqlite(df, p, table_name="results")),
    "db": ("db", (".db", ".sqlite", ".sqlite3"), lambda df, p: save_to_sqlite(df, p, table_name="results")),
    "parquet": ("parquet", (".parquet",), save_to_parquet),
    "pq": ("parquet", (".parquet",), save_to_parquet),
    "jsonl": ("jsonl", (".jsonl",), save_to_jsonl),
    "json": ("jsonl", (".jsonl",), save_to_jsonl),
    "csv": ("csv", (".csv",), save_to_csv),
}


@dataclass
class _ReplState:
    """Mutable session state shared cleanly across interactive REPL handlers."""

    connection: Optional[str]
    target_db_url: Optional[str]
    provider_override: Optional[str]
    db_status: str
    db_type: str
    db_name: str
    llm_name: str
    table_count: Optional[int]
    chat_session: Optional[Any] = None
    last_sql: Optional[str] = None
    last_parameters: Optional[Dict[str, Any]] = None
    last_result: Optional[QueryResult] = None
    last_nl_query: Optional[str] = None
    last_dialect: str = "SQL"
    last_error: Optional[str] = None
    session_queries: int = 0
    session_total_time: float = 0.0
    session_total_tokens: int = 0
    session_history: List[str] = field(default_factory=list)
    pt_session: Optional[Any] = None
    pt_formatted_text: Optional[Any] = None
    pt_history_cls: Optional[Any] = None


def _resolve_local_model_label() -> str:
    """Determine a short display label for the configured local GGUF model."""
    models_dir = Path.home() / ".teshq" / "models"
    if not models_dir.exists():
        return "Local (Local GGUF)"

    ggufs = sorted(models_dir.glob("*.gguf"))
    if not ggufs:
        return "Local (Local GGUF)"

    stem = ggufs[0].stem
    for needle, label in _LOCAL_MODEL_LABELS:
        if needle in stem:
            return f"Local ({label})"
    return f"Local ({stem[:20]})"


def _resolve_llm_display_name(settings: Any, provider_override: Optional[str]) -> str:
    """Resolve the display name for the active LLM provider."""
    prov = (provider_override or settings.llm_provider or "google").lower()
    if prov == "azure":
        return "Azure OpenAI"
    if prov == "local":
        return _resolve_local_model_label()
    return settings.gemini_model or "Gemini 2.0 Flash"


def _resolve_db_url_from_config(connection: Optional[str]) -> Optional[str]:
    """Resolve active database URL using named connections or default config."""
    if connection:
        from teshq.core.connection import connection_manager
        return connection_manager.get_named_connection(connection).db_url

    db_url = get_db_url()
    if db_url:
        return db_url

    try:
        from teshq.core.connection import connection_manager
        return connection_manager.get_named_connection(None).db_url
    except Exception:
        return None


def _read_table_count_from_json(json_path: Path) -> Optional[int]:
    """Read table count from a schema JSON payload if valid and non-empty."""
    if not json_path.exists():
        return None
    try:
        with open(json_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        tables_dict = data.get("tables", {}) if isinstance(data, dict) else {}
        return len(tables_dict) if tables_dict else None
    except Exception:
        return None


def _read_table_count_from_txt(schema_path: Path) -> Optional[int]:
    """Read table count from minimal or legacy schema text files."""
    if not schema_path.exists():
        return None
    import re

    content = schema_path.read_text(encoding="utf-8", errors="ignore")
    header_match = re.search(r"^--\s*(\d+)\s+table\(s\)", content, re.MULTILINE)
    if header_match:
        return int(header_match.group(1))
    tables = [line for line in content.splitlines() if line.startswith(("TABLE ", "Table "))]
    return len(tables) if tables else None


def _count_cached_tables(db_url: Optional[str]) -> Optional[int]:
    """Count cached schema tables from per-DB/global schema.json, schema.txt, or cache files."""
    import hashlib
    from teshq.config.paths import SCHEMA_DIR, get_db_schema_path, get_schema_path

    json_candidates: List[Path] = []
    txt_candidates: List[Path] = []
    if db_url:
        per_db_dir = get_db_schema_path(db_url).parent
        json_candidates.append(per_db_dir / "schema.json")
        txt_candidates.append(per_db_dir / "schema.txt")
    json_candidates.append(get_schema_path("schema.json"))
    txt_candidates.append(get_schema_path("schema.txt"))

    for path in json_candidates:
        if (count := _read_table_count_from_json(path)) is not None:
            return count

    for path in txt_candidates:
        if (count := _read_table_count_from_txt(path)) is not None:
            return count

    if not SCHEMA_DIR.exists():
        return None

    pattern = (
        f"schema_cache_*_{hashlib.md5(db_url.encode()).hexdigest()}.json"
        if db_url
        else "schema_cache_*.json"
    )
    for candidate in sorted(SCHEMA_DIR.glob(pattern), key=os.path.getmtime, reverse=True):
        if (count := _read_table_count_from_json(candidate)) is not None:
            return count
    return None


def _get_env_summary(
    connection: Optional[str] = None,
    provider_override: Optional[str] = None,
) -> tuple[str, str, str, Optional[int]]:
    """Gather quick environment status for the HUD without raising."""
    db_type = "Database"
    db_status = "Not Connected"
    llm_name = "Gemini 2.0"
    table_count: Optional[int] = None
    db_url: Optional[str] = None

    try:
        settings = get_settings()
        llm_name = _resolve_llm_display_name(settings, provider_override)
        db_url = _resolve_db_url_from_config(connection)
        if db_url:
            from teshq.core.dialect import SQLDialect, detect_dialect
            dialect = detect_dialect(db_url)
            db_type = dialect.value if dialect != SQLDialect.GENERIC else "SQL DB"
            db_status = "Connected"
    except Exception:
        pass

    try:
        table_count = _count_cached_tables(db_url)
    except Exception:
        pass

    return db_status, db_type, llm_name, table_count


def _extract_db_name(db_url: Optional[str]) -> str:
    """Extract a clean, human-readable database name from a connection URL."""
    if not db_url:
        return ""
    try:
        parsed = urlparse(db_url)
        qs = parse_qs(parsed.query)
        if "catalog" in qs and "schema" in qs:
            return f"{qs['catalog'][0]}.{qs['schema'][0]}"
        if "schema" in qs:
            return qs["schema"][0]
        if "catalog" in qs:
            return qs["catalog"][0]
        if "sqlite" in db_url.lower():
            raw_name = parsed.path.strip("/").split("/")[-1] if parsed.path else ""
            stem = raw_name.rsplit(".", 1)[0] if "." in raw_name else raw_name
            return stem or "sqlite"
        if parsed.path and parsed.path.strip("/"):
            return parsed.path.strip("/").split("/")[-1]
        return parsed.hostname or ""
    except Exception:
        return ""


def _load_schema_graph(engine: TeshEngine) -> Any:
    """Retrieve schema graph from active engine or fallback schema cache."""
    if hasattr(engine, "_get_schema_graph"):
        try:
            graph = engine._get_schema_graph()
            if graph and graph.get_all_tables():
                return graph
        except Exception:
            pass

    from teshq.config.paths import get_db_schema_path
    from teshq.core.schema_graph import SchemaGraph

    db_url = getattr(engine, "_db_url", None)
    if db_url:
        per_db_path = get_db_schema_path(db_url).parent / "schema.json"
        if per_db_path.exists():
            return SchemaGraph.from_schema_file(str(per_db_path))
    return SchemaGraph.from_schema_file()


def _format_schema_column(col: Dict[str, Any], fk_col_map: Dict[str, str]) -> str:
    """Format a single schema column entry with PK/FK badges."""
    name = col.get("name", "")
    ctype = col.get("type", "")
    badges: List[str] = []
    if col.get("primary_key", False):
        badges.append(f"[bold {Colors.WARNING}]{Icons.key()} PK[/bold {Colors.WARNING}]")
    if name in fk_col_map:
        badges.append(
            f"[{Colors.AI_ACCENT}]{Icons.link()} FK {Icons.arrow()} {fk_col_map[name]}[/{Colors.AI_ACCENT}]"
        )
    badge_str = f"  {' '.join(badges)}" if badges else ""
    return (
        f"[{Colors.TEXT_TERTIARY}]{name}[/{Colors.TEXT_TERTIARY}] "
        f"[{Colors.TEXT_MUTED}]({ctype})[/{Colors.TEXT_MUTED}]{badge_str}"
    )


def _render_schema_tree(engine: TeshEngine) -> Tree:
    """Build a visual Rich Tree of the database schema."""
    db_url = getattr(engine, "_db_url", "") or ""
    dialect = getattr(engine, "_dialect", "SQL") or "SQL"
    db_name = _extract_db_name(db_url) or "Database Schema"

    root = Tree(
        f"[bold {Colors.PRIMARY}]{Icons.database()} {db_name}"
        f"[/bold {Colors.PRIMARY}] [{Colors.TEXT_MUTED}]({str(dialect).upper()})[/{Colors.TEXT_MUTED}]",
        guide_style=Colors.BORDER_DEFAULT,
    )

    try:
        graph = _load_schema_graph(engine)
        all_tables = graph.get_all_tables()
        if not all_tables:
            root.add(
                f"[italic {Colors.TEXT_MUTED}]No cached schema found. "
                f"Introspecting live database schema...[/italic {Colors.TEXT_MUTED}]"
            )
            return root

        for tbl in sorted(all_tables):
            cols = graph.get_columns_for_table(tbl)
            fk_col_map = {
                fk.get("constrained_column"): fk.get("referred_table")
                for fk in graph.get_foreign_keys_for_table(tbl)
            }
            tbl_node = root.add(
                f"[bold {Colors.TEXT_PRIMARY}]{Icons.table()} {tbl}[/bold {Colors.TEXT_PRIMARY}] "
                f"[{Colors.TEXT_MUTED}]({len(cols)} cols)[/{Colors.TEXT_MUTED}]"
            )
            for col in cols:
                tbl_node.add(_format_schema_column(col, fk_col_map))
    except Exception as exc:
        root.add(f"[{Colors.ERROR}]Could not parse schema: {exc}[/{Colors.ERROR}]")

    return root


def _render_session_summary(query_count: int, total_time_s: float, total_tokens: int) -> Text:
    """Render a compact session summary on exit."""
    summary = Text()
    summary.append(f"\n  {Icons.check()} ", style=f"bold {Colors.SUCCESS}")
    parts = [f"{query_count} quer{'ies' if query_count != 1 else 'y'}"]
    if total_time_s > 0:
        parts.append(f"{total_time_s:.1f}s total")
    if total_tokens > 0:
        parts.append(f"{total_tokens:,} tokens")
    summary.append(f" {Icons.separator()} ".join(parts), style=Colors.TEXT_TERTIARY)
    summary.append("\n")
    return summary


def copy_to_clipboard(text: str) -> bool:
    """Copy text to system clipboard across Windows, macOS, and Linux without extra dependencies."""
    if not text:
        return False

    platform_cmds: Dict[str, List[List[str]]] = {
        "win32": [["clip"]],
        "darwin": [["pbcopy"]],
    }
    candidates = platform_cmds.get(
        sys.platform,
        [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]],
    )

    payload = text.encode("utf-8")
    for cmd in candidates:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            proc.communicate(payload)
            if proc.returncode == 0:
                return True
        except Exception:
            continue
    return False


def clear_terminal_screen() -> None:
    """Clear terminal screen and scrollback buffer across platforms."""
    try:
        os.system("cls" if os.name == "nt" else "clear")
    except Exception:
        pass
    console.clear()


def clear_command_history() -> None:
    """Clear interactive input history so Up-arrow begins fresh."""
    import importlib

    for mod_name in ("_pyrepl.readline", "readline"):
        try:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, "clear_history"):
                mod.clear_history()
        except Exception:
            pass

    if sys.platform == "win32":
        try:
            os.system("doskey /listsize=0 >nul 2>&1")
            os.system("doskey /listsize=50 >nul 2>&1")
        except Exception:
            pass


def _create_repl_session():
    """Create a prompt_toolkit session on interactive TTY terminals."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None, None, None

    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
        from prompt_toolkit.completion import WordCompleter
        from prompt_toolkit.formatted_text import FormattedText
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.styles import Style

        words = list(dict.fromkeys(
            [cmd.split()[0] for cmd, _ in SLASH_COMMANDS] + ["/quit", "/q", "exit", "quit"]
        ))
        completer = WordCompleter(words, ignore_case=True, sentence=True)
        pt_style = Style.from_dict({
            "bottom-toolbar": f"bg:{Colors.SURFACE_1} {Colors.TEXT_TERTIARY}",
            "bottom-toolbar.text": Colors.TEXT_TERTIARY,
            "completion-menu.completion": f"bg:{Colors.SURFACE_1} #E2E8F0",
            "completion-menu.completion.current": f"bg:{Colors.PRIMARY} {Colors.BG_BASE} bold",
            "scrollbar.background": f"bg:{Colors.SURFACE_1}",
            "scrollbar.button": f"bg:{Colors.BORDER_DEFAULT}",
        })
        session = PromptSession(
            history=InMemoryHistory(),
            completer=completer,
            complete_while_typing=True,
            auto_suggest=AutoSuggestFromHistory(),
            style=pt_style,
        )
        return session, FormattedText, InMemoryHistory
    except Exception:
        return None, None, None


def _build_repl_toolbar(
    formatted_text_cls: Any,
    db_status: str,
    db_type: str,
    db_name: str,
    llm_name: str,
    session_queries: int,
) -> Any:
    """Build a Slate & Ocean Teal bottom status bar for the prompt_toolkit REPL."""
    is_err = "error" in db_status.lower() or "not" in db_status.lower()
    dot_color = Colors.ERROR if is_err else Colors.SUCCESS
    db_label = f"{db_type} {db_name}".strip() if db_name else db_type
    q_word = "query" if session_queries == 1 else "queries"
    return formatted_text_cls([
        (f"fg:{dot_color} bold", " ● "),
        (f"fg:{Colors.TEXT_TERTIARY}", db_label),
        (f"fg:{Colors.BORDER_DEFAULT}", "  ·  "),
        (f"fg:{Colors.AI_ACCENT}", llm_name),
        (f"fg:{Colors.BORDER_DEFAULT}", "  ·  "),
        (f"fg:{Colors.TEXT_TERTIARY}", f"{session_queries} {q_word}"),
        (f"fg:{Colors.BORDER_DEFAULT}", "  ·  "),
        (f"fg:{Colors.PRIMARY_HOVER}", "/help"),
        (f"fg:{Colors.TEXT_MUTED}", " commands  "),
        (f"fg:{Colors.PRIMARY_HOVER}", "/exit"),
        (f"fg:{Colors.TEXT_MUTED}", " quit"),
    ])


def _resolve_target_db(connection: Optional[str]) -> tuple[Optional[str], str]:
    """Resolve initial database URL and display name for the session."""
    try:
        target_url = _resolve_db_url_from_config(connection)
        if not target_url:
            return None, ""
        label = connection if connection else _extract_db_name(target_url)
        return target_url, label
    except Exception:
        return None, ""


def _read_user_input(state: _ReplState) -> str:
    """Read a trimmed command line from TTY prompt_toolkit or plain console fallback."""
    if state.pt_session is not None and state.pt_formatted_text is not None:
        pt_prompt = state.pt_formatted_text([
            (f"fg:{Colors.PRIMARY_HOVER} bold", "◆ "),
            ("bold", "teshq "),
            (f"fg:{Colors.TEXT_MUTED}", "› "),
        ])

        def _toolbar():
            return _build_repl_toolbar(
                state.pt_formatted_text,
                state.db_status,
                state.db_type,
                state.db_name,
                state.llm_name,
                state.session_queries,
            )

        return state.pt_session.prompt(pt_prompt, bottom_toolbar=_toolbar).strip()

    prompt_str = (
        f"[bold {Colors.PRIMARY_HOVER}]◆[/bold {Colors.PRIMARY_HOVER}] "
        f"[bold {Colors.TEXT_PRIMARY}]teshq[/bold {Colors.TEXT_PRIMARY}] "
        f"[{Colors.TEXT_MUTED}]›[/{Colors.TEXT_MUTED}] "
    )
    return console.input(prompt_str).strip()


def _resolve_shortcut(clean_input: str, state: _ReplState) -> str:
    """Normalize numbered chips and plain aliases into canonical slash commands."""
    if clean_input.startswith("/"):
        return clean_input

    candidate = clean_input.lower()
    if candidate in ("1", "2", "3", "4", "5") and (state.last_sql or state.last_error or state.last_nl_query):
        action_map = _NUMBERED_ERROR_ACTIONS if (state.last_error and not state.last_sql) else _NUMBERED_SUCCESS_ACTIONS
        return action_map.get(candidate, clean_input)

    if candidate.startswith("export "):
        return f"/{clean_input}"

    return _TEXT_COMMAND_ALIASES.get(candidate, clean_input)


def _ensure_session(state: _ReplState, context: str) -> Optional[Any]:
    """Lazily initialize and return the underlying TeshChatSession."""
    if state.chat_session is not None:
        return state.chat_session
    try:
        from teshq.api import TeshQuery
        client = TeshQuery(
            db_url=state.target_db_url,
            provider=state.provider_override,
            connection_name=state.connection,
        )
        state.chat_session = client.create_session()
        return state.chat_session
    except Exception as exc:
        print_error_card(exc, context=context)
        return None


def _cmd_help(_parts: List[str], _state: _ReplState) -> Optional[str]:
    print_help_sheet()
    return None


def _cmd_clear(_parts: List[str], state: _ReplState) -> Optional[str]:
    clear_command_history()
    if state.pt_session is not None and state.pt_history_cls is not None:
        state.pt_session.history = state.pt_history_cls()
    clear_terminal_screen()
    print_status_bar(
        db_status=state.db_status,
        db_type=state.db_type,
        db_name=state.db_name,
        llm_model=state.llm_name,
        schema_tables_count=state.table_count,
        session_queries=state.session_queries,
    )
    console.print()
    return None


def _cmd_tables(parts: List[str], state: _ReplState) -> Optional[str]:
    target_conn = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    if target_conn:
        try:
            from teshq.api import TeshQuery
            temp_client = TeshQuery(provider=state.provider_override, connection_name=target_conn)
            console.print()
            console.print(_render_schema_tree(temp_client.engine))
            console.print()
        except Exception as exc:
            print_error_card(exc, context=f"Schema Inspection ({target_conn})")
        return None

    session = _ensure_session(state, context="Schema Inspection")
    if session is None:
        return None
    console.print()
    console.print(_render_schema_tree(session.client.engine))
    console.print()
    return None


def _cmd_dbs(_parts: List[str], state: _ReplState) -> Optional[str]:
    from rich.table import Table
    from teshq.cli.ui.theme import ROUNDED_BOX
    from teshq.core.connection import connection_manager

    conns = connection_manager.list_connections()
    if not conns:
        console.print(
            f"  [{Colors.TEXT_TERTIARY}]No named connections configured. "
            f"Run [bold {Colors.PRIMARY}]teshq db connection add <name> <db_url>[/bold {Colors.PRIMARY}] "
            f"to add any number of databases.[/{Colors.TEXT_TERTIARY}]\n"
        )
        return None

    table = Table(box=ROUNDED_BOX, border_style=Colors.BORDER_DEFAULT, expand=False)
    table.add_column("Active", justify="center")
    table.add_column("Name", style=f"bold {Colors.PRIMARY}")
    table.add_column("Dialect", style=Colors.TEXT_SECONDARY)
    table.add_column("Default", justify="center")
    table.add_column("URL", style=Colors.TEXT_TERTIARY)

    for conn in conns:
        is_active = state.connection == conn["name"]
        active_badge = f"[bold {Colors.SUCCESS}]● Active[/bold {Colors.SUCCESS}]" if is_active else "[dim]—[/dim]"
        default_badge = f"[{Colors.PRIMARY}]Yes[/{Colors.PRIMARY}]" if conn.get("is_default") else "[dim]No[/dim]"
        dialect_str = getattr(conn.get("dialect"), "value", conn.get("dialect", "SQL"))
        table.add_row(active_badge, conn["name"], str(dialect_str), default_badge, conn.get("masked_url", "—"))

    console.print()
    console.print(table)
    console.print(
        f"  [{Colors.TEXT_MUTED}]Tip: Switch anytime with [bold {Colors.PRIMARY}]/use <name>[/bold {Colors.PRIMARY}]"
        f" or federate with [bold {Colors.PRIMARY}]/cross <question>[/bold {Colors.PRIMARY}][/{Colors.TEXT_MUTED}]\n"
    )
    return None


def _cmd_use(parts: List[str], state: _ReplState) -> Optional[str]:
    if len(parts) <= 1 or not parts[1].strip():
        active_label = state.connection or state.db_name or "default"
        console.print(
            f"  [{Colors.TEXT_TERTIARY}]Active connection: "
            f"[bold {Colors.PRIMARY}]{active_label}[/bold {Colors.PRIMARY}][/{Colors.TEXT_TERTIARY}]"
        )
        return _cmd_dbs(parts, state)

    target_name = parts[1].strip()
    try:
        from teshq.api import TeshQuery
        from teshq.core.connection import connection_manager

        conn = connection_manager.get_named_connection(target_name)
        state.connection = conn.name
        state.target_db_url = conn.db_url
        state.last_sql = None
        state.last_parameters = None
        state.last_result = None
        state.last_nl_query = None
        state.last_error = None
        state.db_status, state.db_type, state.llm_name, state.table_count = _get_env_summary(
            connection=conn.name, provider_override=state.provider_override
        )
        state.db_name = conn.name
        try:
            new_client = TeshQuery(
                db_url=conn.db_url,
                provider=state.provider_override,
                connection_name=conn.name,
            )
            state.chat_session = new_client.create_session()
        except Exception as exc:
            state.chat_session = None
            console.print(
                f"  [{Colors.WARNING}]{Icons.warn()} Switched connection, lazy session pending: {exc}[/{Colors.WARNING}]"
            )

        console.print(
            f"  [{Colors.SUCCESS}]{Icons.check()}[/{Colors.SUCCESS}] "
            f"Switched active database to [bold {Colors.PRIMARY}]{conn.name}[/bold {Colors.PRIMARY}] "
            f"[dim]({state.db_type})[/dim]\n"
        )
        print_status_bar(
            db_status=state.db_status,
            db_type=state.db_type,
            db_name=state.db_name,
            llm_model=state.llm_name,
            schema_tables_count=state.table_count,
            session_queries=state.session_queries,
        )
        console.print()
    except Exception as exc:
        print_error_card(exc, context=f"Switch Database ({target_name})")
    return None


def _parse_cross_args(parts: List[str]) -> Tuple[List[str], str]:
    """Parse `/cross [conn1,conn2 :: ]<question>` arguments cleanly."""
    from teshq.core.connection import parse_connection_names

    raw = " ".join(parts[1:]).strip()
    if "::" in raw:
        conn_part, question_part = raw.split("::", 1)
        conn_clean = conn_part.strip()
        if conn_clean.lower() in ("all", "*"):
            return parse_connection_names(None, all_connections=True), question_part.strip()
        return parse_connection_names(conn_clean), question_part.strip()

    tokens = raw.split(maxsplit=1)
    if len(tokens) == 2 and "," in tokens[0]:
        return parse_connection_names(tokens[0]), tokens[1].strip()
    return parse_connection_names(None, all_connections=True), raw


def _cmd_cross(parts: List[str], state: _ReplState) -> Optional[str]:
    raw_arg = " ".join(parts[1:]).strip()
    if not raw_arg:
        console.print(
            f"  [{Colors.TEXT_TERTIARY}]Usage: /cross <question>  or  "
            f"/cross conn1,conn2 :: <question>[/{Colors.TEXT_TERTIARY}]\n"
        )
        return None

    try:
        from teshq.core.connection import connection_manager
        from teshq.core.federation import CrossDatabaseOrchestrator

        target_names, nl_question = _parse_cross_args(parts)
        if not nl_question:
            console.print(f"  [{Colors.WARNING}]{Icons.warn()} Provide a question after connections.[/{Colors.WARNING}]\n")
            return None
        session = _ensure_session(state, context="Cross-Database Federation")
        if session is None:
            return None

        orchestrator = CrossDatabaseOrchestrator(connection_manager)
        stage_tracker = StageTracker(QUERY_STAGES, console=console)
        with stage_tracker:
            plan = orchestrator.synthesize_plan(
                nl_query=nl_question,
                engine=session.client.engine,
                target_connections=target_names,
                on_progress=stage_tracker.on_progress,
            )
            fed_res = orchestrator.execute_plan(plan, dry_run=False)

        if not fed_res.success:
            raise RuntimeError(fed_res.error or "Cross-database execution failed.")

        combined_sql = "\n\n".join(f"-- [{sq.database}]\n{sq.sql}" for sq in plan.subqueries)
        state.last_nl_query = nl_question
        state.last_sql = combined_sql
        state.last_parameters = {}
        state.last_dialect = "Multi-DB"
        state.last_error = None
        state.session_queries += 1
        state.session_total_time += fed_res.total_latency_ms / 1000.0

        wrapped = QueryResult(
            results=fed_res.rows,
            query=combined_sql,
            parameters={},
            natural_language_query=nl_question,
        )
        state.last_result = wrapped

        block = CommandBlock(nl_question)
        block.set_sql(combined_sql, dialect="Multi-DB")
        if wrapped and len(wrapped) > 0:
            disp = wrapped.display_results
            headers = list(disp[0].keys())
            rows = [[r[h] for h in headers] for r in disp]
            block.set_results(
                render_results_table(headers=headers, rows=rows, title="Federated Results",
                                     summary=f"Merged {len(wrapped):,} row(s) across {', '.join(target_names)}"),
                len(wrapped),
            )
        block.set_metrics(total_ms=fed_res.total_latency_ms, total_tokens=0, cost_usd=0.0)
        block.print()
    except Exception as exc:
        state.last_error = str(exc)
        print_error_card(exc, context="Cross-Database Query")
    return None


def _cmd_sql(_parts: List[str], state: _ReplState) -> Optional[str]:
    if not state.last_sql:
        console.print(f"  [{Colors.TEXT_TERTIARY}]No query generated yet in this session.[/{Colors.TEXT_TERTIARY}]\n")
        return None
    print_sql_card(state.last_sql, dialect=state.last_dialect, parameters=state.last_parameters, title="Last SQL")
    console.print()
    return None


def _cmd_export(parts: List[str], state: _ReplState) -> Optional[str]:
    if not state.last_result or state.last_result.dataframe is None:
        console.print(f"  [{Colors.WARNING}]{Icons.warn()} No active results to export.[/{Colors.WARNING}]\n")
        return None

    fmt = parts[1].lower() if len(parts) > 1 else "csv"
    custom_name = parts[2] if len(parts) > 2 else None
    ext, suffixes, saver = _EXPORT_FORMAT_MAP.get(fmt, _EXPORT_FORMAT_MAP["csv"])

    try:
        df = state.last_result.dataframe
        resolved_path, display_path = resolve_output_path(
            query_text=state.last_nl_query,
            ext=ext,
            custom_path=custom_name,
        )
        target_path = str(resolved_path)
        if not target_path.endswith(suffixes):
            target_path += f".{ext}"
            display_path += f".{ext}"

        saver(df, target_path)
        console.print(
            f"  [{Colors.SUCCESS}]{Icons.check()}[/{Colors.SUCCESS}] "
            f"Exported {len(df):,} rows to "
            f"[bold {Colors.TEXT_PRIMARY}]{display_path}[/bold {Colors.TEXT_PRIMARY}]\n"
        )
    except Exception as exc:
        print_error_card(exc, context="Export Results")
    return None


def _cmd_model(parts: List[str], state: _ReplState) -> Optional[str]:
    if len(parts) <= 1:
        console.print(
            f"  [{Colors.TEXT_TERTIARY}]Active provider: "
            f"[bold {Colors.PRIMARY}]{state.llm_name}[/bold {Colors.PRIMARY}][/{Colors.TEXT_TERTIARY}]\n"
        )
        return None

    new_provider = parts[1].lower().strip()
    if new_provider not in ("google", "azure", "local"):
        console.print(
            f"  [{Colors.WARNING}]{Icons.warn()} Unknown provider '{new_provider}'. "
            f"Choose: google, azure, or local.[/{Colors.WARNING}]\n"
        )
        return None

    try:
        from teshq.api import TeshQuery
        new_client = TeshQuery(
            db_url=state.target_db_url,
            provider=new_provider,
            connection_name=state.connection,
        )
        state.chat_session = new_client.create_session()
        state.provider_override = new_provider
        _, _, state.llm_name, _ = _get_env_summary(connection=state.connection, provider_override=new_provider)
        console.print(
            f"  [{Colors.SUCCESS}]{Icons.check()}[/{Colors.SUCCESS}] "
            f"Switched to [bold {Colors.PRIMARY}]{state.llm_name}[/bold {Colors.PRIMARY}]\n"
        )
    except Exception as exc:
        print_error_card(exc, context="Switch Provider")
    return None


def _copy_payload(
    payload: Optional[str],
    empty_msg: str,
    success_msg: str,
    fallback_sql: Optional[_ReplState] = None,
) -> None:
    """Attempt clipboard copy with consistent user feedback."""
    if not payload:
        console.print(f"  [{Colors.TEXT_TERTIARY}]{empty_msg}[/{Colors.TEXT_TERTIARY}]\n")
        return

    if copy_to_clipboard(payload):
        console.print(
            f"  [{Colors.SUCCESS}]{Icons.check()}[/{Colors.SUCCESS}] "
            f"[bold {Colors.TEXT_PRIMARY}]{success_msg}[/bold {Colors.TEXT_PRIMARY}]\n"
        )
        return

    warn_msg = (
        "Clipboard not available in this environment. Here is the SQL query:"
        if fallback_sql is not None
        else "Clipboard not available in this environment."
    )
    console.print(f"  [{Colors.WARNING}]{Icons.warn()} {warn_msg}[/{Colors.WARNING}]\n")
    if fallback_sql is not None:
        print_sql_card(payload, dialect=fallback_sql.last_dialect, parameters=fallback_sql.last_parameters, title="SQL")
        console.print()


def _cmd_copy(parts: List[str], state: _ReplState) -> Optional[str]:
    target = parts[1].lower() if len(parts) > 1 else "sql"
    if target in ("sql", "query"):
        _copy_payload(
            state.last_sql,
            "No SQL query generated yet to copy.",
            "SQL copied to system clipboard!",
            fallback_sql=state,
        )
    elif target in ("results", "data", "result", "csv"):
        if not state.last_result or state.last_result.dataframe is None:
            console.print(f"  [{Colors.WARNING}]{Icons.warn()} No active results to copy.[/{Colors.WARNING}]\n")
        else:
            df = state.last_result.dataframe
            _copy_payload(
                df.to_csv(index=False),
                "No active results to copy.",
                f"Results ({len(df):,} rows) copied to clipboard as CSV!",
            )
    elif target in ("error", "err"):
        _copy_payload(state.last_error, "No error recorded to copy.", "Error details copied to clipboard!")
    else:
        console.print(f"  [{Colors.TEXT_TERTIARY}]Usage: /copy [sql|results|error][/{Colors.TEXT_TERTIARY}]\n")
    return None


def _cmd_rerun(_parts: List[str], state: _ReplState) -> Optional[str]:
    if not state.last_nl_query:
        console.print(f"  [{Colors.TEXT_TERTIARY}]No previous query to rerun yet.[/{Colors.TEXT_TERTIARY}]\n")
        return None
    console.print(
        f"  [{Colors.AI_ACCENT}]{Icons.arrow()}[/{Colors.AI_ACCENT}] "
        f"[bold]Rerunning:[/bold] [{Colors.TEXT_PRIMARY}]\"{state.last_nl_query}\"[/{Colors.TEXT_PRIMARY}]\n"
    )
    return state.last_nl_query


def _cmd_explain(_parts: List[str], state: _ReplState) -> Optional[str]:
    if not state.last_sql and not state.last_error:
        console.print(f"  [{Colors.TEXT_TERTIARY}]No query or error to explain yet.[/{Colors.TEXT_TERTIARY}]\n")
        return None

    from teshq.cli.ui.ai_context import print_ai_explanation
    if state.last_sql:
        explanation = f'Query: "{state.last_nl_query}"\nSQL: {state.last_sql}\nDialect: {state.last_dialect}'
        if state.last_parameters:
            explanation += f"\nParameters: {state.last_parameters}"
        print_ai_explanation(explanation, title="Query Breakdown")
    else:
        print_ai_explanation(
            f'Query: "{state.last_nl_query}"\nError Encountered: {state.last_error}',
            title="Error Explanation",
        )
    console.print()
    return None


def _cmd_history(_parts: List[str], state: _ReplState) -> Optional[str]:
    if not state.session_history:
        console.print(f"  [{Colors.TEXT_TERTIARY}]No commands executed in this session yet.[/{Colors.TEXT_TERTIARY}]\n")
        return None

    console.print(f"  [bold {Colors.PRIMARY}]{Icons.time()} Session Command History:[/bold {Colors.PRIMARY}]")
    for idx, h_cmd in enumerate(state.session_history, 1):
        console.print(f"    [dim]{idx}.[/dim] [{Colors.TEXT_PRIMARY}]{h_cmd}[/{Colors.TEXT_PRIMARY}]")
    console.print()
    return None


def _cmd_search(parts: List[str], state: _ReplState) -> Optional[str]:
    query = parts[1] if len(parts) > 1 else ""
    if not query:
        console.print(f"  [{Colors.TEXT_TERTIARY}]Usage: /search <text>[/{Colors.TEXT_TERTIARY}]\n")
        return None

    matches = [item for item in state.session_history if query.lower() in item.lower()]
    if matches:
        console.print(f'  [bold {Colors.PRIMARY}]Matches for "{query}":[/bold {Colors.PRIMARY}]')
        for match in matches:
            console.print(f"    • [{Colors.TEXT_PRIMARY}]{match}[/{Colors.TEXT_PRIMARY}]")
    else:
        console.print(
            f'  [{Colors.TEXT_MUTED}]No matches found in session history for "{query}".[/{Colors.TEXT_MUTED}]'
        )
    console.print()
    return None


def _cmd_preview(parts: List[str], state: _ReplState) -> Optional[str]:
    table_name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else ""
    if not table_name:
        console.print(f"  [{Colors.TEXT_TERTIARY}]Usage: /preview <table_name>[/{Colors.TEXT_TERTIARY}]\n")
        return None
    if not state.target_db_url:
        console.print(f"  [{Colors.WARNING}]{Icons.warn()} Configure a database connection first.[/{Colors.WARNING}]\n")
        return None
    try:
        from teshq.cli.db import _build_preview_query
        from teshq.core.connection import connection_manager

        sql = _build_preview_query(table_name, 10, state.target_db_url)
        rows = connection_manager.execute_query_with_timeout(
            state.target_db_url,
            sql,
            engine_name=state.connection or "default",
        )
        console.print()
        if not rows:
            console.print(f"  [{Colors.TEXT_MUTED}]Table '{table_name}' contains 0 rows.[/{Colors.TEXT_MUTED}]\n")
            return None
        headers = list(rows[0].keys())
        data = [[r[h] for h in headers] for r in rows]
        console.print(render_results_table(headers=headers, rows=data, title=f"Preview: {table_name}"))
        console.print()
    except Exception as exc:
        print_error_card(exc, context=f"Preview ({table_name})")
    return None


def _cmd_ui(_parts: List[str], state: _ReplState) -> Optional[str]:
    from teshq.cli.tui import TerminalStudio

    studio = TerminalStudio(initial_view="ask")
    if state.connection:
        studio.state.active_connection = state.connection
    studio.run()
    clear_terminal_screen()
    print_status_bar(
        db_status=state.db_status,
        db_type=state.db_type,
        db_name=state.db_name,
        llm_model=state.llm_name,
        schema_tables_count=state.table_count,
        session_queries=state.session_queries,
    )
    console.print()
    return None


_SLASH_HANDLERS: Dict[str, Callable[[List[str], _ReplState], Optional[str]]] = {
    "/help": _cmd_help,
    "/?": _cmd_help,
    "/clear": _cmd_clear,
    "/cls": _cmd_clear,
    "/dbs": _cmd_dbs,
    "/connections": _cmd_dbs,
    "/conns": _cmd_dbs,
    "/use": _cmd_use,
    "/connect": _cmd_use,
    "/switch": _cmd_use,
    "/cross": _cmd_cross,
    "/federate": _cmd_cross,
    "/tables": _cmd_tables,
    "/schema": _cmd_tables,
    "/preview": _cmd_preview,
    "/sql": _cmd_sql,
    "/export": _cmd_export,
    "/model": _cmd_model,
    "/ui": _cmd_ui,
    "/studio": _cmd_ui,
    "/copy": _cmd_copy,
    "/rerun": _cmd_rerun,
    "/retry": _cmd_rerun,
    "/explain": _cmd_explain,
    "/history": _cmd_history,
    "/hist": _cmd_history,
    "/search": _cmd_search,
}


def _execute_nl_query(user_input: str, state: _ReplState) -> None:
    """Execute a natural-language query turn and render its CommandBlock."""
    try:
        state.last_nl_query = user_input
        session = _ensure_session(state, context="Query Initialization")
        if session is None:
            return

        state.last_dialect = getattr(session.client.engine, "_dialect", "SQL") or "SQL"
        stage_tracker = StageTracker(QUERY_STAGES, console=console)
        with stage_tracker:
            adv_result = session.ask(
                user_input,
                output_format="advanced",
                on_progress=stage_tracker.on_progress,
                event_callback=stage_tracker.on_progress,
            )

        state.last_sql = adv_result.query
        state.last_parameters = adv_result.parameters
        state.last_error = None
        state.last_result = adv_result
        state.session_queries += 1

        total_ms = session.last_turn.duration_ms if session.last_turn else 0
        state.session_total_time += total_ms / 1000.0

        block = CommandBlock(user_input)
        block.set_sql(state.last_sql, dialect=state.last_dialect, parameters=state.last_parameters)
        if adv_result and len(adv_result) > 0:
            display_results = adv_result.display_results
            headers = list(display_results[0].keys())
            rows = [[row[h] for h in headers] for row in display_results]
            results_panel = render_results_table(
                headers=headers,
                rows=rows,
                title="Results",
                summary=f"Found {len(adv_result):,} record(s)",
            )
            block.set_results(results_panel, len(adv_result))

        block.set_metrics(total_ms=total_ms, total_tokens=0, cost_usd=0.0)
        block.print()
    except Exception as exc:
        state.last_error = str(exc)
        state.last_sql = getattr(exc, "sql", None)
        state.last_parameters = getattr(exc, "parameters", {}) if state.last_sql else None
        state.last_result = None

        console.print()
        block = CommandBlock(user_input)
        if state.last_sql:
            block.set_sql(state.last_sql, dialect=state.last_dialect, parameters=state.last_parameters)
        block.set_error(str(exc))
        block.print()


def _get_cached_table_names(db_url: Optional[str]) -> List[str]:
    """Return sorted cached table names cleanly without opening DB connections."""
    try:
        from teshq.config.paths import get_db_schema_path
        from teshq.core.schema_graph import SchemaGraph

        if db_url:
            schema_file = get_db_schema_path(db_url).parent / "schema.json"
            if schema_file.exists():
                return sorted(SchemaGraph.from_schema_file(str(schema_file)).get_all_tables())
        return sorted(SchemaGraph.from_schema_file().get_all_tables())
    except Exception:
        return []


def _create_initial_state(
    connection: Optional[str],
    provider_override: Optional[str],
) -> _ReplState:
    """Initialize REPL state, HUD banner, session client, and TTY prompt."""
    target_db_url, db_name = _resolve_target_db(connection)
    db_status, db_type, llm_name, table_count = _get_env_summary(
        connection=connection,
        provider_override=provider_override,
    )
    print_hud(db_status=db_status, db_type=db_type, llm_model=llm_name, schema_tables_count=table_count)
    console.print()
    print_suggested_prompts(table_names=_get_cached_table_names(target_db_url))
    console.print()

    state = _ReplState(
        connection=connection,
        target_db_url=target_db_url,
        provider_override=provider_override,
        db_status=db_status,
        db_type=db_type,
        db_name=db_name,
        llm_name=llm_name,
        table_count=table_count,
    )

    try:
        from teshq.api import TeshQuery
        state.chat_session = TeshQuery(
            db_url=target_db_url,
            provider=provider_override,
            connection_name=connection,
        ).create_session()
    except Exception as exc:
        console.print(
            f"  [{Colors.WARNING}]{Icons.warn()} Engine will initialize on first query"
            f"[/{Colors.WARNING}] [{Colors.TEXT_MUTED}]({exc})[/{Colors.TEXT_MUTED}]"
        )

    CommandBlock.reset_counter()
    state.pt_session, state.pt_formatted_text, state.pt_history_cls = _create_repl_session()
    return state


@app.callback(invoke_without_command=True)
def interactive_chat(
    ctx: typer.Context,
    connection: Optional[str] = typer.Option(
        None,
        "--connection",
        "-c",
        help="Target named database connection to chat against.",
    ),
    local: bool = typer.Option(False, "--local", help="Force local GGUF model."),
    cloud: bool = typer.Option(False, "--cloud", help="Force cloud model."),
) -> None:
    """Launch the interactive TESH-Query conversational terminal."""
    clear_command_history()
    clear_terminal_screen()
    print_hero_banner()

    provider_override = "local" if local else ("google" if cloud else None)
    state = _create_initial_state(connection=connection, provider_override=provider_override)

    while True:
        try:
            user_input = _read_user_input(state)
        except (KeyboardInterrupt, EOFError):
            console.print(
                _render_session_summary(state.session_queries, state.session_total_time, state.session_total_tokens)
            )
            break

        if not user_input:
            continue

        state.session_history.append(user_input)
        clean_input = user_input.strip()
        if clean_input.startswith("[") and clean_input.endswith("]"):
            clean_input = clean_input[1:-1].strip()

        if clean_input.lower() in _EXIT_COMMANDS:
            console.print(
                _render_session_summary(state.session_queries, state.session_total_time, state.session_total_tokens)
            )
            break

        clean_input = _resolve_shortcut(clean_input, state)
        if clean_input.startswith("/"):
            parts = clean_input.split(maxsplit=2)
            cmd = parts[0].lower()
            handler = _SLASH_HANDLERS.get(cmd)
            if handler is None:
                console.print(
                    f"  [{Colors.WARNING}]{Icons.warn()} Unknown command:[/{Colors.WARNING}] "
                    f"'{cmd}' {Icons.separator()} Type "
                    f"[bold {Colors.PRIMARY}]/help[/bold {Colors.PRIMARY}] for commands.\n"
                )
                continue
            rerun_query = handler(parts, state)
            if not rerun_query:
                continue
            user_input = rerun_query

        _execute_nl_query(user_input, state)
