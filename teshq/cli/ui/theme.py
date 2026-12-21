"""
TESH-Query — OpenCode Charcoal & Warm Peach Design System.

Follows the official OpenCode TUI palette:
  - Matte charcoal canvas (#0a0a0a) and elevated dark panels (#141414 / #1e1e1e)
  - Warm peach primary (#fab283), sky secondary (#5c9cf5), soft violet AI (#9d7cd8)
  - Crisp sage success (#7fd88f), warm amber warning (#f5a742), coral error (#e06c75)
"""

import sys

from typing import List
from rich import box
from rich.console import Console
from rich.theme import Theme
from rich.text import Text


# ═══════════════════════════════════════════════════════════════════════════════
#  COLOR PALETTE — OpenCode Theme
# ═══════════════════════════════════════════════════════════════════════════════

class Colors:
    """Official OpenCode TUI color tokens."""

    # Surfaces (OpenCode dark matte layers)
    BG_VOID = "#0a0a0a"
    BG_BASE = "#141414"
    SURFACE_1 = "#141414"
    SURFACE_2 = "#1e1e1e"
    SURFACE_3 = "#282828"

    # Borders (subtle matte borders + warm peach focus)
    BORDER_NONE = "#141414"
    BORDER_SUBTLE = "#282828"
    BORDER_DEFAULT = "#3c3c3c"
    BORDER_FOCUS = "#fab283"

    # Brand — OpenCode Warm Peach
    PRIMARY = "#fab283"
    PRIMARY_HOVER = "#fcc8a5"
    PRIMARY_MUTED = "#d99262"
    PRIMARY_GLOW = "#ffd9bf"

    # Semantic State
    SUCCESS = "#7fd88f"
    SUCCESS_DIM = "#5eb870"
    WARNING = "#f5a742"
    WARNING_DIM = "#d18a2e"
    ERROR = "#e06c75"
    ERROR_DIM = "#be505a"
    INFO = "#56b6c2"

    # Special Accents
    AI_ACCENT = "#9d7cd8"
    DB_ACCENT = "#56b6c2"
    SQL_ACCENT = "#5c9cf5"

    # Text (adaptive 5-tier hierarchy)
    TEXT_PRIMARY = "default"
    TEXT_SECONDARY = "default"
    TEXT_TERTIARY = "#a0a0a0"
    TEXT_MUTED = "#808080"
    TEXT_GHOST = "#484848"

    # Backward-compatibility aliases
    PRIMARY_LIGHT = PRIMARY_HOVER
    PRIMARY_DARK = PRIMARY_MUTED
    SECONDARY = "#5c9cf5"
    SECONDARY_DIM = "#3e78c8"
    ACCENT = AI_ACCENT
    ACCENT_HOT = "#b496e8"
    TEAL = DB_ACCENT
    SUCCESS_DARK = SUCCESS_DIM
    WARNING_DARK = WARNING_DIM
    ERROR_DARK = ERROR_DIM
    BG_DEEP = BG_VOID
    BG_BASE_OLD = BG_BASE
    SURFACE = SURFACE_1
    SURFACE_HOVER = SURFACE_2
    OVERLAY = SURFACE_3
    BORDER = BORDER_DEFAULT
    BORDER_GLOW = BORDER_FOCUS
    TEXT = TEXT_PRIMARY
    TEXT_BODY = TEXT_SECONDARY
    TEXT_MUTED_OLD = TEXT_TERTIARY
    MUTED = TEXT_TERTIARY
    DIM = TEXT_MUTED
    GHOST = TEXT_GHOST
    CARD_BG = SURFACE_1


class Typography:
    """Semantic typography tokens for Rich markup."""

    HEADLINE = "bold"
    BODY = ""
    CAPTION = "dim"
    OVERLINE = "dim bold"
    CODE = "bold"
    EMPHASIS = "italic"


class Spacing:
    """Padding tuples (vertical, horizontal) for Rich panels."""

    NONE = (0, 0)
    COMPACT = (0, 1)
    NORMAL = (0, 2)
    RELAXED = (1, 2)
    GENEROUS = (1, 3)


def _supports_unicode() -> bool:
    """Check if the terminal safely supports UTF-8 symbols."""
    try:
        encoding = getattr(sys.stdout, "encoding", "utf-8") or "utf-8"
        if encoding.lower().startswith("utf"):
            return True
        return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
    except Exception:
        return False


SUPPORTS_UNICODE = _supports_unicode()


