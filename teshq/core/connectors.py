"""
Unified database connector interface for enhanced database compatibility.

This module provides a standardized interface for connecting to various database systems
with optimized configurations and error handling for each database type.
"""

import importlib
import importlib.util
import os
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import QueuePool, StaticPool

from teshq.utils.logging import logger


_PKG_IMPORT_NAMES = {
    "PyMySQL": "pymysql",
    "PyAthena": "pyathena",
    "mysql-connector-python": "mysql.connector",
    "psycopg2-binary": "psycopg2",
    "cassandra-driver": "cassandra",
    "sqlalchemy-bigquery": "sqlalchemy_bigquery",
    "google-cloud-bigquery": "google.cloud.bigquery",
    "snowflake-sqlalchemy": "snowflake.sqlalchemy",
    "snowflake-connector-python": "snowflake.connector",
    "clickhouse-connect": "clickhouse_connect",
    "clickhouse-sqlalchemy": "clickhouse_sqlalchemy",
    "sqlalchemy-redshift": "sqlalchemy_redshift",
    "databricks-sql-connector": "databricks.sql",
    "databricks-sqlalchemy": "databricks.sqlalchemy",
    "sqlalchemy-trino": "sqlalchemy_trino",
    "presto-python-client": "prestodb",
    "redshift-connector": "redshift_connector",
    "clickhouse-driver": "clickhouse_driver",
}


_ALT_DRIVER_IMPORTS = {
    "PyMySQL": ("mysql.connector", "MySQLdb", "mariadb"),
    "oracledb": ("cx_Oracle",),
    "cx_Oracle": ("oracledb",),
    "psycopg": ("psycopg2",),
    "psycopg2-binary": ("psycopg", "redshift_connector"),
    "pymssql": ("pyodbc",),
    "clickhouse-connect": ("clickhouse_driver",),
}


def _is_package_available(package_name: str) -> bool:
    """Return True if an optional Python package is importable without importing it."""
    if package_name in sys.modules:
        return sys.modules[package_name] is not None
    try:
        return importlib.util.find_spec(package_name) is not None
    except (ImportError, ValueError):
        return False


class DatabaseConnector(ABC):
    """Abstract base class for database connectors."""

    @abstractmethod
    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """Get SQLAlchemy engine arguments specific to this database type."""
        pass

    @abstractmethod
    def test_connection_query(self) -> str:
        """Get a simple query to test database connectivity."""
        pass

    @abstractmethod
    def get_introspection_config(self) -> Dict[str, Any]:
        """Get configuration for database introspection."""
        pass

    @abstractmethod
    def normalize_url(self, url: str) -> str:
        """Normalize the database URL for this connector."""
        pass

    @abstractmethod
    def get_required_packages(self) -> List[str]:
        """Get list of required packages for this database."""
        pass

    def create_custom_engine(
        self,
        url: str,
        config: Dict[str, Any],
        **kwargs: Any,
    ) -> Optional[Engine]:
        """Optionally create a custom Engine (e.g. for Delta Lake or file-based Lakehouse engines)."""
        return None


