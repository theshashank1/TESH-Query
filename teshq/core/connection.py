"""
Database connection pooling and timeout management for production workloads.

Provides connection pooling, timeout configuration, and resource management
to ensure reliable database operations under production conditions.
"""

import atexit
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import QueuePool, StaticPool


from teshq.config.paths import CONNECTIONS_FILE, ensure_teshq_dir
from teshq.core.connectors import UnifiedDatabaseConnector
from teshq.core.dialect import detect_dialect
from teshq.utils.logging import log_operation, logger, metrics
from teshq.core.retry import retry_database_operation


_SENSITIVE_QUERY_KEYS = frozenset({
    "password", "pwd", "pass", "secret", "token", "access_token",
    "auth_token", "api_key", "apikey", "client_secret", "private_key",
    "private_key_passphrase", "passphrase", "pat", "credentials", "key",
})


def _has_env_placeholder(url: str) -> bool:
    """Return True if *url* already references an explicit ${ENV_VAR} template."""
    return bool(re.search(r"\$\{[A-Za-z0-9_]+(?::-[^}]*)?\}", url or ""))


def _connection_secret_key(name: str) -> str:
    """Build the environment variable key used to store a named connection's secret URL."""
    return f"TESHQ_DB_{name.upper().replace('-', '_')}_URL"


def _dispose_matching_engines(engines: Dict[str, Engine], name: str, db_url: Optional[str] = None) -> None:
    """Dispose and remove cached SQLAlchemy engines belonging to *name* (or *db_url*)."""
    to_dispose = [
        k for k in list(engines.keys())
        if k.startswith(f"{name}:") or k == name or (db_url and k == db_url)
    ]
    for k in to_dispose:
        try:
            engines[k].dispose()
            logger.info("Disposed engine for connection", engine_name=name)
        except Exception as e:
            logger.warning("Error disposing engine", error=str(e), engine_name=name)
        engines.pop(k, None)


def _coerce_dialect(raw_dialect: Any, resolved_url: str) -> Any:
    """Normalize a serialized dialect name or URL to SQLDialect when possible."""
    from teshq.core.dialect import SQLDialect

    if isinstance(raw_dialect, SQLDialect):
        return raw_dialect
    if isinstance(raw_dialect, str) and raw_dialect.strip():
        candidate = raw_dialect.strip()
        for member in SQLDialect:
            if member.value.lower() == candidate.lower() or member.name.lower() == candidate.lower():
                return member
    return detect_dialect(resolved_url)


def _has_sensitive_credentials(url_obj: Any) -> bool:
    """Return True when a parsed URL contains a password or sensitive query credential."""
    if getattr(url_obj, "password", None):
        return True
    query = getattr(url_obj, "query", None) or {}
    return any(str(k).lower() in _SENSITIVE_QUERY_KEYS for k in query)


def _atomic_write_yaml(dest: Path, content: str) -> None:
    """Write *content* atomically to *dest* with 0o600 permissions, cleaning temp files on failure."""
    temp_file = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    try:
        temp_file.write_text(content, encoding="utf-8")
        try:
            os.chmod(temp_file, 0o600)
        except Exception:
            pass
        os.replace(temp_file, dest)
    except Exception:
        if temp_file.exists():
            try:
                temp_file.unlink()
            except OSError:
                pass
        raise


def _resolve_sqlite_url_if_needed(url: str) -> str:
    """Recover missing sqlite:// scheme or leading POSIX slash on SQLite paths cleanly."""
    clean = (url or "").strip()
    if clean.lower().startswith("sqlite"):
        from teshq.core.connectors import SQLiteConnector
        return SQLiteConnector().normalize_url(clean)
    if "://" not in clean and (
        clean == ":memory:"
        or clean.lower().endswith((".db", ".sqlite", ".sqlite3"))
        or os.path.exists(clean)
        or (not sys.platform.startswith("win") and os.path.exists("/" + clean.lstrip("/")))
    ):
        from teshq.core.connectors import SQLiteConnector
        return SQLiteConnector.build_url(clean)
    return url


