"""Engine and driver-level read-only enforcement for TESH-Query.

Provides centralized, fail-closed read-only guarantees across SQLite,
PostgreSQL/CockroachDB, Redshift, MySQL/MariaDB, Oracle, ClickHouse, DuckDB,
and generic SQLAlchemy drivers—independent of AST validation in sql_validator.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import sqlite3
import sys
from typing import Any, Callable, Dict, Iterator, Optional, Tuple
from urllib.parse import unquote

from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url

from teshq.core.exceptions import ReadOnlyEnforcementError
from teshq.core.models import _collect_sql_tokens_with_depth, _contains_disallowed_mutation, _has_read_only_top_verb
from teshq.utils.logging import logger

_INTERNAL_BYPASS_DEPTH: ContextVar[int] = ContextVar("teshq_ro_internal_bypass_depth", default=0)

_DRIVER_NATIVE_LOCK_TYPES = frozenset({
    "sqlite",
    "postgresql",
    "redshift",
    "mysql",
    "oracle",
    "clickhouse",
})

DRIVER_READONLY_CAPABILITIES: Dict[str, Dict[str, Any]] = {
    "sqlite": {"native_lock": True, "mechanism": "URI mode=ro + PRAGMA query_only=ON + sqlite3.set_authorizer"},
    "postgresql": {
        "native_lock": True,
        "mechanism": "SET default_transaction_read_only=on + SET TRANSACTION READ ONLY + SHOW verify",
    },
    "redshift": {"native_lock": True, "mechanism": "SET SESSION CHARACTERISTICS/TRANSACTION READ ONLY + SHOW verify"},
    "mysql": {"native_lock": True, "mechanism": "SET SESSION/TRANSACTION READ ONLY + @@transaction_read_only verify"},
    "oracle": {"native_lock": True, "mechanism": "SET TRANSACTION READ ONLY per transaction"},
    "clickhouse": {"native_lock": True, "mechanism": "SET readonly=1 + system.settings verify"},
    "duckdb": {"native_lock": True, "mechanism": "connect_args read_only=True (file DBs) + statement barrier"},
    "delta": {"native_lock": False, "mechanism": "Engine-layer before_cursor_execute SQL read-only barrier"},
    "lakehouse": {"native_lock": False, "mechanism": "Engine-layer before_cursor_execute SQL read-only barrier"},
    "mssql": {"native_lock": False, "mechanism": "ApplicationIntent=ReadOnly (ODBC) + before_cursor_execute barrier"},
    "snowflake": {"native_lock": False, "mechanism": "before_cursor_execute barrier (server RBAC required for role lock)"},
    "bigquery": {"native_lock": False, "mechanism": "before_cursor_execute barrier (IAM read-only role required)"},
    "databricks": {"native_lock": False, "mechanism": "before_cursor_execute barrier (catalog RBAC required)"},
    "trino": {"native_lock": False, "mechanism": "before_cursor_execute barrier (catalog access-control required)"},
    "presto": {"native_lock": False, "mechanism": "before_cursor_execute barrier (catalog access-control required)"},
    "athena": {"native_lock": False, "mechanism": "before_cursor_execute barrier (IAM read-only policy required)"},
    "cassandra": {"native_lock": False, "mechanism": "before_cursor_execute barrier (role permissions required)"},
}

_SQLITE_READ_ACTIONS = frozenset(
    getattr(sqlite3, name)
    for name in ("SQLITE_SELECT", "SQLITE_READ", "SQLITE_FUNCTION", "SQLITE_RECURSIVE", "SQLITE_TRANSACTION")
    if hasattr(sqlite3, name)
)

_SQLITE_TABLE_ARG_PRAGMAS = frozenset({
    "table_info",
    "table_xinfo",
    "table_list",
    "index_list",
    "index_info",
    "index_xinfo",
    "foreign_key_list",
})

_SQLITE_SCALAR_READ_PRAGMAS = frozenset({
    "query_only",
    "database_list",
    "collation_list",
    "compile_options",
    "function_list",
    "pragma_list",
    "synchronous",
    "cache_size",
    "temp_store",
    "mmap_size",
    "encoding",
    "page_size",
    "user_version",
    "schema_version",
    "data_version",
    "foreign_keys",
    "journal_mode",
})

_SQLITE_ALL_READ_PRAGMAS = _SQLITE_TABLE_ARG_PRAGMAS | _SQLITE_SCALAR_READ_PRAGMAS

# Mutation/admin verbs that are never valid anywhere in read-only SQL expressions/CTEs
_BLOCKED_SQL_VERBS = frozenset({
    "INSERT", "UPDATE", "DELETE", "REPLACE", "UPSERT", "MERGE",
    "CREATE", "DROP", "ALTER", "TRUNCATE", "RENAME",
    "GRANT", "REVOKE", "DENY", "ATTACH", "DETACH", "VACUUM", "REINDEX",
    "ANALYZE", "COPY", "CALL", "EXEC", "EXECUTE", "DO", "PRAGMA", "SHUTDOWN",
})

# Session/DDL verbs forbidden as top-level statements (though safe if referenced as column identifiers in SELECT)
_TOP_LEVEL_BLOCKED_VERBS = _BLOCKED_SQL_VERBS | frozenset({
    "COMMENT", "EXPORT", "IMPORT", "LOAD", "UNLOAD", "PUT", "GET",
    "PREPARE", "DEALLOCATE", "SET", "RESET", "USE", "LOCK", "UNLOCK",
    "BEGIN", "START", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE",
})


@contextmanager
def readonly_internal_bypass() -> Iterator[None]:
    """Allow trusted internal setup/verification SQL temporarily without user override exposure."""
    token = _INTERNAL_BYPASS_DEPTH.set(_INTERNAL_BYPASS_DEPTH.get() + 1)
    try:
        yield
    finally:
        _INTERNAL_BYPASS_DEPTH.reset(token)


def _in_internal_bypass() -> bool:
    """Return True only while internal enforcement/setup executes trusted statements."""
    return _INTERNAL_BYPASS_DEPTH.get() > 0


def _mark_record_verified(connection_record: Any, conn_info: Optional[Dict[str, Any]] = None) -> None:
    """Record a pool connection record / SQLAlchemy connection as read-only verified."""
    if connection_record is not None:
        info = getattr(connection_record, "info", None)
        if isinstance(info, dict):
            info["_teshq_ro_init"] = True
    if isinstance(conn_info, dict):
        conn_info["_teshq_ro_init"] = True


def _is_record_verified(connection_record: Any, conn_info: Optional[Dict[str, Any]] = None) -> bool:
    """Return True if *connection_record* (or *conn_info*) has already been verified read-only."""
    if connection_record is not None:
        info = getattr(connection_record, "info", None)
        if isinstance(info, dict) and info.get("_teshq_ro_init"):
            return True
    if isinstance(conn_info, dict) and conn_info.get("_teshq_ro_init"):
        return True
    return False


def _clear_record_verified(connection_record: Any, conn_info: Optional[Dict[str, Any]] = None) -> None:
    """Remove per-connection verification flag when resetting or invalidating."""
    if connection_record is not None:
        info = getattr(connection_record, "info", None)
        if isinstance(info, dict):
            info.pop("_teshq_ro_init", None)
    if isinstance(conn_info, dict):
        conn_info.pop("_teshq_ro_init", None)


def _unwrap_dbapi_connection(conn_or_fairy: Any) -> Any:
    """Extract the concrete driver DBAPI connection from SQLAlchemy wrappers."""
    inner = getattr(conn_or_fairy, "driver_connection", None)
    if inner is not None:
        return inner
    inner = getattr(conn_or_fairy, "dbapi_connection", None)
    if inner is not None:
        return inner
    return conn_or_fairy


def is_sqlite_memory_url(url: str) -> bool:
    """Return True if *url* refers to an in-memory SQLite database."""
    lowered = (url or "").lower()
    if ":memory:" in lowered or "mode=memory" in lowered:
        return True
    try:
        db = make_url(url).database or ""
    except Exception:
        return False
    return db in ("", ":memory:", "file::memory:")


def _normalize_candidate_sqlite_path(raw_path: str) -> Path:
    """Resolve POSIX leading-slash fallback for a filesystem SQLite path string."""
    candidate = Path(raw_path)
    if (
        not sys.platform.startswith("win")
        and not candidate.is_absolute()
        and not candidate.exists()
        and Path("/" + raw_path).exists()
    ):
        candidate = Path("/" + raw_path)
    return candidate


def resolve_sqlite_file_path(url: str) -> Path:
    """Extract and resolve the filesystem Path for a file-backed SQLite URL."""
    raw_db: Optional[str] = None
    try:
        raw_db = make_url(url).database
    except Exception:
        raw_db = None

    if not raw_db:
        _, _, rest = (url or "").partition("://")
        raw_db = rest.lstrip("/").split("?", 1)[0]
        if rest.startswith("//") and not sys.platform.startswith("win"):
            raw_db = "/" + raw_db.lstrip("/")

    path_str = unquote(raw_db).split("?", 1)[0]
    if path_str.startswith("file:"):
        path_str = path_str[5:]
    candidate = _normalize_candidate_sqlite_path(path_str)
    if not candidate.exists() and "#" in path_str:
        before_hash = _normalize_candidate_sqlite_path(path_str.split("#", 1)[0])
        if before_hash.exists():
            candidate = before_hash
    return candidate.resolve()


def build_sqlite_readonly_creator(url: str, timeout: float = 20.0) -> Callable[[], sqlite3.Connection]:
    """Return a DBAPI creator opening the SQLite file strictly in URI mode=ro."""
    resolved_path = resolve_sqlite_file_path(url)
    readonly_uri = f"{resolved_path.as_uri()}?mode=ro"

    def _connect_readonly() -> sqlite3.Connection:
        return sqlite3.connect(
            readonly_uri,
            uri=True,
            check_same_thread=False,
            timeout=timeout,
        )

    return _connect_readonly


def sqlite_readonly_authorizer(
    action: int,
    arg1: Optional[str],
    arg2: Optional[str],
    db_name: Optional[str],
    trigger_name: Optional[str],
) -> int:
    """SQLite C-layer authorizer permitting read operations and denying all writes/mutations."""
    del db_name, trigger_name
    if action in _SQLITE_READ_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        pname = (arg1 or "").strip().lower()
        if pname in _SQLITE_TABLE_ARG_PRAGMAS:
            return sqlite3.SQLITE_OK
        if pname in _SQLITE_SCALAR_READ_PRAGMAS and arg2 is None:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def apply_sqlite_performance_pragmas(dbapi_connection: Any) -> None:
    """Apply safe connection-local SQLite performance pragmas prior to authorizer lockdown."""
    pragmas = (
        "PRAGMA synchronous = NORMAL",
        "PRAGMA journal_mode = WAL",
        "PRAGMA cache_size = -64000",
        "PRAGMA temp_store = MEMORY",
        "PRAGMA mmap_size = 268435456",
    )
    try:
        cursor = dbapi_connection.cursor()
    except Exception:
        return
    try:
        for pragma in pragmas:
            try:
                cursor.execute(pragma)
            except Exception:
                pass
    finally:
        try:
            cursor.close()
        except Exception:
            pass


def _fail_closed(
    reason: str,
    dbapi_connection: Any = None,
    connection_record: Any = None,
    exc: Optional[BaseException] = None,
) -> None:
    """Discard any tainted/unverified connection and raise ReadOnlyEnforcementError."""
    _clear_record_verified(connection_record)
    if connection_record is not None:
        try:
            connection_record.invalidate(exc)
        except Exception:
            pass
    if dbapi_connection is not None:
        try:
            dbapi_connection.rollback()
        except Exception:
            pass
        try:
            dbapi_connection.close()
        except Exception:
            pass
    logger.error("Read-only enforcement fail-closed triggered", reason=reason)
    if exc is not None:
        raise ReadOnlyEnforcementError(reason, detail=str(exc)) from exc
    raise ReadOnlyEnforcementError(reason)


def _exec_scalar(dbapi_connection: Any, sql: str) -> Any:
    """Execute one SQL statement directly on DBAPI cursor and return scalar value if present."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(sql)
        try:
            row = cursor.fetchone()
            return row[0] if row is not None else None
        except Exception:
            return None
    finally:
        try:
            cursor.close()
        except Exception:
            pass