class PostgreSQLConnector(DatabaseConnector):
    """PostgreSQL database connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """Get PostgreSQL-specific engine arguments."""
        lower_url = url.lower()
        connect_timeout = config.get("connect_timeout", 10)
        if "+asyncpg" in lower_url:
            connect_args: Dict[str, Any] = {
                "timeout": connect_timeout,
                "server_settings": {
                    "statement_timeout": "300000",
                    "default_transaction_read_only": "on",
                },
            }
        elif "+pg8000" in lower_url:
            connect_args = {"timeout": connect_timeout}
        else:
            connect_args = {
                "connect_timeout": connect_timeout,
                "options": "-c default_transaction_read_only=on -c statement_timeout=300000",  # 5 minutes
            }

        return {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 10),
            "max_overflow": config.get("max_overflow", 20),
            "pool_timeout": config.get("pool_timeout", 30),
            "pool_recycle": config.get("pool_recycle", 3600),
            "pool_pre_ping": config.get("pool_pre_ping", True),
            "echo": config.get("echo", False),
            "connect_args": connect_args,
        }

    def test_connection_query(self) -> str:
        return "SELECT version()"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": True,
            "supports_check_constraints": True,
            "supports_sequences": True,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        """Ensure proper PostgreSQL URL format."""
        if url.startswith("postgres://"):
            # Update deprecated postgres:// to postgresql://
            url = url.replace("postgres://", "postgresql://", 1)
        if url.startswith("postgresql://"):
            if not _is_package_available("psycopg2") and _is_package_available("psycopg"):
                url = url.replace("postgresql://", "postgresql+psycopg://", 1)
        return url

    def get_required_packages(self) -> List[str]:
        return ["psycopg[binary]", "psycopg2-binary"]


class MySQLConnector(DatabaseConnector):
    """MySQL and MariaDB database connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """Get MySQL/MariaDB-specific engine arguments tailored to the DBAPI driver."""
        lower_url = url.lower()
        timeout = config.get("connect_timeout", 10)

        if "+mysqlconnector" in lower_url:
            connect_args: Dict[str, Any] = {
                "connection_timeout": timeout,
                "autocommit": True,
                "charset": "utf8mb4",
            }
        elif "+mariadbconnector" in lower_url:
            connect_args = {
                "connect_timeout": timeout,
                "autocommit": True,
            }
        elif "+aiomysql" in lower_url or "+asyncmy" in lower_url:
            connect_args = {"connect_timeout": timeout}
        else:
            connect_args = {
                "connect_timeout": timeout,
                "autocommit": True,
                "charset": "utf8mb4",
            }

        if config.get("ssl_ca"):
            connect_args["ssl_ca"] = config["ssl_ca"]

        return {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 10),
            "max_overflow": config.get("max_overflow", 20),
            "pool_timeout": config.get("pool_timeout", 30),
            "pool_recycle": config.get("pool_recycle", 3600),
            "pool_pre_ping": config.get("pool_pre_ping", True),
            "echo": config.get("echo", False),
            "connect_args": connect_args,
        }

    def test_connection_query(self) -> str:
        return "SELECT VERSION()"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": True,
            "supports_check_constraints": True,
            "supports_sequences": False,  # MySQL 5.7+ limited; MariaDB 10.3+ supports sequences
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        """Ensure proper MySQL/MariaDB URL format using available installed drivers."""
        if url.startswith("mysql://"):
            if _is_package_available("pymysql"):
                driver = "pymysql"
            elif _is_package_available("mysql.connector"):
                driver = "mysqlconnector"
            elif _is_package_available("MySQLdb"):
                driver = "mysqldb"
            else:
                driver = "pymysql"
            return url.replace("mysql://", f"mysql+{driver}://", 1)

        if url.startswith("mariadb://"):
            if _is_package_available("mariadb"):
                driver = "mariadbconnector"
            elif _is_package_available("pymysql"):
                driver = "pymysql"
            elif _is_package_available("mysql.connector"):
                driver = "mysqlconnector"
            else:
                driver = "pymysql"
            return url.replace("mariadb://", f"mariadb+{driver}://", 1)

        return url

    def get_required_packages(self) -> List[str]:
        return ["PyMySQL"]


class SQLiteConnector(DatabaseConnector):
    """SQLite database connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """Get SQLite-specific engine arguments enforcing URI mode=ro for file databases."""
        from sqlalchemy.pool import NullPool
        from teshq.core.readonly import build_sqlite_readonly_creator, is_sqlite_memory_url

        is_memory = is_sqlite_memory_url(url)
        timeout = config.get("connect_timeout", 20)
        args: Dict[str, Any] = {
            "poolclass": StaticPool if is_memory else NullPool,
            "echo": config.get("echo", False),
        }
        if is_memory:
            args["connect_args"] = {
                "check_same_thread": False,
                "timeout": timeout,
            }
        else:
            args["creator"] = build_sqlite_readonly_creator(url, timeout=timeout)
        return args

    def test_connection_query(self) -> str:
        return "SELECT sqlite_version()"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,  # If enabled
            "supports_indexes": True,
            "supports_check_constraints": True,
            "supports_sequences": False,
            "information_schema_available": False,  # Uses pragma statements
        }

    def normalize_url(self, url: str) -> str:
        """Ensure proper SQLite URL format and recover missing leading '/' on POSIX paths."""
        if not url or not url.lower().startswith("sqlite") or ":memory:" in url:
            return url
        scheme, sep, rest = url.partition("://")
        if not sep or not rest.startswith("/") or rest.startswith("//"):
            return url
        rel_part = rest[1:]
        path_no_q = unquote(rel_part.split("?", 1)[0].split("#", 1)[0])
        if not path_no_q or path_no_q.startswith("/") or (len(path_no_q) >= 2 and path_no_q[1] == ":"):
            return url
        if not sys.platform.startswith("win") and not Path(path_no_q).exists() and Path("/" + path_no_q).exists():
            return f"{scheme}:////{rel_part}"
        return url

    @staticmethod
    def build_url(raw_input: str) -> str:
        """Build a normalized SQLite URL from a user-supplied file path or sqlite:// URL."""
        cleaned = (raw_input or "").strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
            cleaned = cleaned[1:-1].strip()
        if cleaned.lower().startswith("sqlite"):
            return SQLiteConnector().normalize_url(cleaned)
        if cleaned == ":memory:":
            return "sqlite:///:memory:"
        is_win_drive = len(cleaned) >= 2 and cleaned[1] == ":"
        if (
            not sys.platform.startswith("win")
            and cleaned
            and not cleaned.startswith("/")
            and not is_win_drive
            and not Path(cleaned).exists()
            and Path("/" + cleaned).exists()
        ):
            cleaned = "/" + cleaned
        return f"sqlite:///{cleaned}"

    @staticmethod
    def inspect_display_status(url: str, cwd: Optional[str] = None) -> Tuple[str, bool]:
        """Return (display_url, is_accessible) for status dashboards without opening the DB."""
        normalized = SQLiteConnector().normalize_url(url)
        db_path = make_url(normalized).database or ""
        if db_path == ":memory:":
            return "sqlite:///:memory:", True
        is_accessible = bool(db_path) and os.path.exists(db_path)
        base_cwd = cwd or os.getcwd()
        try:
            rel_path = os.path.relpath(db_path, base_cwd)
            display_path = rel_path if not rel_path.startswith("..") else os.path.basename(db_path)
        except Exception:
            display_path = os.path.basename(db_path) or db_path
        display_path = display_path.replace("\\", "/")
        return f"sqlite:///{display_path}", is_accessible

    def get_required_packages(self) -> List[str]:
        return []  # SQLite is built into Python