def mask_database_url(url_or_text: str) -> str:
    """Mask passwords, tokens, and sensitive query parameters in URLs or log text."""
    if not url_or_text:
        return ""
    try:
        u = make_url(url_or_text)
        has_sensitive_query = False
        if u.query:
            masked_q = {}
            for k, v in u.query.items():
                if k.lower() in _SENSITIVE_QUERY_KEYS:
                    masked_q[k] = "***"
                    has_sensitive_query = True
                else:
                    masked_q[k] = v
            if has_sensitive_query:
                u = u.set(query=masked_q)
        rendered = u.render_as_string(hide_password=True)
        if has_sensitive_query:
            rendered = rendered.replace("=%2A%2A%2A", "=***")
        return rendered
    except Exception:
        pass
    # Fallback regex masking for passwords in URI format user:password@host
    res = re.sub(r":([^:@/ \t\n\r]+)@(\[?[a-zA-Z0-9_.:-]+\]?)", r":***@\2", url_or_text)
    # Regex masking for query params and key-value connection strings like password=..., token=...
    res = re.sub(
        r"(?i)([?&;\s,]|\b)(password|pwd|secret|token|access_token|auth_token|api[_-]?key|"
        r"client_secret|private_key|passphrase|pat)\s*([=:])\s*['\"]?[^'\"\s&;,)>\]]+['\"]?",
        r"\1\2\3***",
        res,
    )
    # Regex masking for Bearer tokens and Databricks PAT prefixes in free-form error traces
    res = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1***", res)
    res = re.sub(r"\bdapi[0-9a-fA-F]{16,}\b", "***", res)
    return res


def expand_connection_url(url: str) -> str:
    """Resolve environment variables like ${DB_PASSWORD} or ${DB_HOST:-localhost} in a database URL."""
    if not url:
        return ""

    def replace_var(match: re.Match) -> str:
        var_name = match.group(1) or match.group(3)
        default_val = match.group(2) if match.group(2) is not None else ""
        val = os.environ.get(var_name)
        if val is None:
            try:
                from teshq.config.secrets import load_secrets
                secrets = load_secrets()
                val = secrets.get(var_name)
            except Exception:
                val = None
        if val is None or val == "":
            return default_val
        return val

    return re.sub(r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}|\$([A-Za-z0-9_]+)", replace_var, url)