def _is_dbapi_autocommit(dbapi_connection: Any) -> bool:
    """Safely check DBAPI autocommit across boolean properties and PyMySQL-style methods."""
    attr = getattr(dbapi_connection, "autocommit", False)
    if callable(attr):
        if hasattr(dbapi_connection, "autocommit_mode"):
            return bool(getattr(dbapi_connection, "autocommit_mode"))
        if hasattr(dbapi_connection, "get_autocommit"):
            try:
                return bool(dbapi_connection.get_autocommit())
            except Exception:
                return False
        return False
    return bool(attr)


def _commit_if_not_autocommit(dbapi_connection: Any) -> None:
    """Commit session-scoped SET commands so they survive subsequent rollbacks."""
    if _is_dbapi_autocommit(dbapi_connection):
        return
    if hasattr(dbapi_connection, "commit"):
        dbapi_connection.commit()


def _enforce_sqlite_connection(
    dbapi_conn: Any,
    is_checkout: bool,
    apply_pragmas: bool,
    already_initialized: bool = False,
) -> None:
    """Apply and verify PRAGMA query_only=ON plus strict SQLite C-layer authorizer."""
    if not is_checkout and apply_pragmas:
        apply_sqlite_performance_pragmas(dbapi_conn)

    if not already_initialized:
        _exec_scalar(dbapi_conn, "PRAGMA query_only = ON")

    q_val = _exec_scalar(dbapi_conn, "PRAGMA query_only")
    if str(q_val) not in ("1", "True", "true", "ON", "on"):
        raise ReadOnlyEnforcementError(
            f"SQLite PRAGMA query_only verification failed (got {q_val!r})"
        )
    if hasattr(dbapi_conn, "set_authorizer"):
        dbapi_conn.set_authorizer(sqlite_readonly_authorizer)


