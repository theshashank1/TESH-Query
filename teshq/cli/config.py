"""
Configuration Command for TESH-Query CLI.

Streamlined configuration experience:
  • `teshq config`          -> Status dashboard
  • `teshq config --wizard` -> Guided Quick Setup (DB + AI in 30 seconds)
  • `teshq config --db`     -> Interactive database setup
  • `teshq config --ai`     -> Interactive AI model provider setup
  • Scripting flags preserved for non-interactive automation.

Secrets (DATABASE_URL, GEMINI_API_KEY, AZURE_OPENAI_API_KEY) -> ~/.teshq/.teshq.env
Non-secret settings -> ~/.teshq/config.yaml
"""

from __future__ import annotations

from getpass import getpass
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from sqlalchemy.engine.url import make_url
import typer

from teshq.cli.ui.theme import Colors, ROUNDED_BOX
from teshq.config.loader import (
    DEFAULT_GEMINI_MODEL,
    get_config_with_source,
    save_config,
)
from teshq.core.connectors import SQLiteConnector, UnifiedDatabaseConnector
from teshq.core.validation import (
    ConfigValidator,
    resolve_llm_provider,
    validate_production_readiness,
)
from teshq.utils.ui import (
    clear_screen,
    confirm,
    error,
    handle_error,
    indent_context,
    info,
    print_config,
    print_divider,
    print_header,
    prompt,
    section,
    space,
    success,
    tip,
    warning,
)


app = typer.Typer(
    invoke_without_command=True,
    help="Configure database, AI models, and CLI settings.",
)
SUPPORTED_DBS = UnifiedDatabaseConnector.get_supported_databases()

PANEL_QUICK = "✨ Quick Setup (Interactive)"
PANEL_DB = "🗄️ Database Options (Power Users & Scripting)"
PANEL_AI = "🤖 AI Provider Options (Power Users & Scripting)"
PANEL_STORAGE = "⚙️ Storage & Settings"

_LAKEHOUSE_SCHEME_PREFIXES = ("/", "./", "../", "s3://", "gcs://", "http://", "https://", "abfss://")

_DB_DEFAULT_PORTS: Dict[str, int] = {
    "postgresql": 5432,
    "postgres": 5432,
    "cockroachdb": 26257,
    "mysql": 3306,
    "mariadb": 3306,
    "mssql": 1433,
    "sqlserver": 1433,
    "oracle": 1521,
    "redshift": 5439,
    "clickhouse": 9000,
    "trino": 8080,
    "presto": 8080,
    "cassandra": 9042,
    "snowflake": 443,
    "databricks": 443,
    "bigquery": 443,
    "athena": 443,
}

_QUICK_ACTIONS: Tuple[Tuple[str, str], ...] = (
    ("teshq config --wizard     ", "Guided setup (DB + AI in 30s)"),
    ("teshq config --db         ", "Configure default database interactively"),
    ("teshq config --db -c NAME ", "Add or update a named database connection"),
    ("teshq config --ai         ", "Configure AI provider"),
    ("teshq config validate     ", "Test connection & validate"),
    ("teshq config --help       ", "Show all options & scripting flags"),
)


def _console() -> Console:
    """Return a Console bound dynamically to current sys.stdout."""
    return Console()


# ═══════════════════════════════════════════════════════════════════════════════
#  STATUS DASHBOARD
# ═══════════════════════════════════════════════════════════════════════════════

def _format_remote_db_uri(url_obj: Any, backend: str) -> str:
    """Build a clean, password-masked summary URI for remote database backends."""
    db_name = url_obj.database or ""
    if not db_name and url_obj.query:
        cat = url_obj.query.get("catalog")
        sch = url_obj.query.get("schema")
        db_name = f"{cat}.{sch}" if (cat and sch) else str(sch or cat or "")
    db_name = db_name or "—"
    host = url_obj.host or "localhost"
    port_str = f":{url_obj.port}" if url_obj.port else ""
    if url_obj.username and url_obj.password:
        return f"{backend}://{url_obj.username}:*****@{host}{port_str}/{db_name}"
    if url_obj.username:
        return f"{backend}://{url_obj.username}@{host}{port_str}/{db_name}"
    return f"{backend}://{host}{port_str}/{db_name}"


def _resolve_db_dashboard_row(db_url: str) -> Tuple[str, str]:
    """Return formatted (status_markup, detail_markup) for the dashboard DB row."""
    if not db_url:
        return (
            f"[{Colors.ERROR}]● Not Configured[/{Colors.ERROR}]",
            f"[{Colors.TEXT_MUTED}]Run: teshq config --db[/{Colors.TEXT_MUTED}]",
        )
    try:
        url_obj = make_url(db_url)
        backend = (url_obj.get_backend_name() or "database").lower()
        if backend == "sqlite":
            masked, is_accessible = SQLiteConnector.inspect_display_status(db_url)
            status_tag = (
                f"[{Colors.SUCCESS}]● Connected[/{Colors.SUCCESS}]"
                if is_accessible
                else f"[{Colors.ERROR}]● File Not Found[/{Colors.ERROR}]"
            )
            from rich.markup import escape as _escape_markup

            return status_tag, f"[{Colors.TEXT_SECONDARY}]{_escape_markup(str(masked))}[/{Colors.TEXT_SECONDARY}]"

        masked = _format_remote_db_uri(url_obj, backend)
        from rich.markup import escape as _escape_markup

        return (
            f"[{Colors.SUCCESS}]● Connected[/{Colors.SUCCESS}]",
            f"[{Colors.TEXT_SECONDARY}]{_escape_markup(str(masked))}[/{Colors.TEXT_SECONDARY}]",
        )
    except Exception:
        return (
            f"[{Colors.WARNING}]● Configured[/{Colors.WARNING}]",
            f"[{Colors.TEXT_TERTIARY}](URL set but could not parse)[/{Colors.TEXT_TERTIARY}]",
        )


def _find_default_gguf_path() -> str:
    """Locate the first cached local GGUF model path if present."""
    from teshq.config.paths import TESHQ_DIR

    models_dir = TESHQ_DIR / "models"
    if not models_dir.exists():
        return ""
    ggufs = sorted(models_dir.glob("*.gguf"))
    return str(ggufs[0]) if ggufs else ""


def _shorten_path_display(raw_path: str) -> str:
    """Shorten an on-disk path relative to CWD or basename for dashboard display."""
    if not raw_path:
        return "—"
    try:
        rel_path = os.path.relpath(raw_path, os.getcwd())
        display = rel_path if not rel_path.startswith("..") else os.path.basename(raw_path)
    except Exception:
        display = os.path.basename(raw_path)
    return display.replace("\\", "/")