class OracleConnector(DatabaseConnector):
    """Oracle database connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """Get Oracle-specific engine arguments."""
        args: Dict[str, Any] = {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 10),
            "max_overflow": config.get("max_overflow", 20),
            "pool_timeout": config.get("pool_timeout", 30),
            "pool_recycle": config.get("pool_recycle", 3600),
            "pool_pre_ping": config.get("pool_pre_ping", True),
            "echo": config.get("echo", False),
        }
        if "+oracledb" in url.lower():
            args["connect_args"] = {"tcp_connect_timeout": config.get("connect_timeout", 10)}
        return args

    def test_connection_query(self) -> str:
        return "SELECT 1 FROM DUAL"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": True,
            "supports_check_constraints": True,
            "supports_sequences": True,
            "information_schema_available": False,  # Uses Oracle data dictionary
        }

    def normalize_url(self, url: str) -> str:
        """Ensure proper Oracle URL format, preferring modern python-oracledb."""
        if url.startswith("oracle://"):
            driver = "oracledb"
            if not _is_package_available("oracledb") and _is_package_available("cx_Oracle"):
                driver = "cx_oracle"
            url = url.replace("oracle://", f"oracle+{driver}://", 1)
        return url

    def get_required_packages(self) -> List[str]:
        return ["oracledb", "cx_Oracle"]


class CassandraConnector(DatabaseConnector):
    """Cassandra database connector (via SQLAlchemy CQL)."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """Get Cassandra-specific engine arguments."""
        return {
            "echo": config.get("echo", False),
            "connect_args": {
                "timeout": config.get("connect_timeout", 10),
            }
        }

    def test_connection_query(self) -> str:
        return "SELECT release_version FROM system.local"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": True,  # Secondary indexes
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": False,  # Uses Cassandra system tables
        }

    def normalize_url(self, url: str) -> str:
        """Ensure proper Cassandra URL format."""
        if url.startswith("cassandra://"):
            url = url.replace("cassandra://", "cassandra+cqlalchemy://", 1)
        return url

    def get_required_packages(self) -> List[str]:
        return ["cassandra-driver", "cqlalchemy"]


class BigQueryConnector(DatabaseConnector):
    """Google BigQuery connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool
        return {
            "poolclass": NullPool,
            "echo": config.get("echo", False),
        }

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["sqlalchemy-bigquery", "google-cloud-bigquery"]


class SnowflakeConnector(DatabaseConnector):
    """Snowflake data warehouse connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool
        timeout = config.get("connect_timeout", 10)
        return {
            "poolclass": NullPool,
            "echo": config.get("echo", False),
            "connect_args": {
                "client_session_keep_alive": True,
                "login_timeout": timeout,
                "network_timeout": max(timeout, 30),
            },
        }

    def test_connection_query(self) -> str:
        return "SELECT CURRENT_VERSION()"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": True,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["snowflake-sqlalchemy", "snowflake-connector-python"]


class DuckDBConnector(DatabaseConnector):
    """DuckDB embedded analytical database connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool
        lowered = (url or "").lower()
        args: Dict[str, Any] = {
            "poolclass": NullPool,
            "echo": config.get("echo", False),
        }
        is_motherduck = "md:" in lowered or "motherduck" in lowered
        if ":memory:" not in lowered and not is_motherduck:
            args["connect_args"] = {"read_only": True}
        return args

    def test_connection_query(self) -> str:
        return "SELECT version()"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": True,
            "supports_check_constraints": True,
            "supports_sequences": True,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["duckdb-engine", "duckdb"]


