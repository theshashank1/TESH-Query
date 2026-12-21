"""Live ephemeral MySQL server read-only enforcement integration tests."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from teshq.core.connectors import UnifiedDatabaseConnector
from teshq.core.exceptions import ReadOnlyEnforcementError
from teshq.core.introspect import introspect_db
from teshq.core.query import execute_sql_query
from teshq.core.readonly import enforce_engine_readonly
from teshq.core.sql_validator import validate_sql


def _find_mysqld_binary() -> str | None:
    """Return path to mysqld binary if installed locally."""
    found = shutil.which("mysqld")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/mysqld", "/usr/local/bin/mysqld"):
        if os.path.exists(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _pick_free_port() -> int:
    """Bind an ephemeral TCP port on loopback and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_mysql_ready(
    pymysql_mod, port: int, proc: subprocess.Popen[str], timeout_s: float = 20.0
) -> None:
    """Poll loopback MySQL port until connections succeed or fail fast if mysqld exits."""
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            stderr_out = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"mysqld exited early ({proc.returncode}): {stderr_out.strip()}")
        try:
            conn = pymysql_mod.connect(host="127.0.0.1", port=port, user="root", connect_timeout=2)
            conn.close()
            return
        except Exception as exc:
            last_err = exc
            time.sleep(0.25)
    raise TimeoutError(f"Ephemeral mysqld failed to become ready on 127.0.0.1:{port}: {last_err}")