def _resolve_ai_dashboard_row(config: Dict[str, Any]) -> Tuple[str, str, str]:
    """Return (ai_status_markup, ai_name, ai_detail_markup) for dashboard display."""
    from rich.markup import escape as _escape_markup

    provider = config.get("LLM_PROVIDER", "google").lower()
    if provider == "azure":
        deployment = _escape_markup(str(config.get("AZURE_OPENAI_DEPLOYMENT", "—")))
        api_key = config.get("AZURE_OPENAI_API_KEY", "") or os.environ.get("AZURE_OPENAI_API_KEY", "")
        ai_status = (
            f"[{Colors.SUCCESS}]● Ready[/{Colors.SUCCESS}]"
            if api_key
            else f"[{Colors.ERROR}]● API Key Missing[/{Colors.ERROR}]"
        )
        return ai_status, "Azure OpenAI", f"[{Colors.TEXT_SECONDARY}]{deployment}[/{Colors.TEXT_SECONDARY}]"

    if provider == "local":
        model_path = config.get("LOCAL_MODEL_PATH", "") or _find_default_gguf_path()
        display_m = _escape_markup(str(_shorten_path_display(model_path)))
        ai_status = (
            f"[{Colors.SUCCESS}]● Ready[/{Colors.SUCCESS}]"
            if model_path
            else f"[{Colors.ERROR}]● Model Missing[/{Colors.ERROR}]"
        )
        return ai_status, "Local GGUF", f"[{Colors.TEXT_SECONDARY}]{display_m}[/{Colors.TEXT_SECONDARY}]"

    model = _escape_markup(str(config.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)))
    api_key = config.get("GEMINI_API_KEY", "") or os.environ.get("GEMINI_API_KEY", "")
    ai_status = (
        f"[{Colors.SUCCESS}]● Ready[/{Colors.SUCCESS}]"
        if api_key
        else f"[{Colors.ERROR}]● API Key Missing[/{Colors.ERROR}]"
    )
    return ai_status, "Google Gemini", f"[{Colors.TEXT_SECONDARY}]{model}[/{Colors.TEXT_SECONDARY}]"


def _format_output_dir(output_path: str) -> str:
    """Format export output directory cleanly with ~ home compression."""
    home = os.path.expanduser("~")
    norm_out = os.path.normpath(output_path)
    norm_home = os.path.normpath(home)

    if norm_out.lower().startswith(norm_home.lower()):
        display_output = "~" + norm_out[len(norm_home):]
    else:
        try:
            rel_output = os.path.relpath(output_path, os.getcwd())
            display_output = rel_output if not rel_output.startswith("..") else output_path
        except Exception:
            display_output = output_path

    display_output = display_output.replace("\\", "/")
    return display_output if display_output.endswith("/") else f"{display_output}/"


def _resolve_named_connections_row() -> Optional[Tuple[str, str]]:
    """Summarize registered named multi-DB connections for the config dashboard."""
    try:
        from teshq.core.connection import connection_manager
        conns = connection_manager.list_connections()
    except Exception:
        return None
    if not conns:
        return None
    names = [f"{c['name']}*" if c.get("is_default") else c["name"] for c in conns]
    summary = ", ".join(names[:5])
    if len(names) > 5:
        summary += f" (+{len(names) - 5} more)"
    from rich.markup import escape as _escape_markup

    return (
        f"[{Colors.SUCCESS}]● {len(conns)} configured[/{Colors.SUCCESS}]",
        f"[{Colors.TEXT_SECONDARY}]{_escape_markup(summary)}[/{Colors.TEXT_SECONDARY}]",
    )


def display_config_dashboard() -> None:
    """Render the Slate & Ocean Teal configuration status dashboard."""
    rich_console = _console()
    config, _sources = get_config_with_source()

    raw_db_url = config.get("DATABASE_URL", "")
    if not raw_db_url:
        try:
            from teshq.core.connection import resolve_effective_database_url
            raw_db_url = resolve_effective_database_url(raw_db_url) or ""
        except Exception:
            pass

    db_status, db_detail = _resolve_db_dashboard_row(raw_db_url)
    named_row = _resolve_named_connections_row()
    ai_status, ai_name, ai_detail = _resolve_ai_dashboard_row(config)
    display_output = _format_output_dir(config.get("OUTPUT_PATH", ".teshq/outputs/"))

    table = Table(
        show_header=False,
        box=box.SIMPLE,
        padding=(0, 2),
        expand=True,
        show_edge=False,
    )
    table.add_column("Category", style=Colors.TEXT_TERTIARY, width=14)
    table.add_column("Status", width=22)
    table.add_column("Detail", ratio=1)

    table.add_row("Database", db_status, db_detail)
    if named_row is not None:
        table.add_row("Connections", named_row[0], named_row[1])
    table.add_row(
        "AI Engine",
        ai_status,
        f"[bold {Colors.PRIMARY}]{ai_name}[/bold {Colors.PRIMARY}]  {ai_detail}",
    )
    from rich.markup import escape as _escape_markup

    table.add_row(
        "Exports",
        f"[{Colors.SUCCESS}]● Ready[/{Colors.SUCCESS}]",
        f"[{Colors.TEXT_SECONDARY}]{_escape_markup(str(display_output))}[/{Colors.TEXT_SECONDARY}]",
    )

    panel = Panel(
        table,
        title=f"[bold {Colors.TEXT_PRIMARY}]⚙ TESHQ Configuration[/bold {Colors.TEXT_PRIMARY}]",
        subtitle=f"[{Colors.TEXT_MUTED}]~/.teshq/[/{Colors.TEXT_MUTED}]",
        border_style=Colors.BORDER_DEFAULT,
        box=ROUNDED_BOX,
        padding=(1, 2),
    )
    rich_console.print()
    rich_console.print(panel)
    rich_console.print()

    rich_console.print(f"  [{Colors.TEXT_TERTIARY}]Quick Actions:[/{Colors.TEXT_TERTIARY}]")
    for cmd_label, desc in _QUICK_ACTIONS:
        rich_console.print(
            f"    [{Colors.PRIMARY}]{cmd_label}[/{Colors.PRIMARY}]   "
            f"[{Colors.TEXT_MUTED}]{desc}[/{Colors.TEXT_MUTED}]"
        )
    rich_console.print()


# ═══════════════════════════════════════════════════════════════════════════════
#  QUICK SETUP WIZARD
# ═══════════════════════════════════════════════════════════════════════════════

def _wizard_prompt_gemini() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {"LLM_PROVIDER": "google"}
    api_key = getpass("  Gemini API Key: ")
    if api_key:
        cfg["GEMINI_API_KEY"] = api_key
    cfg["GEMINI_MODEL"] = prompt("  Model", default=DEFAULT_GEMINI_MODEL)
    return cfg


def _wizard_prompt_azure() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {"LLM_PROVIDER": "azure", "AZURE_OPENAI_API_VERSION": "2024-10-21"}
    api_key = getpass("  Azure API Key: ")
    if api_key:
        cfg["AZURE_OPENAI_API_KEY"] = api_key
    cfg["AZURE_OPENAI_ENDPOINT"] = prompt("  Endpoint URL")
    cfg["AZURE_OPENAI_DEPLOYMENT"] = prompt("  Deployment name")
    return cfg


def _wizard_prompt_local() -> Dict[str, Any]:
    from teshq.core.hardware import detect_hardware

    hw = detect_hardware()
    default_model_path = _find_default_gguf_path()
    model_path = prompt("  GGUF model path", default=default_model_path)
    gpu_layers = int(prompt("  GPU layers (-1=auto, 0=CPU)", default=str(hw.recommended_n_gpu_layers)))
    return {
        "LLM_PROVIDER": "local",
        "LOCAL_MODEL_PATH": model_path,
        "LOCAL_N_GPU_LAYERS": gpu_layers,
    }


