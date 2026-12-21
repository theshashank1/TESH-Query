"""Comprehensive security tests for mandatory engine/driver-level read-only enforcement."""

import hashlib
import sqlite3
from typing import Any, List
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from teshq.api import TeshQuery
from teshq.core.connection import ConnectionConfig, ConnectionManager
from teshq.core.connectors import (
    DuckDBConnector,
    PostgreSQLConnector,
    SQLiteConnector,
    UnifiedDatabaseConnector,
)
from teshq.core.engine import TeshEngine
from teshq.core.exceptions import ReadOnlyEnforcementError
from teshq.core.introspect import introspect_db
from teshq.core.query import execute_sql_query
from teshq.core.readonly import (
    enforce_dbapi_connection_readonly,
    enforce_engine_readonly,
    is_statement_allowed_under_readonly,
    readonly_internal_bypass,
)
from teshq.core.retry import RetryConfig, is_retryable


def _seed_sqlite_db(path) -> str:
    """Create a populated SQLite test file directly via raw setup handle and return its SHA-256."""
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, owner TEXT, balance REAL)")
    con.execute("CREATE INDEX idx_accounts_owner ON accounts(owner)")
    con.execute("INSERT INTO accounts VALUES (1, 'Alice', 100.0)")
    con.execute("INSERT INTO accounts VALUES (2, 'Bob', 250.5)")
    con.execute("CREATE VIEW v_accounts AS SELECT id, owner FROM accounts")
    con.commit()
    con.close()
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _RecordingCursor:
    """In-memory fake DBAPI cursor capturing SQL commands and serving configured responses."""

    def __init__(self, responses: dict, fail_on: str = "") -> None:
        self.executed: List[str] = []
        self._responses = responses
        self._fail_on = fail_on
        self._last_sql = ""

    def execute(self, sql: str, params: Any = None) -> None:
        del params
        self.executed.append(sql)
        self._last_sql = sql
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError(f"Simulated failure on {sql}")
        for key, val in self._responses.items():
            if key in sql and isinstance(val, Exception):
                raise val

    def fetchone(self):
        for key, val in self._responses.items():
            if key in self._last_sql:
                return (val,)
        return (1,)

    def close(self) -> None:
        pass


class _RecordingDBAPIConn:
    """Minimal DBAPI 2.0 fake connection supporting cursor, commit, rollback, and close."""

    def __init__(self, responses: dict, fail_on: str = "", autocommit: bool = False) -> None:
        self.autocommit = autocommit
        self.responses = responses
        self.fail_on = fail_on
        self.executed: List[str] = []
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self) -> _RecordingCursor:
        cur = _RecordingCursor(self.responses, fail_on=self.fail_on)
        orig_exec = cur.execute

        def _wrapped(sql: str, params: Any = None) -> None:
            self.executed.append(sql)
            orig_exec(sql, params)

        cur.execute = _wrapped  # type: ignore[method-assign]
        return cur

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = True


