"""
TESH-Query v2 Settings — single source of truth for all configuration.

Priority (highest → lowest):
  1. Environment variables (DATABASE_URL, GEMINI_API_KEY, AZURE_OPENAI_API_KEY, …)
  2. ~/.teshq/.env  (secrets file, never committed)
  3. ~/.teshq/config.yaml  (non-secret settings)
  4. Hard-coded defaults below
"""

from __future__ import annotations

import os
import re
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import Field, field_validator

from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from teshq.config.paths import CONFIG_FILE, SECRETS_FILE, ensure_teshq_dir
from teshq.config.secrets import _read_env_file, _write_env_file

# ---------------------------------------------------------------------------
# Keys that are secrets (go to .env) vs general settings (go to config.yaml)
# ---------------------------------------------------------------------------
SECRET_KEYS = {
    "DATABASE_URL",
    "GEMINI_API_KEY",
    "AZURE_OPENAI_API_KEY",
}
SETTINGS_KEYS = {
    "GEMINI_MODEL",
    "OUTPUT_PATH",
    "FILE_STORE_PATH",
    "TESHQ_NO_TELEMETRY",
    "LLM_PROVIDER",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_DEPLOYMENT",
    "AZURE_OPENAI_API_VERSION",
    "LOCAL_MODEL_PATH",
    "LOCAL_N_GPU_LAYERS",
    "LOCAL_N_CTX",
    "LOCAL_N_THREADS",
    "TESHQ_API_BASE_URL",
    "TESHQ_API_TIMEOUT",
    "SUBSCRIBER_EMAIL",
    "SUBSCRIBER_ID",
}


class _YamlConfigSource(PydanticBaseSettingsSource):
    """
    Custom Pydantic settings source that reads ~/.teshq/config.yaml.

    All keys are uppercased before being matched against field aliases.
    This source has the lowest priority — env vars and the .env file always win.
    """

    def get_field_value(self, field, field_name):
        # Not used directly — we override __call__ instead
        return None, field_name, False

    def __call__(self):
        data = {}
        if not CONFIG_FILE.exists():
            return data
        try:
            import yaml
            raw = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
            # Normalise keys to uppercase so they match field aliases
            for k, v in raw.items():
                if v is not None and v != "":
                    data[k.upper()] = v
        except Exception:
            pass
        return data


class Settings(BaseSettings):
    """
    All TESH-Query runtime configuration in one typed model.

    Usage::

        from teshq.config.settings import get_settings
        s = get_settings()
        print(s.gemini_model)
        print(s.llm_provider)  # "google", "azure" or "local"
    """

    # --- Secrets (loaded from env or ~/.teshq/.env) ---
    database_url: str = Field(default="", alias="DATABASE_URL")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")

    # --- Azure OpenAI secrets ---
    azure_openai_api_key: str = Field(default="", alias="AZURE_OPENAI_API_KEY")

    # --- LLM provider selection ---
    llm_provider: str = Field(default="google", alias="LLM_PROVIDER")

    # --- Non-secret settings (Google Gemini) ---
    gemini_model: str = Field(default="gemini-2.0-flash-lite", alias="GEMINI_MODEL")

    # --- Non-secret settings (Azure OpenAI) ---
    azure_openai_endpoint: str = Field(default="", alias="AZURE_OPENAI_ENDPOINT")
    azure_openai_deployment: str = Field(default="", alias="AZURE_OPENAI_DEPLOYMENT")
    azure_openai_api_version: str = Field(default="2024-10-21", alias="AZURE_OPENAI_API_VERSION")

    # --- Non-secret settings (Local LLM via llama-cpp-python) ---
    local_model_path: str = Field(default="", alias="LOCAL_MODEL_PATH")
    local_n_gpu_layers: int = Field(default=-1, alias="LOCAL_N_GPU_LAYERS")
    local_n_ctx: int = Field(default=4096, alias="LOCAL_N_CTX")
    local_n_threads: int = Field(default=0, alias="LOCAL_N_THREADS")

    # --- Storage paths ---
    output_path: Path = Field(
        default_factory=lambda: Path.home() / ".teshq" / "output",
        alias="OUTPUT_PATH",
    )
    file_store_path: Path = Field(
        default_factory=lambda: Path.home() / ".teshq" / "files",
        alias="FILE_STORE_PATH",
    )
    no_telemetry: bool = Field(default=False, alias="TESHQ_NO_TELEMETRY")

    # --- Subscription settings ---
    teshq_api_base_url: str = Field(default="", alias="TESHQ_API_BASE_URL")
    teshq_api_timeout: int = Field(default=10, alias="TESHQ_API_TIMEOUT")
    subscriber_email: Optional[str] = Field(default=None, alias="SUBSCRIBER_EMAIL")
    subscriber_id: Optional[str] = Field(default=None, alias="SUBSCRIBER_ID")

    model_config = SettingsConfigDict(
        env_file=str(SECRETS_FILE),
        env_file_encoding="utf-8",
        populate_by_name=True,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        **kwargs,
    ):
        """
        Priority (highest to lowest):
          1. init kwargs (explicit constructor overrides)
          2. environment variables
          3. ~/.teshq/.env  (secrets file)
          4. ~/.teshq/config.yaml  (non-secret settings)
        """
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _YamlConfigSource(settings_cls),
        )

    @field_validator("output_path", "file_store_path", mode="before")
    @classmethod
    def coerce_path(cls, v: Any) -> Path:
        return Path(v) if not isinstance(v, Path) else v

    @property
    def is_configured(self) -> bool:
        """Return True if the database and at least one LLM provider are configured."""
        db_ok = bool(self.database_url)
        google_ok = bool(self.gemini_api_key)
        azure_ok = (
            bool(self.azure_openai_api_key)
            and bool(self.azure_openai_endpoint)
            and bool(self.azure_openai_deployment)
        )
        local_ok = bool(self.local_model_path)
        return db_ok and (google_ok or azure_ok or local_ok)

    @property
    def effective_provider(self) -> str:
        """
        Return the effective LLM provider string.

        If ``LLM_PROVIDER`` is explicitly set to ``"azure"`` (or Azure keys are
        present and no Gemini key is set), return ``"azure"``; otherwise
        ``"google"``.
        """
        provider = self.llm_provider.lower().strip()
        if provider == "local":
            return "local"
        if provider == "azure":
            return "azure"
        # Auto-detect: if Azure is fully configured but Gemini key is absent
        azure_ready = bool(self.azure_openai_api_key) and bool(self.azure_openai_endpoint)
        if azure_ready and not self.gemini_api_key:
            return "azure"
        # Auto-detect local: if a model path is set but no cloud API keys are set
        if self.local_model_path and not self.gemini_api_key and not self.azure_openai_api_key:
            return "local"
        return "google"

    def masked_database_url(self) -> str:
        """Return the database URL with the password replaced by ****."""
        if not self.database_url:
            return "(not set)"
        try:
            from sqlalchemy.engine import make_url
            url = make_url(self.database_url)
            return str(url._replace(password="****")) if url.password else self.database_url
        except Exception:
            # Safe fallback: redact password portion with regex instead of returning raw credentials
            import re
            return re.sub(r'(://[^:@]*:)[^@]*(@)', r'\1****\2', self.database_url)