def run_quick_wizard() -> Dict[str, Any]:
    """Guided quick setup (DB + AI) returning a dict ready for save_config()."""
    rich_console = _console()
    rich_console.print()
    rich_console.print(f"  [bold {Colors.TEXT_PRIMARY}]Quick Setup Wizard[/bold {Colors.TEXT_PRIMARY}]")
    rich_console.print(f"  [{Colors.TEXT_MUTED}]Configure database and AI in a few steps.[/{Colors.TEXT_MUTED}]")
    rich_console.print()

    config_to_save: Dict[str, Any] = {}

    rich_console.print(
        f"  [bold {Colors.PRIMARY}]Step 1/2[/bold {Colors.PRIMARY}] "
        f"[{Colors.TEXT_SECONDARY}]Database Connection[/{Colors.TEXT_SECONDARY}]"
    )
    rich_console.print()
    config_to_save["DATABASE_URL"] = _prompt_for_database_url(indent="  ")
    rich_console.print(f"  [{Colors.SUCCESS}]✓[/{Colors.SUCCESS}] Database configured")
    rich_console.print()

    rich_console.print(
        f"  [bold {Colors.PRIMARY}]Step 2/2[/bold {Colors.PRIMARY}] "
        f"[{Colors.TEXT_SECONDARY}]AI Model Provider[/{Colors.TEXT_SECONDARY}]"
    )
    rich_console.print()

    ai_choice = prompt("  Provider", choices=["gemini", "azure", "local"], default="gemini").lower()
    ai_prompters = {
        "gemini": _wizard_prompt_gemini,
        "azure": _wizard_prompt_azure,
        "local": _wizard_prompt_local,
    }
    config_to_save.update(ai_prompters[ai_choice]())

    rich_console.print(f"  [{Colors.SUCCESS}]✓[/{Colors.SUCCESS}] AI provider configured")
    rich_console.print()
    return config_to_save


# ═══════════════════════════════════════════════════════════════════════════════
#  INTERACTIVE DATABASE URL BUILDERS
# ═══════════════════════════════════════════════════════════════════════════════

def display_current_config() -> None:
    """Display current configuration, masking sensitive data like API keys."""
    config_data, sources = get_config_with_source()
    if not config_data:
        warning("No configuration found.")
        with indent_context():
            tip("Use interactive configuration options (e.g., --db, --ai) to set up TESH-Query.")
        return

    try:
        print_config(config_data, "Current Configuration", mask_keys=["GEMINI_API_KEY", "AZURE_OPENAI_API_KEY"])
    except Exception:
        info("Current Configuration:")
        with indent_context():
            for key, value in config_data.items():
                display_value = "********" if key in ("GEMINI_API_KEY", "AZURE_OPENAI_API_KEY") and value else value
                info(f"{key}: {display_value}")

    space()
    info("Configuration Source:")
    with indent_context():
        for key, source in sources.items():
            info(f"{key}: {source}")


def _prompt_sqlite_url(indent: str) -> str:
    sqlite_files = [f for f in os.listdir(".") if f.endswith((".sqlite", ".db", ".sqlite3")) and os.path.isfile(f)]
    default_sqlite = sqlite_files[0] if sqlite_files else "sqlite.db"
    return SQLiteConnector.build_url(prompt(f"{indent}SQLite file path", default=default_sqlite))


def _prompt_duckdb_url(indent: str) -> str:
    target = prompt(f"{indent}DuckDB file path (or :memory: / MotherDuck token)", default=":memory:")
    return f"duckdb:///{target}"


def _prompt_lakehouse_url(scheme: str, label: str, default_dir: str, indent: str) -> str:
    lake_path = prompt(f"{indent}{label} (local or s3/gcs/abfss)", default=default_dir).strip()
    is_win_drive = len(lake_path) >= 2 and lake_path[1] == ":"
    if not lake_path.startswith(_LAKEHOUSE_SCHEME_PREFIXES) and not is_win_drive:
        lake_path = "/" + lake_path
    elif lake_path.startswith(("./", "../")) or is_win_drive:
        return f"{scheme}:///{lake_path}"
    return f"{scheme}://{lake_path}"


def _prompt_catalog_engine_url(scheme: str, label: str, default_user: str, default_catalog: str, indent: str) -> str:
    host = prompt(f"{indent}{label} Coordinator Host", default="localhost")
    port = prompt(f"{indent}{label} Port", default=8080, expected_type=int)
    user = prompt(f"{indent}Username", default=default_user)
    catalog = prompt(f"{indent}Catalog", default=default_catalog)
    schema = prompt(f"{indent}Schema", default="default")
    return f"{scheme}://{user}@{host}:{port}/{catalog}/{schema}"


def _prompt_athena_url(indent: str) -> str:
    region = prompt(f"{indent}AWS Region", default="us-east-1").strip()
    s3_staging = prompt(f"{indent}S3 Staging Directory (e.g. s3://my-bucket/athena-results/)").strip()
    database = prompt(f"{indent}Database / Workgroup", default="default").strip()
    return (
        f"awsathena+rest://:@athena.{region}.amazonaws.com:443/{quote_plus(database)}"
        f"?s3_staging_dir={quote_plus(s3_staging)}"
    )


def _prompt_bigquery_url(indent: str) -> str:
    project_id = prompt(f"{indent}Google Cloud Project ID")
    dataset = prompt(f"{indent}Dataset name (optional)", default="")
    credentials_path = prompt(f"{indent}Service Account JSON path (leave empty to use default ADC)", default="")

    url = f"bigquery://{project_id}"
    if dataset:
        url += f"/{dataset}"
    if credentials_path:
        url += f"?credentials_path={quote_plus(credentials_path)}"
    return url


def _prompt_snowflake_url(indent: str) -> str:
    account = prompt(f"{indent}Account Identifier (e.g., xy12345.us-east-1)").strip()
    user = prompt(f"{indent}Username").strip()
    password = getpass(f"{indent}Password (leave empty for SSO / key-pair): ")
    database = prompt(f"{indent}Database").strip()
    schema = prompt(f"{indent}Schema (optional)", default="PUBLIC").strip()
    warehouse = prompt(f"{indent}Warehouse (optional)", default="").strip()
    role = prompt(f"{indent}Role (optional)", default="").strip()

    auth = f"{quote_plus(user)}:{quote_plus(password)}" if password else quote_plus(user)
    url = f"snowflake://{auth}@{account}/{quote_plus(database)}/{quote_plus(schema)}"
    params = []
    if warehouse:
        params.append(f"warehouse={quote_plus(warehouse)}")
    if role:
        params.append(f"role={quote_plus(role)}")
    return f"{url}?{'&'.join(params)}" if params else url


def _prompt_databricks_url(indent: str) -> str:
    host = prompt(f"{indent}Workspace Host (e.g., adb-123.azuredatabricks.net)")
    host = host.strip().replace("https://", "").replace("http://", "").rstrip("/")
    http_path = prompt(f"{indent}HTTP Path").strip()
    if not http_path.startswith("/"):
        http_path = "/" + http_path
    token = getpass(f"{indent}Personal Access Token: ")
    catalog = prompt(f"{indent}Catalog (optional)", default="hive_metastore").strip()
    schema = prompt(f"{indent}Schema (optional)", default="default").strip()
    return (
        f"databricks://token:{quote_plus(token)}@{host}"
        f"?http_path={quote_plus(http_path)}&catalog={quote_plus(catalog)}&schema={quote_plus(schema)}"
    )


