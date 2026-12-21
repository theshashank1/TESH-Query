"""
Comprehensive offline matrix tests covering all 18 connectors/dialects,
timeout query safety, introspection robustness, SchemaGraph edge cases,
and cross-database federation fixes.
"""

from decimal import Decimal
import json
import sqlite3
import sys
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from teshq.core.connection import ConnectionManager
from teshq.core.connectors import (
    DeltaLakeConnector,
    MySQLConnector,
    OracleConnector,
    PostgreSQLConnector,
    SQLiteConnector,
    UnifiedDatabaseConnector,
    _is_package_available,
)
from teshq.core.dialect import SQLDialect, detect_dialect
from teshq.core.federation import CrossDatabaseOrchestrator, CrossDatabasePlan, SubquerySpec, _apply_dialect_row_limit
from teshq.core.introspect import detect_implicit_relationships, introspect_db, save_schema_to_files
from teshq.core.schema_graph import SchemaGraph


class TestAllConnectorsAndDialectsMatrix:
    """Verify URL normalization, engine args, dialect detection, and resource cleanup across all backends."""

    @pytest.mark.parametrize(
        "url,expected_type,expected_dialect,expected_query_substr",
        [
            ("postgresql://u:p@host:5432/db", "postgresql", SQLDialect.POSTGRESQL, "version()"),
            ("postgresql+asyncpg://u:p@host:5432/db", "postgresql", SQLDialect.POSTGRESQL, "version()"),
            ("postgresql+pg8000://u:p@host:5432/db", "postgresql", SQLDialect.POSTGRESQL, "version()"),
            ("cockroachdb://root@host:26257/defaultdb", "postgresql", SQLDialect.POSTGRESQL, "version()"),
            ("mysql://u:p@host:3306/db", "mysql", SQLDialect.MYSQL, "VERSION()"),
            ("mariadb://u:p@host:3306/db", "mysql", SQLDialect.MYSQL, "VERSION()"),
            ("sqlite:///local.db", "sqlite", SQLDialect.SQLITE, "sqlite_version()"),
            ("mssql://u:p@host:1433/db", "mssql", SQLDialect.MSSQL, "@@VERSION"),
            ("sqlserver://u:p@host:1433/db", "mssql", SQLDialect.MSSQL, "@@VERSION"),
            ("oracle://u:p@host:1521/XEPDB1", "oracle", SQLDialect.ORACLE, "FROM DUAL"),
            ("oracle+cx_oracle://u:p@host:1521/XEPDB1", "oracle", SQLDialect.ORACLE, "FROM DUAL"),
            ("bigquery://my-proj/my_dataset", "bigquery", SQLDialect.BIGQUERY, "SELECT 1"),
            ("snowflake://u:p@acct/db/schema", "snowflake", SQLDialect.SNOWFLAKE, "CURRENT_VERSION"),
            ("databricks://token:dapi123@host:443/default?http_path=/sql", "databricks", SQLDialect.DATABRICKS, "SELECT 1"),
            ("redshift://u:p@cluster:5439/db", "redshift", SQLDialect.REDSHIFT, "version()"),
            ("clickhouse://default:p@host:9000/default", "clickhouse", SQLDialect.CLICKHOUSE, "version()"),
            ("trino://user@host:8080/hive/default", "trino", SQLDialect.TRINO, "SELECT 1"),
            ("presto://user@host:8080/hive/default", "presto", SQLDialect.PRESTO, "SELECT 1"),
            ("athena://:@athena.us-east-1.amazonaws.com/default", "athena", SQLDialect.ATHENA, "SELECT 1"),
            ("duckdb:///analytics.duckdb", "duckdb", SQLDialect.DUCKDB, "version()"),
            ("delta:///tmp/delta_dir", "delta", SQLDialect.DELTALAKE, "SELECT 1"),
            ("lakehouse:///tmp/parquet_dir", "lakehouse", SQLDialect.DELTALAKE, "SELECT 1"),
            ("cassandra://host:9042/keyspace", "cassandra", SQLDialect.GENERIC, "system.local"),
        ],
    )
    def test_connector_matrix(self, url, expected_type, expected_dialect, expected_query_substr):
        assert UnifiedDatabaseConnector.detect_database_type(url) == expected_type
        assert detect_dialect(url) == expected_dialect
        connector = UnifiedDatabaseConnector.get_connector(url)
        norm = connector.normalize_url(url)
        assert isinstance(norm, str) and "://" in norm
        args = connector.get_engine_args(norm, {})
        assert isinstance(args, dict)
        assert expected_query_substr in connector.test_connection_query()

    def test_postgres_asyncpg_and_pg8000_connect_args_compatible(self):
        pg = UnifiedDatabaseConnector.get_connector("postgresql://u:p@h:5432/db")
        asyncpg_args = pg.get_engine_args("postgresql+asyncpg://u:p@h:5432/db", {})
        assert "options" not in asyncpg_args["connect_args"]
        assert "server_settings" in asyncpg_args["connect_args"]

        pg8000_args = pg.get_engine_args("postgresql+pg8000://u:p@h:5432/db", {})
        assert list(pg8000_args["connect_args"].keys()) == ["timeout"]

    def test_oracle_connect_args_safe_for_oracledb(self):
        ora = UnifiedDatabaseConnector.get_connector("oracle://u:p@h:1521/db")
        norm = ora.normalize_url("oracle://u:p@h:1521/db")
        assert norm.startswith(("oracle+oracledb://", "oracle+cx_oracle://"))
        args = ora.get_engine_args("oracle+oracledb://u:p@h:1521/db", {})
        assert "timeout" not in args.get("connect_args", {})

    def test_test_connection_disposes_engine_even_on_failure(self):
        mock_engine = MagicMock()
        mock_engine.connect.side_effect = RuntimeError("connection refused")

        with patch.object(UnifiedDatabaseConnector, "create_engine", return_value=mock_engine):
            ok, msg = UnifiedDatabaseConnector.test_connection("sqlite:///any.db")

        assert ok is False
        assert "connection refused" in msg
        mock_engine.dispose.assert_called_once()


