"""
Health check system for TESH-Query production monitoring.

Provides comprehensive health checks for database connectivity, API availability,
and configuration validity using a modular, decorator-based approach.
"""

import functools
import time
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from teshq.config.loader import get_database_url
from teshq.utils.logging import logger
from teshq.core.validation import ConfigValidator


_health_checks: Dict[str, Callable[[], Tuple["HealthStatus", str, Dict[str, Any]]]] = {}


def health_check(name: str) -> Callable:
    """Decorator to register a function as a health check."""

    def decorator(
        func: Callable[[], Tuple["HealthStatus", str, Dict[str, Any]]]
    ) -> Callable[[], Tuple["HealthStatus", str, Dict[str, Any]]]:
        _health_checks[name] = func

        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> Tuple["HealthStatus", str, Dict[str, Any]]:
            return func(*args, **kwargs)

        return wrapper

    return decorator


class HealthStatus(str, Enum):
    """Health status enumeration."""

    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    DEGRADED = "degraded"


class HealthCheckResult(BaseModel):
    """Pydantic model for an individual health check result."""

    name: str
    status: HealthStatus
    message: str = ""
    duration_ms: float = 0
    details: Dict[str, Any] = Field(default_factory=dict)
    timestamp: float = Field(default_factory=time.time)


class HealthChecker:
    """Comprehensive and modular health check system."""

    def __init__(
        self,
        checks_to_run: Dict[str, Callable] = None,
        connection_name: Optional[str] = None,
        all_connections: bool = False,
    ):
        self.connection_name = connection_name
        self.all_connections = all_connections
        if checks_to_run is not None:
            self.check_functions = checks_to_run
        elif connection_name or all_connections:
            self.check_functions = self._build_targeted_checks()
        else:
            self.check_functions = _health_checks

    def _build_targeted_checks(self) -> Dict[str, Callable]:
        """Build health check map scoped to named multi-database connection(s)."""
        from teshq.core.connection import connection_manager, parse_connection_names

        checks: Dict[str, Callable] = {}
        try:
            names = parse_connection_names(self.connection_name, all_connections=self.all_connections)
        except KeyError as exc:
            msg = str(exc)
            return {
                "configuration": check_configuration,
                "database_connectivity": lambda m=msg: (HealthStatus.UNHEALTHY, m, {}),
                "api_connectivity": check_api_connectivity,
            }

        first_url = connection_manager.get_named_connection(names[0]).db_url
        checks["configuration"] = lambda u=first_url: check_configuration(database_url_override=u)
        checks["api_connectivity"] = check_api_connectivity

        for conn_name in names:
            def _make_check(name: str) -> Callable:
                def _check() -> Tuple[HealthStatus, str, Dict[str, Any]]:
                    ok, message = connection_manager.test_named_connection(name)
                    if ok:
                        return HealthStatus.HEALTHY, message, {"connection": name}
                    return HealthStatus.UNHEALTHY, message, {"connection": name}
                return _check

            checks[f"database:{conn_name}"] = _make_check(conn_name)
        return checks

    def run_all_checks(self) -> Dict[str, Any]:
        """Run all registered health checks and return a comprehensive status report."""
        logger.info(f"Starting {len(self.check_functions)} health checks...")
        start_time = time.time()

        check_results: List[HealthCheckResult] = []
        for name, check_func in self.check_functions.items():
            check_start_time = time.time()
            try:
                status, message, details = check_func()
            except Exception as e:
                logger.error(f"Health check '{name}' raised an unhandled exception.", error=e)
                status = HealthStatus.UNHEALTHY
                message = f"Check failed with an unhandled exception: {e}"
                details = {"error_type": type(e).__name__, "error_message": str(e)}

            duration_ms = (time.time() - check_start_time) * 1000
            check_results.append(
                HealthCheckResult(name=name, status=status, message=message, duration_ms=duration_ms, details=details)
            )

        total_duration = (time.time() - start_time) * 1000
        overall_status = self._calculate_overall_status(check_results)
        summary = self._generate_summary(check_results)

        report = {
            "status": overall_status.value,
            "timestamp": time.time(),
            "duration_ms": total_duration,
            "checks": [result.model_dump() for result in check_results],
            "summary": summary,
        }

        logger.info(
            "Health checks completed",
            overall_status=report["status"],
            total_duration_ms=report["duration_ms"],
            healthy_checks=summary["status_breakdown"].get(HealthStatus.HEALTHY.value, 0),
            total_checks=summary["total_checks"],
        )
        return report

    def is_healthy(self) -> bool:
        report = self.run_all_checks()
        return report["status"] == HealthStatus.HEALTHY.value

    def _calculate_overall_status(self, results: List[HealthCheckResult]) -> HealthStatus:
        statuses = {result.status for result in results}
        if HealthStatus.UNHEALTHY in statuses:
            return HealthStatus.UNHEALTHY
        if HealthStatus.DEGRADED in statuses:
            return HealthStatus.DEGRADED
        return HealthStatus.HEALTHY

    def _generate_summary(self, results: List[HealthCheckResult]) -> Dict[str, Any]:
        status_counts: Dict[str, int] = {}
        for result in results:
            status_value = result.status.value
            status_counts[status_value] = status_counts.get(status_value, 0) + 1

        return {
            "total_checks": len(results),
            "status_breakdown": status_counts,
            "critical_issues": [r.name for r in results if r.status == HealthStatus.UNHEALTHY],
            "warnings": [r.name for r in results if r.status == HealthStatus.DEGRADED],
        }