class TestSQLiteEngineAndDriverReadOnly:
    """Verify live SQLite enforcement via mode=ro URI, PRAGMA query_only, and authorizer."""

    def test_file_uri_mode_ro_strips_rw_override_and_blocks_missing_creation(self, tmp_path):
        db_file = tmp_path / "ro #test db.sqlite"
        orig_hash = _seed_sqlite_db(db_file)

        # Malicious mode=rw attempt inside URL must be stripped and opened strictly with mode=ro
        rw_attempt_url = f"sqlite:///{db_file}?mode=rw&cache=shared"
        engine = UnifiedDatabaseConnector.create_engine(rw_attempt_url)
        try:
            with engine.connect() as conn:
                rows = conn.execute(text("SELECT id, owner FROM accounts ORDER BY id")).fetchall()
                assert rows == [(1, "Alice"), (2, "Bob")]
                assert conn.execute(text("PRAGMA query_only")).scalar() == 1
        finally:
            engine.dispose()

        assert hashlib.sha256(db_file.read_bytes()).hexdigest() == orig_hash

        # Missing file must fail without creating any empty file on disk
        missing = tmp_path / "never_created.sqlite"
        bad_engine = UnifiedDatabaseConnector.create_engine(f"sqlite:///{missing}")
        try:
            with pytest.raises(Exception):
                with bad_engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
            assert not missing.exists()
        finally:
            bad_engine.dispose()

    @pytest.mark.parametrize(
        "write_sql",
        [
            "INSERT INTO accounts VALUES (3, 'Eve', 999.0)",
            "UPDATE accounts SET balance = 0 WHERE id = 1",
            "DELETE FROM accounts WHERE id = 1",
            "REPLACE INTO accounts VALUES (1, 'Mallory', 0.0)",
            "DROP TABLE accounts",
            "ALTER TABLE accounts ADD COLUMN note TEXT",
            "CREATE TABLE shadow (id INT)",
            "CREATE TEMP TABLE t_shadow (id INT)",
            "ATTACH DATABASE ':memory:' AS extra",
            "REINDEX",
            "VACUUM",
            "ANALYZE",
            "PRAGMA query_only = OFF",
            "PRAGMA writable_schema = ON",
            "PRAGMA journal_mode = DELETE",
            "WITH d AS (DELETE FROM accounts RETURNING id) SELECT id FROM d",
            "SELECT 1; DROP TABLE accounts",
            "EXPLAIN ANALYZE DELETE FROM accounts",
            "SET TRANSACTION READ WRITE",
            "BEGIN; INSERT INTO accounts VALUES (4, 'X', 1.0); COMMIT",
        ],
    )
    def test_ast_bypass_write_operations_rejected_on_engine_and_raw_dbapi(self, tmp_path, write_sql):
        db_file = tmp_path / "strict.sqlite"
        orig_hash = _seed_sqlite_db(db_file)
        mgr = ConnectionManager(auto_load=False)
        engine = mgr.get_engine(f"sqlite:///{db_file}", engine_name="strict_db")
        try:
            # 1. Direct execute_sql_query bypasses sql_validator.py completely
            with pytest.raises(ReadOnlyEnforcementError):
                execute_sql_query(f"sqlite:///{db_file}", write_sql)

            # 2. Direct ConnectionManager connection bypasses sql_validator.py
            with mgr.get_connection(f"sqlite:///{db_file}", engine_name="strict_db") as conn:
                with pytest.raises(ReadOnlyEnforcementError):
                    conn.execute(text(write_sql))

            # 3. Raw DBAPI cursor completely bypasses SQLAlchemy before_cursor_execute too
            raw = engine.raw_connection()
            try:
                cur = raw.cursor()
                # Multi-statement SQL raises sqlite3.Warning on Python 3.10 and ProgrammingError on 3.11+
                with pytest.raises(
                    (sqlite3.DatabaseError, sqlite3.OperationalError, sqlite3.ProgrammingError, sqlite3.Warning)
                ):
                    cur.execute(write_sql)
            finally:
                raw.close()

            # Read queries still work after every rejected write attempt
            rows = mgr.execute_query_with_timeout(
                f"sqlite:///{db_file}",
                "SELECT COUNT(*) AS cnt FROM accounts",
                engine_name="strict_db",
            )
            assert rows == [{"cnt": 2}]
        finally:
            mgr.clear_all()

        assert hashlib.sha256(db_file.read_bytes()).hexdigest() == orig_hash

    def test_introspection_and_views_work_under_strict_readonly(self, tmp_path):
        db_file = tmp_path / "introspect_ro.sqlite"
        orig_hash = _seed_sqlite_db(db_file)

        schema = introspect_db(f"sqlite:///{db_file}", include_sample_data=True)
        assert "accounts" in schema["tables"]
        assert "v_accounts" in schema["tables"]
        assert schema["tables"]["accounts"]["row_count"] == 2
        assert hashlib.sha256(db_file.read_bytes()).hexdigest() == orig_hash

    def test_byoe_prepopulated_memory_and_file_engines_are_locked_readonly(self, tmp_path):
        # 1. Pre-populated :memory: SingletonThreadPool BYOE engine
        mem_engine = create_engine("sqlite:///:memory:")
        with mem_engine.begin() as conn:
            conn.execute(text("CREATE TABLE secrets (id INT PRIMARY KEY, token TEXT)"))
            conn.execute(text("INSERT INTO secrets VALUES (1, 'ok')"))

        client = TeshQuery(engine=mem_engine, gemini_api_key="test-key")
        # Reads succeed
        assert client.execute_query("SELECT id, token FROM secrets").results == [{"id": 1, "token": "ok"}]
        # Direct write even via raw engine or execute_query(read_only=False) must be rejected
        with pytest.raises(ReadOnlyEnforcementError):
            client.execute_query("DELETE FROM secrets WHERE id = :id", parameters={"id": 1}, read_only=False)
        with mem_engine.connect() as conn:
            with pytest.raises(ReadOnlyEnforcementError):
                conn.execute(text("INSERT INTO secrets VALUES (2, 'bad')"))
        mem_engine.dispose()

        # 2. TeshEngine BYOE file engine
        db_file = tmp_path / "byoe_file.sqlite"
        _seed_sqlite_db(db_file)
        ext_file_engine = create_engine(f"sqlite:///{db_file}")
        with patch("teshq.core.connection.connection_manager._engines", {}):
            TeshEngine(engine=ext_file_engine, connection_name="byoe_ro", api_key="test-key", provider="google")
            with ext_file_engine.connect() as conn:
                assert conn.execute(text("SELECT COUNT(*) FROM accounts")).scalar() == 2
                with pytest.raises(ReadOnlyEnforcementError):
                    conn.execute(text("UPDATE accounts SET balance = 0"))
        ext_file_engine.dispose()