class TestQueryTimeoutDialectBehavior:
    """Verify ConnectionManager._set_query_timeout skips non-Postgres warehouses."""

    @pytest.mark.parametrize(
        "url",
        [
            "databricks://token:dapi123@host:443/default?http_path=/sql",
            "bigquery://proj/dataset",
            "trino://user@host:8080/hive/default",
            "presto://user@host:8080/hive/default",
            "athena://:@athena.us-east-1.amazonaws.com/default",
            "clickhouse://default@host:9000/default",
            "oracle://u:p@host:1521/db",
            "sqlite:///x.db",
            "duckdb:///x.duckdb",
            "delta:///tmp/x",
        ],
    )
    def test_non_timeout_backends_execute_no_timeout_sql(self, url):
        mock_conn = MagicMock()
        ConnectionManager._set_query_timeout(mock_conn, url, 30)
        mock_conn.execute.assert_not_called()

    def test_supported_backends_issue_correct_timeout_sql(self):
        mock_conn = MagicMock()
        ConnectionManager._set_query_timeout(mock_conn, "postgresql://u:p@h:5432/db", 15)
        sql_pg = str(mock_conn.execute.call_args[0][0])
        assert "SET statement_timeout = 15000" in sql_pg

        mock_conn.reset_mock()
        ConnectionManager._set_query_timeout(mock_conn, "mysql+pymysql://u:p@h:3306/db", 15)
        sql_my = str(mock_conn.execute.call_args[0][0])
        assert "MAX_EXECUTION_TIME = 15000" in sql_my

        mock_conn.reset_mock()
        ConnectionManager._set_query_timeout(mock_conn, "snowflake://u:p@acct/db/sch", 25)
        sql_sf = str(mock_conn.execute.call_args[0][0])
        assert "STATEMENT_TIMEOUT_IN_SECONDS = 25" in sql_sf


