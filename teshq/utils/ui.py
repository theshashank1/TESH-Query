"""
Modern UI utilities for TESH-Query CLI application - Final Simplified Edition

Ultra-clean, maintainable design with maximum simplicity and full functionality.
Preserves complete 2025 design aesthetics while being easy to understand and modify.
"""

import sys
import threading
import time
from contextlib import contextmanager
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

import typer
from rich import box
from rich.console import Console as RichConsole
from rich.markdown import Markdown
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
)
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from teshq.cli.ui.theme import Colors as _ThemeColors


# --- Design System (Unified Slate & Ocean Teal Palette) ---
class Colors:
    """Unified Slate & Ocean Teal Color Palette (shared with teshq.cli.ui.theme)."""

    PRIMARY = _ThemeColors.PRIMARY
    SUCCESS = _ThemeColors.SUCCESS
    WARNING = _ThemeColors.WARNING
    ERROR = _ThemeColors.ERROR
    INFO = _ThemeColors.INFO
    ACCENT = _ThemeColors.AI_ACCENT
    MUTED = _ThemeColors.TEXT_TERTIARY
    BORDER = _ThemeColors.BORDER_DEFAULT


class Icons:
    """Modern Icons with Smart Fallbacks"""

    # Primary icons
    INFO, SUCCESS, WARNING, ERROR = "ⓘ", "✓", "⚠", "✗"
    TIP, PROMPT, CHEVRON, BULLET = "💡", "❯", "▸", "•"

    # Smart fallback system
    FALLBACK_MAP = {"ⓘ": "i", "✓": "+", "⚠": "!", "✗": "x", "💡": "*", "❯": ">", "▸": ">", "•": "*"}


class MessageType(Enum):
    """Message Types with 2025 Styling"""

    INFO = (Icons.INFO, Colors.INFO)
    SUCCESS = (Icons.SUCCESS, Colors.SUCCESS)
    WARNING = (Icons.WARNING, Colors.WARNING)
    ERROR = (Icons.ERROR, Colors.ERROR)
    TIP = (Icons.TIP, Colors.ACCENT)