def _prompt_clickhouse_url(indent: str) -> str:
    host = prompt(f"{indent}Host", default="localhost").strip()
    port = prompt(f"{indent}Port (Native=9000, HTTP=8123)", default="9000").strip()
    user = prompt(f"{indent}Username", default="default").strip()
    password = getpass(f"{indent}Password: ")
    database = prompt(f"{indent}Database", default="default").strip()
    driver = "connect" if port in ("8123", "8443") else "native"
    auth = f"{quote_plus(user)}:{quote_plus(password)}" if password else quote_plus(user)
    return f"clickhouse+{driver}://{auth}@{host}:{port}/{quote_plus(database)}"


def _prompt_standard_db_url(db_type: str, indent: str) -> str:
    info(f"Configuring {db_type.upper()} connection...")
    db_user = prompt(f"{indent}Database username").strip()
    while True:
        db_password = getpass(f"{indent}Database password: ")
        if db_password or confirm(f"{indent}Empty password – is this correct?"):
            break
    db_host = prompt(f"{indent}Database host", default="localhost").strip()
    db_port = prompt(
        f"{indent}Database port",
        default=_DB_DEFAULT_PORTS.get(db_type, 5432),
        expected_type=int,
        validate=lambda p: 1 <= p <= 65535,
    )
    db_name = prompt(f"{indent}Database name").strip()
    scheme = {
        "redshift": "redshift+psycopg2",
        "mssql": "mssql+pymssql",
        "sqlserver": "mssql+pymssql",
    }.get(db_type, db_type)
    auth = f"{quote_plus(db_user)}:{quote_plus(db_password)}" if db_password else quote_plus(db_user)
    return f"{scheme}://{auth}@{db_host}:{db_port}/{quote_plus(db_name)}"


_DB_URL_PROMPT_BUILDERS: Dict[str, Callable[[str], str]] = {
    "sqlite": _prompt_sqlite_url,
    "duckdb": _prompt_duckdb_url,
    "delta": lambda indent: _prompt_lakehouse_url(
        "delta", "Delta Lake table or directory path", "./data/delta", indent
    ),
    "deltalake": lambda indent: _prompt_lakehouse_url(
        "delta", "Delta Lake table or directory path", "./data/delta", indent
    ),
    "lakehouse": lambda indent: _prompt_lakehouse_url(
        "lakehouse", "Parquet dataset or directory path", "./data/lakehouse", indent
    ),
    "parquet": lambda indent: _prompt_lakehouse_url(
        "lakehouse", "Parquet dataset or directory path", "./data/lakehouse", indent
    ),
    "trino": lambda indent: _prompt_catalog_engine_url("trino", "Trino", "trino", "delta", indent),
    "presto": lambda indent: _prompt_catalog_engine_url("presto", "Presto", "presto", "hive", indent),
    "athena": _prompt_athena_url,
    "bigquery": _prompt_bigquery_url,
    "snowflake": _prompt_snowflake_url,
    "databricks": _prompt_databricks_url,
    "clickhouse": _prompt_clickhouse_url,
}


def _prompt_for_database_url(indent: str = "") -> str:
    """Prompt interactively for database connection details by connector category."""
    rich_console = _console()
    categories = UnifiedDatabaseConnector.get_categorized_connectors()

    rich_console.print(f"{indent}[bold]Select Database Category:[/bold]")
    cat_keys = list(categories.keys())
    for i, cat in enumerate(cat_keys, 1):
        rich_console.print(f"{indent}  {i}. {cat}")

    cat_idx = prompt(f"{indent}Category (1-{len(cat_keys)})", default="1", expected_type=int)
    cat_idx = max(1, min(cat_idx, len(cat_keys)))
    db_choices = categories[cat_keys[cat_idx - 1]]
    db_type = prompt(f"{indent}Database type", choices=db_choices, default=db_choices[0]).lower()

    builder = _DB_URL_PROMPT_BUILDERS.get(db_type)
    return builder(indent) if builder else _prompt_standard_db_url(db_type, indent)


# ═══════════════════════════════════════════════════════════════════════════════
#  INTERACTIVE AI PROVIDER HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

def configure_database_interactive() -> str:
    """Interactively configure the database connection and return its URL."""
    info("Setting up database connection...")
    space()
    db_url = _prompt_for_database_url()
    try:
        from teshq.core.connection import mask_database_url
        info(f"Database URL: {mask_database_url(db_url)}")
    except Exception:
        info("Database URL configured successfully.")
    return db_url


def configure_gemini_interactive() -> Tuple[Optional[str], str]:
    """Interactively configure Google Gemini API key and model."""
    info("Setting up Gemini API configuration...")
    space()
    while True:
        api_key = getpass("Gemini API Key (press Enter to skip): ")
        if api_key:
            break
        if confirm("Skip Gemini API configuration?", default=True):
            api_key = None
            break
        warning("API key is required for Gemini functionality")
    return api_key, prompt("Gemini model name", default=DEFAULT_GEMINI_MODEL)


def configure_azure_interactive() -> Dict[str, Any]:
    """Interactively configure Azure OpenAI credentials and deployment."""
    info("Setting up Azure OpenAI configuration...")
    space()
    while True:
        api_key = getpass("Azure OpenAI API Key: ")
        if api_key:
            break
        warning("Azure OpenAI API key is required.")

    return {
        "AZURE_OPENAI_API_KEY": api_key,
        "AZURE_OPENAI_ENDPOINT": prompt("Azure OpenAI Endpoint (e.g. https://<resource>.openai.azure.com/)"),
        "AZURE_OPENAI_DEPLOYMENT": prompt("Azure OpenAI Deployment name (model deployment)"),
        "AZURE_OPENAI_API_VERSION": prompt("Azure OpenAI API Version", default="2024-10-21"),
        "LLM_PROVIDER": "azure",
    }


def configure_local_interactive() -> Dict[str, Any]:
    """Interactively configure local GGUF inference settings."""
    info("Setting up local GGUF LLM configuration...")
    space()

    from teshq.core.hardware import detect_hardware
    hw = detect_hardware()

    tip(f"Recommended model size: Sub-4B parameters. Suggested quant: {hw.recommended_quant}.")
    model_path = prompt("Local GGUF model path", default=_find_default_gguf_path())
    gpu_layers = prompt(
        "Number of layers to offload to GPU (-1 for auto, 0 for CPU-only)",
        default=str(hw.recommended_n_gpu_layers),
        validate=lambda x: x.replace("-", "").isdigit(),
    )
    ctx_size = prompt("Local model context size", default=str(hw.recommended_n_ctx), expected_type=int)
    threads = prompt(
        "Number of CPU threads (0 for auto)",
        default=str(max(1, hw.cpu_cores - 1)),
        expected_type=int,
    )
    return {
        "LOCAL_MODEL_PATH": model_path,
        "LOCAL_N_GPU_LAYERS": int(gpu_layers),
        "LOCAL_N_CTX": int(ctx_size),
        "LOCAL_N_THREADS": int(threads),
        "LLM_PROVIDER": "local",
    }


