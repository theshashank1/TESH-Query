from importlib import import_module
from importlib.util import find_spec
import os
import sys
import warnings

# ──────────────────────────────────────────────────────────────────────────────
# Suppress LangChain / Pydantic V1 compatibility warnings on Python 3.14+.
# These come from langchain_core internals and are not actionable by users.
# We suppress them at the earliest possible point — before any langchain import.
# ──────────────────────────────────────────────────────────────────────────────
warnings.filterwarnings(
    "ignore",
    message=r".*Pydantic V1 functionality.*",
    category=UserWarning,
)
warnings.filterwarnings(
    "ignore",
    message=r".*pydantic.v1.*",
    category=UserWarning,
)

from typing import Any, Dict, Optional, Tuple  # noqa: E402

import click  # noqa: E402
import typer  # noqa: E402
from typer.core import TyperGroup  # noqa: E402

_LAZY_SUBCOMMANDS: Dict[str, Tuple[str, str, str, bool]] = {
    "ui": ("teshq.cli.tui", "app", "Launch interactive Terminal Studio GUI.", False),
    "db": ("teshq.cli.db", "app", "Manage database connections and schema introspection.", False),
    "config": ("teshq.cli.config", "app", "Configure database, AI models, and exports.", False),
    "query": ("teshq.cli.query", "app", "Run a natural language query against your database.", False),
    "local": ("teshq.cli.local", "app", "Manage local GGUF models, hardware acceleration, and offline inference.", False),
    "bench": ("teshq.cli.bench", "app", "Run text-to-SQL benchmarks against backends.", False),
    "model": ("teshq.cli.model", "app", "Manage local GGUF models and downloads.", False),
    "analytics": ("teshq.cli.analytics", "app", "View token usage and cost analytics.", False),
    "health": ("teshq.cli.health", "app", "Check system health and connectivity.", True),
    "subscribe": ("teshq.cli.subscribe", "app", "Subscribe to TESH-Query updates.", True),
    "unsubscribe": ("teshq.cli.unsubscribe", "app", "Unsubscribe from TESH-Query updates.", True),
    "telemetry": ("teshq.cli.telemetry", "app", "Manage anonymous usage telemetry.", True),
    "introspect": (
        "teshq.cli.db",
        "introspect",
        "Perform database schema introspection (alias for `db introspect`)",
        False,
    ),
}


class _LazyTyperGroup(TyperGroup):
    """Typer/Click Group that imports heavy CLI subcommands on demand."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._resolved_cache: Dict[str, click.Command] = {}
        self._help_stubs: Dict[str, click.Command] = {}
        self._rendering_help = False

    def list_commands(self, ctx: click.Context) -> list[str]:
        """Return available top-level commands in display order without eager imports."""
        names = list(super().list_commands(ctx))
        for name, (mod_name, _, _, optional) in _LAZY_SUBCOMMANDS.items():
            if name in names:
                continue
            if optional and find_spec(mod_name) is None:
                continue
            names.append(name)
        return sorted(names)

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Render top-level --help using lightweight stubs so help is instant."""
        self._rendering_help = True
        try:
            super().format_help(ctx, formatter)
        finally:
            self._rendering_help = False

    def get_command(self, ctx: click.Context, cmd_name: str) -> Optional[click.Command]:
        """Resolve a command immediately for --help stubs, or import target module on invocation."""
        existing = super().get_command(ctx, cmd_name)
        if existing is not None:
            return existing
        entry = _LAZY_SUBCOMMANDS.get(cmd_name)
        if entry is None:
            return None
        mod_name, attr_name, help_text, optional = entry
        if self._rendering_help:
            stub = self._help_stubs.get(cmd_name)
            if stub is None:
                stub = click.Command(name=cmd_name, help=help_text)
                self._help_stubs[cmd_name] = stub
            return stub
        return self._load_lazy_command(cmd_name, mod_name, attr_name, help_text, optional)

    def _load_lazy_command(
        self, cmd_name: str, mod_name: str, attr_name: str, help_text: str, optional: bool
    ) -> Optional[click.Command]:
        """Import and convert a sub-typer or callable command once, then cache it."""
        cached = self._resolved_cache.get(cmd_name)
        if cached is not None:
            return cached
        try:
            mod = import_module(mod_name)
        except ImportError:
            if optional:
                return None
            raise
        target = getattr(mod, attr_name)
        if isinstance(target, typer.Typer):
            cmd = typer.main.get_command(target)
        else:
            wrapper = typer.Typer()
            wrapper.command(name=cmd_name, help=help_text)(target)
            cmd = typer.main.get_command(wrapper)
        cmd.name = cmd_name
        self._resolved_cache[cmd_name] = cmd
        return cmd


app = typer.Typer(
    name="teshq",
    cls=_LazyTyperGroup,
    help=(
        "TESH-Query: Autonomous Natural Language SQL Exploration Engine.\n\n"
        "Quick start:\n\n"
        "  1. teshq ui                   # launch interactive Terminal Studio GUI\n\n"
        "  2. teshq query \"your question\" # run single natural language query\n\n"
        "  3. teshq db explore           # view database schema in a visual tree\n\n"
        "  4. teshq config --wizard      # configure database & AI in 30 seconds\n\n"
        "Tips:\n\n"
        "  • Run bare 'teshq' (or 'teshq ui') in a terminal to open the interactive Studio GUI.\n\n"
        "  • Set NO_COLOR=1 to disable coloured output (CI / piped output).\n\n"
        "  • Use --verbose to write detailed logs to ~/.teshq/logs/ for debugging.\n"
    ),
    short_help="Autonomous Natural Language SQL Engine",
    epilog="Docs & source: https://github.com/theshashank1/TESH-Query",
    no_args_is_help=False,
)


