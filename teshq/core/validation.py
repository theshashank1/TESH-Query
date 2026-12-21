"""
Input validation utilities for TESH-Query.

Provides comprehensive validation for configuration, CLI inputs, and API
parameters to ensure production-ready input handling and security.
"""

import importlib.util
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy.engine import make_url

from teshq.core.connectors import UnifiedDatabaseConnector


_BACKEND_ALIAS_MAP: Dict[str, str] = {
    "postgres": "postgresql",
    "cockroachdb": "postgresql",
    "sqlserver": "mssql",
    "mssql": "mssql",
    "mariadb": "mysql",
    "delta": "delta",
    "deltalake": "delta",
    "lakehouse": "lakehouse",
    "parquet": "lakehouse",
    "awsathena": "athena",
    "athena": "athena",
}

_EMBEDDED_DB_TYPES = frozenset({"sqlite", "duckdb", "delta", "lakehouse"})
_CLOUD_URI_MARKERS = ("s3://", "gcs://", "http://", "https://", "abfss://")
_HOSTLESS_DB_TYPES = frozenset({"bigquery", "athena"})
_DBNAME_OPTIONAL_TYPES = frozenset({
    "snowflake", "bigquery", "clickhouse", "teradata",
    "duckdb", "databricks", "trino", "presto", "athena",
})


def resolve_llm_provider(config: Dict[str, Any]) -> str:
    """Resolve active LLM provider ('google', 'azure', or 'local') consistently with Settings."""
    provider = (config.get("LLM_PROVIDER") or "google").lower().strip()
    if provider in ("azure", "local"):
        return provider
    if not config.get("GEMINI_API_KEY"):
        if config.get("AZURE_OPENAI_API_KEY") and config.get("AZURE_OPENAI_ENDPOINT"):
            return "azure"
        if config.get("LOCAL_MODEL_PATH"):
            return "local"
    return "google"


def _mask_secret_in_text(text_val: str, secret: Optional[str]) -> str:
    """Redact any occurrence of a configured API key from diagnostic error messages."""
    if secret and secret in text_val:
        return text_val.replace(secret, "***")
    return text_val


def _invoke_with_timeout(
    llm: Any,
    timeout: float,
) -> Tuple[List[Any], List[Exception], float]:
    """Invoke LLM health ping inside a daemon thread with bounded wait time."""
    from langchain_core.messages import HumanMessage

    result_holder: List[Any] = []
    error_holder: List[Exception] = []
    start_ts = time.time()

    def _worker() -> None:
        try:
            result_holder.append(llm.invoke([HumanMessage(content="Reply with OK")]))
        except Exception as exc:
            error_holder.append(exc)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    return result_holder, error_holder, (time.time() - start_ts) * 1000