class ClickHouseConnector(DatabaseConnector):
    """ClickHouse analytical database connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import QueuePool
        timeout = config.get("connect_timeout", 10)
        lowered = (url or "").lower()
        if "+connect" in lowered or "+http" in lowered:
            connect_args: Dict[str, Any] = {
                "connect_timeout": timeout,
                "settings": {"readonly": 1},
            }
        else:
            connect_args = {"connect_timeout": timeout}
        return {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 5),
            "pool_timeout": config.get("pool_timeout", 30),
            "echo": config.get("echo", False),
            "connect_args": connect_args,
        }

    def test_connection_query(self) -> str:
        return "SELECT version()"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        if url.startswith("clickhouse://"):
            try:
                port = make_url(url).port
            except Exception:
                port = None
            is_http_port = port in (8123, 8443)
            prefer_connect = is_http_port or (
                port != 9000
                and _is_package_available("clickhouse_connect")
                and not _is_package_available("clickhouse_driver")
            )
            driver = "connect" if prefer_connect else "native"
            url = url.replace("clickhouse://", f"clickhouse+{driver}://", 1)
        return url

    def get_required_packages(self) -> List[str]:
        return ["clickhouse-connect", "clickhouse-sqlalchemy"]


class RedshiftConnector(DatabaseConnector):
    """Amazon Redshift connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        connect_timeout = config.get("connect_timeout", 10)
        if "+redshift_connector" in url.lower():
            connect_args = {"timeout": connect_timeout}
        else:
            connect_args = {"connect_timeout": connect_timeout}
        return {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 10),
            "max_overflow": config.get("max_overflow", 20),
            "pool_timeout": config.get("pool_timeout", 30),
            "pool_pre_ping": config.get("pool_pre_ping", True),
            "echo": config.get("echo", False),
            "connect_args": connect_args,
        }

    def test_connection_query(self) -> str:
        return "SELECT version()"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        if url.startswith("redshift://"):
            driver = (
                "redshift_connector"
                if not _is_package_available("psycopg2") and _is_package_available("redshift_connector")
                else "psycopg2"
            )
            url = url.replace("redshift://", f"redshift+{driver}://", 1)
        return url

    def get_required_packages(self) -> List[str]:
        return ["sqlalchemy-redshift", "psycopg2-binary"]


class DatabricksConnector(DatabaseConnector):
    """Databricks SQL connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import QueuePool
        return {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 5),
            "pool_timeout": config.get("pool_timeout", 30),
            "pool_recycle": config.get("pool_recycle", 1800),
            "pool_pre_ping": config.get("pool_pre_ping", True),
            "echo": config.get("echo", False),
            "connect_args": {
                "_socket_timeout": config.get("connect_timeout", 30),
            },
        }

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["databricks-sql-connector", "databricks-sqlalchemy"]


class MSSQLConnector(DatabaseConnector):
    """Microsoft SQL Server connector (via pymssql)."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        timeout = config.get("connect_timeout", 10)
        if "+pyodbc" in (url or "").lower():
            connect_args: Dict[str, Any] = {"timeout": timeout}
        else:
            connect_args = {"login_timeout": timeout, "timeout": config.get("query_timeout", 300)}
        return {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 10),
            "max_overflow": config.get("max_overflow", 20),
            "pool_timeout": config.get("pool_timeout", 30),
            "pool_pre_ping": config.get("pool_pre_ping", True),
            "echo": config.get("echo", False),
            "connect_args": connect_args,
        }

    def test_connection_query(self) -> str:
        return "SELECT @@VERSION"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": True,
            "supports_check_constraints": True,
            "supports_sequences": True,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        """Ensure proper MSSQL URL format (prefer pymssql, falling back to pyodbc if installed)."""
        driver = (
            "pyodbc"
            if not _is_package_available("pymssql") and _is_package_available("pyodbc")
            else "pymssql"
        )
        if url.startswith("mssql://"):
            url = url.replace("mssql://", f"mssql+{driver}://", 1)
        elif url.startswith("sqlserver://"):
            url = url.replace("sqlserver://", f"mssql+{driver}://", 1)
        return url

    def get_required_packages(self) -> List[str]:
        return ["pymssql"]


class TrinoConnector(DatabaseConnector):
    """Trino distributed query engine connector for data lakehouses and federated warehouses."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import QueuePool
        return {
            "poolclass": QueuePool,
            "pool_size": config.get("pool_size", 5),
            "max_overflow": config.get("max_overflow", 10),
            "pool_timeout": config.get("pool_timeout", 30),
            "pool_pre_ping": config.get("pool_pre_ping", True),
            "echo": config.get("echo", False),
            "connect_args": {
                "request_timeout": config.get("connect_timeout", 30),
            },
        }

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["trino", "sqlalchemy-trino"]


class PrestoConnector(DatabaseConnector):
    """Presto distributed SQL query engine connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool
        return {
            "poolclass": NullPool,
            "echo": config.get("echo", False),
        }

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["pyhive", "presto-python-client"]