def _seed_mysql_instance(pymysql_mod, port: int) -> None:
    """Create schema, test table, sample rows, and least-privilege reader account."""
    conn = pymysql_mod.connect(host="127.0.0.1", port=port, user="root", autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE DATABASE teshq_ro_test")
            cur.execute("USE teshq_ro_test")
            cur.execute(
                "CREATE TABLE items (id INT PRIMARY KEY, title VARCHAR(100) NOT NULL, qty INT NOT NULL)"
            )
            cur.execute("INSERT INTO items (id, title, qty) VALUES (1, 'Widget', 10), (2, 'Gadget', 25)")
            cur.execute("CREATE USER 'ro_reader'@'127.0.0.1' IDENTIFIED BY 'ro_pass_123'")
            cur.execute("GRANT SELECT ON teshq_ro_test.* TO 'ro_reader'@'127.0.0.1'")
            cur.execute("FLUSH PRIVILEGES")
    finally:
        conn.close()


@pytest.fixture(scope="module")
def live_mysql_urls(tmp_path_factory) -> Iterator[dict[str, str]]:
    """Spin up an ephemeral local mysqld process in tmp_path and tear it down cleanly."""
    mysqld_bin = _find_mysqld_binary()
    if not mysqld_bin:
        pytest.skip("mysqld binary not installed locally")
    pymysql_mod = pytest.importorskip("pymysql")

    srv_dir: Path = tmp_path_factory.mktemp("mysql_ro_srv")
    data_dir = srv_dir / "data"
    tmp_dir = srv_dir / "tmp"
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    init_res = subprocess.run(
        [mysqld_bin, "--initialize-insecure", f"--datadir={data_dir}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if init_res.returncode != 0:
        pytest.skip(f"mysqld --initialize-insecure failed: {init_res.stderr.strip()}")

    port = _pick_free_port()
    pid_path = srv_dir / "mysql.pid"
    with tempfile.TemporaryDirectory(prefix="mq_", dir="/tmp") as sock_dir:
        sock_path = Path(sock_dir) / "m.sock"
        proc = subprocess.Popen(
            [
                mysqld_bin,
                f"--datadir={data_dir}",
                f"--tmpdir={tmp_dir}",
                f"--port={port}",
                "--bind-address=127.0.0.1",
                f"--socket={sock_path}",
                f"--pid-file={pid_path}",
                "--mysqlx=OFF",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _wait_for_mysql_ready(pymysql_mod, port, proc)
            _seed_mysql_instance(pymysql_mod, port)
            yield {
                "root_url": f"mysql+pymysql://root@127.0.0.1:{port}/teshq_ro_test",
                "reader_url": f"mysql+pymysql://ro_reader:ro_pass_123@127.0.0.1:{port}/teshq_ro_test",
            }
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


class TestLiveMySQLReadOnlyEnforcement:
    """Verify read-only guarantees against a live MySQL daemon and PyMySQL driver."""

    def test_mysql_introspection_and_select_succeed(self, live_mysql_urls: dict[str, str]) -> None:
        url = live_mysql_urls["root_url"]
        schema = introspect_db(url)
        assert "items" in schema["tables"]
        cols = [c["name"] for c in schema["tables"]["items"]["columns"]]
        assert cols == ["id", "title", "qty"]

        rows = execute_sql_query(url, "SELECT id, title, qty FROM items ORDER BY id")
        assert rows == [
            {"id": 1, "title": "Widget", "qty": 10},
            {"id": 2, "title": "Gadget", "qty": 25},
        ]

        ro_flag = execute_sql_query(url, "SELECT @@transaction_read_only AS ro")
        assert ro_flag == [{"ro": 1}]

    def test_mysql_engine_barrier_blocks_ast_bypass_and_mutations(
        self, live_mysql_urls: dict[str, str]
    ) -> None:
        url = live_mysql_urls["root_url"]
        for ast_allowed_sql, params in (
            ("DELETE FROM items WHERE id = :id", {"id": 1}),
            ("UPDATE items SET qty = :qty WHERE id = :id", {"qty": 999, "id": 1}),
        ):
            validate_sql(ast_allowed_sql)
            with pytest.raises(ReadOnlyEnforcementError):
                execute_sql_query(url, ast_allowed_sql, parameters=params)

        eng = UnifiedDatabaseConnector().create_engine(url)
        try:
            with eng.connect() as conn:
                for blocked_sql in (
                    "INSERT INTO items (id, title, qty) VALUES (3, 'Hack', 1)",
                    "DROP TABLE items",
                    "ALTER TABLE items ADD COLUMN note VARCHAR(20)",
                    "TRUNCATE TABLE items",
                    "CREATE TABLE evil (id INT)",
                    "SET SESSION TRANSACTION READ WRITE",
                    "SET @@transaction_read_only = 0",
                    "LOAD DATA INFILE '/etc/passwd' INTO TABLE items",
                ):
                    with pytest.raises(ReadOnlyEnforcementError):
                        conn.execute(text(blocked_sql))
        finally:
            eng.dispose()

    def test_mysql_driver_native_session_lock_rejects_raw_writes(
        self, live_mysql_urls: dict[str, str]
    ) -> None:
        import pymysql

        for url_key in ("root_url", "reader_url"):
            eng = UnifiedDatabaseConnector().create_engine(live_mysql_urls[url_key])
            try:
                raw = eng.raw_connection()
                try:
                    with raw.cursor() as cur:
                        cur.execute("SELECT @@transaction_read_only")
                        assert cur.fetchone()[0] == 1

                        for dml_sql in (
                            "INSERT INTO items (id, title, qty) VALUES (99, 'RawHack', 0)",
                            "UPDATE items SET qty = 0 WHERE id = 1",
                            "DELETE FROM items WHERE id = 1",
                            "TRUNCATE TABLE items",
                            "REPLACE INTO items (id, title, qty) VALUES (1, 'Replaced', 0)",
                        ):
                            with pytest.raises(pymysql.err.OperationalError) as exc_info:
                                cur.execute(dml_sql)
                            # 1792: ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION (even root blocked)
                            # 1142: ER_TABLEACCESS_DENIED_ERROR (for SELECT-only reader account)
                            expected_codes = (1792,) if url_key == "root_url" else (1142, 1792)
                            assert exc_info.value.args[0] in expected_codes

                        if url_key == "reader_url":
                            with pytest.raises(pymysql.err.OperationalError):
                                cur.execute("CREATE TABLE raw_evil (id INT)")
                            with pytest.raises(pymysql.err.OperationalError):
                                cur.execute("DROP TABLE items")
                finally:
                    raw.close()
            finally:
                eng.dispose()

    def test_mysql_queue_pool_checkout_and_reconnect_preserve_readonly(
        self, live_mysql_urls: dict[str, str]
    ) -> None:
        url = live_mysql_urls["root_url"]
        pool_eng = create_engine(url, poolclass=QueuePool, pool_size=1, max_overflow=0)
        enforce_engine_readonly(pool_eng, url)
        try:
            with pool_eng.connect() as conn1:
                assert conn1.execute(text("SELECT @@transaction_read_only")).scalar() == 1
                conn1.rollback()

            # Checkout pooled connection across transaction boundary
            with pool_eng.connect() as conn2:
                assert conn2.execute(text("SELECT @@transaction_read_only")).scalar() == 1
                conn2.invalidate()

            # Reconnect after invalidation must re-apply MySQL read-only state
            with pool_eng.connect() as conn3:
                assert conn3.execute(text("SELECT @@transaction_read_only")).scalar() == 1
                rows = conn3.execute(text("SELECT COUNT(*) FROM items")).scalar()
                assert rows == 2
        finally:
            pool_eng.dispose()