class ModernUI:
    """
    Ultra-Simplified Modern UI Manager

    Single, focused class that handles all UI operations with minimal complexity
    while preserving complete 2025 design aesthetics and full functionality.
    """

    def __init__(self, use_rich: bool = True, quiet: bool = False):
        """Initialize with minimal setup"""
        self.quiet = quiet
        self._lock = threading.Lock()

        # Simple, reliable initialization
        self.console = self._setup_rich_console() if use_rich else None
        self.has_rich = self.console is not None
        self.has_unicode = self._detect_unicode()
        self.has_color = self._detect_color()

    def _setup_rich_console(self) -> Optional[RichConsole]:
        """Setup Rich console with error handling"""
        try:
            console = RichConsole(
                force_terminal=True, color_system="auto", highlight=False, legacy_windows=False, safe_box=True
            )
            console.print("", end="")  # Test console
            return console
        except Exception:
            return None

    def _detect_unicode(self) -> bool:
        """Detect Unicode support without polluting stdout."""
        try:
            encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
            "•".encode(encoding)
            return True
        except (UnicodeEncodeError, UnicodeError):
            return False

    def _detect_color(self) -> bool:
        """Detect color support"""
        if self.console:
            return self.console.color_system is not None
        return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()

    def _get_icon(self, icon: str) -> str:
        """Get icon with smart fallback"""
        return icon if self.has_unicode else Icons.FALLBACK_MAP.get(icon, icon)

    # --- Core Messaging System ---
    def _print_message(self, message: str, msg_type: MessageType, dim: bool = False, prefix: str = "", indent: int = 0):
        """Unified message printing with 2025 styling"""
        if self.quiet and msg_type == MessageType.INFO:
            return

        with self._lock:  # Thread safety
            icon, color = msg_type.value
            display_icon = self._get_icon(icon)

            # Format message with indentation and prefix
            indent_str = "  " * indent
            prefix_str = f"{prefix} " if prefix else ""
            formatted_message = f"{indent_str}{prefix_str}{message}"

            if self.has_rich:
                # Rich console output with 2025 styling
                style = f"{color}" + (" dim" if dim else "")
                self.console.print(f"[{style}]{display_icon}[/] {formatted_message}")
            else:
                # Typer fallback with color mapping
                color_mapping = {
                    Colors.INFO: typer.colors.CYAN,
                    Colors.SUCCESS: typer.colors.GREEN,
                    Colors.WARNING: typer.colors.YELLOW,
                    Colors.ERROR: typer.colors.RED,
                    Colors.ACCENT: typer.colors.MAGENTA,
                }
                typer.secho(f"{display_icon} {formatted_message}", fg=color_mapping.get(color, typer.colors.WHITE), dim=dim)

    # Message methods - clean and simple
    def info(self, message: str, **kwargs):
        """Display info message"""
        self._print_message(message, MessageType.INFO, **kwargs)

    def success(self, message: str, **kwargs):
        """Display success message"""
        self._print_message(message, MessageType.SUCCESS, **kwargs)

    def warning(self, message: str, **kwargs):
        """Display warning message"""
        self._print_message(message, MessageType.WARNING, **kwargs)

    def error(self, message: str, **kwargs):
        """Display error message"""
        self._print_message(message, MessageType.ERROR, **kwargs)

    def tip(self, message: str, **kwargs):
        """Display tip message"""
        self._print_message(message, MessageType.TIP, **kwargs)

    def debug(self, message: str, **kwargs):
        """Display debug message (respects quiet mode)"""
        if not self.quiet:
            self._print_message(message, MessageType.INFO, dim=True, **kwargs)

    # --- Layout and Structure ---
    def space(self, count: int = 1):
        """Add vertical spacing"""
        for _ in range(count):
            print()

    def print_header(self, text: str, subtitle: str = "", level: int = 1, divider: bool = True):
        """Print styled header with 2025 typography"""
        self.space()

        if self.has_rich:
            if level == 1:
                # Main header with bold styling
                header_text = Text(text.upper(), style=f"bold {Colors.PRIMARY}")
                if subtitle:
                    header_text.append(f"\n{subtitle}", style=Colors.MUTED)

                self.console.print(header_text)
                if divider:
                    self.console.print("─" * min(len(text) + 4, 80), style=Colors.BORDER)
            else:
                # Sub-header with chevron
                chevron = self._get_icon(Icons.CHEVRON)
                header_text = Text(f"{chevron} {text}", style=f"bold {Colors.MUTED}")
                if subtitle:
                    header_text.append(f" • {subtitle}", style=Colors.MUTED)
                self.console.print(header_text)
        else:
            # Fallback headers
            prefix = "◆" if level == 1 else self._get_icon(Icons.CHEVRON)
            display_text = text.upper() if level == 1 else text
            color = typer.colors.CYAN if level == 1 else typer.colors.WHITE

            full_header = f"{prefix} {display_text}"
            if subtitle:
                full_header += f" • {subtitle}"

            typer.secho(full_header, fg=color, bold=True)

            if level == 1 and divider:
                typer.echo("─" * min(len(text) + 2, 80))

    def print_divider(self, text: str = "", style: str = "line"):
        """Print styled divider"""
        if self.has_rich:
            if style == "line":
                self.console.rule(text or None, style=Colors.BORDER)
            elif style == "dots":
                self.console.print("•" * 40, style=Colors.MUTED, justify="center")
        else:
            typer.echo(f"─── {text} ───" if text else "─" * 80)

    def print_footer(self, text: str = "", style: str = "line"):
        """Print styled footer message or divider."""
        self.space()
        self.print_divider(text, style=style)
        self.space()

    # --- Panel System ---
    def _create_panel(self, content: Any, title: str = "", subtitle: str = "") -> Panel:
        """Create modern 2025 styled panel"""
        panel_title = None
        if title:
            title_text = Text()
            title_text.append(self._get_icon(Icons.CHEVRON), style=Colors.PRIMARY)
            title_text.append(f" {title}", style=f"bold {Colors.PRIMARY}")
            if subtitle:
                title_text.append(f" • {subtitle}", style=Colors.MUTED)
            panel_title = title_text

        return Panel(content, title=panel_title, border_style=Colors.BORDER, box=box.ROUNDED, padding=(1, 2), expand=False)

    def _print_panel(self, content: Any, title: str = "", subtitle: str = ""):
        """Print panel with consistent spacing"""
        self.space()

        if self.has_rich:
            panel = self._create_panel(content, title, subtitle)
            self.console.print(panel)
        else:
            # Fallback panel
            if title:
                display_title = f"{self._get_icon(Icons.CHEVRON)} {title}"
                if subtitle:
                    display_title += f" • {subtitle}"
                typer.secho(f"\n{display_title}", fg=typer.colors.CYAN, bold=True)
                typer.echo("─" * min(len(display_title), 80))

            for line in str(content).split("\n"):
                typer.echo(f"  {line}")

        self.space()

    # --- Code Display ---
    def print_code(
        self, code: str, language: str = "text", title: str = "", line_numbers: bool = False, theme: str = "nord"
    ):
        """Display code with syntax highlighting"""
        if not code.strip():
            self.warning("No code content to display")
            return

        if self.has_rich:
            syntax = Syntax(
                code.strip(),
                language,
                theme=theme,
                line_numbers=line_numbers,
                word_wrap=True,
                padding=(1, 2),
                background_color="default",
            )
            subtitle = language.upper() if language != "text" else ""
            self._print_panel(syntax, title, subtitle)
        else:
            # Fallback code display
            if title:
                self.print_header(title, level=2, divider=False)

            for i, line in enumerate(code.strip().split("\n"), 1):
                prefix = f"{i:3d} │ " if line_numbers else "    "
                typer.echo(f"{prefix}{line}")
            self.space()

    def print_sql(self, sql: str, title: str = "SQL Query", show_line_numbers: bool = False):
        """Display SQL with syntax highlighting"""
        from teshq.cli.ui.cards import print_sql_card
        print_sql_card(sql, title=title)

    def print_json(self, json_data: str, title: str = "JSON Data"):
        """Display JSON with syntax highlighting"""
        self.print_code(json_data, "json", title)

    def print_yaml(self, yaml_data: str, title: str = "YAML Configuration"):
        """Display YAML with syntax highlighting"""
        self.print_code(yaml_data, "yaml", title)

    # --- Table System ---
    def print_table(self, title: str, headers: List[str], rows: List[List[Any]], caption: str = "", show_lines: bool = True):
        """Display table with modern 2025 styling"""
        if not rows:
            self.warning("No data to display in table")
            return

        if self.has_rich:
            table = Table(
                show_header=bool(headers),
                header_style=f"bold {Colors.PRIMARY}",
                border_style=_ThemeColors.BORDER_SUBTLE,
                box=box.SIMPLE_HEAD if not show_lines else box.SIMPLE,
                caption=caption or None,
                caption_style=Colors.MUTED,
                expand=False,
                show_lines=show_lines,
            )

            for header in headers:
                table.add_column(header, style=_ThemeColors.TEXT_SECONDARY, justify="left")

            for row in rows:
                table.add_row(*[str(item) for item in row])

            subtitle = f"{len(rows):,} rows" if rows else "No data"
            self._print_panel(table, title, subtitle)
        else:
            # Fallback table
            if title:
                self.print_header(title, level=2, divider=False)

            if headers:
                header_line = " │ ".join(f"{h:<15}" for h in headers)
                typer.echo(header_line)
                typer.echo("─" * len(header_line))

            for row in rows:
                row_line = " │ ".join(f"{str(item):<15}" for item in row)
                typer.echo(row_line)

            if caption:
                typer.echo(f"\n{caption}")
            self.space()

    def print_query_results(
        self,
        headers: List[str],
        rows: List[List[Any]],
        title: str = "Query Results",
        summary: str = "",
        execution_time: float = None,
    ):
        """Display query results with execution metrics"""
        display_title = title
        if execution_time:
            display_title += f" ({execution_time:.3f}s)"

        self.print_table(display_title, headers, rows, summary)

        if execution_time:
            self.debug(f"Query execution time: {execution_time:.3f} seconds")

    # --- Configuration Display ---
    def print_config(
        self, config: Dict[str, Any], title: str = "Configuration", mask_keys: List[str] = None, show_types: bool = False
    ):
        """Display configuration with modern styling"""
        if not config:
            self.warning("No configuration data to display")
            return

        mask_keys = mask_keys or []

        if self.has_rich:
            table = Table(box=box.SIMPLE, show_header=False, padding=(0, 2, 0, 0), show_edge=False, expand=False)

            table.add_column("Key", style=f"bold {Colors.MUTED}", justify="right", min_width=20)
            table.add_column("Value", style=Colors.PRIMARY, no_wrap=False)

            if show_types:
                table.add_column("Type", style=Colors.MUTED, justify="center")

            for key, value in config.items():
                display_value = "••••••••" if key in mask_keys else str(value)
                row_data = [key, display_value]
                if show_types:
                    row_data.append(type(value).__name__)
                table.add_row(*row_data)

            subtitle = f"{len(config)} settings"
            self._print_panel(table, title, subtitle)
        else:
            # Fallback configuration display
            self.print_header(title, level=2, divider=False)

            for key, value in config.items():
                display_value = "••••••••" if key in mask_keys else str(value)
                type_info = f" ({type(value).__name__})" if show_types else ""
                typer.echo(f"  {key}: {display_value}{type_info}")
            self.space()

    def print_list(self, items: List[Any], title: str = "", numbered: bool = False, columns: int = 1):
        """Display list with modern formatting"""
        if not items:
            if title:
                self.warning(f"No items in {title.lower()}")
            return

        if self.has_rich:
            content_lines = []
            for i, item in enumerate(items, 1):
                prefix = f"{i}. " if numbered else f"{Icons.BULLET} "
                content_lines.append(f"{prefix}{item}")

            content = "\n".join(content_lines)
            subtitle = f"{len(items)} items"
            self._print_panel(content, title, subtitle)
        else:
            # Fallback list display
            if title:
                self.print_header(title, level=2, divider=False)

            for i, item in enumerate(items, 1):
                prefix = f"{i}. " if numbered else f"{self._get_icon(Icons.BULLET)} "
                typer.echo(f"  {prefix}{item}")
            self.space()

    def print_markdown(self, content: str, title: str = ""):
        """Display markdown content"""
        if not content.strip():
            return

        if self.has_rich:
            markdown = Markdown(content)
            self._print_panel(markdown, title)
        else:
            # Strip markdown for fallback
            import re

            plain_text = re.sub(r"[*_`#]", "", content)
            if title:
                self.print_header(title, level=2)
            typer.echo(plain_text)
            self.space()

    # --- Progress System ---
    @contextmanager
    def status(self, message: str, success_message: str = "", spinner: str = "dots"):
        """Status indicator with modern styling"""
        if self.has_rich:
            with self.console.status(
                f"[{Colors.PRIMARY}]{self._get_icon(Icons.INFO)} {message}[/]", spinner=spinner
            ) as status_obj:
                try:
                    yield
                    if success_message:
                        icon = self._get_icon(Icons.SUCCESS)
                        status_obj.update(f"[{Colors.SUCCESS}]{icon} {success_message}[/]")
                        time.sleep(0.3)
                except Exception as e:
                    icon = self._get_icon(Icons.ERROR)
                    status_obj.update(f"[{Colors.ERROR}]{icon} Failed: {str(e)}[/]")
                    time.sleep(0.5)
                    raise
        else:
            # Fallback status
            self.info(f"{message}...")
            try:
                yield
                if success_message:
                    self.success(success_message)
            except Exception as e:
                self.error(f"Failed: {str(e)}")
                raise

    @contextmanager
    def progress(self, description: str = "Processing", total: int = None):
        """Progress bar with modern styling"""
        if self.has_rich:
            columns = [
                SpinnerColumn(style=Colors.PRIMARY),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(bar_width=None, complete_style=Colors.SUCCESS, finished_style=Colors.SUCCESS),
                TaskProgressColumn(),
            ]

            if total:
                columns.append(MofNCompleteColumn())
            else:
                columns.append(TimeRemainingColumn())

            with Progress(*columns, console=self.console, transient=True) as progress_bar:
                task = progress_bar.add_task(description, total=total)
                yield progress_bar, task
        else:
            # Fallback progress
            self.info(f"{description}...")
            yield None
            self.success(f"{description} complete")

    # --- Interactive System ---
    def _validate_prompt_result(
        self,
        raw_value: str,
        choices: Optional[List[str]],
        expected_type: Optional[type],
        validate: Optional[Callable[[Any], bool]],
    ) -> tuple[bool, Any]:
        """Validate choice membership, type coercion, and custom predicate for prompt()."""
        if choices and raw_value not in choices:
            self.warning(f"Please choose from: {', '.join(choices)}")
            return False, None

        value: Any = raw_value
        if expected_type and expected_type != str:
            try:
                value = expected_type(raw_value)
            except ValueError:
                self.warning(f"Invalid {expected_type.__name__}. Please try again.")
                return False, None

        if validate and not validate(value):
            self.warning("Invalid input. Please try again.")
            return False, None

        return True, value

    def prompt(
        self,
        text: str,
        default: Any = None,
        password: bool = False,
        validate: Callable = None,
        expected_type: type = None,
        choices: List[str] = None,
    ) -> Any:
        """Enhanced prompt with validation and bounded retries."""
        from rich.prompt import Prompt

        icon = self._get_icon(Icons.PROMPT)
        prompt_parts = [f"[{Colors.PRIMARY}]{icon}[/]", text]
        if choices:
            prompt_parts.append(f"[{Colors.MUTED}]({'/'.join(choices)})[/]")
        elif default is not None and str(default).strip() != "":
            prompt_parts.append(f"[{Colors.MUTED}]({default})[/]")
        prompt_text = " ".join(prompt_parts) + f" [{Colors.MUTED}]❯[/]"

        ask_kwargs: Dict[str, Any] = {
            "prompt": prompt_text,
            "console": self.console,
            "password": password,
            "show_default": False,
        }
        if choices:
            ask_kwargs["choices"] = choices
        if default is not None:
            ask_kwargs["default"] = str(default)

        for _ in range(3):
            try:
                raw_value = Prompt.ask(**ask_kwargs)
            except (typer.Abort, KeyboardInterrupt):
                self.info("Operation cancelled")
                raise
            valid, parsed = self._validate_prompt_result(raw_value, choices, expected_type, validate)
            if valid:
                return parsed

        self.error("Maximum attempts exceeded")
        raise typer.Abort()

    def confirm(self, text: str, default: bool = False, danger: bool = False) -> bool:
        """Confirmation with optional danger styling"""
        from rich.prompt import Confirm

        icon_type = Icons.WARNING if danger else Icons.PROMPT
        color = Colors.WARNING if danger else Colors.PRIMARY

        icon = self._get_icon(icon_type)
        prompt_text = f"[{color}]{icon}[/] {text} [{Colors.MUTED}]❯[/]"

        try:
            return Confirm.ask(prompt_text, default=default, console=self.console)
        except (typer.Abort, KeyboardInterrupt):
            self.info("Confirmation cancelled")
            return False

    def _display_options(self, options: List[str], default_idx: int, show_numbers: bool) -> None:
        """Render option rows cleanly in Rich or plain fallback mode."""
        for i, option in enumerate(options):
            is_default = i == default_idx
            if self.has_rich:
                style = f"bold {Colors.PRIMARY}" if is_default else Colors.MUTED
                prefix = f"{i + 1}. " if show_numbers else f"{self._get_icon(Icons.BULLET)} "
                self.console.print(f"  [{style}]{prefix}{option}[/]")
            else:
                marker = "●" if is_default else "○"
                prefix = f"{i + 1}. " if show_numbers else f"{marker} "
                typer.echo(f"  {prefix}{option}")

    def select_option(self, prompt_text: str, options: List[str], default_idx: int = 0, show_numbers: bool = True) -> str:
        """Option selection with unified validation."""
        if not options:
            raise ValueError("Options list cannot be empty")

        default_idx = max(0, min(default_idx, len(options) - 1))
        self.info(prompt_text)
        self._display_options(options, default_idx, show_numbers)

        label = "Select option number" if show_numbers else "Enter option"
        default_val = str(default_idx + 1) if show_numbers else options[default_idx]

        while True:
            try:
                choice = self.prompt(label, default=default_val, expected_type=str)
            except typer.Abort:
                self.info("Selection cancelled")
                raise

            if not show_numbers:
                if choice in options:
                    return choice
                self.warning(f"Please choose from: {', '.join(options)}")
                continue

            try:
                choice_num = int(choice)
            except ValueError:
                self.warning("Invalid input. Please enter a valid number.")
                continue

            if 1 <= choice_num <= len(options):
                return options[choice_num - 1]
            self.warning(f"Please select a number between 1 and {len(options)}")

    # --- Error Handling ---
    def handle_error(
        self, error: Exception, context: str = "Operation", show_traceback: bool = False, suggest_action: str = ""
    ):
        """Enhanced error handling with empathetic self-healing card."""
        from teshq.cli.ui.cards import print_error_card
        print_error_card(error, context=context, suggest_action=suggest_action, show_traceback=show_traceback)

    # --- Context Managers ---
    @contextmanager
    def section(self, title: str, collapsed: bool = False):
        """Section context with automatic spacing"""
        self.print_header(title, level=2)
        try:
            yield
        finally:
            if not collapsed:
                self.space()

    @contextmanager
    def indent_context(self, level: int = 1):
        """Context manager for indented output"""
        original_methods = {name: getattr(self, name) for name in ["info", "success", "warning", "error", "tip"]}

        # Create indented versions
        def make_indented(method):
            def wrapper(message: str, **kwargs):
                current_indent = kwargs.get("indent", 0)
                kwargs["indent"] = current_indent + level
                return method(message, **kwargs)

            return wrapper

        for name, method in original_methods.items():
            setattr(self, name, make_indented(method))

        try:
            yield
        finally:
            # Restore original methods
            for name, method in original_methods.items():
                setattr(self, name, method)

    # --- Utilities ---
    def clear_screen(self):
        """Clear terminal screen"""
        if self.has_rich:
            self.console.clear()
        else:
            typer.clear()

    def set_quiet_mode(self, quiet: bool):
        """Set quiet mode"""
        self.quiet = quiet

    def get_console_info(self) -> Dict[str, Any]:
        """Return runtime console capability metadata."""
        from datetime import datetime, timezone

        console_meta: Dict[str, Any] = {
            "rich_console": self.has_rich,
            "supports_color": self.has_color,
            "supports_unicode": self.has_unicode,
            "quiet_mode": self.quiet,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }

        if self.console:
            console_meta.update(
                {
                    "console_width": self.console.width,
                    "console_height": self.console.height,
                    "color_system": self.console.color_system,
                    "encoding": self.console.encoding,
                }
            )

        return console_meta