class TestIntrospectAndFederationFixes:
    """Verify schema introspection hardening, SchemaGraph guards, and federation fixes."""

    def test_implicit_relationships_matches_schema_qualified_tables(self):
        schema_info = {
            "tables": {
                "gold.users": {"columns": [{"name": "id"}]},
                "gold.orders": {"columns": [{"name": "id"}, {"name": "user_id"}]},
            },
            "relationships": {"explicit": [], "implicit": []},
        }
        detect_implicit_relationships(
            schema_info,
            ["gold.users", "gold.orders"],
            {"gold.users": ["id"], "gold.orders": ["id"]},
        )
        implicit = schema_info["relationships"]["implicit"]
        assert len(implicit) == 1
        assert implicit[0]["from_table"] == "gold.orders"
        assert implicit[0]["to_table"] == "gold.users"

    def test_save_schema_handles_decimal_and_reserved_table_names(self, tmp_path):
        db_file = tmp_path / "reserved.sqlite"
        c = sqlite3.connect(str(db_file))
        c.execute('CREATE TABLE "order" (id INT PRIMARY KEY, total TEXT);')
        c.execute('INSERT INTO "order" VALUES (1, "99.50");')
        c.commit()
        c.close()

        out_dir = tmp_path / "schema_out"
        schema_info = introspect_db(db_url=f"sqlite:///{db_file}")
        schema_info["tables"]["order"]["extra_decimal"] = Decimal("12.34")
        json_p, txt_p = save_schema_to_files(schema_info, output_dir=str(out_dir))
        assert json_p is not None and txt_p is not None
        parsed = json.loads((out_dir / "schema.json").read_text(encoding="utf-8"))
        assert parsed["tables"]["order"]["extra_decimal"] == "12.34"

    def test_schema_graph_handles_empty_table_and_from_text(self):
        g = SchemaGraph(tables={"empty_tbl": [], "users": ["id PK", "name TEXT"]}, joins=[], summary="")
        assert g.get_table_columns("empty_tbl") == []
        out = g.compressed_schema_within_budget(["empty_tbl", "users"], max_tokens=1)
        assert "TABLE users" in out

        parsed = SchemaGraph.from_text(
            "TABLE orders(id INTEGER PK, user_id FK→users.id, amount DECIMAL(10, 2))\n\n"
            "JOINS:\norders.user_id → users.id"
        )
        assert "orders" in parsed.tables
        assert len(parsed.tables["orders"]) == 3
        cols = parsed.get_columns_for_table("orders")
        assert cols[0] == {"name": "id", "type": "INTEGER", "primary_key": True}
        assert cols[2] == {"name": "amount", "type": "DECIMAL(10, 2)", "primary_key": False}
        assert len(parsed.joins) == 1

    def test_federation_dialect_row_limits_and_numeric_join_keys(self):
        assert _apply_dialect_row_limit("SELECT id FROM orders", 10, "mssql+pymssql://u:p@h/db") == (
            "SELECT TOP 10 id FROM orders"
        )
        assert _apply_dialect_row_limit("SELECT DISTINCT id FROM orders", 10, "mssql+pymssql://u:p@h/db") == (
            "SELECT DISTINCT TOP 10 id FROM orders"
        )
        assert _apply_dialect_row_limit("SELECT id FROM employees", 5, "oracle+oracledb://u:p@h/db") == (
            "SELECT id FROM employees FETCH FIRST 5 ROWS ONLY"
        )
        assert _apply_dialect_row_limit("SELECT id FROM batters", 5, "databricks://token:t@h") == (
            "SELECT id FROM batters LIMIT 5"
        )

        # Numeric join keys across heterogeneous engines (1 int vs 1.0 float vs Decimal('1.00'))
        orch = CrossDatabaseOrchestrator()
        df1 = pd.DataFrame({"customer_id": [1, 2], "a": ["x", "y"]})
        df2 = pd.DataFrame({"customer_id": [1.0, Decimal("2.00")], "b": [10, 20]})
        combined, _ = orch._combine_result_sets({"src1": df1, "src2": df2}, join_keys=["customer_id"], join_type="inner")
        assert len(combined) == 2

        # Security check blocks constrained DELETE inside federation plan
        mgr = ConnectionManager(auto_load=False)
        bad_plan = CrossDatabasePlan(
            nl_query="wipe rows",
            subqueries=[SubquerySpec(connection_name="c1", sql="DELETE FROM orders WHERE id = 1")],
        )
        ok, errs = CrossDatabaseOrchestrator(connection_manager=mgr).validate_plan(bad_plan)
        assert ok is False
        assert any("read-only" in e.lower() for e in errs)


