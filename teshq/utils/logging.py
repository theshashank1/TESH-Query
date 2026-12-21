"""
Structured logging utilities for TESH-Query

Provides production-grade logging with proper formatting, levels,
and structured file output.
"""

import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import threading

from collections import defaultdict, deque
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from rich.console import Console

_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per rotated log file
_LOG_BACKUP_COUNT = 3
_MAX_METRIC_POINTS = 10_000


class TeshqLogger:
    """Production-grade logger for TESH-Query with structured logging."""

    def __init__(self, name: str = "teshq", enable_cli_output: bool = False, log_file_path: Optional[str] = None):
        self.logger = logging.getLogger(name)
        self.console = Console()
        self.enable_cli_output = enable_cli_output
        self._lock = threading.RLock()
        self.log_file_path = log_file_path or self._get_default_log_path()
        self._setup_logger()

    def _get_default_log_path(self) -> str:
        """Get the default log file path under ~/.teshq/logs/."""
        from teshq.config.paths import LOGS_DIR
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        return str(LOGS_DIR / "teshq.log")

    def _setup_logger(self):
        """Configure the logger with appropriate handlers and formatters."""
        with self._lock:
            if self.logger.handlers:
                # Close and clear existing handlers to avoid fd leaks or duplicates
                for handler in self.logger.handlers:
                    with suppress(Exception):
                        handler.close()
                self.logger.handlers.clear()

            # Always set up rotating file handler for logging to file
            self._setup_file_handler()

            # Set up console handler only if CLI output is enabled
            if self.enable_cli_output:
                self._setup_console_handler()

            self.logger.setLevel(logging.INFO)

    def _setup_file_handler(self):
        """Set up size-bounded rotating file handler with 0o600 permissions."""
        try:
            # Ensure log directory exists
            log_path = Path(self.log_file_path)
            log_path.parent.mkdir(parents=True, exist_ok=True)

            file_handler = RotatingFileHandler(
                self.log_file_path,
                mode="a",
                maxBytes=_LOG_MAX_BYTES,
                backupCount=_LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            with suppress(OSError):
                os.chmod(self.log_file_path, 0o600)
            formatter = logging.Formatter(
                "%(asctime)s - %(name)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
            )
            file_handler.setFormatter(formatter)
            self.logger.addHandler(file_handler)
        except Exception as e:
            # If file logging fails, fallback to stderr
            fallback_handler = logging.StreamHandler(sys.stderr)
            fallback_handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
            self.logger.addHandler(fallback_handler)
            # Log the error to stderr
            self.logger.error(f"Failed to set up file logging: {e}")

    def _setup_console_handler(self):
        """Set up console handler for CLI output."""
        console_handler = logging.StreamHandler(sys.stdout)
        formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        console_handler.setFormatter(formatter)
        self.logger.addHandler(console_handler)

    def enable_cli_logging(self):
        """Enable CLI output for debugging."""
        if not self.enable_cli_output:
            self.enable_cli_output = True
            self._setup_console_handler()

    def disable_cli_logging(self):
        """Disable CLI output, keep only file logging."""
        if self.enable_cli_output:
            self.enable_cli_output = False
            # Remove console handlers
            self.logger.handlers = [
                h for h in self.logger.handlers if not isinstance(h, logging.StreamHandler) or h.stream != sys.stdout
            ]

    def info(self, message: str, **kwargs):
        """Log info message with structured data."""
        self.logger.info(message, extra=kwargs)

    def error(self, message: str, error: Exception = None, **kwargs):
        """Log error message with structured data."""
        if error:
            kwargs["error_type"] = type(error).__name__
            kwargs["error_message"] = str(error)
        self.logger.error(message, extra=kwargs)

    def warning(self, message: str, **kwargs):
        """Log warning message with structured data."""
        self.logger.warning(message, extra=kwargs)

    def debug(self, message: str, **kwargs):
        """Log debug message with structured data."""
        self.logger.debug(message, extra=kwargs)

    def success(self, message: str, **kwargs):
        """Log success message with structured data."""
        self.logger.info(f"SUCCESS: {message}", extra=kwargs)


# Global logger instance - default to file-only logging
logger = TeshqLogger()


# Function to configure global logger
def configure_global_logger(enable_cli_output: bool = False, log_file_path: Optional[str] = None):
    """Configure the global logger in-place so existing module imports see updates."""
    logger.enable_cli_output = enable_cli_output
    if log_file_path:
        logger.log_file_path = log_file_path
    logger._setup_logger()
    return logger


# ---------------------------------------------------------------------------
# Metrics collector
# ---------------------------------------------------------------------------

class MetricsCollector:
    """Thread-safe, memory-bounded in-process metrics aggregator."""

    def __init__(self, max_points_per_metric: int = _MAX_METRIC_POINTS):
        self._lock = threading.RLock()
        self._max_points = max(1, max_points_per_metric)
        self._counters: Dict[str, int] = defaultdict(int)
        self._points: Dict[str, Deque[float]] = {}

    def increment_counter(self, name: str, amount: int = 1, tags: Optional[Dict[str, Any]] = None):
        """Increment a named counter. ``tags`` are accepted for API compatibility."""
        del tags
        with self._lock:
            self._counters[name] += amount

    def add_point(self, name: str, value: float, tags: Optional[Dict[str, Any]] = None):
        """Record a data point for a metric. ``tags`` are accepted for API compatibility."""
        del tags
        with self._lock:
            buf = self._points.get(name)
            if buf is None:
                buf = deque(maxlen=self._max_points)
                self._points[name] = buf
            buf.append(value)

    def set_gauge(self, name: str, value: float, tags: Optional[Dict[str, Any]] = None):
        """Set a gauge value. Delegates to add_point for consistent storage."""
        self.add_point(name, value, tags=tags)

    def get_summary(self) -> Dict[str, Any]:
        """Return a summary dict of all recorded metrics."""
        with self._lock:
            summary: Dict[str, Any] = {}
            for name, pts in self._points.items():
                if pts:
                    total = sum(pts)
                    summary[name] = {
                        "count": len(pts),
                        "total": total,
                        "avg": total / len(pts),
                        "min": min(pts),
                        "max": max(pts),
                    }
            for name, count in self._counters.items():
                summary.setdefault(name, {})["counter"] = count
            return summary

    def reset(self):
        """Clear all collected metrics."""
        with self._lock:
            self._counters.clear()
            self._points.clear()


# Global metrics instance
metrics = MetricsCollector()


# ---------------------------------------------------------------------------
# Convenience helpers expected by core modules
# ---------------------------------------------------------------------------

def log_api_call(
    provider: str,
    model: str,
    tokens_used: int = 0,
    execution_time_seconds: float = 0.0,
    **kwargs,
):
    """Log an LLM API call to the global logger and metrics."""
    logger.info(
        "LLM API call",
        provider=provider,
        model=model,
        tokens_used=tokens_used,
        execution_time_seconds=round(execution_time_seconds, 3),
        **kwargs,
    )
    metrics.increment_counter("api_calls_total")
    metrics.add_point("api_tokens_used", tokens_used)
    metrics.add_point("api_execution_time_seconds", execution_time_seconds)


@contextmanager
def log_operation(operation_name: str, **context):
    """Context manager that logs the start/end of a named operation."""
    logger.info(f"Starting {operation_name}", **context)
    try:
        yield
        logger.info(f"Completed {operation_name}", **context)
    except Exception as exc:
        logger.error(f"Failed {operation_name}", error=exc, **context)
        raise