# --- Global Instance ---
ui = ModernUI()

# --- Direct Method Exports (Primary API) ---
info = ui.info
success = ui.success
warning = ui.warning
error = ui.error
debug = ui.debug
tip = ui.tip

space = ui.space
print_header = ui.print_header
print_divider = ui.print_divider
print_footer = ui.print_footer

print_code = ui.print_code
print_sql = ui.print_sql
print_json = ui.print_json
print_yaml = ui.print_yaml

print_table = ui.print_table
print_query_results = ui.print_query_results
print_config = ui.print_config
print_list = ui.print_list
print_markdown = ui.print_markdown

status = ui.status
progress = ui.progress

prompt = ui.prompt
confirm = ui.confirm
select_option = ui.select_option

handle_error = ui.handle_error

section = ui.section
indent_context = ui.indent_context

clear_screen = ui.clear_screen
set_quiet_mode = ui.set_quiet_mode
get_console_info = ui.get_console_info


def _run_ui_smoke_demo() -> None:
    """Minimal self-contained UI showcase entrypoint."""
    clear_screen()
    console_meta = get_console_info()
    subtitle = (
        f"Rich: {console_meta['rich_console']} • "
        f"Colors: {console_meta['supports_color']} • "
        f"Unicode: {console_meta['supports_unicode']}"
    )
    print_header("TESH-QUERY UI", subtitle)
    info("UI utilities initialized.")
    success("Palette and rendering checks ready.")


if __name__ == "__main__":
    _run_ui_smoke_demo()