@app.callback(invoke_without_command=True)
def _callback(
    ctx: typer.Context,
    version: Optional[bool] = typer.Option(
        None, "--version", "-v", is_eager=True, help="Show version and exit."
    ),
    developer: Optional[bool] = typer.Option(
        None, "--developer", "-d", is_eager=True, help="Show developer info and exit."
    ),
    verbose: bool = typer.Option(
        False, "--verbose", help="Write detailed logs to ~/.teshq/logs/ for debugging."
    ),
    no_ui: bool = typer.Option(
        False, "--no-ui", help="Print status summary instead of launching the interactive Studio GUI."
    ),
):
    """TESH-Query CLI — autonomous natural language to SQL."""
    from dotenv import load_dotenv
    from teshq.utils.logging import configure_global_logger

    load_dotenv()
    configure_global_logger(enable_cli_output=verbose)

    if version:
        try:
            from importlib.metadata import PackageNotFoundError, version as _ver
            try:
                __version__ = _ver("teshq")
                typer.echo(f"teshq v{__version__}")
            except PackageNotFoundError:
                typer.echo("teshq: version unknown (package not installed)")
        except ImportError:
            typer.echo("teshq: version unknown")
        raise typer.Exit()

    if developer:
        typer.echo("Developer: Shashank")
        typer.echo("LinkedIn: https://www.linkedin.com/in/gunda-shashank/")
        raise typer.Exit()

    # Launch interactive Terminal Studio GUI on live TTY terminals unless disabled
    if ctx.invoked_subcommand is None:
        is_live_tty = sys.stdin.isatty() and sys.stdout.isatty()
        if is_live_tty and not no_ui and not os.environ.get("TESHQ_NO_TUI"):
            from teshq.cli.tui import TerminalStudio

            TerminalStudio().run()
            raise typer.Exit()

        from teshq.cli.ui.banner import print_hero_banner, print_hud
        from teshq.cli.ui.env import _get_env_summary
        from teshq.cli.ui.theme import console, Colors, Icons

        print_hero_banner()

        db_status, db_type, llm_name, table_count = _get_env_summary()
        print_hud(db_status=db_status, db_type=db_type, llm_model=llm_name, schema_tables_count=table_count)
        console.print()

        # Clean command list — no panels, no borders
        commands = [
            ("teshq ui",                "Interactive Terminal Studio GUI"),
            ('teshq query "..."',       "Single natural language query"),
            ("teshq db explore",        "Explore database schema"),
            ("teshq config --wizard",   "Guided DB & AI setup wizard"),
            ("teshq --help",            "All commands and options"),
        ]

        console.print(f"  [{Colors.TEXT_TERTIARY}]Get started:[/{Colors.TEXT_TERTIARY}]")
        for cmd, desc in commands:
            console.print(
                f"    [{Colors.PRIMARY}]{cmd:<28s}[/{Colors.PRIMARY}]"
                f"[{Colors.TEXT_MUTED}]{desc}[/{Colors.TEXT_MUTED}]"
            )

        console.print()
        console.print(
            f"  [{Colors.TEXT_TERTIARY}]Try:[/{Colors.TEXT_TERTIARY}]"
        )
        console.print(
            f"    [{Colors.PRIMARY}]{Icons.prompt()}[/{Colors.PRIMARY}] "
            f"[italic {Colors.TEXT_SECONDARY}]teshq query "
            f"\"show top 5 customers by revenue\""
            f"[/italic {Colors.TEXT_SECONDARY}]"
        )
        console.print()
        raise typer.Exit()


def __getattr__(name: str) -> Any:
    """Lazily expose CLI submodules if accessed as attributes on teshq.cli.main."""
    if name in {
        "analytics", "bench", "config", "db", "health",
        "local", "model", "query", "subscribe", "telemetry", "tui", "unsubscribe",
    }:
        mod = import_module(f"teshq.cli.{name}")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _is_sqlalchemy_error(exc: BaseException) -> bool:
    """Check whether *exc* is a SQLAlchemyError without importing SQLAlchemy eagerly."""
    sa_exc = sys.modules.get("sqlalchemy.exc")
    err_cls = getattr(sa_exc, "SQLAlchemyError", None) if sa_exc is not None else None
    return err_cls is not None and isinstance(exc, err_cls)


def main():
    """Main entry point with consistent error handling."""
    from teshq.cli.ui import handle_error, info as ui_info

    try:
        app()
    except KeyboardInterrupt:
        ui_info("\nOperation cancelled.")
        sys.exit(130)
    except typer.Abort:
        ui_info("Aborted.")
        sys.exit(1)
    except (ImportError, ModuleNotFoundError) as e:
        handle_error(e, "Missing dependency", suggest_action="Run: pip install teshq[all]")
        sys.exit(1)
    except FileNotFoundError as e:
        handle_error(e, "File not found", suggest_action="Ensure all required files exist.")
        sys.exit(1)
    except PermissionError as e:
        handle_error(e, "Permission denied", suggest_action="Check file permissions.")
        sys.exit(1)
    except ConnectionError as e:
        handle_error(e, "Network error", suggest_action="Check internet connection and API credentials.")
        sys.exit(1)
    except Exception as e:
        if _is_sqlalchemy_error(e):
            handle_error(
                e,
                "Database error",
                suggest_action="Check your connection with: teshq config",
            )
        else:
            handle_error(
                e,
                "Unexpected error",
                show_traceback=True,
                suggest_action="Please report this at: https://github.com/theshashank1/TESH-Query/issues",
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
