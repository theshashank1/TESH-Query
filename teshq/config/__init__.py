"""
TESH-Query configuration package.

Provides a clean, single-directory configuration system rooted at ~/.teshq/.

Sub-modules:
  paths    – canonical paths for the config directory, secrets file, schema cache
  secrets  – secure storage for DATABASE_URL and GEMINI_API_KEY
  settings – pydantic-settings based Settings model (v2)
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from teshq.config.paths import (
    CONFIG_FILE,
    LOGS_DIR,
    SCHEMA_DIR,
    SECRETS_FILE,
    TESHQ_DIR,
    ensure_teshq_dir,
    get_schema_path,
)

if TYPE_CHECKING:
    from teshq.config.settings import Settings, get_settings, save_secret, save_setting

_LAZY_SETTINGS_EXPORTS = {
    "Settings": ("teshq.config.settings", "Settings"),
    "get_settings": ("teshq.config.settings", "get_settings"),
    "save_secret": ("teshq.config.settings", "save_secret"),
    "save_setting": ("teshq.config.settings", "save_setting"),
}


def __getattr__(name: str) -> Any:
    """Lazily import pydantic-settings symbols when requested."""
    target = _LAZY_SETTINGS_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    value = getattr(import_module(mod_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Expose lazy settings exports to dir(teshq.config)."""
    return sorted(set(globals()) | set(__all__))


__all__ = [
    # paths
    "TESHQ_DIR",
    "SECRETS_FILE",
    "CONFIG_FILE",
    "SCHEMA_DIR",
    "LOGS_DIR",
    "ensure_teshq_dir",
    "get_schema_path",
    # settings (v2)
    "Settings",
    "get_settings",
    "save_secret",
    "save_setting",
]