class AthenaConnector(DatabaseConnector):
    """Amazon Athena lakehouse query engine connector."""

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool
        return {
            "poolclass": NullPool,
            "echo": config.get("echo", False),
        }

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        if url.startswith("athena://"):
            url = url.replace("athena://", "awsathena+rest://", 1)
        return url

    def get_required_packages(self) -> List[str]:
        return ["PyAthena"]


def _sanitize_view_identifier(raw_name: str, fallback: str) -> str:
    """Normalize a filesystem or cloud segment into a safe SQL view identifier."""
    import re

    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", raw_name)
    return cleaned or fallback


def _load_duckdb_extension(dbapi_con: Any, extension: str) -> bool:
    """Load (and lazily install if missing) a DuckDB extension on an active DBAPI connection."""
    try:
        dbapi_con.execute(f"LOAD {extension};")
        return True
    except Exception:
        try:
            dbapi_con.execute(f"INSTALL {extension}; LOAD {extension};")
            return True
        except Exception:
            return False


def _discover_delta_tables(raw_path: str, is_cloud: bool) -> Dict[str, str]:
    """Resolve Delta table name -> path mappings for cloud or local directories."""
    if is_cloud:
        tbl_name = _sanitize_view_identifier(raw_path.rstrip("/").split("/")[-1], "delta_table")
        return {tbl_name: raw_path}

    delta_tables: Dict[str, str] = {}
    root = Path(raw_path).resolve()
    if (root / "_delta_log").exists():
        delta_tables[_sanitize_view_identifier(root.name, "delta_table")] = str(root)
        return delta_tables

    if root.is_dir():
        for sub in root.iterdir():
            if sub.is_dir() and (sub / "_delta_log").exists():
                delta_tables[_sanitize_view_identifier(sub.name, "delta_table")] = str(sub.resolve())

    if not delta_tables:
        delta_tables[_sanitize_view_identifier(root.name, "delta_table")] = str(root)
    return delta_tables


def _discover_parquet_tables(raw_path: str, is_cloud: bool) -> Dict[str, str]:
    """Resolve Parquet dataset view name -> path/glob mappings for cloud or local paths."""
    if is_cloud:
        tbl_name = _sanitize_view_identifier(raw_path.rstrip("/").split("/")[-1], "lakehouse_data")
        return {tbl_name: raw_path}

    parquet_tables: Dict[str, str] = {}
    root = Path(raw_path).resolve()
    if root.is_file() or raw_path.endswith(".parquet"):
        parquet_tables[_sanitize_view_identifier(root.stem, "dataset")] = str(root)
        return parquet_tables

    if root.is_dir():
        for item in root.glob("*.parquet"):
            parquet_tables[_sanitize_view_identifier(item.stem, "dataset")] = str(item.resolve())
        for sub in root.iterdir():
            if sub.is_dir() and any(sub.glob("*.parquet")):
                parquet_tables[_sanitize_view_identifier(sub.name, "dataset")] = str((sub / "*.parquet").resolve())

    if not parquet_tables:
        parquet_tables[_sanitize_view_identifier(root.name, "lakehouse_data")] = str(root)
    return parquet_tables


def _register_deltalake_arrow_dataset(dbapi_con: Any, tbl_name: str, tbl_path: str) -> bool:
    """Mount a Delta Lake table via Python `deltalake` PyArrow dataset registration."""
    if not _is_package_available("deltalake"):
        return False
    try:
        delta_table_cls = getattr(importlib.import_module("deltalake"), "DeltaTable")
        arrow_ds = delta_table_cls(tbl_path).to_pyarrow_dataset()
        if hasattr(dbapi_con, "register"):
            dbapi_con.register(tbl_name, arrow_ds)
            return True
        if hasattr(dbapi_con, "cursor"):
            dbapi_con.cursor().register(tbl_name, arrow_ds)
            return True
    except Exception:
        return False
    return False


def _parse_storage_lake_path(url: str, prefixes: Tuple[str, ...]) -> str:
    """Extract filesystem or cloud path from a lakehouse URI without corrupting ./ or Windows drives."""
    raw = url
    for prefix in prefixes:
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            if prefix.endswith("///"):
                is_rel = raw.startswith(("./", "../"))
                is_win_drive = len(raw) >= 2 and raw[1] == ":"
                if raw and not raw.startswith("/") and not is_rel and not is_win_drive:
                    raw = "/" + raw
            break
    return raw