def configure_ai_interactive() -> Dict[str, Any]:
    """Interactively select and configure an AI provider (Gemini, Azure, or Local)."""
    rich_console = _console()
    rich_console.print()
    rich_console.print(f"  [bold {Colors.TEXT_PRIMARY}]Choose AI Provider:[/bold {Colors.TEXT_PRIMARY}]")
    providers = (
        ("1.", "Gemini", "Fast cloud API"),
        ("2.", "Azure OpenAI", "Enterprise Cloud API"),
        ("3.", "Local GGUF", "Offline / On-Device"),
    )
    for num, name, note in providers:
        rich_console.print(
            f"    [{Colors.PRIMARY}]{num}[/{Colors.PRIMARY}] [bold]{name:<20}[/bold] "
            f"[{Colors.TEXT_MUTED}]({note})[/{Colors.TEXT_MUTED}]"
        )
    rich_console.print()

    choice = prompt(
        "  Select provider (1, 2, or 3)",
        choices=["1", "2", "3", "gemini", "azure", "local"],
        default="1",
    ).lower()

    if choice in ("1", "gemini"):
        api_key, model_name = configure_gemini_interactive()
        cfg: Dict[str, Any] = {"LLM_PROVIDER": "google", "GEMINI_MODEL": model_name}
        if api_key:
            cfg["GEMINI_API_KEY"] = api_key
        return cfg
    if choice in ("2", "azure"):
        return configure_azure_interactive()
    return configure_local_interactive()


# ═══════════════════════════════════════════════════════════════════════════════
#  COMMAND HELPERS FOR `teshq config`
# ═══════════════════════════════════════════════════════════════════════════════

def _handle_wizard_mode(
    save: bool,
    connection_name: Optional[str] = None,
    set_as_default: bool = False,
    description: Optional[str] = None,
) -> None:
    """Execute interactive quick wizard flow and persist results if enabled."""
    try:
        wizard_config = run_quick_wizard()
        if not wizard_config:
            return
        if not save:
            warning("Configuration not saved (--no-save specified).")
            return
        if connection_name and wizard_config.get("DATABASE_URL"):
            from teshq.core.connection import connection_manager
            db_url = wizard_config.pop("DATABASE_URL")
            connection_manager.add_connection(
                name=connection_name,
                db_url=db_url,
                set_as_default=set_as_default,
                description=description or "",
                overwrite=True,
                persist=True,
            )
            success(f"Named connection '{connection_name}' saved successfully!")
        if wizard_config and not save_config(wizard_config):
            error("Could not save configuration.")
            raise typer.Exit(1)
        success("Configuration saved successfully!")
        space()
        display_config_dashboard()
    except KeyboardInterrupt:
        warning("\nWizard cancelled.")
        raise typer.Exit(0)


def _build_db_url_from_flags(
    db_type_opt: Optional[str],
    db_user_opt: Optional[str],
    db_password_opt: Optional[str],
    db_host_opt: Optional[str],
    db_port_opt: Optional[int],
    db_name_opt: Optional[str],
) -> str:
    """Construct a connection URL from explicit CLI scripting flags."""
    if not db_type_opt:
        error("--db-type is required with individual database options.")
        raise typer.Exit(1)

    db_type = db_type_opt.lower()
    if db_type not in SUPPORTED_DBS:
        error(f"Unsupported database type: {db_type}")
        raise typer.Exit(1)

    if db_type == "sqlite":
        if not db_name_opt:
            error("--db-name is required for SQLite.")
            raise typer.Exit(1)
        return SQLiteConnector.build_url(db_name_opt)

    if not all([db_user_opt, db_host_opt, db_name_opt]):
        error("--db-user, --db-host, and --db-name are required for non-SQLite databases.")
        raise typer.Exit(1)

    password = db_password_opt if db_password_opt else getpass("Database password: ")
    host = (db_host_opt or "localhost").strip()
    port = db_port_opt or _DB_DEFAULT_PORTS.get(db_type, 5432)
    scheme = {
        "redshift": "redshift+psycopg2",
        "mssql": "mssql+pymssql",
        "sqlserver": "mssql+pymssql",
        "postgres": "postgresql",
    }.get(db_type, db_type)
    auth = f"{quote_plus(db_user_opt.strip())}:{quote_plus(password)}" if password else quote_plus(db_user_opt.strip())
    return f"{scheme}://{auth}@{host}:{port}/{quote_plus(db_name_opt.strip())}"


def _resolve_db_updates(
    db_url: Optional[str],
    force_configure_db: bool,
    db_options_provided: bool,
    db_flags: Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[int], Optional[str]],
) -> Optional[str]:
    """Process DB flag or interactive DB configuration."""
    if db_url:
        with section("Database Configuration"):
            from teshq.core.connection import _resolve_sqlite_url_if_needed

            info("Using provided database URL.")
            return _resolve_sqlite_url_if_needed(db_url)

    if force_configure_db:
        with section("Database Configuration"):
            try:
                return configure_database_interactive()
            except KeyboardInterrupt:
                warning("Database configuration cancelled.")
                raise typer.Exit(0)

    if db_options_provided:
        with section("Database Configuration"):
            info("Constructing database URL from provided options...")
            constructed = _build_db_url_from_flags(*db_flags)
            success("Database URL constructed successfully.")
            return constructed

    return None


def _resolve_azure_updates(
    force_configure_azure: bool,
    azure_options_provided: bool,
    azure_endpoint_opt: Optional[str],
    azure_deployment_opt: Optional[str],
    azure_api_version_opt: Optional[str],
    azure_api_key_opt: Optional[str],
    llm_provider_opt: Optional[str],
) -> Dict[str, Any]:
    """Resolve Azure OpenAI configuration interactively or from CLI flags."""
    if force_configure_azure:
        with section("Azure OpenAI Configuration"):
            try:
                return configure_azure_interactive()
            except KeyboardInterrupt:
                warning("Azure OpenAI configuration cancelled.")
                raise typer.Exit(0)

    if not azure_options_provided:
        return {}

    with section("Azure OpenAI Configuration"):
        info("Using provided Azure OpenAI configuration.")
        azure_api_key = azure_api_key_opt or os.environ.get("AZURE_OPENAI_API_KEY")
        if not azure_api_key:
            error("Azure OpenAI API key is required. Pass --azure-api-key or set AZURE_OPENAI_API_KEY env var.")
            raise typer.Exit(1)
        if not azure_endpoint_opt:
            error("--azure-endpoint is required when using Azure OpenAI.")
            raise typer.Exit(1)
        if not azure_deployment_opt:
            error("--azure-deployment is required when using Azure OpenAI.")
            raise typer.Exit(1)
        return {
            "AZURE_OPENAI_API_KEY": azure_api_key,
            "AZURE_OPENAI_ENDPOINT": azure_endpoint_opt,
            "AZURE_OPENAI_DEPLOYMENT": azure_deployment_opt,
            "AZURE_OPENAI_API_VERSION": azure_api_version_opt or "2024-10-21",
            "LLM_PROVIDER": llm_provider_opt or "azure",
        }


def _resolve_local_updates(
    force_configure_local: bool,
    local_options_provided: bool,
    local_model_path_opt: Optional[str],
    local_gpu_layers_opt: Optional[int],
    local_ctx_opt: Optional[int],
    local_threads_opt: Optional[int],
    llm_provider_opt: Optional[str],
) -> Dict[str, Any]:
    """Resolve local GGUF configuration interactively or from CLI flags."""
    if force_configure_local:
        with section("Local LLM Configuration"):
            try:
                return configure_local_interactive()
            except KeyboardInterrupt:
                warning("Local LLM configuration cancelled.")
                raise typer.Exit(0)

    if not local_options_provided:
        return {}

    with section("Local LLM Configuration"):
        info("Using provided local GGUF LLM configuration.")
        raw = {
            "LOCAL_MODEL_PATH": local_model_path_opt,
            "LOCAL_N_GPU_LAYERS": local_gpu_layers_opt,
            "LOCAL_N_CTX": local_ctx_opt,
            "LOCAL_N_THREADS": local_threads_opt,
            "LLM_PROVIDER": llm_provider_opt or "local",
        }
        return {k: v for k, v in raw.items() if v is not None}