class ConnectionDict(dict):
    """Dictionary representing connection metadata with attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(f"'ConnectionDict' object has no attribute '{name}'")

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


@dataclass
class DatabaseConnection:
    """Represents a named database connection configuration."""

    name: str
    db_url: str  # fully resolved URL
    dialect: str
    is_default: bool = False
    description: str = ""
    created_at: float = field(default_factory=time.time)
    raw_url: str = ""  # original unresolved URL (may contain ${VAR})

    @property
    def masked_url(self) -> str:
        return mask_database_url(self.db_url)

    def to_dict(self, mask_secret: bool = True) -> Dict[str, Any]:
        raw_val = self.raw_url or self.db_url
        target_url = self.masked_url if mask_secret else self.db_url
        safe_raw = mask_database_url(raw_val) if mask_secret else raw_val
        return ConnectionDict({
            "name": self.name,
            "url": target_url,
            "db_url": target_url,
            "masked_url": self.masked_url,
            "raw_url": safe_raw,
            "dialect": self.dialect,
            "is_default": self.is_default,
            "description": self.description,
            "created_at": self.created_at,
        })

    def __repr__(self) -> str:
        return (
            f"DatabaseConnection(name='{self.name}', dialect='{self.dialect}', "
            f"db_url='{self.masked_url}', is_default={self.is_default})"
        )


class ConnectionConfig:
    """Configuration for database connections and pooling."""

    def __init__(
        self,
        pool_size: int = 10,
        max_overflow: int = 20,
        pool_timeout: int = 30,
        pool_recycle: int = 3600,  # 1 hour
        connect_timeout: int = 10,
        query_timeout: int = 300,  # 5 minutes
        pool_pre_ping: bool = True,
        echo: bool = False,
    ):
        self.pool_size = pool_size
        self.max_overflow = max_overflow
        self.pool_timeout = pool_timeout
        self.pool_recycle = pool_recycle
        self.connect_timeout = connect_timeout
        self.query_timeout = query_timeout
        self.pool_pre_ping = pool_pre_ping
        self.echo = echo


class ConnectionManager:
    """Manages database connections with pooling, named connections, and timeout configuration."""

    def __init__(self, config: Optional[ConnectionConfig] = None, auto_load: bool = True):
        self.config = config or ConnectionConfig()
        self._lock = threading.RLock()
        self._engines: Dict[str, Engine] = {}
        self._connections: Dict[str, DatabaseConnection] = {}
        self._default_connection_name: Optional[str] = None
        if auto_load:
            self._load_saved_connections()

    @staticmethod
    def _record_pool_checkout(dbapi_connection, connection_proxy, engine_name: str) -> None:
        """Record checkout metrics safely without propagating pool state errors."""
        metrics.increment_counter("db_checkouts_total", tags={"engine": engine_name})
        if dbapi_connection is None:
            return
        try:
            pool = connection_proxy._pool
            metrics.set_gauge("db_pool_connections", pool.size(), tags={"engine": engine_name})
            metrics.set_gauge("db_pool_checkedout", pool.checkedout(), tags={"engine": engine_name})
        except Exception:
            pass  # Never crash the CLI due to metrics

    @staticmethod
    def _record_pool_checkin(dbapi_connection, connection_record, engine_name: str) -> None:
        """Record checkin metrics safely without propagating pool state errors."""
        if dbapi_connection is None:
            return
        try:
            pool = connection_record._pool
            metrics.set_gauge("db_pool_checkedin", pool.checkedin(), tags={"engine": engine_name})
        except Exception:
            pass  # Never crash the CLI due to metrics

    def _setup_metrics_listeners(self, engine: Engine, engine_name: str):
        """Set up event listeners for metrics for a given engine's pool."""
        if getattr(engine, "_metrics_listeners_installed", False):
            return

        @event.listens_for(engine.pool, "connect")
        def connect(dbapi_connection, connection_record):
            metrics.increment_counter("db_connections_total", tags={"engine": engine_name})

        @event.listens_for(engine.pool, "checkout")
        def checkout(dbapi_connection, connection_record, connection_proxy):
            self._record_pool_checkout(dbapi_connection, connection_proxy, engine_name)

        @event.listens_for(engine.pool, "checkin")
        def checkin(dbapi_connection, connection_record):
            self._record_pool_checkin(dbapi_connection, connection_record, engine_name)

        @event.listens_for(engine.pool, "soft_invalidate")
        def soft_invalidate(dbapi_connection, connection_record, exception):
            metrics.increment_counter("db_connection_invalidated_total", tags={"engine": engine_name})

        engine._metrics_listeners_installed = True

    def _setup_sqlite_optimizations(self, engine: Engine):
        """Configure SQLite pragmas for maximum query performance and memory caching."""
        if getattr(engine, "_sqlite_optimizations_installed", False):
            return

        @event.listens_for(engine, "connect")
        def _optimize_sqlite_connection(dbapi_connection, connection_record):
            try:
                cursor = dbapi_connection.cursor()
                for pragma in (
                    "PRAGMA synchronous = NORMAL",
                    "PRAGMA cache_size = -64000",
                    "PRAGMA temp_store = MEMORY",
                    "PRAGMA mmap_size = 268435456",
                ):
                    try:
                        cursor.execute(pragma)
                    except Exception:
                        pass
                cursor.close()
            except Exception:
                pass

        engine._sqlite_optimizations_installed = True

    def get_engine(self, database_url: str, engine_name: str = "default") -> Engine:
        """Get or create a database engine with the unified connector system."""
        cache_key = f"{engine_name}:{database_url}"
        with self._lock:
            if cache_key in self._engines:
                return self._engines[cache_key]

            with log_operation("create_database_engine", engine_name=engine_name):
                # Use unified connector system for enhanced database support
                config_dict = {
                    "pool_size": self.config.pool_size,
                    "max_overflow": self.config.max_overflow,
                    "pool_timeout": self.config.pool_timeout,
                    "pool_recycle": self.config.pool_recycle,
                    "connect_timeout": self.config.connect_timeout,
                    "pool_pre_ping": self.config.pool_pre_ping,
                    "echo": self.config.echo,
                }

                try:
                    engine = UnifiedDatabaseConnector.create_engine(database_url, config_dict)
                    self._engines[cache_key] = engine

                    # Set up listeners only once per engine
                    self._setup_metrics_listeners(engine, engine_name)

                    db_type = UnifiedDatabaseConnector.detect_database_type(database_url)
                    if db_type == "sqlite":
                        self._setup_sqlite_optimizations(engine)

                    logger.info(
                        "Database engine created",
                        engine_name=engine_name,
                        database_type=db_type,
                        supports_pooling=db_type != "sqlite"
                    )

                    return engine

                except ValueError as e:
                    # Safety fallback — enforce read-only strictly on fallback engines as well
                    from teshq.core.readonly import enforce_engine_readonly

                    logger.warning(f"Connector fallback triggered: {e}")
                    database_url, engine_args = self._get_engine_args(database_url)
                    engine = create_engine(database_url, **engine_args)
                    is_sqlite = database_url.lower().startswith("sqlite")
                    enforce_engine_readonly(
                        engine,
                        database_url,
                        apply_sqlite_pragmas=is_sqlite,
                    )
                    self._engines[cache_key] = engine
                    self._setup_metrics_listeners(engine, engine_name)
                    if is_sqlite:
                        self._setup_sqlite_optimizations(engine)

                    logger.info("Database engine created (fallback mode)", engine_name=engine_name)
                    return engine

    def _get_engine_args(self, database_url: str) -> tuple[str, Dict[str, Any]]:
        """Get the appropriate database_url and arguments for creating a SQLAlchemy engine."""
        if database_url.lower().startswith("sqlite"):
            from teshq.core.readonly import build_sqlite_readonly_creator, is_sqlite_memory_url

            if is_sqlite_memory_url(database_url):
                return database_url, {
                    "poolclass": StaticPool,
                    "echo": self.config.echo,
                    "connect_args": {"check_same_thread": False},
                }
            return database_url, {
                "poolclass": StaticPool,
                "echo": self.config.echo,
                "creator": build_sqlite_readonly_creator(database_url, timeout=self.config.connect_timeout),
            }
        else:
            # Append connect_timeout to the URL for non-SQLite databases
            if "?" not in database_url:
                database_url += f"?connect_timeout={self.config.connect_timeout}"
            else:
                database_url += f"&connect_timeout={self.config.connect_timeout}"
            return database_url, {
                "poolclass": QueuePool,
                "pool_size": self.config.pool_size,
                "max_overflow": self.config.max_overflow,
                "pool_timeout": self.config.pool_timeout,
                "pool_recycle": self.config.pool_recycle,
                "pool_pre_ping": self.config.pool_pre_ping,
                "echo": self.config.echo,
            }

    @staticmethod
    def _build_timeout_statement(db_type: str, database_url: str, timeout_seconds: int) -> Optional[str]:
        """Build dialect-specific timeout SQL statement when supported via SQL."""
        timeout_ms = timeout_seconds * 1000
        if db_type in ("postgresql", "cockroachdb", "redshift"):
            return f"SET statement_timeout = {timeout_ms}"
        if db_type == "mysql":
            scheme_prefix = database_url.split("://", 1)[0].lower()
            if "mariadb" in scheme_prefix.split("+"):
                return f"SET SESSION max_statement_time = {int(timeout_seconds)}"
            return f"SET SESSION MAX_EXECUTION_TIME = {timeout_ms}"
        if db_type == "snowflake":
            return f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = {int(timeout_seconds)}"
        return None

    @staticmethod
    def _apply_mssql_timeout(connection, timeout_seconds: int) -> None:
        """Apply DBAPI timeout attribute on SQL Server connections when exposed."""
        try:
            dbapi_conn = connection.connection.dbapi_connection
            if hasattr(dbapi_conn, "timeout"):
                dbapi_conn.timeout = timeout_seconds
        except Exception:
            logger.debug("Query timeout configuration not supported on this MSSQL connection")

    @staticmethod
    def _set_query_timeout(connection, database_url: str, timeout_seconds: int) -> None:
        """Set a per-connection query timeout using dialect-appropriate SQL or DBAPI."""
        from teshq.core.connectors import UnifiedDatabaseConnector

        db_type = UnifiedDatabaseConnector.detect_database_type(database_url)
        if db_type == "mssql":
            ConnectionManager._apply_mssql_timeout(connection, timeout_seconds)
            return

        from teshq.core.readonly import readonly_internal_bypass

        stmt = ConnectionManager._build_timeout_statement(db_type, database_url, timeout_seconds)
        if not stmt:
            return
        try:
            with readonly_internal_bypass():
                connection.execute(text(stmt))
        except SQLAlchemyError:
            try:
                connection.rollback()
            except Exception:
                pass

    @contextmanager
    def get_connection(self, database_url_or_name: str, engine_name: str = "default"):
        """Get a database connection with automatic cleanup and verified read-only mode.

        Supports both raw database URLs and registered named connections.
        """
        from teshq.core.readonly import ensure_connection_readonly

        target_url = database_url_or_name
        target_engine_name = engine_name
        if database_url_or_name in self._connections:
            target_url = self._connections[database_url_or_name].db_url
            target_engine_name = database_url_or_name

        engine = self.get_engine(target_url, target_engine_name)
        connection = None

        try:
            with log_operation("get_database_connection", engine_name=target_engine_name):
                connection = engine.connect()
                ensure_connection_readonly(connection, target_url)
                if not target_url.startswith(("sqlite", "duckdb", "delta", "deltalake", "lakehouse", "parquet")):
                    self._set_query_timeout(connection, target_url, self.config.query_timeout)
                yield connection
        except Exception as e:
            logger.error("Database connection error", error=e, engine_name=target_engine_name)
            raise
        finally:
            if connection:
                connection.close()
                logger.debug("Database connection closed", engine_name=target_engine_name)

    def _is_read_only(self, query: str) -> bool:
        """Return True if *query* is empty or a single read-only SQL query."""
        if not query or not query.strip():
            return True
        from teshq.core.models import SQLQuery

        return SQLQuery(query=query).is_read_only()

    @staticmethod
    def _escape_nonbind_colons(query: str, parameters: Optional[Dict[str, Any]]) -> str:
        """Escape Snowflake VARIANT/array-slice colons (e.g. `]:key`, `[:3]`) absent from *parameters*."""
        if not query or ":" not in query:
            return query
        param_keys = set((parameters or {}).keys())

        def _repl_slice(m: re.Match) -> str:
            return f"{m.group(1)}\\:{m.group(2)}"

        def _repl_variant(m: re.Match) -> str:
            key = m.group(2)
            return m.group(0) if key in param_keys else f"{m.group(1)}\\:{key}"

        out = re.sub(r"(\[|\():(\d+)", _repl_slice, query)
        return re.sub(r"(\]|\))\s*:([A-Za-z_][A-Za-z0-9_]*)", _repl_variant, out)

    def execute_query_with_timeout(
        self,
        database_url_or_name: str,
        query: str,
        parameters: Optional[Dict[str, Any]] = None,
        engine_name: str = "default",
    ):
        """Execute a query with timeout and retry logic."""
        target_url = database_url_or_name
        target_engine_name = engine_name
        if database_url_or_name in self._connections:
            target_url = self._connections[database_url_or_name].db_url
            target_engine_name = database_url_or_name

        def _execute():
            start_time = time.time()
            safe_query = self._escape_nonbind_colons(query, parameters)
            with self.get_connection(target_url, target_engine_name) as conn:
                try:
                    result = conn.execute(text(safe_query), parameters or {})
                    if result.returns_rows:
                        rows = result.fetchall()
                        columns = list(result.keys())
                    else:
                        rows = []
                        columns = []
                        try:
                            conn.commit()
                        except Exception:
                            pass
                    execution_time = time.time() - start_time

                    tags = {"engine": target_engine_name, "status": "success"}
                    metrics.add_point("db_query_execution_time", execution_time, tags)
                    metrics.add_point("db_query_row_count", len(rows), tags)
                    metrics.increment_counter("db_queries_total", tags=tags)

                    logger.info(
                        "Query executed successfully",
                        execution_time_seconds=execution_time,
                        row_count=len(rows),
                        engine_name=target_engine_name,
                    )
                    return [dict(zip(columns, row)) for row in rows]
                except Exception as e:
                    execution_time = time.time() - start_time
                    tags = {"engine": target_engine_name, "status": "error"}
                    metrics.increment_counter("db_queries_total", tags=tags)
                    logger.error(
                        "Query execution failed",
                        error=e,
                        execution_time_seconds=execution_time,
                        engine_name=target_engine_name,
                    )
                    raise

        if self._is_read_only(query):
            decorated = retry_database_operation("execute_query")(_execute)
            return decorated()
        return _execute()

    def test_connection(self, database_url_or_name: str, engine_name: str = "default") -> bool:
        """Test database connectivity using the unified connector system."""
        target_url = database_url_or_name
        target_engine_name = engine_name
        if database_url_or_name in self._connections:
            target_url = self._connections[database_url_or_name].db_url
            target_engine_name = database_url_or_name
        try:
            success, message = UnifiedDatabaseConnector.test_connection(
                target_url,
                {
                    "connect_timeout": self.config.connect_timeout,
                    "echo": False,
                }
            )

            if success:
                logger.info("Database connection test successful", engine_name=target_engine_name, details=message)
            else:
                logger.error("Database connection test failed", engine_name=target_engine_name, details=message)

            return success
        except Exception as e:
            logger.error("Database connection test failed", error=e, engine_name=target_engine_name)
            return False

    def test_named_connection(self, name: str) -> Tuple[bool, str]:
        """Test a named database connection and return (success, message)."""
        try:
            conn = self.get_named_connection(name)
        except KeyError:
            return False, f"Connection '{name}' not found."

        try:
            success, message = UnifiedDatabaseConnector.test_connection(
                conn.db_url,
                {
                    "connect_timeout": self.config.connect_timeout,
                    "echo": False,
                }
            )
            return success, message or ("Connected successfully" if success else "Connection failed")
        except Exception as e:
            return False, str(e)

    # ------------------------------------------------------------------
    # Named Connection Management
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_connection_inputs(name: str, db_url: str) -> Tuple[str, str, str]:
        """Validate name/URL inputs and return (normalized_name, raw_url, resolved_url)."""
        if not name or not isinstance(name, str):
            raise ValueError("Connection name must be a non-empty string.")
        normalized_name = name.strip()
        if not re.match(r"^[a-zA-Z0-9_-]+$", normalized_name):
            raise ValueError(
                f"Invalid connection name '{normalized_name}'. Use letters, numbers, hyphens, and underscores."
            )
        if not db_url or not isinstance(db_url, str):
            raise ValueError("Database URL must be a non-empty string.")

        raw_url = db_url.strip()
        resolved_url = _resolve_sqlite_url_if_needed(expand_connection_url(raw_url))
        try:
            make_url(resolved_url)
        except Exception as e:
            raise ValueError(
                f"Invalid database URL for connection '{normalized_name}': {mask_database_url(resolved_url)}"
            ) from e
        return normalized_name, raw_url, resolved_url

    def add_connection(
        self,
        name: str,
        db_url: str,
        is_default: bool = False,
        set_as_default: bool = False,
        description: str = "",
        overwrite: bool = False,
        persist: bool = False,
    ) -> DatabaseConnection:
        """Add and register a named database connection."""
        is_default = is_default or set_as_default
        name, raw_url, resolved_url = self._validate_connection_inputs(name, db_url)

        with self._lock:
            if name in self._connections and not overwrite:
                raise ValueError(f"Connection '{name}' already exists. Pass overwrite=True to replace it.")
            if name in self._connections:
                _dispose_matching_engines(self._engines, name, self._connections[name].db_url)

            dialect = detect_dialect(resolved_url)
            if is_default or not self._connections or not self._default_connection_name:
                for c in self._connections.values():
                    c.is_default = False
                is_default = True
                self._default_connection_name = name

            conn = DatabaseConnection(
                name=name,
                db_url=resolved_url,
                dialect=dialect,
                is_default=is_default,
                description=description,
                raw_url=raw_url,
            )
            self._connections[name] = conn

            if persist:
                self.save_connections()

            logger.info(
                "Registered named database connection",
                connection_name=name,
                dialect=dialect,
                is_default=is_default,
            )
            return conn

    def get_named_connection(self, name: Optional[str] = None) -> DatabaseConnection:
        """Retrieve a registered named database connection."""
        with self._lock:
            if name is None or name == "default":
                if self._default_connection_name and self._default_connection_name in self._connections:
                    return self._connections[self._default_connection_name]
                if "default" in self._connections:
                    return self._connections["default"]

                # Fallback to single configured database_url if available
                try:
                    from teshq.config.loader import get_database_url
                    configured_url = get_database_url()
                    if configured_url:
                        resolved = expand_connection_url(configured_url)
                        return DatabaseConnection(
                            name="default",
                            db_url=resolved,
                            dialect=detect_dialect(resolved),
                            is_default=True,
                            description="Default configured database",
                            raw_url=configured_url,
                        )
                except Exception:
                    pass

                if len(self._connections) == 1:
                    return next(iter(self._connections.values()))

                raise KeyError("No default database connection configured. Specify a connection name.")

            if name in self._connections:
                return self._connections[name]

            available = list(self._connections.keys())
            raise KeyError(f"Database connection '{name}' not found. Available connections: {available}")

    def get_connection_metadata(self, name: Optional[str] = None) -> DatabaseConnection:
        """Alias for get_named_connection."""
        return self.get_named_connection(name)

    def list_connections(self, as_dict: bool = False) -> Any:
        """List all registered named connections with masked credentials."""
        with self._lock:
            if as_dict:
                return {name: conn.to_dict(mask_secret=True) for name, conn in self._connections.items()}
            return [conn.to_dict(mask_secret=True) for conn in self._connections.values()]

    def remove_connection(self, name: str, persist: bool = False) -> bool:
        """Remove a named database connection and dispose its engine and connection pool."""
        with self._lock:
            if name not in self._connections:
                raise KeyError(f"Connection '{name}' not found.")

            conn = self._connections[name]
            _dispose_matching_engines(self._engines, name, conn.db_url)

            del self._connections[name]

            if self._default_connection_name == name:
                self._default_connection_name = next(iter(self._connections.keys()), None)
                if self._default_connection_name:
                    self._connections[self._default_connection_name].is_default = True

            if persist:
                from teshq.config.secrets import save_secrets
                save_secrets({_connection_secret_key(name): None})
                self.save_connections()
            return True

    def clear_all(self) -> None:
        """Clear all connections and dispose of all active engines."""
        with self._lock:
            for engine in list(self._engines.values()):
                try:
                    engine.dispose()
                except Exception:
                    pass
            self._engines.clear()
            self._connections.clear()
            self._default_connection_name = None

    def set_default_connection(self, name: str, persist: bool = False) -> None:
        """Set the default connection name."""
        with self._lock:
            if name not in self._connections:
                raise KeyError(f"Connection '{name}' not found.")
            for conn in self._connections.values():
                conn.is_default = (conn.name == name)
            self._default_connection_name = name
            if persist:
                self.save_connections()

    def save_connections(self, file_path: Optional[Path] = None) -> bool:
        """Save registered named connections to YAML configuration file."""
        import yaml
        from teshq.config.secrets import save_secrets

        dest = file_path or CONNECTIONS_FILE
        ensure_teshq_dir()
        try:
            with self._lock:
                data = {"connections": {}, "default_connection": self._default_connection_name}
                secrets_to_save: Dict[str, Optional[str]] = {}

                for name, conn in self._connections.items():
                    url_to_store = conn.raw_url or conn.db_url
                    try:
                        u = make_url(conn.db_url)
                        if _has_sensitive_credentials(u) and not _has_env_placeholder(url_to_store):
                            secret_key = _connection_secret_key(name)
                            secrets_to_save[secret_key] = conn.db_url
                            url_to_store = f"${{{secret_key}}}"
                    except Exception:
                        pass

                    dialect_str = conn.dialect.value if hasattr(conn.dialect, "value") else str(conn.dialect)
                    data["connections"][name] = {
                        "db_url": url_to_store,
                        "dialect": dialect_str,
                        "is_default": conn.is_default,
                        "description": conn.description,
                        "created_at": conn.created_at,
                    }

            if secrets_to_save:
                save_secrets(secrets_to_save)

            _atomic_write_yaml(dest, yaml.safe_dump(data, sort_keys=False))
            return True
        except Exception as e:
            logger.error("Failed to save connections to file", error=str(e), path=str(dest))
            return False

    def _finalize_loaded_defaults(self, default_conn: Optional[str]) -> None:
        """Ensure exactly one loaded connection is marked as default."""
        if default_conn and default_conn in self._connections:
            self._default_connection_name = default_conn
        elif self._connections:
            flagged = next((n for n, c in self._connections.items() if c.is_default), None)
            self._default_connection_name = flagged or next(iter(self._connections.keys()))

        for n, c in self._connections.items():
            c.is_default = (n == self._default_connection_name)

    def _load_saved_connections(self, file_path: Optional[Path] = None) -> None:
        """Load saved named connections from YAML configuration file."""
        import yaml
        src = file_path or CONNECTIONS_FILE
        if not src.exists():
            return
        try:
            raw = yaml.safe_load(src.read_text(encoding="utf-8")) or {}
            conns = raw.get("connections", {})
            default_conn = raw.get("default_connection")
            has_named_default = bool(default_conn and default_conn in conns)
            for name, item in conns.items():
                raw_url = item.get("db_url", "")
                resolved_url = _resolve_sqlite_url_if_needed(expand_connection_url(raw_url))
                if not resolved_url:
                    continue
                dialect = _coerce_dialect(item.get("dialect"), resolved_url)
                is_def = (name == default_conn) if has_named_default else bool(item.get("is_default", False))
                self._connections[name] = DatabaseConnection(
                    name=name,
                    db_url=resolved_url,
                    dialect=dialect,
                    is_default=is_def,
                    description=item.get("description", "") or "",
                    created_at=item.get("created_at", time.time()),
                    raw_url=raw_url,
                )
            self._finalize_loaded_defaults(default_conn)
        except Exception as e:
            logger.warning("Failed to load connections configuration", error=str(e), path=str(src))

    def get_connection_info(self, engine_name: str = "default") -> Dict[str, Any]:
        """Get connection pool information for monitoring."""
        prefix = f"{engine_name}:"
        found_engine = None
        with self._lock:
            for key, engine in self._engines.items():
                if key.startswith(prefix) or key == engine_name:
                    found_engine = engine
                    break

        if not found_engine:
            return {"status": "not_connected"}

        pool = found_engine.pool
        info: Dict[str, Any] = {
            "status": "connected",
            "pool_class": type(pool).__name__,
        }
        if not isinstance(pool, QueuePool):
            return info

        for output_key, attr_name in (
            ("pool_size", "size"),
            ("checked_in", "checkedin"),
            ("checked_out", "checkedout"),
            ("overflow", "overflow"),
            ("invalidated", "invalidated"),
        ):
            metric = getattr(pool, attr_name, None)
            if callable(metric):
                info[output_key] = metric()
        return info

    def close_all_connections(self):
        """Close all database connections and engines."""
        with self._lock:
            for cache_key, engine in list(self._engines.items()):
                safe_name = cache_key.split(":")[0] if ":" in cache_key else cache_key
                try:
                    engine.dispose()
                    logger.info("Database engine disposed", engine_name=safe_name)
                except Exception as e:
                    logger.error("Error disposing database engine", error=e, engine_name=safe_name)
            self._engines.clear()

    dispose_all = close_all_connections


