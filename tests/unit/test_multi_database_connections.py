"""
Unit tests for TESH-Query Multi-Database Connection Management.

Verifies named connection lifecycle, independent SQLAlchemy engine pools,
credential masking, environment variable resolution, and engine disposal.
"""

import json
import os
from pathlib import Path
import sqlite3

import pytest

from teshq.core.connection import (
    ConnectionManager,
    DatabaseConnection,
    expand_connection_url,
    mask_database_url,
)


class TestConnectionUrlSecurity:
    """Test URL parsing, masking, and environment variable expansion."""

    def test_mask_password_in_postgresql_url(self):
        url = "postgresql://myuser:SuperSecretPassword123@db.prod.internal:5432/orders_db"
        masked = mask_database_url(url)
        assert "SuperSecretPassword123" not in masked
        assert "myuser" in masked
        assert "db.prod.internal" in masked
        assert "orders_db" in masked

    def test_mask_password_in_mysql_url(self):
        url = "mysql+pymysql://admin:P@ssw0rd!@10.0.0.15:3306/analytics"
        masked = mask_database_url(url)
        assert "P@ssw0rd!" not in masked
        assert "admin" in masked

    def test_sqlite_url_preserves_path(self):
        url = "sqlite:///testing/databases/ecommerce.sqlite"
        masked = mask_database_url(url)
        assert masked == "sqlite:///testing/databases/ecommerce.sqlite"

    def test_expand_connection_url_from_environ(self, monkeypatch):
        monkeypatch.setenv("TEST_DB_HOST", "db.example.org")
        monkeypatch.setenv("TEST_DB_PORT", "5433")
        monkeypatch.setenv("TEST_DB_NAME", "warehouse")

        raw_url = "postgresql://user:pass@${TEST_DB_HOST}:${TEST_DB_PORT}/${TEST_DB_NAME}"
        expanded = expand_connection_url(raw_url)
        assert "db.example.org:5433/warehouse" in expanded

    def test_expand_connection_url_with_default_fallback(self):
        raw_url = "postgresql://user:pass@${UNDEFINED_VAR_XYZ:-localhost}:5432/mydb"
        expanded = expand_connection_url(raw_url)
        assert "localhost:5432/mydb" in expanded


class TestDatabaseConnectionDataclass:
    """Test DatabaseConnection representation and serialization safety."""

    def test_repr_never_leaks_password(self):
        secret_url = "postgresql://app_user:ultra_confidential_pass@host:5432/dbname"
        conn = DatabaseConnection(
            name="prod_pg",
            db_url=secret_url,
            dialect="postgresql",
            description="Production PG"
        )
        repr_str = repr(conn)
        str_str = str(conn)

        assert "ultra_confidential_pass" not in repr_str
        assert "ultra_confidential_pass" not in str_str
        assert "prod_pg" in repr_str

    def test_to_dict_masks_secret_by_default(self):
        secret_url = "postgresql://app_user:ultra_confidential_pass@host:5432/dbname"
        conn = DatabaseConnection(name="prod_pg", db_url=secret_url, dialect="postgresql")
        data = conn.to_dict(mask_secret=True)

        assert "ultra_confidential_pass" not in data["url"]
        assert data["name"] == "prod_pg"