def _persist_or_preview_updates(
    save: bool,
    config_to_save: Dict[str, Any],
    file_path_options_provided: bool,
    connection_name: Optional[str] = None,
    connection_default: bool = False,
    connection_desc: Optional[str] = None,
) -> None:
    """Save gathered configuration updates or display dry-run preview."""
    if not save:
        with section("Configuration Preview"):
            warning("Configuration not saved (--no-save specified).")
            if "DATABASE_URL" in config_to_save:
                if connection_name:
                    info(f"Named connection '{connection_name}' would be saved.")
                else:
                    info("Database URL would be saved.")
            if "GEMINI_API_KEY" in config_to_save:
                info("Gemini API configuration would be saved.")
            if file_path_options_provided:
                info("File paths would be saved.")
            if "LOCAL_MODEL_PATH" in config_to_save or config_to_save.get("LLM_PROVIDER") == "local":
                info("Local GGUF LLM configuration would be saved.")
        return

    with section("Saving Configuration"):
        if not config_to_save:
            warning("No new configuration to save.")
            return
        updates = dict(config_to_save)
        if connection_name and updates.get("DATABASE_URL"):
            from teshq.core.connection import connection_manager
            db_url = updates.pop("DATABASE_URL")
            connection_manager.add_connection(
                name=connection_name,
                db_url=db_url,
                set_as_default=connection_default,
                description=connection_desc or "",
                overwrite=True,
                persist=True,
            )
            success(f"Named connection '{connection_name}' saved successfully!")
        if updates and not save_config(updates):
            error("Some configuration files could not be saved.")
            raise typer.Exit(1)
        print_divider("Configuration Complete")
        success("All configuration saved successfully!")
        with indent_context():
            tip("Run your TESH-Query commands to start using the configured settings.")


# ═══════════════════════════════════════════════════════════════════════════════
#  MAIN CONFIG COMMAND
# ═══════════════════════════════════════════════════════════════════════════════

def _resolve_gemini_updates(
    force_configure_gemini: bool,
    gemini_options_provided: bool,
    gemini_api_key_opt: Optional[str],
    gemini_model_name_opt: str,
) -> Dict[str, Any]:
    """Resolve Gemini configuration interactively or from CLI flags."""
    if force_configure_gemini:
        with section("Gemini API Configuration"):
            try:
                g_key, g_model = configure_gemini_interactive()
                cfg: Dict[str, Any] = {"LLM_PROVIDER": "google", "GEMINI_MODEL": g_model}
                if g_key is not None:
                    cfg["GEMINI_API_KEY"] = g_key
                return cfg
            except KeyboardInterrupt:
                warning("Gemini configuration cancelled.")
                raise typer.Exit(0)

    if not gemini_options_provided:
        return {}

    with section("Gemini API Configuration"):
        info("Using provided Gemini API configuration.")
        cfg = {"LLM_PROVIDER": "google", "GEMINI_MODEL": gemini_model_name_opt}
        if gemini_api_key_opt is not None:
            cfg["GEMINI_API_KEY"] = gemini_api_key_opt
        return cfg


def _resolve_file_path_updates(
    output_file_path: Optional[str],
    file_store_path: Optional[str],
) -> Dict[str, str]:
    """Ensure export/store directories exist and return path settings."""
    if not (output_file_path or file_store_path):
        return {}

    updates: Dict[str, str] = {}
    with section("File Path Configuration"):
        info("Using provided file store path(s).")
        if output_file_path:
            resolved_out = os.path.abspath(output_file_path)
            target_dir = os.path.dirname(resolved_out) if os.path.splitext(resolved_out)[1] else resolved_out
            os.makedirs(target_dir, exist_ok=True)
            updates["OUTPUT_PATH"] = resolved_out
        if file_store_path:
            resolved_store = os.path.abspath(file_store_path)
            os.makedirs(resolved_store, exist_ok=True)
            updates["FILE_STORE_PATH"] = resolved_store
    return updates


def _resolve_interactive_ai_updates() -> Dict[str, Any]:
    """Run interactive AI selector with graceful Ctrl+C exit."""
    with section("AI Model Configuration"):
        try:
            return configure_ai_interactive()
        except KeyboardInterrupt:
            warning("AI configuration cancelled.")
            raise typer.Exit(0)


def _validate_provider_override(llm_provider_opt: str) -> str:
    """Validate --llm-provider option and exit on invalid values."""
    valid_provider = llm_provider_opt.lower()
    if valid_provider not in ("google", "azure", "local"):
        handle_error(
            ValueError(f"Invalid LLM provider: {llm_provider_opt}"),
            "Configuration",
            suggest_action="Use 'google', 'azure', or 'local'",
        )
        raise typer.Exit(1)
    return valid_provider


def _gather_config_updates(
    force_configure_db: bool,
    force_configure_ai: bool,
    force_configure_gemini: bool,
    force_configure_azure: bool,
    force_configure_local: bool,
    db_url: Optional[str],
    db_opts: bool,
    db_flags: Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[int], Optional[str]],
    gemini_opts: bool,
    gemini_api_key_opt: Optional[str],
    gemini_model_name_opt: str,
    azure_opts: bool,
    azure_endpoint_opt: Optional[str],
    azure_deployment_opt: Optional[str],
    azure_api_version_opt: Optional[str],
    azure_api_key_opt: Optional[str],
    local_opts: bool,
    local_model_path_opt: Optional[str],
    local_gpu_layers_opt: Optional[int],
    local_ctx_opt: Optional[int],
    local_threads_opt: Optional[int],
    llm_provider_opt: Optional[str],
    output_file_path: Optional[str],
    file_store_path: Optional[str],
) -> Dict[str, Any]:
    """Collect all configuration updates from interactive prompts and CLI flags."""
    updates: Dict[str, Any] = {}
    final_db_url = _resolve_db_updates(db_url, force_configure_db, db_opts, db_flags)
    if final_db_url:
        updates["DATABASE_URL"] = final_db_url

    if force_configure_ai:
        updates.update(_resolve_interactive_ai_updates())

    updates.update(_resolve_gemini_updates(
        force_configure_gemini, gemini_opts, gemini_api_key_opt, gemini_model_name_opt,
    ))
    updates.update(_resolve_azure_updates(
        force_configure_azure, azure_opts,
        azure_endpoint_opt, azure_deployment_opt, azure_api_version_opt, azure_api_key_opt, llm_provider_opt,
    ))
    updates.update(_resolve_local_updates(
        force_configure_local, local_opts,
        local_model_path_opt, local_gpu_layers_opt, local_ctx_opt, local_threads_opt, llm_provider_opt,
    ))
    if llm_provider_opt:
        updates["LLM_PROVIDER"] = _validate_provider_override(llm_provider_opt)
    updates.update(_resolve_file_path_updates(output_file_path, file_store_path))
    return updates