def _resolve_database_url() -> str:
    """Resolve active database URL from settings or named default connection."""
    database_url = get_database_url()
    if database_url:
        return database_url
    try:
        from teshq.core.connection import connection_manager
        return connection_manager.get_named_connection(None).db_url or ""
    except Exception:
        return ""


def _validate_local_provider_health(llm_cfg: Dict[str, Any]) -> Tuple[List[str], bool, str]:
    """Validate local GGUF runtime availability and model path resolution."""
    import importlib.util
    from pathlib import Path
    from teshq.config.paths import TESHQ_DIR

    issues: List[str] = []
    local_path = llm_cfg.get("local_model_path")
    if importlib.util.find_spec("llama_cpp") is None:
        issues.append("llama-cpp-python is not installed (run: pip install 'teshq[local]')")

    models_dir = TESHQ_DIR / "models"
    resolved_local = bool(local_path and Path(local_path).expanduser().exists())
    has_downloaded = models_dir.exists() and any(models_dir.glob("*.gguf"))
    if local_path and not resolved_local:
        issues.append(f"Local GGUF model path does not exist: {local_path}")
    elif not resolved_local and not has_downloaded:
        issues.append("No local GGUF model found (set LOCAL_MODEL_PATH or run 'teshq model download')")
    return issues, (resolved_local or has_downloaded), str(local_path or "local-gguf")


def _validate_provider_health(provider: str, llm_cfg: Dict[str, Any]) -> Tuple[List[str], bool, str]:
    """Validate active LLM provider configuration fields and return (issues, ready_flag, model_label)."""
    if provider == "local":
        return _validate_local_provider_health(llm_cfg)

    issues: List[str] = []
    api_key = llm_cfg.get("api_key")
    model = llm_cfg.get("model_name") or "(not set)"

    if provider == "azure":
        required = (
            (api_key, "Azure OpenAI API Key (AZURE_OPENAI_API_KEY) is not configured"),
            (llm_cfg.get("azure_endpoint"), "Azure OpenAI Endpoint (AZURE_OPENAI_ENDPOINT) is not configured"),
            (llm_cfg.get("azure_deployment"), "Azure OpenAI Deployment (AZURE_OPENAI_DEPLOYMENT) is not configured"),
        )
        for val, msg in required:
            if not val:
                issues.append(msg)
        return issues, all(val for val, _ in required), model

    if not api_key:
        issues.append("Gemini API Key is not configured")
    else:
        is_valid, msg = ConfigValidator.validate_gemini_api_key(api_key)
        if not is_valid:
            issues.append(f"Gemini API Key: {msg}")
    return issues, bool(api_key), model