class TestConnectionManagerLifecycle:
    """Test adding, retrieving, listing, testing, and removing connections."""

    @pytest.fixture
    def manager(self):
        """Create an isolated ConnectionManager instance."""
        mgr = ConnectionManager()
        # Clean existing state for clean test run
        mgr.clear_all()
        return mgr

    def test_add_and_retrieve_named_connection(self, manager, tmp_path):
        db_file = tmp_path / "source1.sqlite"
        db_file.touch()
        url = f"sqlite:///{db_file}"

        conn = manager.add_connection(name="source1", db_url=url, description="Test Source 1")
        assert conn.name == "source1"
        assert str(conn.dialect).lower() == "sqlite"

        retrieved = manager.get_named_connection("source1")
        assert retrieved.name == "source1"
        assert retrieved.db_url == url

    def test_add_duplicate_connection_raises_error(self, manager, tmp_path):
        db_file = tmp_path / "dup.sqlite"
        db_file.touch()
        url = f"sqlite:///{db_file}"

        manager.add_connection(name="dup_test", db_url=url)
        with pytest.raises(ValueError, match="already exists"):
            manager.add_connection(name="dup_test", db_url=url)

    def test_invalid_url_raises_value_error(self, manager):
        with pytest.raises(ValueError, match="Invalid database URL"):
            manager.add_connection(name="invalid", db_url="not_a_valid_url")

    def test_get_nonexistent_connection_raises_key_error(self, manager):
        with pytest.raises(KeyError, match="not found"):
            manager.get_named_connection("missing")

    def test_list_connections_returns_all_metadata(self, manager, tmp_path):
        db1 = tmp_path / "db1.sqlite"
        db2 = tmp_path / "db2.sqlite"
        db1.touch()
        db2.touch()

        manager.add_connection(name="db1", db_url=f"sqlite:///{db1}", description="DB 1")
        manager.add_connection(name="db2", db_url=f"sqlite:///{db2}", description="DB 2")

        conns = manager.list_connections()
        names = [c["name"] for c in conns]
        assert "db1" in names
        assert "db2" in names

    def test_set_and_get_default_connection(self, manager, tmp_path):
        db1 = tmp_path / "db1.sqlite"
        db1.touch()
        url = f"sqlite:///{db1}"

        manager.add_connection(name="primary", db_url=url)
        manager.set_default_connection("primary")

        default_conn = manager.get_named_connection("default")
        assert default_conn.name == "primary"

    def test_engine_pool_isolation_and_disposal(self, manager, tmp_path):
        db1 = tmp_path / "pool1.sqlite"
        db2 = tmp_path / "pool2.sqlite"
        db1.touch()
        db2.touch()

        url1 = f"sqlite:///{db1}"
        url2 = f"sqlite:///{db2}"
        manager.add_connection(name="c1", db_url=url1)
        manager.add_connection(name="c2", db_url=url2)

        engine1 = manager.get_engine(url1, engine_name="c1")
        engine2 = manager.get_engine(url2, engine_name="c2")

        # Independent engines
        assert engine1 is not engine2

        # Engine disposal on connection removal
        assert f"c1:{url1}" in manager._engines
        manager.remove_connection("c1")
        assert f"c1:{url1}" not in manager._engines

    def test_test_named_connection_success_and_failure(self, manager, tmp_path):
        valid_db = tmp_path / "valid.sqlite"
        valid_db.touch()
        manager.add_connection(name="valid_conn", db_url=f"sqlite:///{valid_db}")

        success, msg = manager.test_named_connection("valid_conn")
        assert success is True
        assert "successful" in msg.lower()

        # Nonexistent name
        success_missing, msg_missing = manager.test_named_connection("non_existent")
        assert success_missing is False
        assert "not found" in msg_missing.lower()

    def test_dispose_all_alias(self, manager, tmp_path):
        db = tmp_path / "dispose_test.sqlite"
        db.touch()
        url = f"sqlite:///{db}"
        manager.add_connection(name="disp", db_url=url)
        manager.get_engine(url, engine_name="disp")
        assert len(manager._engines) > 0
        manager.dispose_all()
        assert len(manager._engines) == 0

    def test_concurrent_connection_operations(self, manager, tmp_path):
        import concurrent.futures

        def worker(idx):
            db = tmp_path / f"thread_{idx}.sqlite"
            db.touch()
            url = f"sqlite:///{db}"
            conn_name = f"tconn_{idx}"
            manager.add_connection(name=conn_name, db_url=url)
            retrieved = manager.get_named_connection(conn_name)
            assert retrieved.name == conn_name
            engine = manager.get_engine(url, engine_name=conn_name)
            assert engine is not None
            conns = manager.list_connections()
            assert len(conns) > 0
            return True

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(worker, i) for i in range(16)]
            results = [f.result() for f in futures]
            assert all(results)

    def test_read_only_query_with_comments(self, manager):
        assert manager._is_read_only("SELECT id FROM users") is True
        assert manager._is_read_only("SELECT /* update */ id FROM users") is True
        assert manager._is_read_only("SELECT id FROM users -- update counter") is True
        assert manager._is_read_only("UPDATE users SET name = 'alice'") is False
        assert manager._is_read_only("DELETE FROM users WHERE id = 1") is False

    def test_save_and_reload_connection_with_password(self, manager, tmp_path, monkeypatch):
        test_env = tmp_path / ".teshq.env"
        test_yaml = tmp_path / "connections.yaml"
        monkeypatch.setattr("teshq.config.secrets.SECRETS_FILE", test_env)
        monkeypatch.setattr("teshq.config.paths.CONNECTIONS_FILE", test_yaml)
        monkeypatch.setattr("teshq.core.connection.CONNECTIONS_FILE", test_yaml)

        url_with_pass = "postgresql://dbuser:MySuperPassword999@remotehost:5432/appdb"
        manager.add_connection(name="secure_pg", db_url=url_with_pass, persist=True)

        # Fresh manager loading from yaml
        new_mgr = ConnectionManager(auto_load=False)
        new_mgr._load_saved_connections(file_path=test_yaml)
        loaded_conn = new_mgr.get_named_connection("secure_pg")
        assert loaded_conn.name == "secure_pg"
        assert loaded_conn.db_url == url_with_pass
        assert loaded_conn.masked_url == "postgresql://dbuser:***@remotehost:5432/appdb"

    def test_combine_result_sets_memory_guard(self):
        import pandas as pd

        from teshq.core.federation import CrossDatabaseOrchestrator
        orch = CrossDatabaseOrchestrator()
        orch.MAX_COMBINED_ROWS = 100

        # Create two dataframes that would create 10,000 joined rows (100 x 100)
        df1 = pd.DataFrame({"id": ["A"] * 100, "val1": range(100)})
        df2 = pd.DataFrame({"id": ["A"] * 100, "val2": range(100)})

        combined, _ = orch._combine_result_sets(
            source_dfs={"src1": df1, "src2": df2},
            join_keys=["id"],
            join_type="inner",
        )
        assert len(combined) == 100

    def test_sqlite_pragmas_applied_on_connect(self, manager, tmp_path):
        from sqlalchemy import text
        db_file = tmp_path / "pragmas.sqlite"
        db_file.touch()
        url = f"sqlite:///{db_file}"
        engine = manager.get_engine(url, "sqlite_pragmas")
        with engine.connect() as conn:
            sync = conn.execute(text("PRAGMA synchronous")).scalar()
            cache = conn.execute(text("PRAGMA cache_size")).scalar()
            temp = conn.execute(text("PRAGMA temp_store")).scalar()
            assert sync == 1  # NORMAL
            assert cache == -64000  # 64MB
            assert temp == 2  # MEMORY

    def test_cross_database_parallel_execution(self, tmp_path):
        import sqlite3
        from teshq.core.federation import (
            CrossDatabaseOrchestrator,
            CrossDatabasePlan,
            SubquerySpec,
        )

        db1_path = tmp_path / "db1.sqlite"
        db2_path = tmp_path / "db2.sqlite"

        for path, tbl, col, val in (
            (db1_path, "t1", "v1", 100),
            (db2_path, "t2", "v2", 200),
        ):
            c = sqlite3.connect(str(path))
            c.execute(f"CREATE TABLE {tbl} (id INT PRIMARY KEY, {col} INT);")
            c.execute(f"INSERT INTO {tbl} VALUES (1, {val});")
            c.commit()
            c.close()

        manager = ConnectionManager(auto_load=False)
        manager.add_connection("db1", f"sqlite:///{db1_path}")
        manager.add_connection("db2", f"sqlite:///{db2_path}")

        orch = CrossDatabaseOrchestrator(connection_manager=manager)

        plan = CrossDatabasePlan(
            plan_id="p_parallel",
            query_text="Join t1 and t2 on id",
            subqueries=[
                SubquerySpec(connection_name="db1", sql="SELECT id, v1 FROM t1"),
                SubquerySpec(connection_name="db2", sql="SELECT id, v2 FROM t2"),
            ],
            join_keys=["id"],
            join_type="inner",
        )

        res = orch.execute_plan(plan)
        assert res.success is True
        assert len(res.rows) == 1
        assert res.rows[0]["db1_v1"] == 100
        assert res.rows[0]["db2_v2"] == 200

    def test_tesh_engine_retriever_caching(self, tmp_path, monkeypatch):
        import sqlite3
        from teshq.core.engine import TeshEngine
        from teshq.core.models import QueryPlan, SQLQuery

        db_file = tmp_path / "cached_retriever.sqlite"
        c = sqlite3.connect(str(db_file))
        c.execute("CREATE TABLE products (id INT PRIMARY KEY, name TEXT);")
        c.commit()
        c.close()

        class MockPlanner:
            def plan(self, query, schema, callbacks=None, **kwargs):
                return QueryPlan(tables=["products"], filters=[], aggregations=[], joins_needed=[])

        class MockSQLGen:
            def generate(self, query, schema, plan, callbacks=None, **kwargs):
                return SQLQuery(query="SELECT id, name FROM products;", parameters={}, explanation="Test")

        engine = TeshEngine(db_url=f"sqlite:///{db_file}", api_key="test_key", provider="gemini")
        monkeypatch.setattr(engine, "_get_planner", lambda: MockPlanner())
        monkeypatch.setattr(engine, "_get_sql_gen", lambda: MockSQLGen())

        # First query should populate retriever cache
        res1 = engine.query("List products", dry_run=True)
        assert res1.success is True
        assert len(engine._retrievers) == 1
        first_retriever = next(iter(engine._retrievers.values()))

        # Second query should reuse the exact same retriever instance
        res2 = engine.query("Show all product records", dry_run=True)
        assert res2.success is True
        assert len(engine._retrievers) == 1
        assert next(iter(engine._retrievers.values())) is first_retriever

    def test_save_connections_protects_dollar_passwords_and_query_tokens_and_cleans_secrets(
        self, manager, tmp_path, monkeypatch
    ):
        test_env = tmp_path / ".teshq.env"
        test_yaml = tmp_path / "connections.yaml"
        monkeypatch.setattr("teshq.config.secrets.SECRETS_FILE", test_env)
        monkeypatch.setattr("teshq.config.paths.CONNECTIONS_FILE", test_yaml)
        monkeypatch.setattr("teshq.core.connection.CONNECTIONS_FILE", test_yaml)
        monkeypatch.setattr("teshq.core.connection.ensure_teshq_dir", lambda: tmp_path)

        dollar_url = "postgresql://dbuser:p@ss$word123@remotehost:5432/appdb"
        token_url = "clickhouse://user@ch.example.com:9000/analytics?token=tok_secret_999"
        manager.add_connection(name="pg_dollar", db_url=dollar_url, persist=True)
        manager.add_connection(name="ch_token", db_url=token_url, persist=True)

        yaml_text = test_yaml.read_text(encoding="utf-8")
        assert "p@ss$word123" not in yaml_text
        assert "tok_secret_999" not in yaml_text
        assert "${TESHQ_DB_PG_DOLLAR_URL}" in yaml_text
        assert "${TESHQ_DB_CH_TOKEN_URL}" in yaml_text

        env_text = test_env.read_text(encoding="utf-8")
        assert "TESHQ_DB_PG_DOLLAR_URL=" in env_text
        assert "TESHQ_DB_CH_TOKEN_URL=" in env_text

        manager.remove_connection("pg_dollar", persist=True)
        env_after = test_env.read_text(encoding="utf-8")
        assert "TESHQ_DB_PG_DOLLAR_URL=" not in env_after
        assert "TESHQ_DB_CH_TOKEN_URL=" in env_after

    def test_load_saved_connections_normalizes_single_default_and_dialect_enum(self, tmp_path):
        from teshq.core.dialect import SQLDialect

        yaml_file = tmp_path / "connections.yaml"
        yaml_file.write_text(
            "connections:\n"
            "  first:\n"
            "    db_url: sqlite:///a.sqlite\n"
            "    dialect: SQLite\n"
            "    is_default: true\n"
            "  second:\n"
            "    db_url: postgresql://u:p@host/db\n"
            "    dialect: PostgreSQL\n"
            "    is_default: false\n"
            "default_connection: second\n",
            encoding="utf-8",
        )
        mgr = ConnectionManager(auto_load=False)
        mgr._load_saved_connections(file_path=yaml_file)
        assert mgr.get_named_connection("first").is_default is False
        assert mgr.get_named_connection("second").is_default is True
        assert mgr.get_named_connection("default").name == "second"
        assert isinstance(mgr.get_named_connection("second").dialect, SQLDialect)

    def test_byoe_custom_engine_and_named_pool_reused(self, tmp_path, monkeypatch):
        from unittest.mock import MagicMock
        from sqlalchemy import create_engine, text
        from sqlalchemy.pool import QueuePool
        from teshq.core.connection import connection_manager
        from teshq.core.engine import TeshEngine
        from teshq.core.models import QueryPlan, SQLQuery

        connection_manager.clear_all()
        mem_engine = create_engine("sqlite:///:memory:")
        with mem_engine.begin() as c:
            c.execute(text("CREATE TABLE metrics (id INT PRIMARY KEY, score INT);"))
            c.execute(text("INSERT INTO metrics VALUES (1, 42);"))

        mock_client = MagicMock()
        mock_client.generate_plan.return_value = QueryPlan(
            tables=["metrics"], filters=[], aggregations=[], joins_needed=[]
        )
        mock_client.generate_sql.return_value = SQLQuery(
            query="SELECT id, score FROM metrics;", parameters={}
        )

        try:
            eng = TeshEngine(
                engine=mem_engine,
                connection_name="mem_metrics",
                api_key="test_key",
                provider="google",
            )
            monkeypatch.setattr(eng, "_get_llm_client", lambda: mock_client)
            res = eng.query("list metrics")
            assert res.success is True
            assert res.rows == [{"id": 1, "score": 42}]
            info = connection_manager.get_connection_info("mem_metrics")
            assert info == {"status": "connected", "pool_class": "SingletonThreadPool"}

            file_db = tmp_path / "file_pool.sqlite"
            connection_manager.get_engine(f"sqlite:///{file_db}", engine_name="file_pool")
            assert connection_manager.get_connection_info("file_pool") == {
                "status": "connected",
                "pool_class": "NullPool",
            }

            queued_engine = create_engine("sqlite://", poolclass=QueuePool)
            try:
                connection_manager._engines["queued_mem:mem"] = queued_engine
                qinfo = connection_manager.get_connection_info("queued_mem")
                assert qinfo["status"] == "connected"
                assert qinfo["pool_class"] == "QueuePool"
                assert isinstance(qinfo["pool_size"], int)
            finally:
                connection_manager._engines.pop("queued_mem:mem", None)
                queued_engine.dispose()
        finally:
            connection_manager.clear_all()
            mem_engine.dispose()

    def test_engine_local_provider_switches_dialect_per_connection(self, tmp_path):
        from unittest.mock import MagicMock
        from teshq.core.dialect import SQLDialect
        from teshq.core.engine import TeshEngine

        db1 = tmp_path / "base.sqlite"
        db1.touch()
        eng = TeshEngine(db_url=f"sqlite:///{db1}", provider="local")
        eng._local_runtime = MagicMock()
        local_client = eng._get_llm_client_for_connection(
            SQLDialect.MYSQL, "mysql+pymysql://u:p@host:3306/shop"
        )
        assert local_client._dialect == SQLDialect.MYSQL

    def test_cli_query_with_connection_uses_named_connection_not_env_db_url(self, tmp_path):
        from types import SimpleNamespace
        from unittest.mock import patch
        from typer.testing import CliRunner
        from teshq.cli.query import app as query_app
        from teshq.core.connection import connection_manager
        from teshq.core.dialect import SQLDialect

        connection_manager.clear_all()
        db_default = tmp_path / "env_default.sqlite"
        db_target = tmp_path / "target.sqlite"
        for p in (db_default, db_target):
            with sqlite3.connect(p) as c:
                c.execute("CREATE TABLE t (id INT);")

        connection_manager.add_connection("target_conn", f"sqlite:///{db_target}")
        dry_res = SimpleNamespace(
            success=True, rows=[], sql="SELECT id FROM t", parameters={},
            plan=None, plan_latency_ms=1, sql_latency_ms=1, exec_latency_ms=0,
            total_tokens=1, cost_estimate_usd=0.0, dry_run=True,
        )
        try:
            with (
                patch("teshq.cli.query.get_db_url", return_value=f"sqlite:///{db_default}"),
                patch("teshq.cli.query.TeshEngine") as MockEng,
            ):
                MockEng.return_value._dialect = SQLDialect.SQLITE
                MockEng.return_value.query.return_value = dry_res
                res = CliRunner().invoke(query_app, ["show t", "-c", "target_conn", "--dry-run"])
            assert res.exit_code == 0
            assert MockEng.call_args.kwargs["db_url"] is None
            assert MockEng.call_args.kwargs["connection_name"] == "target_conn"
        finally:
            connection_manager.clear_all()

    def test_sdk_remove_non_default_connection_and_overwrite_invalidation(self, tmp_path):
        from unittest.mock import patch
        from teshq.api import TeshQuery
        from teshq.core.connection import connection_manager

        connection_manager.clear_all()
        main_db = tmp_path / "main.sqlite"
        extra_db = tmp_path / "extra.sqlite"
        main_db.touch()
        extra_db.touch()
        main_url = f"sqlite:///{main_db}"
        extra_url = f"sqlite:///{extra_db}"

        try:
            with patch("teshq.api.get_config", return_value={"DATABASE_URL": main_url}):
                client = TeshQuery(db_url=main_url, gemini_api_key="test-key")
                client.add_connection("extra", extra_url, is_default=False)
                client._engine = object()
                client.add_connection("extra", extra_url, overwrite=True)
                assert client._engine is None
                client.remove_connection("extra")
                assert client.db_url == main_url
        finally:
            connection_manager.clear_all()