def _classify_llm_probe_error(
    exc: Exception,
    api_key: str,
    provider: str,
    model_label: str,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Map an exception from live LLM verification to a safe user diagnostic."""
    exc_str = _mask_secret_in_text(str(exc), api_key)
    lower_err = exc_str.lower()

    if "429" in exc_str or "resourceexhausted" in lower_err or "quota" in lower_err:
        err_msg = "API quota or rate limit exceeded (429). Check billing/plan."
    elif "401" in exc_str or "403" in exc_str or "unauthorized" in lower_err or "authentication" in lower_err:
        err_msg = f"API authentication failed: Invalid {provider.capitalize()} credentials"
    elif "404" in exc_str or "deploymentnotfound" in lower_err or "not found" in lower_err:
        err_msg = f"LLM model/deployment '{model_label}' not found ({provider})"
    else:
        err_msg = f"LLM verification failed ({provider}): {exc_str[:120]}"

    return False, err_msg, {"api_configured": True, "provider": provider, "error": exc_str}


def _format_llm_probe_success(
    resp: Any,
    provider: str,
    model_label: str,
    elapsed_ms: float,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Format a successful live LLM probe response payload."""
    if resp is None:
        return False, f"LLM verification returned empty response ({provider})", {
            "api_configured": True,
            "provider": provider,
            "error": "Empty response",
        }

    content = getattr(resp, "content", resp)
    if isinstance(content, list):
        content = " ".join(str(part) for part in content)

    return True, f"LLM verification succeeded ({provider} / {model_label}, {elapsed_ms:.0f}ms)", {
        "api_configured": True,
        "provider": provider,
        "model": model_label,
        "latency_ms": round(elapsed_ms, 1),
        "response_preview": str(content or "").strip()[:40],
        "initialization_successful": True,
    }


def probe_cloud_llm(
    provider: str,
    api_key: Optional[str],
    model_name: Optional[str] = None,
    azure_endpoint: Optional[str] = None,
    azure_deployment: Optional[str] = None,
    azure_api_version: Optional[str] = None,
    timeout: float = 15.0,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Send a minimal live completion request to verify cloud LLM credentials and reachability."""
    provider = (provider or "google").lower().strip()
    if not api_key:
        msg = f"{provider.capitalize()} API key not configured; LLM features unavailable"
        return False, msg, {"api_configured": False, "provider": provider}

    model_label = azure_deployment or model_name or (
        "gemini-2.0-flash-lite" if provider == "google" else "default"
    )
    try:
        logging.getLogger("langchain_google_genai").setLevel(logging.CRITICAL)
        from teshq.core.llm_factory import build_llm

        llm = build_llm(
            provider=provider,
            api_key=api_key,
            model_name=model_name,
            azure_endpoint=azure_endpoint,
            azure_deployment=azure_deployment,
            azure_api_version=azure_api_version,
        )
        result_holder, error_holder, elapsed_ms = _invoke_with_timeout(llm, timeout)

        if result_holder:
            return _format_llm_probe_success(result_holder[0], provider, model_label, elapsed_ms)
        if error_holder:
            return _classify_llm_probe_error(error_holder[0], api_key, provider, model_label)

        return False, f"LLM verification timed out after {timeout:.0f}s ({provider} / {model_label})", {
            "api_configured": True,
            "provider": provider,
            "error": "Timeout",
        }
    except ImportError as exc:
        return False, f"LLM dependency missing: {exc}", {
            "api_configured": True,
            "provider": provider,
            "error": str(exc),
        }
    except Exception as exc:
        safe_err = _mask_secret_in_text(str(exc), api_key)
        return False, f"LLM verification failed ({provider}): {safe_err}", {
            "api_configured": True,
            "provider": provider,
            "error": safe_err,
        }


class ValidationError(Exception):
    """Custom exception for validation errors."""

    def __init__(self, message: str, field: Optional[str] = None):
        super().__init__(message)
        self.field = field
        self.message = message


def _parse_url_backend(db_url: str) -> Tuple[Optional[Any], str]:
    """Extract SQLAlchemy URL object and normalized backend name."""
    try:
        parsed_url = make_url(db_url)
        return parsed_url, parsed_url.get_backend_name().lower()
    except Exception:
        parsed = urlparse(db_url)
        backend = parsed.scheme.lower().split("+")[0] if parsed.scheme else ""
        return None, backend


def _resolve_embedded_db_path(path_str: str) -> Path:
    """Resolve existing or candidate filesystem path for an embedded database."""
    candidates = (Path.cwd() / path_str, Path(path_str), Path("/" + path_str))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return Path(path_str) if path_str.startswith("/") else Path.cwd() / path_str


def _validate_embedded_database_url(
    db_url: str,
    parsed_url: Optional[Any],
    detected_type: str,
) -> Tuple[bool, str]:
    """Validate SQLite, DuckDB, Delta Lake, or Parquet Lakehouse URLs."""
    path_str = getattr(parsed_url, "database", None) or urlparse(db_url).path or ""
    if ":memory:" in db_url or path_str == ":memory:":
        return True, f"Valid {detected_type} database URL format"
    if any(marker in db_url for marker in _CLOUD_URI_MARKERS):
        return True, f"Valid {detected_type} cloud URL format"
    if not path_str:
        return (
            False,
            f"{detected_type.capitalize()} URL must include a path to the database file or lakehouse directory",
        )

    db_path = _resolve_embedded_db_path(path_str)
    if db_path.exists():
        return True, f"Valid {detected_type} database URL format"

    parent = db_path.parent
    if not parent.exists():
        return False, f"Directory for {detected_type.capitalize()} database does not exist: {parent}"
    if not os.access(parent, os.W_OK):
        return False, f"Directory for {detected_type.capitalize()} database is not writable: {parent}"
    return True, f"Valid {detected_type} database URL format"


def _validate_network_database_url(
    db_url: str,
    parsed_url: Optional[Any],
    detected_type: str,
) -> Optional[Tuple[bool, str]]:
    """Validate host and database components for network/warehouse URLs."""
    host = getattr(parsed_url, "host", None)
    parsed_fb = urlparse(db_url)
    if not host and not parsed_fb.hostname and not parsed_fb.netloc:
        if detected_type not in _HOSTLESS_DB_TYPES:
            return False, f"{detected_type} database URL must include hostname"

    database = getattr(parsed_url, "database", None) or parsed_fb.path
    if (not database or database == "/") and detected_type not in _DBNAME_OPTIONAL_TYPES:
        return False, f"{detected_type} database URL must include database name"
    return None


def _validate_local_llm_connection(config: Dict[str, Any]) -> Tuple[bool, str]:
    """Verify local llama-cpp runtime, load configured GGUF model, and generate a short check."""
    if importlib.util.find_spec("llama_cpp") is None:
        return False, "Local LLM runtime (llama-cpp-python) is not installed. Run: pip install 'teshq[local]'"

    from teshq.config.paths import TESHQ_DIR
    from teshq.core.inference import InferenceConfig, InferenceRuntime

    local_path = config.get("LOCAL_MODEL_PATH")
    resolved_path: Optional[Path] = Path(local_path).expanduser() if local_path else None
    if not resolved_path or not resolved_path.exists():
        models_dir = TESHQ_DIR / "models"
        ggufs = sorted(models_dir.glob("*.gguf")) if models_dir.exists() else []
        if ggufs:
            resolved_path = ggufs[0]
        elif local_path:
            return False, f"Local GGUF model not found at path: {local_path}"
        else:
            return False, "No local GGUF model found (set LOCAL_MODEL_PATH or run 'teshq model pull')"

    runtime = InferenceRuntime()
    try:
        raw_layers = config.get("LOCAL_N_GPU_LAYERS")
        raw_threads = config.get("LOCAL_N_THREADS")
        inf_cfg = InferenceConfig(
            model_path=str(resolved_path),
            n_ctx=min(int(config.get("LOCAL_N_CTX") or 512), 512),
            n_gpu_layers=int(raw_layers) if raw_layers is not None else -1,
            n_threads=int(raw_threads) if raw_threads is not None else 0,
        )
        runtime.load(inf_cfg)
        gen = runtime.generate("Reply with OK", system_prompt="Be concise.", max_tokens=4)
        return True, f"Local LLM verification succeeded ({resolved_path.name}, {gen.latency_ms:.0f}ms)"
    except Exception as exc:
        return False, f"Local LLM verification failed: {exc}"
    finally:
        runtime.unload()


def _validate_provider_config_entries(provider: str, config: Dict[str, Any]) -> List[str]:
    """Validate provider-specific credentials and paths in a configuration mapping."""
    errors: List[str] = []
    if provider == "azure":
        for key, label in (
            ("AZURE_OPENAI_API_KEY", "Azure OpenAI API Key"),
            ("AZURE_OPENAI_ENDPOINT", "Azure OpenAI Endpoint"),
            ("AZURE_OPENAI_DEPLOYMENT", "Azure OpenAI Deployment"),
        ):
            if not config.get(key):
                errors.append(f"{key}: {label} is required for Azure provider")
        return errors

    if provider == "local":
        local_path = config.get("LOCAL_MODEL_PATH")
        if local_path:
            is_valid, message = ConfigValidator.validate_file_path(local_path, must_exist=True)
            if not is_valid:
                errors.append(f"LOCAL_MODEL_PATH: {message}")
            return errors

        from teshq.config.paths import TESHQ_DIR
        models_dir = TESHQ_DIR / "models"
        if not (models_dir.exists() and any(models_dir.glob("*.gguf"))):
            errors.append(
                "LOCAL_MODEL_PATH: Required for local provider (set LOCAL_MODEL_PATH or run 'teshq model download')"
            )
        return errors

    if "GEMINI_API_KEY" not in config:
        errors.append("GEMINI_API_KEY: Required for Google Gemini provider (or set LLM_PROVIDER=azure)")
        return errors

    is_valid, message = ConfigValidator.validate_gemini_api_key(config["GEMINI_API_KEY"])
    if not is_valid:
        errors.append(f"GEMINI_API_KEY: {message}")
    return errors


class ConfigValidator:
    """Validates configuration values for production readiness."""

    SUPPORTED_DB_TYPES: set = set(UnifiedDatabaseConnector.get_supported_databases())
    GEMINI_API_KEY_PATTERN = re.compile(r"^(AIza[0-9A-Za-z\-_]{35,}|AQ\.[0-9A-Za-z\-_.]{20,})$")

    @staticmethod
    def validate_database_url(db_url: str) -> Tuple[bool, str]:
        """Validate database URL format supporting all SQLAlchemy database dialects."""
        if not db_url or not isinstance(db_url, str):
            return False, "Database URL cannot be empty"

        db_url = db_url.strip()
        try:
            parsed_url, backend = _parse_url_backend(db_url)
            if not backend:
                return False, "Database URL must include a scheme (postgresql://, mysql://, sqlite://, etc.)"

            detected_type = _BACKEND_ALIAS_MAP.get(backend, backend)
            db_info = UnifiedDatabaseConnector.get_database_info(db_url)
            if not db_info.get("supported", False):
                supported_types = ", ".join(UnifiedDatabaseConnector.get_supported_databases())
                return False, f"Unsupported database type: {detected_type}. Supported types: {supported_types}"

            if detected_type in _EMBEDDED_DB_TYPES:
                return _validate_embedded_database_url(db_url, parsed_url, detected_type)

            network_err = _validate_network_database_url(db_url, parsed_url, detected_type)
            if network_err is not None:
                return network_err

            return True, f"Valid {backend} database URL format"
        except Exception as exc:
            return False, f"Invalid database URL format: {exc}"

    @staticmethod
    def validate_database_connection(db_url: str) -> Tuple[bool, str]:
        """Test actual database connection using unified connector system."""
        try:
            return UnifiedDatabaseConnector.test_connection(db_url)
        except Exception as exc:
            return False, f"Connection test failed: {exc}"

    @staticmethod
    def validate_llm_connection(config: Dict[str, Any], timeout: float = 20.0) -> Tuple[bool, str]:
        """Verify LLM configuration by executing a live test inference request."""
        provider = resolve_llm_provider(config)
        if provider == "local":
            return _validate_local_llm_connection(config)

        if provider == "azure":
            ok, msg, _ = probe_cloud_llm(
                provider="azure",
                api_key=config.get("AZURE_OPENAI_API_KEY"),
                model_name=config.get("AZURE_OPENAI_DEPLOYMENT"),
                azure_endpoint=config.get("AZURE_OPENAI_ENDPOINT"),
                azure_deployment=config.get("AZURE_OPENAI_DEPLOYMENT"),
                azure_api_version=config.get("AZURE_OPENAI_API_VERSION"),
                timeout=timeout,
            )
            return ok, msg

        ok, msg, _ = probe_cloud_llm(
            provider="google",
            api_key=config.get("GEMINI_API_KEY"),
            model_name=config.get("GEMINI_MODEL") or "gemini-2.0-flash-lite",
            timeout=timeout,
        )
        return ok, msg

    @staticmethod
    def validate_gemini_api_key(api_key: str) -> Tuple[bool, str]:
        """Validate Gemini API key format."""
        if not api_key or not isinstance(api_key, str):
            return False, "Gemini API key cannot be empty"

        if not ConfigValidator.GEMINI_API_KEY_PATTERN.match(api_key.strip()):
            return False, "Invalid Gemini API key format. Expected Google API key (starting with 'AIza' or 'AQ.')"

        return True, "Valid Gemini API key format"

    @staticmethod
    def validate_file_path(path: str, must_exist: bool = False, must_be_writable: bool = False) -> Tuple[bool, str]:
        """Validate file path existence, parent directory, and writability."""
        if not path or not isinstance(path, str):
            return False, "File path cannot be empty"

        try:
            path_obj = Path(path).resolve()
            if must_exist and not path_obj.exists():
                return False, f"Path does not exist: {path_obj}"
            if not path_obj.parent.exists():
                return False, f"Directory does not exist: {path_obj.parent}"

            if must_be_writable:
                check_target = path_obj if path_obj.exists() else path_obj.parent
                if not os.access(check_target, os.W_OK):
                    label = "Path" if path_obj.exists() else "Parent directory"
                    return False, f"{label} is not writable: {check_target}"

            return True, f"Valid path: {path_obj}"
        except Exception as exc:
            return False, f"Invalid path: {exc}"

    @staticmethod
    def validate_config(config: Dict[str, Any]) -> List[str]:
        """Validate complete configuration dictionary in a provider-aware manner."""
        errors: List[str] = []

        if "DATABASE_URL" in config:
            is_valid, message = ConfigValidator.validate_database_url(config["DATABASE_URL"])
            if not is_valid:
                errors.append(f"DATABASE_URL: {message}")
        else:
            errors.append("DATABASE_URL: Required configuration missing")

        errors.extend(_validate_provider_config_entries(resolve_llm_provider(config), config))

        for path_key in ("OUTPUT_PATH", "FILE_STORE_PATH"):
            if path_key in config:
                is_valid, message = ConfigValidator.validate_file_path(config[path_key], must_be_writable=True)
                if not is_valid:
                    errors.append(f"{path_key}: {message}")

        return errors


class CLIValidator:
    """Validates CLI arguments and inputs."""

    _DANGEROUS_NL_PATTERNS: Tuple[str, ...] = (
        r";\s*(drop|delete|truncate|alter|create|insert|update|attach|detach|grant|revoke|copy|shutdown)\s+",
        r"--",
        r"/\*.*\*/",
        r"xp_cmdshell",
        r"sp_executesql",
        r"'\s*(or|and)\s*'",
        r"'\s*(or|and)\s*\d+\s*=\s*\d+",
        r"'\s*or\s+true\s*",
        r"union\s+select",
        r"'\s*;\s*exec",
        r"'\s*;\s*declare",
        r"into\s+outfile",
        r"load_file\s*\(",
        r"pg_read_file\s*\(",
        r"pg_ls_dir\s*\(",
        r"sys_eval\s*\(",
    )

    _EXPECTED_EXTENSIONS: Dict[str, List[str]] = {
        "csv": [".csv"],
        "excel": [".xlsx", ".xls"],
        "sqlite": [".db", ".sqlite", ".sqlite3"],
        "json": [".json"],
        "jsonl": [".jsonl"],
        "parquet": [".parquet", ".pq"],
    }

    @staticmethod
    def validate_natural_language_query(query: str) -> Tuple[bool, str]:
        """Validate natural language query length and screen for SQL injection signatures."""
        if not query or not isinstance(query, str):
            return False, "Query cannot be empty"

        cleaned = query.strip()
        if len(cleaned) < 3:
            return False, "Query must be at least 3 characters long"
        if len(cleaned) > 1000:
            return False, "Query is too long (maximum 1000 characters)"

        for pattern in CLIValidator._DANGEROUS_NL_PATTERNS:
            if re.search(pattern, cleaned, re.IGNORECASE):
                return False, "Query contains potentially dangerous SQL patterns"

        return True, "Valid natural language query"

    @staticmethod
    def validate_output_format(format_type: str) -> Tuple[bool, str]:
        """Validate output format type."""
        if not format_type:
            return True, "No format specified (default will be used)"

        valid_formats = {"csv", "excel", "sqlite", "json", "jsonl", "parquet", "table"}
        if format_type.lower() not in valid_formats:
            return False, f"Invalid output format. Supported: {', '.join(valid_formats)}"

        return True, f"Valid output format: {format_type}"

    @staticmethod
    def validate_save_path(save_path: str, format_type: str) -> Tuple[bool, str]:
        """Validate save path and ensure extension matches target export format."""
        if not save_path:
            return False, "Save path cannot be empty"

        extension = Path(save_path).suffix.lower()
        expected = CLIValidator._EXPECTED_EXTENSIONS.get(format_type)
        if expected and extension not in expected:
            return (
                False,
                f"File extension {extension} doesn't match format {format_type}. "
                f"Expected: {', '.join(expected)}",
            )

        return ConfigValidator.validate_file_path(save_path, must_be_writable=True)


def _probe_writable_directory(dir_path: str) -> Optional[str]:
    """Verify directory accessibility and real write permission using a temporary file."""
    path_obj = Path(dir_path)
    try:
        path_exists = path_obj.exists()
    except PermissionError:
        return f"Directory access denied (insufficient permissions): {dir_path}"
    except OSError as exc:
        return f"Directory is not accessible ({exc.strerror}): {dir_path}"

    if not path_exists:
        return f"Directory does not exist: {dir_path}"
    if not os.access(path_obj, os.W_OK):
        return f"Directory is not writable: {dir_path}"

    try:
        with tempfile.TemporaryFile(dir=str(path_obj)):
            pass
    except OSError as exc:
        return f"Directory write probe failed ({exc.strerror}): {dir_path}"
    return None


def validate_production_readiness(
    config: Dict[str, Any],
    skip_connection_test: bool = False,
    check_llm: bool = False,
) -> Tuple[bool, List[str]]:
    """Comprehensive production readiness validation."""
    issues = list(ConfigValidator.validate_config(config))

    db_url = config.get("DATABASE_URL")
    if not skip_connection_test and db_url and not any("DATABASE_URL" in err for err in issues):
        is_connected, message = ConfigValidator.validate_database_connection(db_url)
        if not is_connected:
            issues.append(f"Database Connection: {message}")

    if check_llm:
        llm_ok, llm_msg = ConfigValidator.validate_llm_connection(config)
        if not llm_ok:
            issues.append(f"LLM Connection: {llm_msg}")

    if db_url and ("localhost" in db_url or "127.0.0.1" in db_url):
        issues.append("WARNING: Database URL points to localhost (development setup)")

    for key in ("OUTPUT_PATH", "FILE_STORE_PATH"):
        if key in config:
            dir_issue = _probe_writable_directory(config[key])
            if dir_issue:
                issues.append(dir_issue)

    return len(issues) == 0, issues


def validate_environment() -> Tuple[bool, List[str]]:
    """Validate the runtime environment for production readiness."""
    issues: List[str] = []

    if sys.version_info < (3, 9):
        issues.append(f"Python version {sys.version_info[0]}.{sys.version_info[1]} is not supported. Minimum: 3.9")

    for package in ("sqlalchemy", "typer", "rich", "langchain", "dotenv"):
        try:
            __import__(package.replace("-", "_"))
        except ImportError:
            issues.append(f"Required package not installed: {package}")

    return len(issues) == 0, issues