# ---------------------------------------------------------------------------
# Singleton helper — cached per-process
# ---------------------------------------------------------------------------
_settings_cache: Optional[Settings] = None


def get_settings(reload: bool = False) -> Settings:
    """Return the cached Settings instance, creating it on first call."""
    global _settings_cache
    if _settings_cache is None or reload:
        _settings_cache = Settings()
    return _settings_cache


# ---------------------------------------------------------------------------
# Save helpers (write back to disk)
# ---------------------------------------------------------------------------

def _invalidate_settings_cache() -> None:
    """Clear cached Settings so subsequent reads pick up persisted mutations."""
    global _settings_cache
    _settings_cache = None


def _read_yaml_settings(path: Path, yaml_mod: Any) -> Dict[str, Any]:
    """Read existing YAML configuration mapping if present and valid."""
    if not path.exists():
        return {}
    with suppress(Exception):
        with open(path, "r", encoding="utf-8") as fh:
            loaded = yaml_mod.safe_load(fh)
            if isinstance(loaded, dict):
                return loaded
    return {}


def _write_yaml_settings(path: Path, data: Dict[str, Any], yaml_mod: Any) -> None:
    """Atomically write settings YAML to disk."""
    ensure_teshq_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_file = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        with open(temp_file, "w", encoding="utf-8") as fh:
            yaml_mod.safe_dump(data, fh, default_flow_style=False, sort_keys=True)
        os.replace(temp_file, path)
    except Exception:
        with suppress(OSError):
            temp_file.unlink(missing_ok=True)
        raise


def save_secret(key: str, value: Optional[str]) -> bool:
    """
    Persist or remove a single secret key=value in ``SECRETS_FILE``.

    Reads the existing file, updates or removes the key, and rewrites atomically
    so other secrets are preserved.
    """
    if not re.match(r"^[A-Z_][A-Z0-9_]*$", key):
        print(f"Warning: invalid secret key '{key}' — skipping.")
        return False
    if isinstance(value, str) and ("\n" in value or "\r" in value):
        print(f"Warning: secret value for '{key}' contains newlines — rejecting.")
        return False
    if value is None and not SECRETS_FILE.exists():
        os.environ.pop(key, None)
        _invalidate_settings_cache()
        return True

    env_vars = _read_env_file(SECRETS_FILE)
    if value is None:
        env_vars.pop(key, None)
    else:
        env_vars[key] = str(value)

    try:
        _write_env_file(SECRETS_FILE, env_vars)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = str(value)
        _invalidate_settings_cache()
        return True
    except OSError as exc:
        print(f"Warning: could not save secret to {SECRETS_FILE}: {exc}")
        return False


def save_setting(key: str, value: Any) -> bool:
    """
    Persist or remove a single non-secret setting in ``CONFIG_FILE``.
    """
    if key not in SETTINGS_KEYS:
        print(f"Warning: '{key}' is not an allowed settings key — skipping.")
        return False
    if value is None and not CONFIG_FILE.exists():
        _invalidate_settings_cache()
        return True
    try:
        import yaml
    except ImportError:
        print("Warning: pyyaml is required to save settings.")
        return False

    existing = _read_yaml_settings(CONFIG_FILE, yaml)
    if value is None:
        existing.pop(key, None)
    else:
        existing[key] = str(value) if isinstance(value, Path) else value

    try:
        _write_yaml_settings(CONFIG_FILE, existing, yaml)
        _invalidate_settings_cache()
        return True
    except OSError as exc:
        print(f"Warning: could not save setting to {CONFIG_FILE}: {exc}")
        return False