class TestConnectionPoolAndFailClosedSecurity:
    """Verify pool checkout reuse, reconnect enforcement, tamper detection, and fail-closed errors."""

    def test_queue_pool_preserves_readonly_across_reuse_and_error_recovery(self, tmp_path):
        db_file = tmp_path / "pooled.sqlite"
        _seed_sqlite_db(db_file)

        pool_engine = create_engine(
            f"sqlite:///{db_file}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
        )
        enforce_engine_readonly(pool_engine, f"sqlite:///{db_file}")
        try:
            # First checkout: query + failed write attempt inside transaction
            with pool_engine.connect() as conn:
                assert conn.execute(text("SELECT COUNT(*) FROM accounts")).scalar() == 2
                with pytest.raises(ReadOnlyEnforcementError):
                    conn.execute(text("INSERT INTO accounts VALUES (9, 'Evil', 1.0)"))
                conn.rollback()

            # Second checkout reuses same single pooled DBAPI connection
            with pool_engine.connect() as conn:
                assert conn.execute(text("PRAGMA query_only")).scalar() == 1
                with pytest.raises(ReadOnlyEnforcementError):
                    conn.execute(text("DELETE FROM accounts"))
                assert conn.execute(text("SELECT COUNT(*) FROM accounts")).scalar() == 2

            # Transaction block boundary (begin -> rollback -> begin) remains read-only
            with pool_engine.begin() as conn:
                with pytest.raises(ReadOnlyEnforcementError):
                    conn.execute(text("CREATE TABLE rogue (x INT)"))
        finally:
            pool_engine.dispose()

    def test_checkout_tamper_detection_invalidates_and_fails_closed(self, tmp_path):
        db_file = tmp_path / "tamper.sqlite"
        _seed_sqlite_db(db_file)

        pool_engine = create_engine(f"sqlite:///{db_file}", poolclass=QueuePool, pool_size=1, max_overflow=0)
        enforce_engine_readonly(pool_engine, f"sqlite:///{db_file}")
        try:
            with pool_engine.connect() as conn:
                assert conn.execute(text("SELECT 1")).scalar() == 1

            # Simulate someone disabling query_only outside SQLAlchemy before next checkout
            # (use a permissive callable rather than None because Python 3.10 treats None as non-callable)
            raw = pool_engine.raw_connection()
            rec = raw._connection_record
            inner = raw.driver_connection
            inner.set_authorizer(lambda *_args: sqlite3.SQLITE_OK)
            inner.execute("PRAGMA query_only = OFF")
            raw.close()

            with pytest.raises(ReadOnlyEnforcementError):
                pool_engine.connect()
            # Connection record must be invalidated/cleared rather than returned writable
            assert rec.dbapi_connection is None
        finally:
            pool_engine.dispose()

    def test_fail_closed_error_is_never_retried_and_closes_bad_connection(self):
        err = ReadOnlyEnforcementError("cannot establish read-only mode")
        assert is_retryable(err, RetryConfig()) is False

        bad_pg = _RecordingDBAPIConn(responses={"SHOW transaction_read_only": "off"})
        mock_rec = MagicMock()
        with pytest.raises(ReadOnlyEnforcementError):
            enforce_dbapi_connection_readonly(bad_pg, "postgresql", connection_record=mock_rec)
        mock_rec.invalidate.assert_called_once()
        assert bad_pg.closed is True
        assert bad_pg.rolled_back == 1

        mgr = ConnectionManager(ConnectionConfig(), auto_load=False)
        with patch.object(mgr, "get_connection", side_effect=err):
            with pytest.raises(ReadOnlyEnforcementError):
                mgr.execute_query_with_timeout("postgresql://u:p@h/db", "SELECT 1")