@app.callback(invoke_without_command=True)
def config(
    ctx: typer.Context,
    wizard: bool = typer.Option(
        False, "--wizard", "-w",
        help="Run the Quick Setup Wizard (DB + AI in 30 seconds)",
        rich_help_panel=PANEL_QUICK,
    ),
    show_status: bool = typer.Option(
        False, "--status", "-s",
        help="Show configuration status dashboard and exit",
        rich_help_panel=PANEL_QUICK,
    ),
    force_configure_db: bool = typer.Option(
        False, "--db", "-db",
        help="Interactive database configuration",
        rich_help_panel=PANEL_QUICK,
    ),
    force_configure_ai: bool = typer.Option(
        False, "--ai", "-ai",
        help="Interactive AI provider configuration (Gemini, Azure, or Local)",
        rich_help_panel=PANEL_QUICK,
    ),
    force_configure_gemini: bool = typer.Option(
        False, "--gemini", "-gemini",
        help="Interactive Google Gemini API configuration",
        rich_help_panel=PANEL_QUICK,
    ),
    force_configure_azure: bool = typer.Option(
        False, "--azure", "-azure",
        help="Interactive Azure OpenAI configuration",
        rich_help_panel=PANEL_QUICK,
    ),
    force_configure_local: bool = typer.Option(
        False, "--local", "-local",
        help="Interactive local GGUF model configuration",
        rich_help_panel=PANEL_QUICK,
    ),
    db_url: Optional[str] = typer.Option(
        None, "--db-url",
        help="Full database URL (e.g. postgresql://user:pass@host:port/dbname or sqlite:///path.db)",
        rich_help_panel=PANEL_DB,
    ),
    connection_name_opt: Optional[str] = typer.Option(
        None, "--connection", "-c",
        help="Register or update a named database connection (supports unlimited databases)",
        rich_help_panel=PANEL_DB,
    ),
    connection_default: bool = typer.Option(
        False, "--default",
        help="Set --connection as the default named connection",
        rich_help_panel=PANEL_DB,
    ),
    connection_desc: Optional[str] = typer.Option(
        None, "--description", "--desc",
        help="Optional description when saving a named --connection",
        rich_help_panel=PANEL_DB,
    ),
    db_type_opt: Optional[str] = typer.Option(
        None, "--db-type",
        help=f"Database dialect ({', '.join(SUPPORTED_DBS)})",
        case_sensitive=False,
        rich_help_panel=PANEL_DB,
    ),
    db_host_opt: Optional[str] = typer.Option(
        None, "--db-host",
        help="Database server host [default: localhost]",
        rich_help_panel=PANEL_DB,
    ),
    db_port_opt: Optional[int] = typer.Option(
        None, "--db-port",
        help="Database server port (e.g. 5432 for Postgres, 3306 for MySQL)",
        rich_help_panel=PANEL_DB,
    ),
    db_name_opt: Optional[str] = typer.Option(
        None, "--db-name",
        help="Database name (or SQLite file path)",
        rich_help_panel=PANEL_DB,
    ),
    db_user_opt: Optional[str] = typer.Option(
        None, "--db-user",
        help="Database username",
        rich_help_panel=PANEL_DB,
    ),
    db_password_opt: Optional[str] = typer.Option(
        None, "--db-password",
        help="Database password (prompts securely if omitted)",
        rich_help_panel=PANEL_DB,
    ),
    llm_provider_opt: Optional[str] = typer.Option(
        None, "--llm-provider",
        help="Active LLM provider: 'google', 'azure', or 'local'",
        rich_help_panel=PANEL_AI,
    ),
    gemini_api_key_opt: Optional[str] = typer.Option(
        None, "--gemini-api-key",
        help="Google Gemini API Key",
        rich_help_panel=PANEL_AI,
    ),
    gemini_model_name_opt: str = typer.Option(
        DEFAULT_GEMINI_MODEL, "--gemini-model",
        help="Gemini model name",
        show_default=True,
        rich_help_panel=PANEL_AI,
    ),
    azure_endpoint_opt: Optional[str] = typer.Option(
        None, "--azure-endpoint",
        help="Azure OpenAI endpoint URL (e.g. https://<resource>.openai.azure.com/)",
        rich_help_panel=PANEL_AI,
    ),
    azure_deployment_opt: Optional[str] = typer.Option(
        None, "--azure-deployment",
        help="Azure OpenAI model deployment name",
        rich_help_panel=PANEL_AI,
    ),
    azure_api_key_opt: Optional[str] = typer.Option(
        None, "--azure-api-key",
        help="Azure OpenAI API Key",
        rich_help_panel=PANEL_AI,
    ),
    azure_api_version_opt: Optional[str] = typer.Option(
        None, "--azure-api-version",
        help="Azure OpenAI API version [default: 2024-10-21]",
        rich_help_panel=PANEL_AI,
    ),
    local_model_path_opt: Optional[str] = typer.Option(
        None, "--local-model-path",
        help="Path to local GGUF model file",
        rich_help_panel=PANEL_AI,
    ),
    local_gpu_layers_opt: Optional[int] = typer.Option(
        None, "--local-gpu-layers",
        help="GPU layers to offload (-1 for auto, 0 for CPU-only)",
        rich_help_panel=PANEL_AI,
    ),
    local_ctx_opt: Optional[int] = typer.Option(
        None, "--local-ctx",
        help="Context window size for local LLM",
        rich_help_panel=PANEL_AI,
    ),
    local_threads_opt: Optional[int] = typer.Option(
        None, "--local-threads",
        help="CPU threads for local inference (0 for auto)",
        rich_help_panel=PANEL_AI,
    ),
    save: bool = typer.Option(
        True, "--save/--no-save",
        help="Save configuration to ~/.teshq/ [default: save]",
        rich_help_panel=PANEL_STORAGE,
    ),
    output_file_path: Optional[str] = typer.Option(
        None, "--output-file-path",
        help="Default output directory for exports [default: .teshq/outputs/]",
        rich_help_panel=PANEL_STORAGE,
    ),
    file_store_path: Optional[str] = typer.Option(
        None, "--file-store-path",
        help="File store directory [default: ~/.teshq/store]",
        rich_help_panel=PANEL_STORAGE,
    ),
) -> None:
    """Configure database, AI model providers, and export paths."""
    if ctx.invoked_subcommand is not None:
        return

    try:
        db_opts = any([db_url, db_type_opt, db_user_opt, db_password_opt, db_host_opt, db_port_opt, db_name_opt])
        path_opts = any([output_file_path, file_store_path])
        gemini_opts = gemini_api_key_opt is not None or gemini_model_name_opt != DEFAULT_GEMINI_MODEL
        azure_opts = any([azure_endpoint_opt, azure_deployment_opt, azure_api_version_opt, azure_api_key_opt])
        local_opts = any([local_model_path_opt, local_gpu_layers_opt is not None, local_ctx_opt, local_threads_opt])
        ai_or_path_req = any([
            force_configure_ai, force_configure_gemini, force_configure_azure, force_configure_local,
            path_opts, gemini_opts, azure_opts, local_opts, llm_provider_opt,
        ])
        effective_force_db = force_configure_db or (
            bool(connection_name_opt) and not db_opts and not ai_or_path_req and not wizard
        )
        interactive_req = any([
            effective_force_db, force_configure_ai, force_configure_gemini,
            force_configure_azure, force_configure_local, wizard,
        ])

        has_any_action = any([
            db_opts, path_opts, gemini_opts, azure_opts, local_opts,
            interactive_req, llm_provider_opt, connection_name_opt,
        ])
        if show_status or not has_any_action:
            display_config_dashboard()
            raise typer.Exit(0)

        if wizard:
            _handle_wizard_mode(
                save,
                connection_name=connection_name_opt,
                set_as_default=connection_default,
                description=connection_desc,
            )
            raise typer.Exit(0)

        clear_screen()
        print_header("TESHQ CONFIGURATION", "Database & LLM Setup")

        updates = _gather_config_updates(
            effective_force_db, force_configure_ai, force_configure_gemini,
            force_configure_azure, force_configure_local,
            db_url, db_opts, (db_type_opt, db_user_opt, db_password_opt, db_host_opt, db_port_opt, db_name_opt),
            gemini_opts, gemini_api_key_opt, gemini_model_name_opt,
            azure_opts, azure_endpoint_opt, azure_deployment_opt, azure_api_version_opt, azure_api_key_opt,
            local_opts, local_model_path_opt, local_gpu_layers_opt, local_ctx_opt, local_threads_opt,
            llm_provider_opt, output_file_path, file_store_path,
        )
        _persist_or_preview_updates(
            save,
            updates,
            path_opts,
            connection_name=connection_name_opt,
            connection_default=connection_default,
            connection_desc=connection_desc,
        )

    except typer.Exit:
        raise
    except KeyboardInterrupt:
        warning("\nOperation cancelled.")
        raise typer.Exit(0)
    except Exception as exc:
        handle_error(
            exc,
            "Configuration Setup",
            show_traceback="--debug" in sys.argv,
            suggest_action="Check your input values and try again",
        )
        raise typer.Exit(1)


