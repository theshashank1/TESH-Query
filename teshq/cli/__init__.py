"""
TESHQ CLI Package

Contains all CLI commands and utilities for the TESHQ application.

Modules:
    - main: Main CLI entry point and command registration
    - subscribe: Subscription management command
    - unsubscribe: Unsubscription management command
    - config: Configuration management command
    - db: Database management command
    - query: Query execution command
    - analytics: Usage analytics command
    - health: System health check command
    - telemetry: Telemetry management command
    - ui: UI utilities and helpers
"""

from importlib.metadata import PackageNotFoundError, version as _pkg_version

try:
    __version__ = _pkg_version("teshq")
except PackageNotFoundError:
    __version__ = "3.0.0.dev1"