connection_manager = ConnectionManager()
atexit.register(connection_manager.close_all_connections)


def get_production_config() -> ConnectionConfig:
    return ConnectionConfig(
        pool_size=int(os.getenv("DB_POOL_SIZE", "10")),
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "20")),
        pool_timeout=int(os.getenv("DB_POOL_TIMEOUT", "30")),
        pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "3600")),
        connect_timeout=int(os.getenv("DB_CONNECT_TIMEOUT", "10")),
        query_timeout=int(os.getenv("DB_QUERY_TIMEOUT", "300")),
        pool_pre_ping=os.getenv("DB_POOL_PRE_PING", "true").lower() == "true",
        echo=os.getenv("DB_ECHO", "false").lower() == "true",
    )


def get_development_config() -> ConnectionConfig:
    return ConnectionConfig(
        pool_size=2,
        max_overflow=5,
        pool_timeout=10,
        pool_recycle=1800,
        connect_timeout=5,
        query_timeout=60,
        pool_pre_ping=True,
        echo=True,
    )


@contextmanager
def get_db_connection(database_url: str):
    with connection_manager.get_connection(database_url) as conn:
        yield conn


def parse_connection_names(
    connection_specs: Optional[Any],
    all_connections: bool = False,
    manager: Optional[ConnectionManager] = None,
) -> List[str]:
    """Expand repeatable/comma-separated -c names or --all-connections into ordered unique names."""
    mgr = manager or connection_manager
    if all_connections:
        conns = mgr.list_connections()
        names = [c["name"] if isinstance(c, dict) else getattr(c, "name", str(c)) for c in conns]
        if not names:
            raise KeyError("No named connections configured. Add one with 'teshq db connection add <name> <db_url>'.")
        return names

    if not connection_specs:
        return []

    raw_items = [connection_specs] if isinstance(connection_specs, str) else list(connection_specs)
    seen = set()
    parsed: List[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            clean = part.strip()
            if clean and clean not in seen:
                seen.add(clean)
                parsed.append(clean)
    return parsed


def resolve_effective_database_url(
    configured_url: Optional[str] = None,
    manager: Optional[ConnectionManager] = None,
) -> Optional[str]:
    """Return configured URL or fall back to the default named connection URL."""
    if configured_url:
        return configured_url
    mgr = manager or connection_manager
    try:
        return mgr.get_named_connection(None).db_url or None
    except Exception:
        return None


def execute_query_with_pooling(
    database_url: str,
    query: str,
    parameters: Optional[Dict[str, Any]] = None,
    engine_name: str = "default",
):
    return connection_manager.execute_query_with_timeout(
        database_url,
        query,
        parameters,
        engine_name=engine_name,
    )