def _enforce_postgresql_connection(dbapi_conn: Any, is_begin: bool = False) -> None:
    """Apply and verify PostgreSQL read-only session/transaction guarantees."""
    if is_begin:
        _exec_scalar(dbapi_conn, "SET TRANSACTION READ ONLY")
    else:
        _exec_scalar(dbapi_conn, "SET default_transaction_read_only = on")
        try:
            _exec_scalar(dbapi_conn, "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        except Exception as exc:
            msg = str(exc).lower()
            if "unimplemented" not in msg and "not supported" not in msg:
                raise
            if hasattr(dbapi_conn, "rollback"):
                dbapi_conn.rollback()
        _commit_if_not_autocommit(dbapi_conn)
    ro_state = _exec_scalar(dbapi_conn, "SHOW transaction_read_only")
    if not is_begin:
        _commit_if_not_autocommit(dbapi_conn)
    if str(ro_state or "").strip().lower() not in ("on", "true", "1"):
        raise ReadOnlyEnforcementError(
            f"PostgreSQL transaction_read_only verification failed (got {ro_state!r})"
        )


def _enforce_redshift_connection(dbapi_conn: Any, is_begin: bool = False) -> None:
    """Apply and verify Redshift read-only transaction guarantees."""
    if is_begin:
        _exec_scalar(dbapi_conn, "SET TRANSACTION READ ONLY")
    else:
        _exec_scalar(dbapi_conn, "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        _commit_if_not_autocommit(dbapi_conn)
    ro_state = _exec_scalar(dbapi_conn, "SHOW transaction_read_only")
    if not is_begin:
        _commit_if_not_autocommit(dbapi_conn)
    if str(ro_state or "").strip().lower() not in ("on", "true", "1"):
        raise ReadOnlyEnforcementError(
            f"Redshift transaction_read_only verification failed (got {ro_state!r})"
        )


def _read_mysql_readonly_flag(dbapi_conn: Any) -> Any:
    """Read MySQL/MariaDB session transaction read-only variable safely across versions."""
    try:
        return _exec_scalar(dbapi_conn, "SELECT @@transaction_read_only")
    except Exception as exc:
        msg = str(exc).lower()
        if "unknown system variable" in msg or "1193" in msg:
            return _exec_scalar(dbapi_conn, "SELECT @@tx_read_only")
        raise


def _enforce_mysql_connection(dbapi_conn: Any, is_begin: bool = False) -> None:
    """Apply and verify MySQL/MariaDB read-only session & transaction settings."""
    if is_begin and not _is_dbapi_autocommit(dbapi_conn):
        _exec_scalar(dbapi_conn, "SET TRANSACTION READ ONLY")
    else:
        _exec_scalar(dbapi_conn, "SET SESSION TRANSACTION READ ONLY")
        _commit_if_not_autocommit(dbapi_conn)
    ro_val = _read_mysql_readonly_flag(dbapi_conn)
    if not is_begin:
        _commit_if_not_autocommit(dbapi_conn)
    if str(ro_val or "").strip().lower() not in ("1", "true", "on"):
        raise ReadOnlyEnforcementError(
            f"MySQL transaction_read_only verification failed (got {ro_val!r})"
        )


def _enforce_oracle_connection(dbapi_conn: Any) -> None:
    """Reset any idle implicit transaction and lock Oracle transaction READ ONLY."""
    if hasattr(dbapi_conn, "rollback"):
        try:
            dbapi_conn.rollback()
        except Exception:
            pass
    _exec_scalar(dbapi_conn, "SET TRANSACTION READ ONLY")


def _enforce_clickhouse_connection(dbapi_conn: Any) -> None:
    """Apply and verify ClickHouse readonly=1 session setting (tolerate already-readonly accounts)."""
    try:
        _exec_scalar(dbapi_conn, "SET readonly = 1")
    except Exception as exc:
        if "readonly" not in str(exc).lower():
            raise
    ro_val = _exec_scalar(dbapi_conn, "SELECT value FROM system.settings WHERE name = 'readonly'")
    if str(ro_val or "").strip() != "1":
        raise ReadOnlyEnforcementError(
            f"ClickHouse readonly setting verification failed (got {ro_val!r})"
        )


def _enforce_duckdb_file_connection(dbapi_conn: Any) -> None:
    """Verify file-backed DuckDB opened cleanly in read_only access mode."""
    mode = _exec_scalar(dbapi_conn, "SELECT current_setting('access_mode')")
    if str(mode or "").strip().lower() != "read_only":
        raise ReadOnlyEnforcementError(
            f"DuckDB file access_mode verification failed (got {mode!r})"
        )


def _apply_dialect_readonly(
    dbapi_conn: Any,
    db_type: str,
    *,
    is_memory: bool,
    apply_sqlite_pragmas: bool,
    is_checkout: bool,
    is_begin: bool,
    already_initialized: bool,
) -> None:
    """Dispatch dialect-specific read-only setup and verification."""
    if db_type == "sqlite":
        _enforce_sqlite_connection(
            dbapi_conn,
            is_checkout=is_checkout,
            apply_pragmas=apply_sqlite_pragmas,
            already_initialized=already_initialized,
        )
        return
    if db_type == "postgresql":
        _enforce_postgresql_connection(dbapi_conn, is_begin=is_begin)
        return
    if db_type == "redshift":
        _enforce_redshift_connection(dbapi_conn, is_begin=is_begin)
        return
    if db_type == "mysql":
        _enforce_mysql_connection(dbapi_conn, is_begin=is_begin)
        return
    handlers = {
        "oracle": _enforce_oracle_connection,
        "clickhouse": _enforce_clickhouse_connection,
    }
    if db_type in handlers:
        handlers[db_type](dbapi_conn)
    elif db_type == "duckdb" and not is_memory:
        _enforce_duckdb_file_connection(dbapi_conn)


def enforce_dbapi_connection_readonly(
    dbapi_connection: Any,
    db_type: str,
    *,
    is_memory: bool = False,
    apply_sqlite_pragmas: bool = False,
    connection_record: Any = None,
    is_checkout: bool = False,
    is_begin: bool = False,
    conn_info: Optional[Dict[str, Any]] = None,
) -> None:
    """Enforce and verify driver-native read-only mode on *dbapi_connection*, failing closed."""
    dbapi_conn = _unwrap_dbapi_connection(dbapi_connection)
    if dbapi_conn is None:
        _fail_closed("Missing underlying DBAPI connection", dbapi_connection, connection_record)

    if not is_checkout:
        _clear_record_verified(connection_record, conn_info)
    already_init = _is_record_verified(connection_record, conn_info) if is_checkout else False

    try:
        with readonly_internal_bypass():
            _apply_dialect_readonly(
                dbapi_conn,
                db_type,
                is_memory=is_memory,
                apply_sqlite_pragmas=apply_sqlite_pragmas,
                is_checkout=is_checkout,
                is_begin=is_begin,
                already_initialized=already_init,
            )
        _mark_record_verified(connection_record, conn_info)
    except ReadOnlyEnforcementError as exc:
        _fail_closed(str(exc), dbapi_conn, connection_record, exc)
    except Exception as exc:
        _fail_closed(
            f"Failed to establish or verify read-only mode for {db_type}",
            dbapi_conn,
            connection_record,
            exc,
        )


def _validate_pragma_tokens(sig: list) -> Tuple[bool, str]:
    """Validate that a PRAGMA statement is strictly a safe read-only schema/config lookup."""
    tokens_upper = [
        (getattr(tok, "normalized", None) or tok.value or "").strip()
        for tok, _ in sig
    ]
    if any(t == "=" for t in tokens_upper):
        return False, "PRAGMA assignment is forbidden in read-only mode"
    # Extract identifier before '(' if present (e.g. PRAGMA main.table_xinfo("t"))
    prefix: list = []
    for tok in tokens_upper[1:]:
        if tok == "(":
            break
        prefix.append(tok.strip('"`[]').lower())
    # Drop optional schema prefix 'schema.'
    pragma_name = prefix[-1] if prefix else ""
    if pragma_name in _SQLITE_TABLE_ARG_PRAGMAS:
        return True, "ok"
    if pragma_name in _SQLITE_SCALAR_READ_PRAGMAS and "(" not in tokens_upper:
        return True, "ok"
    return False, f"PRAGMA '{pragma_name}' is not permitted in read-only mode"


def _has_forbidden_sql_tokens(sig: list, token_mod: Any) -> Optional[str]:
    """Detect DML/DDL/TCL/override verbs or SELECT ... INTO clauses outside literals."""
    kw_types = (token_mod.Keyword, token_mod.Keyword.DDL, token_mod.Keyword.DML, token_mod.Keyword.CTE)
    prev_upper = ""
    for tok, _ in sig:
        is_lit = tok.ttype is not None and (
            tok.ttype in token_mod.Literal or str(tok.ttype).startswith("Token.Literal")
        )
        if is_lit:
            prev_upper = ""
            continue
        val_u = (getattr(tok, "normalized", None) or tok.value or "").strip().upper()
        if val_u in _BLOCKED_SQL_VERBS and (tok.ttype in kw_types or tok.ttype is None or val_u in _BLOCKED_SQL_VERBS):
            if tok.ttype not in (token_mod.Name, token_mod.Name.Builtin):
                return f"blocked keyword '{val_u}'"
        if prev_upper == "INTO" and val_u in ("OUTFILE", "DUMPFILE"):
            return f"INTO {val_u} file write forbidden"
        prev_upper = val_u
    return None


def _has_select_into_clause(sig: list, token_mod: Any) -> bool:
    """Return True when top-level SELECT contains SQL INTO table-creation target."""
    if not sig:
        return False
    first_u = (getattr(sig[0][0], "normalized", None) or sig[0][0].value or "").strip().upper()
    if first_u not in ("SELECT", "WITH"):
        return False
    for tok, depth in sig:
        if depth != 0:
            continue
        if tok.ttype in (token_mod.Literal,) or str(tok.ttype).startswith("Token.Literal"):
            continue
        val_u = (getattr(tok, "normalized", None) or tok.value or "").strip().upper()
        if val_u == "INTO":
            return True
    return False


def _tok_upper(tok: Any) -> str:
    """Return normalized uppercase string for a sqlparse token."""
    return (getattr(tok, "normalized", None) or tok.value or "").strip().upper()


def _validate_diagnostic_statement(first_u: str, sig: list, token_mod: Any) -> Tuple[bool, str]:
    """Validate read-only SHOW/DESCRIBE/EXPLAIN diagnostic commands contain no mutations."""
    start_idx = 1
    if (
        first_u == "SHOW"
        and len(sig) >= 3
        and _tok_upper(sig[1][0]) == "CREATE"
        and _tok_upper(sig[2][0]) in ("TABLE", "VIEW")
    ):
        # Allow MySQL schema reflection: SHOW CREATE TABLE/VIEW <ident>
        start_idx = 3

    tail = sig[start_idx:]
    blocked = _has_forbidden_sql_tokens(tail, token_mod)
    if blocked:
        return False, f"Forbidden SQL inside {first_u}: {blocked}"
    if _contains_disallowed_mutation(tail, token_mod):
        return False, f"Mutation keyword forbidden inside {first_u}"
    return True, "ok"


def is_statement_allowed_under_readonly(sql: str) -> Tuple[bool, str]:
    """Validate at the engine layer that SQL is strictly a single non-mutating read query."""
    if not sql or not sql.strip():
        return False, "Empty SQL statement rejected"

    import sqlparse
    from sqlparse import tokens as T

    active_sigs = [
        sig for sig in (_collect_sql_tokens_with_depth(stmt, T) for stmt in sqlparse.parse(sql)) if sig
    ]
    if len(active_sigs) != 1:
        return False, "Multi-statement SQL is forbidden in read-only mode"

    sig = active_sigs[0]
    first_u = (getattr(sig[0][0], "normalized", None) or sig[0][0].value or "").strip().upper()
    if first_u == "PRAGMA":
        return _validate_pragma_tokens(sig)
    if first_u in _TOP_LEVEL_BLOCKED_VERBS:
        return False, f"Forbidden write or session-override SQL: blocked keyword '{first_u}'"
    if first_u in ("SHOW", "DESCRIBE", "DESC", "EXPLAIN"):
        return _validate_diagnostic_statement(first_u, sig, T)
    if _contains_disallowed_mutation(sig, T):
        return False, "DML/DDL/admin mutation keyword forbidden in read-only mode"
    blocked = _has_forbidden_sql_tokens(sig, T)
    if blocked:
        return False, f"Forbidden write or session-override SQL: {blocked}"
    if _has_select_into_clause(sig, T):
        return False, "SELECT ... INTO write target is forbidden in read-only mode"
    if not _has_read_only_top_verb(sig, T):
        return False, f"Only read-only SELECT/WITH/VALUES queries allowed (got '{first_u}')"
    return True, "ok"


def _detect_engine_db_type(engine: Engine, db_url: Optional[str]) -> Tuple[str, bool]:
    """Resolve normalized backend type and is_memory flag for an Engine."""
    from teshq.core.connectors import UnifiedDatabaseConnector

    url_str = db_url
    if not url_str:
        try:
            url_str = engine.url.render_as_string(hide_password=False)
        except Exception:
            url_str = str(getattr(engine, "url", ""))

    db_type = UnifiedDatabaseConnector.detect_database_type(url_str)
    if not db_type or db_type == "generic":
        raw_dialect = getattr(getattr(engine, "dialect", None), "name", "generic").lower()
        alias_map = {
            "postgres": "postgresql",
            "cockroachdb": "postgresql",
            "mariadb": "mysql",
            "sqlserver": "mssql",
        }
        db_type = alias_map.get(raw_dialect, raw_dialect)
    is_memory = is_sqlite_memory_url(url_str) if db_type == "sqlite" else (":memory:" in (url_str or "").lower())
    return db_type, is_memory


def _attach_pool_readonly_listeners(
    engine: Engine,
    db_type: str,
    is_memory: bool,
    apply_sqlite_pragmas: bool,
) -> None:
    """Attach connect and checkout fail-closed read-only enforcement on *engine*."""

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, connection_record):
        enforce_dbapi_connection_readonly(
            dbapi_connection,
            db_type,
            is_memory=is_memory,
            apply_sqlite_pragmas=apply_sqlite_pragmas,
            connection_record=connection_record,
            is_checkout=False,
        )

    @event.listens_for(engine, "checkout")
    def _on_checkout(dbapi_connection, connection_record, connection_proxy):
        del connection_proxy
        enforce_dbapi_connection_readonly(
            dbapi_connection,
            db_type,
            is_memory=is_memory,
            apply_sqlite_pragmas=False,
            connection_record=connection_record,
            is_checkout=True,
        )


def _attach_execution_readonly_listeners(
    engine: Engine,
    db_type: str,
    is_memory: bool,
) -> None:
    """Attach begin and before_cursor_execute barriers on *engine*."""

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        if _in_internal_bypass():
            return
        raw_conn = getattr(conn, "connection", None)
        dbapi_conn = _unwrap_dbapi_connection(raw_conn)
        rec = getattr(raw_conn, "_connection_record", None)
        conn_info = getattr(conn, "info", None)
        if db_type in ("postgresql", "redshift", "mysql", "oracle", "sqlite"):
            enforce_dbapi_connection_readonly(
                dbapi_conn,
                db_type,
                is_memory=is_memory,
                connection_record=rec,
                is_checkout=True,
                is_begin=True,
                conn_info=conn_info,
            )

    @event.listens_for(engine, "before_cursor_execute")
    def _on_before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        del cursor, parameters, context, executemany
        if _in_internal_bypass():
            return
        raw_conn = getattr(conn, "connection", None)
        dbapi_conn = _unwrap_dbapi_connection(raw_conn)
        rec = getattr(raw_conn, "_connection_record", None)
        conn_info = getattr(conn, "info", None)
        if dbapi_conn is not None and not _is_record_verified(rec, conn_info):
            enforce_dbapi_connection_readonly(
                dbapi_conn,
                db_type,
                is_memory=is_memory,
                connection_record=rec,
                is_checkout=True,
                conn_info=conn_info,
            )

        allowed, reason = is_statement_allowed_under_readonly(statement)
        if not allowed:
            logger.warning(
                "Engine-level read-only SQL barrier rejected statement",
                db_type=db_type,
                reason=reason,
            )
            raise ReadOnlyEnforcementError(
                f"Engine read-only enforcement rejected statement: {reason}"
            )


def ensure_connection_readonly(connection: Any, db_url: Optional[str] = None) -> None:
    """Verify an active SQLAlchemy Connection has read-only enforcement applied."""
    raw_conn = getattr(connection, "connection", None)
    dbapi_conn = _unwrap_dbapi_connection(raw_conn)
    if dbapi_conn is None:
        return
    engine = getattr(connection, "engine", None)
    if engine is not None and isinstance(engine, Engine):
        db_type, is_memory = _detect_engine_db_type(engine, db_url)
        rec = getattr(raw_conn, "_connection_record", None)
        conn_info = getattr(connection, "info", None)
        enforce_dbapi_connection_readonly(
            dbapi_conn,
            db_type,
            is_memory=is_memory,
            connection_record=rec,
            is_checkout=True,
            conn_info=conn_info,
        )


def enforce_engine_readonly(
    engine: Any,
    db_url: Optional[str] = None,
    *,
    apply_sqlite_pragmas: bool = False,
) -> Any:
    """Attach centralized fail-closed read-only enforcement to any SQLAlchemy Engine."""
    if not isinstance(engine, Engine):
        return engine
    if getattr(engine, "_readonly_enforced", False):
        return engine

    db_type, is_memory = _detect_engine_db_type(engine, db_url)
    _attach_pool_readonly_listeners(engine, db_type, is_memory, apply_sqlite_pragmas=apply_sqlite_pragmas)
    _attach_execution_readonly_listeners(engine, db_type, is_memory)

    if apply_sqlite_pragmas and db_type == "sqlite":
        setattr(engine, "_sqlite_optimizations_installed", True)
    setattr(engine, "_readonly_enforced", True)
    return engine