class TestConnectorOptionalDriverNormalization:
    """Verify optional DB driver detection avoids direct imports and selects fallback schemes cleanly."""

    def test_is_package_available_respects_sys_modules_and_find_spec(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "oracledb", MagicMock())
        assert _is_package_available("oracledb") is True

        monkeypatch.setitem(sys.modules, "oracledb", None)
        assert _is_package_available("oracledb") is False

        monkeypatch.delitem(sys.modules, "nonexistent_driver_pkg", raising=False)
        with patch("teshq.core.connectors.importlib.util.find_spec", return_value=None) as mock_spec:
            assert _is_package_available("nonexistent_driver_pkg") is False
            mock_spec.assert_called_once_with("nonexistent_driver_pkg")

    def test_oracle_normalize_url_prefers_oracledb_and_falls_back_to_cx_oracle(self):
        conn = OracleConnector()
        with patch("teshq.core.connectors._is_package_available", side_effect=lambda pkg: pkg == "cx_Oracle"):
            assert conn.normalize_url("oracle://u:p@host:1521/svc") == "oracle+cx_oracle://u:p@host:1521/svc"

        with patch("teshq.core.connectors._is_package_available", return_value=True):
            assert conn.normalize_url("oracle://u:p@host:1521/svc") == "oracle+oracledb://u:p@host:1521/svc"

        with patch("teshq.core.connectors._is_package_available", return_value=False):
            assert conn.normalize_url("oracle://u:p@host:1521/svc") == "oracle+oracledb://u:p@host:1521/svc"

    def test_postgres_normalize_url_falls_back_to_psycopg_when_psycopg2_missing(self):
        conn = PostgreSQLConnector()
        with patch("teshq.core.connectors._is_package_available", side_effect=lambda pkg: pkg == "psycopg"):
            assert conn.normalize_url("postgres://u:p@host:5432/db") == "postgresql+psycopg://u:p@host:5432/db"

        with patch("teshq.core.connectors._is_package_available", side_effect=lambda pkg: pkg == "psycopg2"):
            assert conn.normalize_url("postgres://u:p@host:5432/db") == "postgresql://u:p@host:5432/db"

    def test_deltalake_mount_uses_dynamic_import_when_available(self, tmp_path, monkeypatch):
        delta_dir = tmp_path / "orders"
        (delta_dir / "_delta_log").mkdir(parents=True)

        listeners = []

        def _fake_listens_for(_target, identifier):
            def _dec(fn):
                listeners.append((identifier, fn))
                return fn
            return _dec

        fake_ds = MagicMock()
        fake_dt = MagicMock()
        fake_dt.to_pyarrow_dataset.return_value = fake_ds
        fake_deltalake = MagicMock()
        fake_deltalake.DeltaTable.return_value = fake_dt
        monkeypatch.setitem(sys.modules, "deltalake", fake_deltalake)

        with patch("sqlalchemy.create_engine", return_value=MagicMock()), patch(
            "sqlalchemy.event.listens_for", side_effect=_fake_listens_for
        ):
            DeltaLakeConnector().create_custom_engine(f"delta://{delta_dir}", {})

        assert len(listeners) == 1
        dbapi_con = MagicMock()
        dbapi_con.execute.side_effect = [RuntimeError("no delta"), RuntimeError("no install")]
        listeners[0][1](dbapi_con, None)

        fake_deltalake.DeltaTable.assert_called_once_with(str(delta_dir.resolve()))
        dbapi_con.register.assert_called_once_with("orders", fake_ds)

    def test_deltalake_mount_falls_back_to_read_parquet_when_missing(self, tmp_path, monkeypatch):
        delta_dir = tmp_path / "orders"
        (delta_dir / "_delta_log").mkdir(parents=True)

        listeners = []

        def _fake_listens_for(_target, identifier):
            def _dec(fn):
                listeners.append((identifier, fn))
                return fn
            return _dec

        monkeypatch.setitem(sys.modules, "deltalake", None)

        with patch("sqlalchemy.create_engine", return_value=MagicMock()), patch(
            "sqlalchemy.event.listens_for", side_effect=_fake_listens_for
        ):
            DeltaLakeConnector().create_custom_engine(f"delta://{delta_dir}", {})

        assert len(listeners) == 1
        dbapi_con = MagicMock()
        dbapi_con.execute.side_effect = [RuntimeError("no delta"), RuntimeError("no install"), None]
        listeners[0][1](dbapi_con, None)

        dbapi_con.register.assert_not_called()
        executed_sql = [call.args[0] for call in dbapi_con.execute.call_args_list]
        assert any("read_parquet(" in sql for sql in executed_sql)

    def test_sqlite_normalize_url_recovers_missing_leading_slash(self, tmp_path, monkeypatch):
        db_file = tmp_path / "sample.sqlite"
        db_file.write_bytes(b"")
        conn = SQLiteConnector()

        rel_no_slash = str(db_file).lstrip("/")
        three_slash = f"sqlite:///{rel_no_slash}"
        four_slash = f"sqlite:///{db_file}"

        assert conn.normalize_url(three_slash) == four_slash
        assert conn.normalize_url(four_slash) == four_slash
        assert conn.normalize_url("sqlite:///definitely_missing_xyz.sqlite") == "sqlite:///definitely_missing_xyz.sqlite"
        assert conn.normalize_url("sqlite:///:memory:") == "sqlite:///:memory:"

        monkeypatch.chdir(tmp_path)
        assert conn.normalize_url("sqlite:///sample.sqlite") == "sqlite:///sample.sqlite"

    def test_sqlite_build_url_and_display_status(self, tmp_path):
        db_file = tmp_path / "fmcg.sqlite"
        db_file.write_bytes(b"")
        rel_no_slash = str(db_file).lstrip("/")

        assert SQLiteConnector.build_url(f"'{db_file}'") == f"sqlite:///{db_file}"
        assert SQLiteConnector.build_url(rel_no_slash) == f"sqlite:///{db_file}"
        assert SQLiteConnector.build_url(f"sqlite:///{rel_no_slash}") == f"sqlite:///{db_file}"
        assert SQLiteConnector.build_url(":memory:") == "sqlite:///:memory:"

        display_ok, accessible_ok = SQLiteConnector.inspect_display_status(f"sqlite:///{rel_no_slash}")
        assert accessible_ok is True
        assert display_ok == "sqlite:///fmcg.sqlite"

        display_missing, accessible_missing = SQLiteConnector.inspect_display_status("sqlite:///no_such_db.sqlite")
        assert accessible_missing is False
        assert display_missing == "sqlite:///no_such_db.sqlite"

    def test_mysql_and_mariadb_normalize_url_driver_selection(self):
        conn = MySQLConnector()
        with patch("teshq.core.connectors._is_package_available", side_effect=lambda p: p == "pymysql"):
            assert conn.normalize_url("mysql://u:p@h:3306/db") == "mysql+pymysql://u:p@h:3306/db"
            assert conn.normalize_url("mariadb://u:p@h:3306/db") == "mariadb+pymysql://u:p@h:3306/db"

        with patch("teshq.core.connectors._is_package_available", side_effect=lambda p: p == "mysql.connector"):
            assert conn.normalize_url("mysql://u:p@h:3306/db") == "mysql+mysqlconnector://u:p@h:3306/db"
            assert conn.normalize_url("mariadb://u:p@h:3306/db") == "mariadb+mysqlconnector://u:p@h:3306/db"

        with patch("teshq.core.connectors._is_package_available", side_effect=lambda p: p == "MySQLdb"):
            assert conn.normalize_url("mysql://u:p@h:3306/db") == "mysql+mysqldb://u:p@h:3306/db"

        with patch("teshq.core.connectors._is_package_available", side_effect=lambda p: p == "mariadb"):
            assert conn.normalize_url("mariadb://u:p@h:3306/db") == "mariadb+mariadbconnector://u:p@h:3306/db"

        with patch("teshq.core.connectors._is_package_available", return_value=False):
            assert conn.normalize_url("mysql://u:p@h:3306/db") == "mysql+pymysql://u:p@h:3306/db"
            assert conn.normalize_url("mariadb://u:p@h:3306/db") == "mariadb+pymysql://u:p@h:3306/db"

        assert conn.normalize_url("mysql+mysqldb://u:p@h:3306/db") == "mysql+mysqldb://u:p@h:3306/db"

    def test_mysql_driver_aware_connect_args_and_registration(self):
        assert "mariadb" in UnifiedDatabaseConnector._connectors
        conn = MySQLConnector()

        pymysql_args = conn.get_engine_args("mysql+pymysql://u:p@h:3306/db", {"ssl_ca": "/ca.pem"})
        assert pymysql_args["connect_args"]["connect_timeout"] == 10
        assert pymysql_args["connect_args"]["charset"] == "utf8mb4"
        assert pymysql_args["connect_args"]["ssl_ca"] == "/ca.pem"

        mysqlconn_args = conn.get_engine_args("mysql+mysqlconnector://u:p@h:3306/db", {"connect_timeout": 15})
        assert mysqlconn_args["connect_args"]["connection_timeout"] == 15
        assert "connect_timeout" not in mysqlconn_args["connect_args"]

        mariadb_args = conn.get_engine_args("mariadb+mariadbconnector://u:p@h:3306/db", {})
        assert mariadb_args["connect_args"]["connect_timeout"] == 10
        assert "charset" not in mariadb_args["connect_args"]

    def test_mysql_create_engine_no_false_warning_when_pymysql_available(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "pymysql", MagicMock())
        with patch("teshq.core.connectors.create_engine", return_value=MagicMock()) as mock_ce, patch(
            "teshq.core.connectors.logger.warning"
        ) as mock_warn:
            UnifiedDatabaseConnector.create_engine("mysql://u:p@h:3306/shop")
            mock_ce.assert_called_once()
            mock_warn.assert_not_called()

    def test_mariadb_vs_mysql_query_timeout_sql(self):
        mock_conn = MagicMock()
        ConnectionManager._set_query_timeout(mock_conn, "mariadb+pymysql://u:p@h:3306/db", 12)
        sql_maria = str(mock_conn.execute.call_args[0][0])
        assert "SET SESSION max_statement_time = 12" in sql_maria

        mock_conn.reset_mock()
        ConnectionManager._set_query_timeout(mock_conn, "mysql+pymysql://u:p@mariadb-host:3306/db", 12)
        sql_mysql = str(mock_conn.execute.call_args[0][0])
        assert "SET SESSION MAX_EXECUTION_TIME = 12000" in sql_mysql

    def test_mysql_introspect_scopes_to_target_db_and_skips_system_schemas(self):
        mock_engine = MagicMock()
        mock_inspector = MagicMock()
        mock_inspector.default_schema_name = "shop_db"
        mock_inspector.get_schema_names.return_value = [
            "information_schema",
            "mysql",
            "performance_schema",
            "sys",
            "shop_db",
            "other_db",
        ]
        mock_inspector.get_table_names.return_value = []
        mock_inspector.get_view_names.return_value = []

        with patch("teshq.core.connectors.UnifiedDatabaseConnector.create_engine", return_value=mock_engine), patch(
            "teshq.core.introspect.inspect", return_value=mock_inspector
        ):
            introspect_db(db_url="mysql://u:p@h:3306/shop_db", detect_relationships=False)

        mock_inspector.get_table_names.assert_called_once_with(schema="shop_db")

        mock_inspector.reset_mock()
        mock_inspector.default_schema_name = None
        mock_inspector.get_schema_names.return_value = [
            "information_schema",
            "mysql",
            "performance_schema",
            "sys",
            "ndbinfo",
            "shop_db",
            "analytics_db",
        ]
        mock_inspector.get_table_names.return_value = []
        mock_inspector.get_view_names.return_value = []

        with patch("teshq.core.connectors.UnifiedDatabaseConnector.create_engine", return_value=mock_engine), patch(
            "teshq.core.introspect.inspect", return_value=mock_inspector
        ):
            introspect_db(db_url="mysql://u:p@h:3306", detect_relationships=False)

        seen_schemas = [call.kwargs.get("schema") for call in mock_inspector.get_table_names.call_args_list]
        assert seen_schemas == ["shop_db", "analytics_db"]