def _mount_delta_table(dbapi_con: Any, tbl_name: str, tbl_path: str, has_delta_ext: bool) -> bool:
    """Mount a Delta table into DuckDB using delta_scan, deltalake Python API, or read_parquet fallback."""
    quoted_tbl = f'"{tbl_name.replace(chr(34), chr(34) * 2)}"'
    escaped_path = str(tbl_path).replace("'", "''")

    if has_delta_ext:
        try:
            dbapi_con.execute(f"CREATE OR REPLACE VIEW {quoted_tbl} AS SELECT * FROM delta_scan('{escaped_path}')")
            return True
        except Exception:
            pass

    if _register_deltalake_arrow_dataset(dbapi_con, tbl_name, tbl_path):
        return True

    try:
        p_glob = os.path.join(tbl_path, "*.parquet").replace("'", "''")
        dbapi_con.execute(f"CREATE OR REPLACE VIEW {quoted_tbl} AS SELECT * FROM read_parquet('{p_glob}')")
        return True
    except Exception as exc:
        logger.warning(f"Could not mount Delta table '{tbl_name}' from {tbl_path}: {exc}")
        return False


class DeltaLakeConnector(DatabaseConnector):
    """Delta Lake table and lakehouse connector.

    Mounts Delta Lake tables (local directories or cloud object storage)
    into a high-performance in-memory DuckDB query engine, enabling full SQL
    queries, schema introspection, and LLM query generation over Delta tables.
    """

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool
        return {
            "poolclass": NullPool,
            "echo": config.get("echo", False),
        }

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["duckdb", "deltalake"]

    @staticmethod
    def _parse_lake_path(url: str) -> str:
        return _parse_storage_lake_path(url, ("deltalake:///", "delta:///", "deltalake://", "delta://"))

    def create_custom_engine(
        self,
        url: str,
        config: Dict[str, Any],
        **kwargs: Any,
    ) -> Optional[Engine]:
        from sqlalchemy import create_engine as _sqla_create_engine, event

        raw_path = self._parse_lake_path(url)
        is_cloud = raw_path.startswith(("s3://", "gcs://", "http://", "https://", "abfss://", "azure://"))
        delta_tables = _discover_delta_tables(raw_path, is_cloud)
        eng = _sqla_create_engine("duckdb:///:memory:", poolclass=StaticPool, echo=config.get("echo", False))

        @event.listens_for(eng, "connect")
        def _setup_delta(dbapi_con, rec):
            from teshq.core.readonly import readonly_internal_bypass

            with readonly_internal_bypass():
                has_delta_ext = _load_duckdb_extension(dbapi_con, "delta")
                if is_cloud:
                    _load_duckdb_extension(dbapi_con, "httpfs")
                for tbl_name, tbl_path in delta_tables.items():
                    _mount_delta_table(dbapi_con, tbl_name, tbl_path, has_delta_ext)

        return eng


class LakehouseConnector(DatabaseConnector):
    """Data lakehouse connector for Parquet datasets and directories.

    Mounts Parquet datasets and directories into DuckDB as relational views
    for instant schema reflection, querying, and AI SQL generation.
    """

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool
        return {
            "poolclass": NullPool,
            "echo": config.get("echo", False),
        }

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": False,
            "supports_indexes": False,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": True,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return ["duckdb", "pyarrow"]

    @staticmethod
    def _parse_path(url: str) -> str:
        return _parse_storage_lake_path(url, ("lakehouse:///", "parquet:///", "lakehouse://", "parquet://"))

    def create_custom_engine(
        self,
        url: str,
        config: Dict[str, Any],
        **kwargs: Any,
    ) -> Optional[Engine]:
        from sqlalchemy import create_engine as _sqla_create_engine, event

        raw_path = self._parse_path(url)
        is_cloud = raw_path.startswith(("s3://", "gcs://", "http://", "https://", "abfss://"))
        parquet_tables = _discover_parquet_tables(raw_path, is_cloud)
        eng = _sqla_create_engine("duckdb:///:memory:", poolclass=StaticPool, echo=config.get("echo", False))

        @event.listens_for(eng, "connect")
        def _setup_parquet(dbapi_con, rec):
            from teshq.core.readonly import readonly_internal_bypass

            with readonly_internal_bypass():
                if is_cloud:
                    _load_duckdb_extension(dbapi_con, "httpfs")
                for tbl_name, tbl_path in parquet_tables.items():
                    quoted_tbl = f'"{tbl_name.replace(chr(34), chr(34) * 2)}"'
                    escaped_path = str(tbl_path).replace("'", "''")
                    try:
                        dbapi_con.execute(
                            f"CREATE OR REPLACE VIEW {quoted_tbl} AS SELECT * FROM read_parquet('{escaped_path}')"
                        )
                    except Exception as exc:
                        logger.warning(f"Could not mount parquet view for {tbl_name} from {tbl_path}: {exc}")

        return eng