class TestMultiDatabaseCLICommands:
    """End-to-end verification that every CLI & REPL command works across N databases."""

    @staticmethod
    def _create_sqlite_db(path: Path, ddl: str, rows: list[str]) -> str:
        conn = sqlite3.connect(str(path))
        conn.execute(ddl)
        for stmt in rows:
            conn.execute(stmt)
        conn.commit()
        conn.close()
        return f"sqlite:///{path}"

    @staticmethod
    def _isolate_teshq_store(tmp_path: Path, monkeypatch) -> None:
        env_file = tmp_path / ".teshq.env"
        conn_file = tmp_path / "connections.yaml"
        schema_dir = tmp_path / "schema"
        schema_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr("teshq.config.paths.TESHQ_DIR", tmp_path)
        monkeypatch.setattr("teshq.config.paths.ensure_teshq_dir", lambda: tmp_path)
        monkeypatch.setattr("teshq.core.connection.ensure_teshq_dir", lambda: tmp_path)
        monkeypatch.setattr("teshq.config.paths.SECRETS_FILE", env_file)
        monkeypatch.setattr("teshq.config.secrets.SECRETS_FILE", env_file)
        monkeypatch.setattr("teshq.config.paths.CONNECTIONS_FILE", conn_file)
        monkeypatch.setattr("teshq.core.connection.CONNECTIONS_FILE", conn_file)
        monkeypatch.setattr("teshq.config.paths.SCHEMA_DIR", schema_dir)
        monkeypatch.setattr("teshq.cli.db.SCHEMA_DIR", schema_dir)
        monkeypatch.setattr("teshq.core.introspect.SCHEMA_DIR", schema_dir)

    def test_many_databases_db_commands(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner
        from teshq.cli.db import app as db_app
        from teshq.core.connection import connection_manager

        connection_manager.clear_all()
        self._isolate_teshq_store(tmp_path, monkeypatch)

        urls = []
        for idx in range(1, 5):
            db_path = tmp_path / f"db_{idx}.sqlite"
            url = self._create_sqlite_db(
                db_path,
                f"CREATE TABLE items_{idx} (id INTEGER PRIMARY KEY, label TEXT);",
                [f"INSERT INTO items_{idx} VALUES ({idx}, 'item_{idx}');"],
            )
            urls.append((f"db{idx}", db_path, url))

        runner = CliRunner()
        try:
            res1 = runner.invoke(db_app, ["connection", "add", "db1", urls[0][2], "--default", "--desc", "First DB"])
            assert res1.exit_code == 0
            res2 = runner.invoke(
                db_app,
                ["connection", "add", "db2", "--db-type", "sqlite", "--database", str(urls[1][1]), "--test"],
            )
            assert res2.exit_code == 0
            for name, _p, url in urls[2:]:
                assert runner.invoke(db_app, ["connection", "add", name, url]).exit_code == 0

            res_list = runner.invoke(db_app, ["connection", "list"])
            assert res_list.exit_code == 0
            for idx in range(1, 5):
                assert f"db{idx}" in res_list.stdout

            res_test_all = runner.invoke(db_app, ["connection", "test", "--all"])
            assert res_test_all.exit_code == 0
            assert "All 4 database connection(s) succeeded." in res_test_all.stdout

            res_show = runner.invoke(db_app, ["connection", "show", "db2"])
            assert res_show.exit_code == 0
            assert "db2" in res_show.stdout

            res_introspect = runner.invoke(db_app, ["introspect", "--all-connections", "--json"])
            assert res_introspect.exit_code == 0
            parsed = json.loads(res_introspect.stdout)
            assert set(parsed.keys()) == {"db1", "db2", "db3", "db4"}
            assert "items_4" in parsed["db4"]["tables"]

            res_explore = runner.invoke(db_app, ["explore", "-c", "db1", "-c", "db2"])
            assert res_explore.exit_code == 0
            assert "items_1" in res_explore.stdout
            assert "items_2" in res_explore.stdout

            res_preview = runner.invoke(db_app, ["preview", "items_3", "-c", "db3", "-n", "1"])
            assert res_preview.exit_code == 0
            assert "item_3" in res_preview.stdout
        finally:
            connection_manager.clear_all()

    def test_config_cli_named_connections_and_validate_all(self, tmp_path, monkeypatch):
        from unittest.mock import patch
        from typer.testing import CliRunner
        from teshq.cli.config import app as config_app
        from teshq.core.connection import connection_manager

        connection_manager.clear_all()
        self._isolate_teshq_store(tmp_path, monkeypatch)

        db_a = tmp_path / "cfg_a.sqlite"
        db_b = tmp_path / "cfg_b.sqlite"
        self._create_sqlite_db(db_a, "CREATE TABLE t1 (id INTEGER PRIMARY KEY);", [])
        self._create_sqlite_db(db_b, "CREATE TABLE t2 (id INTEGER PRIMARY KEY);", [])
        out_dir = tmp_path / "out"
        store_dir = tmp_path / "store"
        out_dir.mkdir()
        store_dir.mkdir()

        runner = CliRunner()
        try:
            r1 = runner.invoke(config_app, ["-c", "primary_db", "--db-url", f"sqlite:///{db_a}", "--default"])
            assert r1.exit_code == 0
            r2 = runner.invoke(
                config_app,
                ["-c", "secondary_db", "--db-type", "sqlite", "--db-name", str(db_b)],
            )
            assert r2.exit_code == 0
            assert set(connection_manager._connections.keys()) == {"primary_db", "secondary_db"}

            cfg_dict = {
                "LLM_PROVIDER": "google",
                "GEMINI_API_KEY": "AIza" + ("A" * 35),
                "GEMINI_MODEL": "gemini-2.0-flash-lite",
                "OUTPUT_PATH": str(out_dir),
                "FILE_STORE_PATH": str(store_dir),
            }
            with (
                patch("teshq.cli.config.get_config_with_source", return_value=(cfg_dict, {})),
                patch("teshq.core.validation.ConfigValidator.validate_llm_connection", return_value=(True, "LLM OK")),
            ):
                r_status = runner.invoke(config_app, ["--status"])
                assert r_status.exit_code == 0
                assert "primary_db*" in r_status.stdout
                assert "secondary_db" in r_status.stdout

                r_val = runner.invoke(config_app, ["validate", "--all-connections"])
                assert r_val.exit_code == 0
                assert "primary_db" in r_val.stdout
                assert "secondary_db" in r_val.stdout
        finally:
            connection_manager.clear_all()

    def test_federation_synthesize_and_cli_query_three_databases(self, tmp_path, monkeypatch):
        from unittest.mock import patch
        from typer.testing import CliRunner
        from teshq.api import TeshQuery
        from teshq.cli.query import app as query_app
        from teshq.core.connection import connection_manager
        from teshq.core.models import QueryPlan, SQLQuery

        connection_manager.clear_all()
        self._isolate_teshq_store(tmp_path, monkeypatch)

        crm_url = self._create_sqlite_db(
            tmp_path / "crm.sqlite",
            "CREATE TABLE customers (customer_id INTEGER PRIMARY KEY, name TEXT);",
            ["INSERT INTO customers VALUES (1, 'Alice');", "INSERT INTO customers VALUES (2, 'Bob');"],
        )
        bill_url = self._create_sqlite_db(
            tmp_path / "bill.sqlite",
            "CREATE TABLE invoices (customer_id INTEGER, total REAL);",
            ["INSERT INTO invoices VALUES (1, 150.0);"],
        )
        supp_url = self._create_sqlite_db(
            tmp_path / "supp.sqlite",
            "CREATE TABLE tickets (customer_id INTEGER, open_count INTEGER);",
            ["INSERT INTO tickets VALUES (1, 3);"],
        )

        class _FakeFedClient:
            def __init__(self, sql: str, tables: list[str]):
                self._sql = sql
                self._tables = tables

            def generate_plan(self, *_args, **_kwargs):
                return QueryPlan(tables=self._tables, filters=[], aggregations=[], joins_needed=[])

            def generate_sql(self, *_args, **_kwargs):
                return SQLQuery(query=self._sql, parameters={})

        fake_clients = {
            crm_url: _FakeFedClient("SELECT customer_id, name FROM customers", ["customers"]),
            bill_url: _FakeFedClient("SELECT customer_id, total FROM invoices", ["invoices"]),
            supp_url: _FakeFedClient("SELECT customer_id, open_count FROM tickets", ["tickets"]),
        }

        try:
            connection_manager.add_connection("crm", crm_url, is_default=True)
            connection_manager.add_connection("billing", bill_url)
            connection_manager.add_connection("support", supp_url)

            client = TeshQuery(gemini_api_key="test-key", db_url=crm_url)
            with patch.object(
                client.engine,
                "_get_llm_client_for_connection",
                side_effect=lambda _d, url: fake_clients[url],
            ):
                fed_res = client.query_cross_db(
                    "Show customers with invoices and support tickets",
                    target_connections=["crm", "billing", "support"],
                )
            assert fed_res.success is True
            assert "customer_id" in fed_res.plan.join_keys
            assert len(fed_res.rows) == 2
            alice = next(r for r in fed_res.rows if r["customer_id"] == "1")
            assert alice["crm_name"] == "Alice"
            assert alice["billing_total"] == 150.0
            assert alice["support_open_count"] == 3

            out_csv = str(tmp_path / "fed_out.csv")
            with patch("teshq.cli.query.TeshEngine") as MockEng:
                from teshq.core.engine import TeshEngine

                real_eng = TeshEngine(db_url=crm_url, provider="local")
                MockEng.return_value = real_eng
                with patch.object(
                    real_eng,
                    "_get_llm_client_for_connection",
                    side_effect=lambda _d, url: fake_clients[url],
                ):
                    res = CliRunner().invoke(
                        query_app,
                        ["Customer overview", "-c", "crm", "-c", "billing", "-c", "support", "--save-csv", out_csv],
                    )
                    assert res.exit_code == 0
                    assert os.path.exists(out_csv)

                    res_prev = CliRunner().invoke(
                        query_app,
                        ["Customer overview", "--schema-preview", "-c", "crm,support"],
                    )
                    assert res_prev.exit_code == 0
                    assert "Connection: crm" in res_prev.stdout
                    assert "Connection: support" in res_prev.stdout
        finally:
            connection_manager.clear_all()

    def test_chat_repl_dbs_use_and_cross_commands(self, tmp_path, monkeypatch):
        from unittest.mock import MagicMock, patch
        from typer.testing import CliRunner
        from teshq.cli.chat import app as chat_app
        from teshq.core.connection import connection_manager
        from teshq.core.models import QueryPlan, SQLQuery

        connection_manager.clear_all()
        self._isolate_teshq_store(tmp_path, monkeypatch)

        u1 = self._create_sqlite_db(
            tmp_path / "c1.sqlite",
            "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT);",
            ["INSERT INTO users VALUES (1, 'Alice');"],
        )
        u2 = self._create_sqlite_db(
            tmp_path / "c2.sqlite",
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, total REAL);",
            ["INSERT INTO orders VALUES (1, 99.5);"],
        )

        try:
            connection_manager.add_connection("users_db", u1, is_default=True)
            connection_manager.add_connection("orders_db", u2)

            def _fake_client(_self, _dialect, url):
                m = MagicMock()
                if "c1.sqlite" in url:
                    m.generate_plan.return_value = QueryPlan(
                        tables=["users"], filters=[], aggregations=[], joins_needed=[]
                    )
                    m.generate_sql.return_value = SQLQuery(query="SELECT id, name FROM users", parameters={})
                else:
                    m.generate_plan.return_value = QueryPlan(
                        tables=["orders"], filters=[], aggregations=[], joins_needed=[]
                    )
                    m.generate_sql.return_value = SQLQuery(query="SELECT id, total FROM orders", parameters={})
                return m

            with (
                patch("teshq.cli.chat.clear_terminal_screen"),
                patch("teshq.cli.chat.clear_command_history"),
                patch(
                    "teshq.core.engine.TeshEngine._get_llm_client_for_connection",
                    side_effect=_fake_client,
                    autospec=True,
                ),
            ):
                script = "/dbs\n/use orders_db\n/tables\n/cross users_db,orders_db :: summary\n/exit\n"
                res = CliRunner().invoke(chat_app, ["--local", "-c", "users_db"], input=script)
            assert res.exit_code == 0
            assert "users_db" in res.stdout
            assert "orders_db" in res.stdout
            assert "Switched active database to orders_db" in res.stdout
            assert "users_db_name" in res.stdout
            assert "orders_db_total" in res.stdout
            assert "99.5" in res.stdout
        finally:
            connection_manager.clear_all()

    def test_health_and_bench_cli_multi_connection_support(self, tmp_path, monkeypatch):
        from unittest.mock import MagicMock, patch
        from typer.testing import CliRunner
        from teshq.cli.bench import app as bench_app
        from teshq.cli.health import app as health_app
        from teshq.core.connection import connection_manager

        connection_manager.clear_all()
        self._isolate_teshq_store(tmp_path, monkeypatch)

        u1 = self._create_sqlite_db(
            tmp_path / "hb1.sqlite",
            "CREATE TABLE regions (region_id INTEGER PRIMARY KEY, region_name TEXT);",
            ["INSERT INTO regions VALUES (1, 'East');"],
        )
        u2 = self._create_sqlite_db(
            tmp_path / "hb2.sqlite",
            "CREATE TABLE products (id INTEGER PRIMARY KEY, sku TEXT);",
            ["INSERT INTO products VALUES (1, 'SKU1');"],
        )
        q_yaml = tmp_path / "bench_q.yaml"
        q_yaml.write_text(
            "- id: 1\n  question: Show all regions.\n  reference_sql: SELECT region_id, region_name FROM regions;\n",
            encoding="utf-8",
        )

        try:
            connection_manager.add_connection("alpha", u1, is_default=True)
            connection_manager.add_connection("beta", u2)

            with patch("teshq.utils.health.check_api_connectivity") as mock_api:
                from teshq.utils.health import HealthStatus
                mock_api.return_value = (HealthStatus.HEALTHY, "OK", {})
                res_health = CliRunner().invoke(health_app, ["--all-connections", "--json"])
            assert res_health.exit_code == 0
            payload = json.loads(res_health.stdout)
            check_names = {c["name"] for c in payload["checks"]}
            assert "database:alpha" in check_names
            assert "database:beta" in check_names

            fake_qres = MagicMock(sql="SELECT region_id, region_name FROM regions;", parameters={}, total_tokens=10)
            with (
                patch("teshq.core.benchmark.TeshEngine") as MockEng,
                patch("teshq.cli.bench.get_settings") as mock_settings,
            ):
                mock_settings.return_value.database_url = ""
                MockEng.return_value._db_url = u1
                MockEng.return_value._provider = "local"
                MockEng.return_value.query.return_value = fake_qres
                res_bench = CliRunner().invoke(bench_app, ["run", "-c", "alpha", "-q", str(q_yaml)])
            assert res_bench.exit_code == 0
            assert "1/1 (100.0%)" in res_bench.stdout
            assert MockEng.call_args.kwargs["connection_name"] == "alpha"
        finally:
            connection_manager.clear_all()