class TestMultiDialectReadOnlyEnforcement:
    """Verify PostgreSQL, MySQL/MariaDB, Redshift, Oracle, ClickHouse, and DuckDB driver enforcement."""

    def test_postgresql_session_transaction_verify_and_fail_closed(self):
        pg_args = PostgreSQLConnector().get_engine_args("postgresql://u:p@h:5432/db", {})
        assert "default_transaction_read_only=on" in pg_args["connect_args"]["options"]
        async_args = PostgreSQLConnector().get_engine_args("postgresql+asyncpg://u:p@h:5432/db", {})
        assert async_args["connect_args"]["server_settings"]["default_transaction_read_only"] == "on"

        conn = _RecordingDBAPIConn(responses={"SHOW transaction_read_only": "on"})
        enforce_dbapi_connection_readonly(conn, "postgresql")
        assert "SET default_transaction_read_only = on" in conn.executed
        assert "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY" in conn.executed
        assert "SHOW transaction_read_only" in conn.executed
        assert conn.committed == 2
        assert not conn.closed

        conn_tx = _RecordingDBAPIConn(responses={"SHOW transaction_read_only": "on"})
        enforce_dbapi_connection_readonly(conn_tx, "postgresql", is_checkout=True, is_begin=True)
        assert "SET TRANSACTION READ ONLY" in conn_tx.executed
        assert conn_tx.committed == 0

    def test_mysql_and_mariadb_session_verify_and_tx_read_only_fallback(self):
        conn = _RecordingDBAPIConn(responses={"SELECT @@transaction_read_only": 1}, autocommit=True)
        enforce_dbapi_connection_readonly(conn, "mysql")
        assert "SET SESSION TRANSACTION READ ONLY" in conn.executed
        assert "SELECT @@transaction_read_only" in conn.executed
        assert not conn.closed

        # Legacy MySQL 5.6 / older MariaDB falling back from unknown @@transaction_read_only -> @@tx_read_only
        legacy = _RecordingDBAPIConn(
            responses={
                "SELECT @@transaction_read_only": RuntimeError("Unknown system variable 'transaction_read_only'"),
                "SELECT @@tx_read_only": 1,
            },
            autocommit=True,
        )
        enforce_dbapi_connection_readonly(legacy, "mysql")
        assert "SELECT @@tx_read_only" in legacy.executed
        assert not legacy.closed

        # Fail closed when MySQL stays writable (0)
        writable = _RecordingDBAPIConn(responses={"SELECT @@transaction_read_only": 0}, autocommit=True)
        with pytest.raises(ReadOnlyEnforcementError):
            enforce_dbapi_connection_readonly(writable, "mysql")
        assert writable.closed is True

    def test_redshift_oracle_clickhouse_and_duckdb_file_enforcement(self):
        rs = _RecordingDBAPIConn(responses={"SHOW transaction_read_only": "on"})
        enforce_dbapi_connection_readonly(rs, "redshift")
        assert "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY" in rs.executed

        ora = _RecordingDBAPIConn(responses={})
        enforce_dbapi_connection_readonly(ora, "oracle")
        assert "SET TRANSACTION READ ONLY" in ora.executed
        assert ora.rolled_back == 1

        ch = _RecordingDBAPIConn(responses={"system.settings": "1"})
        enforce_dbapi_connection_readonly(ch, "clickhouse")
        assert "SET readonly = 1" in ch.executed

        duck_args = DuckDBConnector().get_engine_args("duckdb:///analytics.duckdb", {})
        assert duck_args["connect_args"]["read_only"] is True
        duck = _RecordingDBAPIConn(responses={"current_setting('access_mode')": "read_only"})
        enforce_dbapi_connection_readonly(duck, "duckdb", is_memory=False)
        assert not duck.closed

        duck_rw = _RecordingDBAPIConn(responses={"current_setting('access_mode')": "read_write"})
        with pytest.raises(ReadOnlyEnforcementError):
            enforce_dbapi_connection_readonly(duck_rw, "duckdb", is_memory=False)
        assert duck_rw.closed is True

    def test_statement_barrier_permits_reads_and_blocks_overrides(self):
        for ok_sql in (
            "SELECT 1",
            "WITH cte AS (SELECT id FROM t) SELECT id FROM cte",
            "SELECT * FROM logs WHERE msg = 'DROP TABLE users; SET TRANSACTION READ WRITE'",
            "PRAGMA table_info('users')",
            "PRAGMA synchronous",
            "SHOW transaction_read_only",
            "EXPLAIN SELECT id FROM t",
        ):
            allowed, reason = is_statement_allowed_under_readonly(ok_sql)
            assert allowed is True, f"{ok_sql} rejected: {reason}"

        for bad_sql in (
            "SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE",
            "SET @@transaction_read_only = 0",
            "SET readonly = 0",
            "ALTER SESSION SET READ_WRITE",
            "CALL dangerous_proc()",
            "EXEC sp_executesql N'DROP TABLE t'",
            "DO $$ BEGIN DELETE FROM t; END $$",
            "SELECT * INTO new_tbl FROM users",
            "SELECT * FROM users INTO OUTFILE '/tmp/out.csv'",
            "PRAGMA query_only = OFF",
            "PRAGMA query_only(0)",
            "COPY (SELECT * FROM t) TO '/tmp/x.csv'",
        ):
            allowed, _ = is_statement_allowed_under_readonly(bad_sql)
            assert allowed is False, f"{bad_sql} should have been rejected"

    def test_internal_timeout_bypass_runs_safely_on_fallback_engine(self, tmp_path):
        from teshq.core.sql_validator import validate_sql

        with readonly_internal_bypass():
            # Context manager unwinds cleanly even under nested calls
            with readonly_internal_bypass():
                pass
        mock_conn = MagicMock()
        ConnectionManager._set_query_timeout(mock_conn, "postgresql://u:p@h:5432/db", 15)
        assert "statement_timeout = 15000" in str(mock_conn.execute.call_args[0][0])

        assert SQLiteConnector().normalize_url("sqlite:///:memory:") == "sqlite:///:memory:"

        # Constrained writes that intentionally pass AST sql_validator must STILL be blocked at engine layer
        db_file = tmp_path / "ast_pass_engine_block.sqlite"
        orig_hash = _seed_sqlite_db(db_file)
        for ast_allowed_write, params in (
            ("DELETE FROM accounts WHERE id = :id", {"id": 1}),
            ("UPDATE accounts SET owner = :owner WHERE id = :id", {"owner": "Hacked", "id": 1}),
            (
                "WITH tgt AS (SELECT id FROM accounts WHERE id > 0) DELETE FROM accounts WHERE id IN (SELECT id FROM tgt)",
                {},
            ),
        ):
            validate_sql(ast_allowed_write)  # Confirms AST validator alone allows these
            with pytest.raises(ReadOnlyEnforcementError):
                execute_sql_query(f"sqlite:///{db_file}", ast_allowed_write, parameters=params)

        assert hashlib.sha256(db_file.read_bytes()).hexdigest() == orig_hash

    def test_reconnect_and_parameterized_and_ddl_blocks(self, tmp_path):
        db_file = tmp_path / "reconnect.sqlite"
        orig_hash = _seed_sqlite_db(db_file)

        pool_engine = create_engine(f"sqlite:///{db_file}", poolclass=QueuePool, pool_size=1, max_overflow=0)
        enforce_engine_readonly(pool_engine, f"sqlite:///{db_file}")
        try:
            # First connection
            with pool_engine.connect() as conn1:
                conn1.invalidate()  # Force stale/disconnected invalidation

            # Next connect triggers pool reconnect to fresh DBAPI connection and re-applies read-only
            with pool_engine.connect() as conn2:
                assert conn2.execute(text("PRAGMA query_only")).scalar() == 1
                for blocked_stmt, params in (
                    ("INSERT INTO accounts VALUES (:id, :owner, :bal)", {"id": 99, "owner": "Z", "bal": 0.0}),
                    ("TRUNCATE TABLE accounts", {}),
                    ("MERGE INTO accounts USING accounts s ON accounts.id = s.id WHEN MATCHED THEN DELETE", {}),
                    ("GRANT ALL ON accounts TO public", {}),
                    ("CREATE VIEW v_evil AS SELECT * FROM accounts", {}),
                    ("CREATE TRIGGER tr_evil AFTER INSERT ON accounts BEGIN SELECT 1; END", {}),
                ):
                    with pytest.raises(ReadOnlyEnforcementError):
                        conn2.execute(text(blocked_stmt), params)
        finally:
            pool_engine.dispose()

        assert hashlib.sha256(db_file.read_bytes()).hexdigest() == orig_hash

    def test_live_duckdb_file_readonly_enforcement(self, tmp_path):
        duckdb = pytest.importorskip("duckdb")
        pytest.importorskip("duckdb_engine")

        db_file = tmp_path / "analytics.duckdb"
        setup_con = duckdb.connect(str(db_file))
        setup_con.execute(
            "CREATE TABLE metrics (id INTEGER, metric VARCHAR, comment VARCHAR, val DOUBLE)"
        )
        setup_con.execute(
            "INSERT INTO metrics VALUES (1, 'latency_ms', 'p95 steady', 12.5), (2, 'qps', 'peak load', 420.0)"
        )
        setup_con.close()
        orig_hash = hashlib.sha256(db_file.read_bytes()).hexdigest()

        db_url = f"duckdb:///{db_file}"
        schema = introspect_db(db_url)
        assert "metrics" in schema["tables"]
        col_names = [c["name"] for c in schema["tables"]["metrics"]["columns"]]
        assert col_names == ["id", "metric", "comment", "val"]

        rows = execute_sql_query(
            db_url,
            "SELECT id, comment, val FROM metrics ORDER BY id",
        )
        assert rows == [
            {"id": 1, "comment": "p95 steady", "val": 12.5},
            {"id": 2, "comment": "peak load", "val": 420.0},
        ]

        connector = DuckDBConnector()
        assert connector.get_engine_args(db_url, {})["connect_args"]["read_only"] is True

        eng = UnifiedDatabaseConnector().create_engine(db_url)
        try:
            with eng.connect() as conn:
                mode = conn.execute(text("SELECT current_setting('access_mode')")).scalar()
                assert str(mode).lower() == "read_only"

                for bad_sql in (
                    "INSERT INTO metrics VALUES (3, 'err', 'bad', 1.0)",
                    "UPDATE metrics SET val = 0 WHERE id = 1",
                    "DELETE FROM metrics WHERE id = 1",
                    "CREATE TABLE rogue (x INT)",
                    "DROP TABLE metrics",
                    "ALTER TABLE metrics ADD COLUMN extra INT",
                    "COMMENT ON TABLE metrics IS 'hack'",
                ):
                    with pytest.raises(ReadOnlyEnforcementError):
                        conn.execute(text(bad_sql))

            raw = eng.raw_connection()
            try:
                cur = raw.cursor()
                with pytest.raises(Exception) as exc_info:
                    cur.execute("INSERT INTO metrics VALUES (99, 'raw', 'bypass', 0.0)")
                assert "read-only" in str(exc_info.value).lower()
            finally:
                raw.close()
        finally:
            eng.dispose()

        assert hashlib.sha256(db_file.read_bytes()).hexdigest() == orig_hash

    def test_show_create_table_allowed_while_show_create_procedure_blocked(self):
        ok_tbl, reason_tbl = is_statement_allowed_under_readonly("SHOW CREATE TABLE `items`")
        assert ok_tbl is True, reason_tbl
        ok_view, reason_view = is_statement_allowed_under_readonly("SHOW CREATE VIEW `v_items`")
        assert ok_view is True, reason_view

        bad_proc, _ = is_statement_allowed_under_readonly("SHOW CREATE PROCEDURE sp_hack")
        assert bad_proc is False
        bad_multi, _ = is_statement_allowed_under_readonly("SHOW CREATE TABLE items; DROP TABLE items")
        assert bad_multi is False

    def test_postgresql_psycopg_engine_wiring_attaches_readonly(self):
        pytest.importorskip("psycopg")
        pg_url = "postgresql+psycopg://ro:pw@127.0.0.1:5432/analytics"
        args = PostgreSQLConnector().get_engine_args(pg_url, {})
        assert "-c default_transaction_read_only=on" in args.get("connect_args", {}).get("options", "")
        eng = UnifiedDatabaseConnector().create_engine(pg_url)
        try:
            assert getattr(eng, "_readonly_enforced", False) is True
        finally:
            eng.dispose()

    def test_pymysql_callable_autocommit_cockroach_and_prelocked_clickhouse(self):
        class _PyMySQLStyleConn:
            def __init__(self, autocommit_mode: bool = False):
                self.autocommit_mode = autocommit_mode
                self.executed = []
                self.commits = 0
                self.closed = False

            def autocommit(self, enabled: bool) -> None:
                self.autocommit_mode = enabled

            def cursor(self):
                outer = self

                class _Cur:
                    def execute(self, sql):
                        outer.executed.append(sql)
                        self._sql = sql

                    def fetchone(self):
                        return (1,) if "transaction_read_only" in self._sql else None

                    def close(self):
                        pass

                return _Cur()

            def commit(self):
                self.commits += 1

            def rollback(self):
                pass

            def close(self):
                self.closed = True

        pym_conn = _PyMySQLStyleConn(autocommit_mode=False)
        enforce_dbapi_connection_readonly(pym_conn, "mysql", is_begin=False)
        assert pym_conn.commits >= 1
        enforce_dbapi_connection_readonly(pym_conn, "mysql", is_begin=True)
        assert "SET TRANSACTION READ ONLY" in pym_conn.executed

        ch_ro = _RecordingDBAPIConn(
            responses={
                "SET readonly = 1": RuntimeError("DB::Exception: Cannot modify 'readonly' setting in readonly mode"),
                "SELECT value FROM system.settings WHERE name = 'readonly'": "1",
            }
        )
        enforce_dbapi_connection_readonly(ch_ro, "clickhouse")
        assert not ch_ro.closed

        crdb = _RecordingDBAPIConn(
            responses={
                "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY": RuntimeError(
                    "unimplemented: SET SESSION CHARACTERISTICS is not supported"
                ),
                "SHOW transaction_read_only": "on",
            }
        )
        enforce_dbapi_connection_readonly(crdb, "postgresql")
        assert "SET default_transaction_read_only = on" in crdb.executed
        assert crdb.rolled_back >= 1
        assert not crdb.closed