class GenericSQLAlchemyConnector(DatabaseConnector):
    """Fallback connector for any SQLAlchemy-supported database.

    Provides sensible defaults (QueuePool, standard timeouts, SELECT 1 health check)
    for databases that don't have a specialized connector registered. This allows
    BigQuery, Snowflake, DuckDB, Redshift, ClickHouse, CockroachDB, etc. to work
    out of the box as long as the user has the appropriate SQLAlchemy dialect driver
    installed (e.g. ``pip install sqlalchemy-bigquery``).
    """

    def get_engine_args(self, url: str, config: Dict[str, Any]) -> Dict[str, Any]:
        from sqlalchemy.pool import NullPool, StaticPool
        is_embedded = ":memory:" in url or "sqlite" in url or "duckdb" in url
        pool_cls = StaticPool if ":memory:" in url else (NullPool if is_embedded else QueuePool)
        args: Dict[str, Any] = {
            "echo": config.get("echo", False),
        }
        if pool_cls == QueuePool:
            args.update({
                "poolclass": QueuePool,
                "pool_size": config.get("pool_size", 5),
                "max_overflow": config.get("max_overflow", 10),
                "pool_timeout": config.get("pool_timeout", 30),
                "pool_recycle": config.get("pool_recycle", 3600),
                "pool_pre_ping": config.get("pool_pre_ping", True),
            })
        else:
            args["poolclass"] = pool_cls
            if "sqlite" in url:
                args["connect_args"] = {"check_same_thread": False}
        return args

    def test_connection_query(self) -> str:
        return "SELECT 1"

    def get_introspection_config(self) -> Dict[str, Any]:
        return {
            "supports_foreign_keys": True,
            "supports_indexes": True,
            "supports_check_constraints": False,
            "supports_sequences": False,
            "information_schema_available": False,
        }

    def normalize_url(self, url: str) -> str:
        return url

    def get_required_packages(self) -> List[str]:
        return []