@health_check("configuration")
def check_configuration(database_url_override: Optional[str] = None) -> Tuple[HealthStatus, str, Dict[str, Any]]:
    """Validate that required database and LLM configuration entries are present and valid."""
    from teshq.config.loader import get_llm_config

    database_url = database_url_override or _resolve_database_url()
    issues: List[str] = []

    if not database_url:
        issues.append("Database URL is not configured")
    else:
        is_valid, msg = ConfigValidator.validate_database_url(database_url)
        if not is_valid:
            issues.append(f"Database URL: {msg}")

    llm_cfg = get_llm_config()
    provider = llm_cfg.get("provider", "google")
    provider_issues, api_key_configured, model = _validate_provider_health(provider, llm_cfg)
    issues.extend(provider_issues)

    details = {
        "provider": provider,
        "database_configured": bool(database_url),
        "api_key_configured": api_key_configured,
        "model": model,
        "issues": issues,
    }
    if issues:
        return HealthStatus.UNHEALTHY, f"Configuration has critical issues: {'; '.join(issues)}", details
    return HealthStatus.HEALTHY, "Configuration is valid and complete", details


@health_check("database_connectivity")
def check_database_connectivity() -> Tuple[HealthStatus, str, Dict[str, Any]]:
    """Check the ability to connect to the database and execute a probe query."""
    database_url = _resolve_database_url()
    if not database_url:
        return HealthStatus.UNHEALTHY, "Database URL not configured", {"error": "No database URL"}

    from teshq.core.connectors import UnifiedDatabaseConnector
    from teshq.core.connection import mask_database_url

    try:
        is_ok, message = UnifiedDatabaseConnector.test_connection(database_url)
        if not is_ok:
            return (
                HealthStatus.UNHEALTHY,
                mask_database_url(message),
                {"database_url": mask_database_url(database_url)},
            )
    except Exception as e:
        safe_err = mask_database_url(str(e))
        return (
            HealthStatus.UNHEALTHY,
            f"An unexpected error occurred during database check: {safe_err}",
            {"error_type": type(e).__name__, "error_message": safe_err},
        )

    return HealthStatus.HEALTHY, "Database connection is healthy and responsive", {}


@health_check("api_connectivity")
def check_api_connectivity() -> Tuple[HealthStatus, str, Dict[str, Any]]:
    """Checks LLM API connectivity with bounded timeout."""
    from teshq.config.loader import get_llm_config
    from teshq.core.validation import probe_cloud_llm

    llm_cfg = get_llm_config()
    provider = (llm_cfg.get("provider") or "google").lower()
    api_key = llm_cfg.get("api_key")

    if provider == "local":
        import importlib.util
        from pathlib import Path
        from teshq.config.paths import TESHQ_DIR

        if importlib.util.find_spec("llama_cpp") is None:
            return HealthStatus.DEGRADED, "Local LLM runtime (llama-cpp-python) is not installed", {
                "provider": "local",
                "offline": True,
                "ready": False,
            }
        local_path = llm_cfg.get("local_model_path")
        models_dir = TESHQ_DIR / "models"
        has_model = bool(
            (local_path and Path(local_path).expanduser().exists())
            or (models_dir.exists() and any(models_dir.glob("*.gguf")))
        )
        if not has_model:
            return HealthStatus.DEGRADED, "Local GGUF model not downloaded (run: teshq model download)", {
                "provider": "local",
                "offline": True,
                "ready": False,
            }
        return HealthStatus.HEALTHY, "Local offline inference runtime is ready", {
            "provider": "local",
            "offline": True,
            "ready": True,
        }

    ok, msg, details = probe_cloud_llm(
        provider=provider,
        api_key=api_key,
        model_name=llm_cfg.get("model_name"),
        azure_endpoint=llm_cfg.get("azure_endpoint"),
        azure_deployment=llm_cfg.get("azure_deployment"),
        azure_api_version=llm_cfg.get("azure_api_version"),
        timeout=12.0,
    )
    return (HealthStatus.HEALTHY if ok else HealthStatus.DEGRADED), msg, details


if __name__ == "__main__":
    import json

    print("Running TESH-Query Health Checks...")
    health_checker = HealthChecker()
    full_report = health_checker.run_all_checks()

    print("\n--- Health Check Report ---")
    print(json.dumps(full_report, indent=2))
    print("--- End of Report ---\n")

    if health_checker.is_healthy():
        print("✅ System is healthy.")
    else:
        print(f"❌ System status is: {full_report['status'].upper()}")