class Icons:
    """Functional iconography with ASCII fallbacks."""

    _SYMBOLS = {
        "prompt": ("›", ">"),
        "arrow": ("→", "->"),
        "arrow_d": ("↓", "v"),
        "expand": ("▸", ">"),
        "collapse": ("▾", "v"),
        "chevron": ("›", ">"),
        "chevron_d": ("»", ">>"),
        "bullet": ("·", "*"),
        "check": ("✓", "+"),
        "cross": ("✗", "x"),
        "warn": ("!", "!"),
        "info": ("i", "i"),
        "dot_filled": ("●", "(*)"),
        "dot_empty": ("○", "( )"),
        "dot_pulse": ("◦", "( )"),
        "dot_ai": ("◎", "(@)"),
        "block": ("▌", "|"),
        "block_err": ("▌", "|"),
        "block_ai": ("▌", "|"),
        "separator": ("·", "."),
        "database": ("⊙", "[DB]"),
        "table": ("⊞", "[T]"),
        "key": ("⚿", "[PK]"),
        "link": ("⇢", "->"),
        "search": ("/", "/"),
        "time": ("◷", "[t]"),
        "rows": ("≡", "="),
        "token": ("◈", "#"),
        "cost": ("◇", "$"),
        "copy": ("⊞", "[C]"),
        "ai": ("◎", "[@]"),
        "gear": ("⚙", "[G]"),
        "bolt": ("⚡", ">"),
        "sparkle": ("✦", "*"),
        "shield": ("◆", "[S]"),
        "brain": ("◎", "@"),
        "pulse": ("◌", "o"),
        "star": ("★", "*"),
        "wave": ("~", "~"),
        "rocket": ("»", ">>"),
        "sparkles": ("✧", "~"),
    }

    @classmethod
    def _icon(cls, name: str) -> str:
        pair = cls._SYMBOLS.get(name, ("?", "?"))
        return pair[0] if SUPPORTS_UNICODE else pair[1]

    @classmethod
    def prompt(cls) -> str:
        return cls._icon("prompt")

    @classmethod
    def arrow(cls) -> str:
        return cls._icon("arrow")

    @classmethod
    def arrow_r(cls) -> str:
        return cls._icon("arrow")

    @classmethod
    def arrow_d(cls) -> str:
        return cls._icon("arrow_d")

    @classmethod
    def expand(cls) -> str:
        return cls._icon("expand")

    @classmethod
    def collapse(cls) -> str:
        return cls._icon("collapse")

    @classmethod
    def chevron(cls) -> str:
        return cls._icon("chevron")

    @classmethod
    def chevron_d(cls) -> str:
        return cls._icon("chevron_d")

    @classmethod
    def bullet(cls) -> str:
        return cls._icon("bullet")

    @classmethod
    def check(cls) -> str:
        return cls._icon("check")

    @classmethod
    def cross(cls) -> str:
        return cls._icon("cross")

    @classmethod
    def warn(cls) -> str:
        return cls._icon("warn")

    @classmethod
    def info(cls) -> str:
        return cls._icon("info")

    @classmethod
    def dot_filled(cls) -> str:
        return cls._icon("dot_filled")

    @classmethod
    def dot_empty(cls) -> str:
        return cls._icon("dot_empty")

    @classmethod
    def dot_pulse(cls) -> str:
        return cls._icon("dot_pulse")

    @classmethod
    def dot_green(cls) -> str:
        return cls._icon("dot_filled")

    @classmethod
    def dot_yellow(cls) -> str:
        return cls._icon("dot_filled")

    @classmethod
    def dot_red(cls) -> str:
        return cls._icon("dot_filled")

    @classmethod
    def block(cls) -> str:
        return cls._icon("block")

    @classmethod
    def block_err(cls) -> str:
        return cls._icon("block_err")

    @classmethod
    def block_ai(cls) -> str:
        return cls._icon("block_ai")

    @classmethod
    def separator(cls) -> str:
        return cls._icon("separator")

    @classmethod
    def database(cls) -> str:
        return cls._icon("database")

    @classmethod
    def table(cls) -> str:
        return cls._icon("table")

    @classmethod
    def key(cls) -> str:
        return cls._icon("key")

    @classmethod
    def link(cls) -> str:
        return cls._icon("link")

    @classmethod
    def search(cls) -> str:
        return cls._icon("search")

    @classmethod
    def time(cls) -> str:
        return cls._icon("time")

    @classmethod
    def clock(cls) -> str:
        return cls._icon("time")

    @classmethod
    def rows(cls) -> str:
        return cls._icon("rows")

    @classmethod
    def token(cls) -> str:
        return cls._icon("token")

    @classmethod
    def cost(cls) -> str:
        return cls._icon("cost")

    @classmethod
    def copy(cls) -> str:
        return cls._icon("copy")

    @classmethod
    def ai(cls) -> str:
        return cls._icon("ai")

    @classmethod
    def gear(cls) -> str:
        return cls._icon("gear")

    @classmethod
    def bolt(cls) -> str:
        return cls._icon("bolt")

    @classmethod
    def sparkle(cls) -> str:
        return cls._icon("sparkle")

    @classmethod
    def sparkles(cls) -> str:
        return cls._icon("sparkles")

    @classmethod
    def shield(cls) -> str:
        return cls._icon("shield")

    @classmethod
    def brain(cls) -> str:
        return cls._icon("brain")

    @classmethod
    def pulse(cls) -> str:
        return cls._icon("pulse")

    @classmethod
    def star(cls) -> str:
        return cls._icon("star")

    @classmethod
    def wave(cls) -> str:
        return cls._icon("wave")

    @classmethod
    def rocket(cls) -> str:
        return cls._icon("rocket")


