"""
TESH-Query v3.0 — Natural Language to SQL Compiler & Multi-Database Execution Harness

A production-grade library and CLI tool that converts natural language queries
into dialect-accurate, AST-validated SQL across relational databases, cloud data
warehouses (Databricks, Snowflake, BigQuery, Redshift, Trino, Athena), and
lakehouses (Delta Lake, DuckDB, Parquet).

Supported LLM providers:
  - Google Gemini (default)
  - Azure OpenAI / Azure AI Foundry
  - Local GGUF models (offline via llama.cpp)

## Programmatic Usage

```python
import teshq

# Google Gemini (default)
client = teshq.TeshQuery(
    db_url="sqlite:///my_database.db",
    gemini_api_key="your-gemini-api-key"
)

# Azure OpenAI
client = teshq.TeshQuery(
    db_url="postgresql://user:pass@host:port/dbname",
    provider="azure",
    azure_api_key="your-azure-key",
    azure_endpoint="https://your-resource.openai.azure.com/",
    azure_deployment="gpt-4o",
)

# Introspect database schema
schema = client.introspect_database()

# Execute natural language queries
results = client.query("show me all users who registered last month")

# Generate SQL without executing
sql_info = client.generate_sql("count all active users")
print(sql_info['query'])
```

## CLI Usage

```bash
# Configure database and Gemini credentials
teshq config --db --gemini

# Or configure for Azure OpenAI
teshq config --db --azure

# Introspect database schema
teshq db introspect

# Execute natural language queries
teshq query "show me all users who registered last month"
```

All configuration, schema cache, logs, and state are stored under ~/.teshq/.
For more information, visit: https://github.com/theshashank1/TESH-Query
"""

# Suppress LangChain / Pydantic V1 compatibility warnings on Python 3.14+.
# These are internal LangChain warnings, not actionable by end-users.
import warnings as _warnings
_warnings.filterwarnings("ignore", message=r".*Pydantic V1 functionality.*", category=UserWarning)
_warnings.filterwarnings("ignore", message=r".*pydantic\.v1.*", category=UserWarning)
del _warnings

from importlib import import_module  # noqa: E402
from importlib.metadata import PackageNotFoundError, version  # noqa: E402
from typing import TYPE_CHECKING, Any  # noqa: E402

if TYPE_CHECKING:
    from .api import TeshQuery, health_check, introspect, query
    from .events import CancellationToken, EventType, QueryCancelledError, QueryEvent
    from .session import ChatTurn, TeshChatSession

try:
    __version__ = version("teshq")
except PackageNotFoundError:
    __version__ = "3.0.0.dev1"

_LAZY_EXPORTS = {
    "TeshQuery": ("teshq.api", "TeshQuery"),
    "health_check": ("teshq.api", "health_check"),
    "introspect": ("teshq.api", "introspect"),
    "query": ("teshq.api", "query"),
    "CancellationToken": ("teshq.events", "CancellationToken"),
    "EventType": ("teshq.events", "EventType"),
    "QueryCancelledError": ("teshq.events", "QueryCancelledError"),
    "QueryEvent": ("teshq.events", "QueryEvent"),
    "TeshChatSession": ("teshq.session", "TeshChatSession"),
    "ChatTurn": ("teshq.session", "ChatTurn"),
}


def __getattr__(name: str) -> Any:
    """Lazily resolve top-level public API symbols on first access."""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    value = getattr(import_module(mod_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Include lazy top-level exports in dir(teshq)."""
    return sorted(set(globals()) | set(__all__))


# Public API
__all__ = [
    "TeshQuery",
    "TeshChatSession",
    "ChatTurn",
    "CancellationToken",
    "QueryCancelledError",
    "QueryEvent",
    "EventType",
    "health_check",
    "introspect",
    "query",
    "__version__",
]