# ═══════════════════════════════════════════════════════════════════════════════
#  VALIDATE SUBCOMMAND
# ═══════════════════════════════════════════════════════════════════════════════

def _validate_live_database(db_url: str) -> None:
    """Run live database connection check and exit on failure."""
    with section("Database Connection Test"):
        info("Testing database connection...")
        db_start = time.time()
        is_connected, message = ConfigValidator.validate_database_connection(db_url)
        db_ms = (time.time() - db_start) * 1000
        if is_connected:
            success(f"{message} ({db_ms:.0f}ms)")
            return
        error(message)
        tip("Check your database server and connection details")
        raise typer.Exit(1)


def _validate_live_llm(config_data: Dict[str, Any]) -> None:
    """Run live LLM verification request and exit on failure."""
    provider = resolve_llm_provider(config_data)
    with section("AI / LLM Live Verification"):
        info(f"Sending live verification request to '{provider}' provider...")
        llm_ok, llm_message = ConfigValidator.validate_llm_connection(config_data)
        if llm_ok:
            success(llm_message)
            return
        error(llm_message)
        tip("Verify your AI provider credentials and deployment/model with 'teshq config --ai'")
        raise typer.Exit(1)


def _ensure_default_storage_dirs(config_data: Dict[str, Any]) -> None:
    """Ensure default ~/.teshq storage subdirs exist when configured to their defaults."""
    from pathlib import Path
    from teshq.config.paths import TESHQ_DIR

    default_dirs = {
        "OUTPUT_PATH": str((TESHQ_DIR / "output").resolve()),
        "FILE_STORE_PATH": str((TESHQ_DIR / "files").resolve()),
    }
    for key, default_path in default_dirs.items():
        val = config_data.get(key)
        if val and str(Path(val).expanduser().resolve()) == default_path:
            Path(default_path).mkdir(parents=True, exist_ok=True)


def _assess_readiness(config_data: Dict[str, Any]) -> None:
    """Evaluate production readiness checks and report warnings or blockers."""
    _ensure_default_storage_dirs(config_data)
    with section("Production Readiness Assessment"):
        info("Evaluating production readiness...")
        is_ready, issues = validate_production_readiness(
            config_data,
            skip_connection_test="DATABASE_URL" in config_data,
        )
        if is_ready:
            success("Configuration is production-ready!")
            return

        warning("Configuration has production readiness issues:")
        with indent_context():
            for issue in issues:
                if issue.startswith("WARNING"):
                    warning(f"• {issue}")
                else:
                    error(f"• {issue}")

        if any(not issue.startswith("WARNING") for issue in issues):
            error("Critical issues must be resolved before production deployment")
            raise typer.Exit(1)
        warning("Consider addressing warnings for optimal production setup")


def _validate_named_connections(conn_names: list[str]) -> None:
    """Run live URL + connectivity checks across requested named connections."""
    from teshq.core.connection import connection_manager

    failures: list[str] = []
    with section("Named Multi-Database Connectivity"):
        for conn_name in conn_names:
            try:
                named = connection_manager.get_named_connection(conn_name)
            except KeyError as exc:
                error(f"• {conn_name}: {exc}")
                failures.append(conn_name)
                continue
            db_start = time.time()
            is_connected, message = ConfigValidator.validate_database_connection(named.db_url)
            db_ms = (time.time() - db_start) * 1000
            if is_connected:
                success(f"• {conn_name} ({named.dialect}): {message} ({db_ms:.0f}ms)")
            else:
                error(f"• {conn_name} ({named.dialect}): {message}")
                failures.append(conn_name)
    if failures:
        tip("Inspect or fix failing connections with 'teshq db connection list' / 'teshq config --db -c <name>'")
        raise typer.Exit(1)


def _resolve_validation_target_config(
    config_data: Dict[str, Any],
    connection: Optional[str],
    all_connections: bool,
) -> Tuple[Dict[str, Any], List[str]]:
    """Resolve config dict and explicit named connections for validation."""
    from teshq.core.connection import connection_manager, parse_connection_names, resolve_effective_database_url

    effective = dict(config_data or {})
    explicit_conns: List[str] = []
    if connection or all_connections:
        explicit_conns = parse_connection_names(connection, all_connections=all_connections)

    if not effective.get("DATABASE_URL"):
        fallback_url = resolve_effective_database_url()
        if explicit_conns and not fallback_url:
            fallback_url = connection_manager.get_named_connection(explicit_conns[0]).db_url
        if fallback_url:
            effective["DATABASE_URL"] = fallback_url
    return effective, explicit_conns


@app.command(name="validate", help="Validate current configuration for production readiness")
def validate_config(
    connection: Optional[str] = typer.Option(
        None, "--connection", "-c",
        help="Validate specific named database connection(s) (comma-separated).",
    ),
    all_connections: bool = typer.Option(
        False, "--all-connections", "--all",
        help="Validate all configured named database connections in addition to global settings.",
    ),
) -> None:
    """Validate the current configuration for production deployment."""
    try:
        with section("Configuration Validation"):
            info("Checking configuration for production readiness...")
            raw_config, _sources = get_config_with_source()
            config_data, explicit_conns = _resolve_validation_target_config(raw_config, connection, all_connections)
            if not config_data:
                error("No configuration found")
                tip("Run 'teshq config --db' or 'teshq config --wizard' to set up configuration")
                raise typer.Exit(1)

            config_errors = ConfigValidator.validate_config(config_data)
            if config_errors:
                error("Configuration validation failed:")
                with indent_context():
                    for err in config_errors:
                        error(f"• {err}")
                tip("Run 'teshq config --wizard' to fix configuration issues")
                raise typer.Exit(1)

            if explicit_conns:
                _validate_named_connections(explicit_conns)
            elif "DATABASE_URL" in config_data:
                _validate_live_database(config_data["DATABASE_URL"])

            _validate_live_llm(config_data)
            _assess_readiness(config_data)
            success("Configuration validation completed successfully")

    except typer.Exit:
        raise
    except KeyboardInterrupt:
        warning("\nValidation cancelled.")
        raise typer.Exit(0)
    except Exception as exc:
        handle_error(
            exc,
            "Configuration Validation",
            show_traceback=True,
            suggest_action="Check your configuration and try again",
        )
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