ROUNDED_BOX = box.ROUNDED
OPENCODE_LEFT_BOX = box.Box("┃   \n┃   \n┃   \n┃   \n┃   \n┃   \n┃   \n┃   \n")
SIMPLE_BOX = box.SIMPLE
MINIMAL_BOX = box.SIMPLE_HEAVY
ASCII_BOX = box.ASCII

# Backward compatibility box aliases
HEAVY_BOX = box.ROUNDED
DOUBLE_BOX = box.ROUNDED


GRADIENT_AURORA: List[str] = [
    "#ffd9bf", "#fcc8a5", "#fab283", "#9d7cd8", "#5c9cf5", "#56b6c2",
]

GRADIENT_OCEAN: List[str] = [
    "#fab283", "#f5a742", "#5c9cf5", "#9d7cd8", "#7fd88f", "#56b6c2",
]

GRADIENT_SUNSET: List[str] = [
    "#fab283", "#e06c75", "#9d7cd8", "#5c9cf5", "#7fd88f", "#fcc8a5",
]

GRADIENT_NEON: List[str] = [
    "#fab283", "#f5a742", "#7fd88f", "#56b6c2", "#5c9cf5", "#9d7cd8",
]


def gradient_text(text: str, gradient: List[str]) -> Text:
    """Apply a per-line color gradient to a multi-line string."""
    rich_text = Text()
    lines = text.split("\n")
    for i, line in enumerate(lines):
        color = gradient[i % len(gradient)]
        rich_text.append(f"{line}\n", style=f"bold {color}")
    return rich_text


RICH_THEME = Theme({
    "primary": Colors.PRIMARY,
    "secondary": Colors.AI_ACCENT,
    "accent": Colors.AI_ACCENT,
    "success": Colors.SUCCESS,
    "warning": Colors.WARNING,
    "error": Colors.ERROR,
    "info": Colors.INFO,
    "muted": Colors.TEXT_TERTIARY,
    "dim": Colors.TEXT_MUTED,
    "ghost": Colors.TEXT_GHOST,
    "card.border": Colors.BORDER_DEFAULT,
    "body": Colors.TEXT_SECONDARY,
})


# ═══════════════════════════════════════════════════════════════════════════════
#  VISUAL PRIMITIVES — Functional micro-components
# ═══════════════════════════════════════════════════════════════════════════════

def badge(label: str, color: str = Colors.PRIMARY) -> str:
    """Inline colored badge/pill for tags."""
    from rich.markup import escape as _escape_markup

    return f"[bold {color} on {Colors.SURFACE_1}] {_escape_markup(str(label))} [/bold {color} on {Colors.SURFACE_1}]"


def dim_label(label: str, value: str, sep: str = ":") -> str:
    """A dim label followed by a bright value."""
    from rich.markup import escape as _escape_markup

    return (
        f"[{Colors.TEXT_TERTIARY}]{_escape_markup(str(label))}{_escape_markup(str(sep))}[/{Colors.TEXT_TERTIARY}] "
        f"[bold {Colors.TEXT_PRIMARY}]{_escape_markup(str(value))}[/bold {Colors.TEXT_PRIMARY}]"
    )


def progress_bar(
    fraction: float,
    width: int = 20,
    fill_color: str = Colors.PRIMARY,
    empty_color: str = Colors.TEXT_GHOST,
) -> str:
    """Render a single-line progress/percentage bar."""
    clamped = max(0.0, min(1.0, float(fraction)))
    filled = int(clamped * width)
    empty = width - filled
    return (
        f"[{fill_color}]{'━' * filled}[/{fill_color}]"
        f"[{empty_color}]{'━' * empty}[/{empty_color}]"
    )


def status_dot(state: str = "ok") -> str:
    """Return a colored status dot based on state."""
    if state == "ok":
        return f"[bold {Colors.SUCCESS}]{Icons.dot_filled()}[/bold {Colors.SUCCESS}]"
    if state == "warn":
        return f"[bold {Colors.WARNING}]{Icons.dot_filled()}[/bold {Colors.WARNING}]"
    if state == "info":
        return f"[bold {Colors.INFO}]{Icons.dot_filled()}[/bold {Colors.INFO}]"
    if state == "ai":
        return f"[bold {Colors.AI_ACCENT}]{Icons.dot_pulse()}[/bold {Colors.AI_ACCENT}]"
    return f"[bold {Colors.ERROR}]{Icons.dot_filled()}[/bold {Colors.ERROR}]"


def latency_color(ms: int) -> str:
    """Return appropriate color for a latency value."""
    if ms < 500:
        return Colors.SUCCESS
    elif ms < 2000:
        return Colors.WARNING
    return Colors.ERROR


# ═══════════════════════════════════════════════════════════════════════════════
#  SHARED CONSOLE SINGLETONS
# ═══════════════════════════════════════════════════════════════════════════════

console = Console(theme=RICH_THEME, safe_box=True)
err_console = Console(stderr=True, theme=RICH_THEME, safe_box=True)