class UnifiedDatabaseConnector:
    """
    Unified interface for connecting to various database systems.

    Provides a consistent API while handling database-specific configurations,
    optimizations, and error handling.
    """

    # Registry of supported database connectors (ordered by analytical relevance)
    _connectors = {
        # Tier 1: Cloud Data Warehouses
        "bigquery": BigQueryConnector(),
        "snowflake": SnowflakeConnector(),
        "databricks": DatabricksConnector(),
        "redshift": RedshiftConnector(),
        "trino": TrinoConnector(),
        "presto": PrestoConnector(),
        "athena": AthenaConnector(),

        # Tier 2: Lakehouses, Lakebases & OLAP
        "delta": DeltaLakeConnector(),
        "deltalake": DeltaLakeConnector(),
        "lakehouse": LakehouseConnector(),
        "parquet": LakehouseConnector(),
        "duckdb": DuckDBConnector(),
        "clickhouse": ClickHouseConnector(),

        # Tier 3: Operational RDBMS
        "postgresql": PostgreSQLConnector(),
        "postgres": PostgreSQLConnector(),  # Alias
        "mysql": MySQLConnector(),
        "mariadb": MySQLConnector(),        # Alias
        "mssql": MSSQLConnector(),
        "sqlserver": MSSQLConnector(),      # Alias
        "oracle": OracleConnector(),

        # Tier 4: Local development & NoSQL
        "sqlite": SQLiteConnector(),
        "cassandra": CassandraConnector(),
    }

    @classmethod
    def get_categorized_connectors(cls) -> Dict[str, List[str]]:
        """Get supported databases grouped by category."""
        return {
            "Cloud Data Warehouses": ["bigquery", "snowflake", "databricks", "redshift", "trino", "presto", "athena"],
            "Lakehouses & Lakebases": ["delta", "lakehouse", "duckdb", "clickhouse"],
            "Relational Databases": ["postgresql", "mysql", "mssql", "oracle", "sqlite"],
            "NoSQL & Specialized": ["cassandra"],
        }

    @classmethod
    def get_supported_databases(cls) -> List[str]:
        """Get list of supported database types."""
        return list(cls._connectors.keys())

    @classmethod
    def detect_database_type(cls, url: str) -> str:
        """Detect database type from URL for any SQLAlchemy database."""
        try:
            from sqlalchemy.engine import make_url
            scheme = make_url(url).get_backend_name().lower()
        except Exception:
            if "://" in url:
                scheme = url.split("://")[0].lower().split("+")[0]
            else:
                scheme = urlparse(url).scheme.lower().split("+")[0]

        # Handle aliases
        if scheme in ("postgres", "cockroachdb"):
            scheme = "postgresql"
        elif scheme in ("sqlserver", "mssql"):
            scheme = "mssql"
        elif scheme == "mariadb":
            scheme = "mysql"
        elif scheme in ("delta", "deltalake"):
            scheme = "delta"
        elif scheme in ("lakehouse", "parquet"):
            scheme = "lakehouse"
        elif scheme in ("awsathena", "athena"):
            scheme = "athena"

        return scheme

    @classmethod
    def get_connector(cls, url: str) -> DatabaseConnector:
        """Get appropriate connector for database URL.

        Returns the optimized connector for known database types, or a
        GenericSQLAlchemyConnector for any unknown database — allowing
        SQLAlchemy-supported databases to work out of the box.
        """
        db_type = cls.detect_database_type(url)

        if db_type not in cls._connectors:
            logger.info(
                f"No optimized connector for '{db_type}' — using generic SQLAlchemy defaults. "
                f"Install the appropriate SQLAlchemy dialect driver for full support."
            )
            return GenericSQLAlchemyConnector()

        return cls._connectors[db_type]

    @classmethod
    def create_engine(
        cls,
        url: str,
        config: Optional[Dict[str, Any]] = None,
        **kwargs
    ) -> Engine:
        """
        Create a SQLAlchemy engine with database-specific optimizations.

        Args:
            url: Database connection URL
            config: Configuration dictionary
            **kwargs: Additional engine arguments

        Returns:
            Configured SQLAlchemy engine

        Raises:
            ValueError: If database type is not supported
            ImportError: If required database driver is not installed
        """
        from teshq.core.readonly import enforce_engine_readonly

        config = config or {}
        connector = cls.get_connector(url)
        db_type = cls.detect_database_type(url)

        # Check for custom engine provider (e.g. Delta Lake, Parquet Lakehouse)
        custom_engine = connector.create_custom_engine(url, config, **kwargs)
        if custom_engine is not None:
            logger.info(
                "Creating specialized data engine",
                database_type=db_type,
            )
            return enforce_engine_readonly(custom_engine, url)

        # Check for required packages
        required_packages = connector.get_required_packages()
        for package in required_packages:
            base_pkg = package.split("[", 1)[0]
            import_name = _PKG_IMPORT_NAMES.get(base_pkg, base_pkg.replace("-", "_"))
            alternatives = _ALT_DRIVER_IMPORTS.get(base_pkg, ())
            if not _is_package_available(import_name) and not any(
                _is_package_available(alt) for alt in alternatives
            ):
                logger.warning(
                    f"Optional database driver not installed: {package}. "
                    f"Install with: pip install {package}"
                )

        # Normalize URL
        normalized_url = connector.normalize_url(url)

        # Get database-specific engine arguments
        engine_args = connector.get_engine_args(normalized_url, config)

        # Merge with any additional kwargs
        engine_args.update(kwargs)

        logger.info(
            "Creating database engine",
            database_type=db_type,
            pool_class=engine_args.get("poolclass", "default").__name__ if engine_args.get("poolclass") else "default"
        )

        engine = create_engine(normalized_url, **engine_args)
        return enforce_engine_readonly(
            engine,
            normalized_url,
            apply_sqlite_pragmas=(db_type == "sqlite"),
        )

    @staticmethod
    def _execute_probe_query(conn: Any, primary_query: str) -> Any:
        """Execute primary connection probe query with dialect-agnostic fallbacks."""
        candidates = (primary_query, "SELECT 1 FROM DUAL", "SELECT 1", "SELECT version()", "SELECT sqlite_version()")
        last_exc: Optional[Exception] = None
        for sql in candidates:
            try:
                return conn.execute(text(sql)).fetchone()
            except Exception as exc:
                last_exc = exc
                try:
                    conn.rollback()
                except Exception:
                    pass
        if last_exc is not None:
            raise last_exc
        return None

    @classmethod
    def test_connection(cls, url: str, config: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
        """
        Test database connectivity.

        Args:
            url: Database connection URL
            config: Configuration dictionary

        Returns:
            Tuple of (success: bool, message: str)
        """
        engine = None
        try:
            connector = cls.get_connector(url)
            engine = cls.create_engine(url, config)

            with engine.connect() as conn:
                version_info = cls._execute_probe_query(conn, connector.test_connection_query())

            return True, f"Connection successful. Database version: {version_info[0] if version_info else 'Unknown'}"

        except ValueError as e:
            return False, f"Configuration error: {e}"
        except ImportError as e:
            return False, f"Missing database driver: {e}"
        except SQLAlchemyError as e:
            return False, f"Database connection failed: {e}"
        except Exception as e:
            return False, f"Unexpected error: {e}"
        finally:
            if engine is not None:
                try:
                    engine.dispose()
                except Exception:
                    pass

    @classmethod
    def get_introspection_capabilities(cls, url: str) -> Dict[str, Any]:
        """Get introspection capabilities for the database type."""
        connector = cls.get_connector(url)
        return connector.get_introspection_config()

    @classmethod
    def get_database_info(cls, url: str) -> Dict[str, Any]:
        """Get comprehensive information about the database and connection."""
        try:
            db_type = cls.detect_database_type(url)
            connector = cls.get_connector(url)

            return {
                "database_type": db_type,
                "supported": True,
                "required_packages": connector.get_required_packages(),
                "introspection_capabilities": connector.get_introspection_config(),
                "normalized_url": connector.normalize_url(url),
            }
        except ValueError:
            return {
                "database_type": cls.detect_database_type(url),
                "supported": False,
                "error": "Database type not supported",
                "supported_types": cls.get_supported_databases(),
            }