class TestDatabricksSnowflakeOltpOlapFixes:
    """Regression suite for Databricks, Snowflake, OLTP, OLAP, and CLI builder fixes."""

    def test_databricks_and_snowflake_connect_timeouts_and_trino(self):
        sf_args = UnifiedDatabaseConnector.get_connector("snowflake://u:p@acct/db/pub").get_engine_args(
            "snowflake://u:p@acct/db/pub", {"connect_timeout": 12}
        )
        assert sf_args["connect_args"]["login_timeout"] == 12
        assert sf_args["connect_args"]["network_timeout"] == 30
        assert sf_args["connect_args"]["client_session_keep_alive"] is True

        dbx_args = UnifiedDatabaseConnector.get_connector(
            "databricks://token:dapi@h?http_path=/sql/1.0/warehouses/x"
        ).get_engine_args("databricks://token:dapi@h?http_path=/sql/1.0/warehouses/x", {"connect_timeout": 18})
        assert dbx_args["connect_args"]["_socket_timeout"] == 18

        trino_args = UnifiedDatabaseConnector.get_connector("trino://u@h:8080/hive/default").get_engine_args(
            "trino://u@h:8080/hive/default", {"connect_timeout": 14}
        )
        assert trino_args["connect_args"]["request_timeout"] == 14

    def test_clickhouse_redshift_mssql_driver_fallback_and_duckdb_motherduck(self, monkeypatch):
        from teshq.core.connectors import (
            ClickHouseConnector,
            DuckDBConnector,
            MSSQLConnector,
            RedshiftConnector,
        )

        ch = ClickHouseConnector()
        assert ch.normalize_url("clickhouse://u:p@host:9000/db").startswith("clickhouse+native://")
        http_url = ch.normalize_url("clickhouse://u:p@host:8123/db")
        assert http_url.startswith("clickhouse+connect://")
        assert ch.get_engine_args(http_url, {})["connect_args"]["settings"] == {"readonly": 1}

        monkeypatch.setitem(sys.modules, "clickhouse_connect", MagicMock())
        monkeypatch.setitem(sys.modules, "clickhouse_driver", None)
        assert ch.normalize_url("clickhouse://u:p@host/db").startswith("clickhouse+connect://")

        rs = RedshiftConnector()
        monkeypatch.setitem(sys.modules, "psycopg2", None)
        monkeypatch.setitem(sys.modules, "redshift_connector", MagicMock())
        assert rs.normalize_url("redshift://u:p@cluster:5439/db").startswith("redshift+redshift_connector://")

        ms = MSSQLConnector()
        monkeypatch.setitem(sys.modules, "pymssql", None)
        monkeypatch.setitem(sys.modules, "pyodbc", MagicMock())
        assert ms.normalize_url("sqlserver://u:p@host:1433/db").startswith("mssql+pyodbc://")
        assert ms.get_engine_args("mssql+pyodbc://u:p@host:1433/db", {"connect_timeout": 9})["connect_args"] == {
            "timeout": 9
        }
        assert ms.get_engine_args("mssql+pymssql://u:p@host:1433/db", {"connect_timeout": 9})["connect_args"] == {
            "login_timeout": 9,
            "timeout": 300,
        }

        duck = DuckDBConnector()
        assert "connect_args" not in duck.get_engine_args("duckdb:///md:analytics_db", {})
        assert duck.get_engine_args("duckdb:///local.duckdb", {})["connect_args"] == {"read_only": True}

    def test_lakehouse_relative_paths_and_probe_rollback(self):
        from teshq.core.connectors import DeltaLakeConnector, LakehouseConnector

        assert DeltaLakeConnector._parse_lake_path("delta:///./data/delta") == "./data/delta"
        assert LakehouseConnector._parse_path("lakehouse:///C:/data/pq") == "C:/data/pq"
        assert LakehouseConnector._parse_path("lakehouse:///tmp/pq") == "/tmp/pq"

        fake_conn = MagicMock()
        fake_conn.execute.side_effect = [RuntimeError("bad version()"), MagicMock(fetchone=lambda: (1,))]
        row = UnifiedDatabaseConnector._execute_probe_query(fake_conn, "SELECT version()")
        assert row == (1,)
        assert fake_conn.rollback.call_count == 1

    def test_snowflake_variant_escape_hyphenated_identifiers_and_scoped_introspect(self):
        from sqlalchemy import text
        from sqlalchemy.dialects import postgresql
        from teshq.cli.db import _build_preview_query
        from teshq.core.connection import ConnectionManager
        from teshq.core.schema_graph import SchemaGraph

        escaped_variant = ConnectionManager._escape_nonbind_colons(
            "SELECT payload['user']:sub_key, arr[:3] FROM events WHERE id = :id",
            {"id": 7},
        )
        compiled = text(escaped_variant).compile(dialect=postgresql.dialect())
        assert list(compiled.params.keys()) == ["id"]
        assert "payload['user']:sub_key" in str(compiled)
        assert "arr[:3]" in str(compiled)

        sg = SchemaGraph.from_text("TABLE `my-proj.my_ds.orders`(id INT PK, total REAL)")
        assert sg.get_all_tables() == ["my-proj.my_ds.orders"]
        assert (
            _build_preview_query("my-proj.my_ds.orders", 5, "bigquery://my-proj/my_ds")
            == "SELECT * FROM `my-proj`.my_ds.orders LIMIT 5"
        )

        mock_engine = MagicMock()
        mock_inspector = MagicMock()
        mock_inspector.default_schema_name = "PUBLIC"
        mock_inspector.get_schema_names.return_value = ["SNOWFLAKE", "SNOWFLAKE_SAMPLE_DATA", "PUBLIC", "ANALYTICS"]
        mock_inspector.get_table_names.return_value = []
        mock_inspector.get_view_names.return_value = []
        with patch("teshq.core.connectors.UnifiedDatabaseConnector.create_engine", return_value=mock_engine), patch(
            "teshq.core.introspect.inspect", return_value=mock_inspector
        ):
            introspect_db(db_url="snowflake://u:p@acct/DB/PUBLIC", detect_relationships=False)
        mock_inspector.get_table_names.assert_called_once_with(schema="PUBLIC")

    def test_cli_config_builders_quote_and_handle_empty_passwords(self):
        from teshq.cli.config import (
            _build_db_url_from_flags,
            _prompt_clickhouse_url,
            _prompt_databricks_url,
            _prompt_lakehouse_url,
            _prompt_snowflake_url,
        )

        with patch("teshq.cli.config.prompt", side_effect=[
            "xy12345.us-east-1", "alice@company.com", "PROD", "PUBLIC", "WH 1", "SYS ADMIN"
        ]), patch("teshq.cli.config.getpass", return_value=""):
            sf_url = _prompt_snowflake_url("")
        assert sf_url.startswith("snowflake://alice%40company.com@xy12345.us-east-1/")
        assert ":@" not in sf_url
        assert "warehouse=WH+1" in sf_url

        with patch("teshq.cli.config.prompt", side_effect=[
            "adb-123.azuredatabricks.net", "/sql/1.0/warehouses/x", "main", "default"
        ]), patch("teshq.cli.config.getpass", return_value="dapi_tok"):
            dbx_url = _prompt_databricks_url("")
        assert "http_path=%2Fsql%2F1.0%2Fwarehouses%2Fx" in dbx_url

        with patch("teshq.cli.config.prompt", side_effect=["ch.host", "8123", "default", "default"]), patch(
            "teshq.cli.config.getpass", return_value="pw"
        ):
            assert _prompt_clickhouse_url("").startswith("clickhouse+connect://")

        with patch("teshq.cli.config.prompt", return_value="./data/delta"):
            assert _prompt_lakehouse_url("delta", "Delta", "./data/delta", "") == "delta:///./data/delta"

        assert _build_db_url_from_flags("sqlserver", "sa", "pw", "db.host", None, "app").startswith(
            "mssql+pymssql://sa:pw@db.host:1433/"
        )
        assert _build_db_url_from_flags("snowflake", "alice@co.com", "pw", "acct", None, "db").startswith(
            "snowflake://alice%40co.com:pw@acct:443/"
        )
