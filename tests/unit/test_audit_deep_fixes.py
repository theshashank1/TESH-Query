"""Regression tests for bugs identified in the deep line-by-line audit."""

import asyncio
import os
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
from sqlalchemy import Column, Integer, MetaData, Table

from teshq.cli.logging import CLILogger, CLILoggerConfig
from teshq.core.benchmark import compare_execution_results
from teshq.core.dialect import SQLDialect, detect_dialect
from teshq.core.federation import (
    CrossDatabaseOrchestrator,
    SubqueryExecutionResult,
    _apply_dialect_row_limit,
)
from teshq.core.inference import GenerationResult
from teshq.core.introspect import collect_stats_and_samples
from teshq.core.llm_client import LocalLLMClient
from teshq.core.models import QueryPlan
from teshq.core.schema_graph import split_schema_cols
from teshq.utils.output import QueryResult


def test_introspect_collect_stats_rolls_back_on_row_count_and_sample_errors():
    metadata = MetaData()
    Table("orders", metadata, Column("id", Integer, primary_key=True))

    mock_conn = MagicMock()
    mock_conn.dialect.name = "postgresql"
    mock_conn.execute.side_effect = RuntimeError("permission denied")

    schema_info = {
        "tables": {
            "orders": {
                "columns": [{"name": "id", "type": "INTEGER"}],
                "row_count": None,
                "sample_data": [],
            }
        }
    }

    collect_stats_and_samples(mock_conn, metadata, ["orders"], schema_info, include_sample_data=True, sample_size=5)
    assert schema_info["tables"]["orders"]["row_count"] == "Unknown"
    mock_conn.rollback.assert_called()

    # Also test rollback when row_count succeeds (>0) but sample_data fails
    mock_conn2 = MagicMock()
    mock_conn2.dialect.name = "postgresql"
    res_count = MagicMock()
    res_count.scalar_one_or_none.return_value = 5
    mock_conn2.execute.side_effect = [res_count, RuntimeError("sample fetch denied")]
    schema_info2 = {
        "tables": {
            "orders": {
                "columns": [{"name": "id", "type": "INTEGER"}],
                "row_count": None,
                "sample_data": [],
            }
        }
    }
    collect_stats_and_samples(mock_conn2, metadata, ["orders"], schema_info2, include_sample_data=True, sample_size=5)
    assert schema_info2["tables"]["orders"]["row_count"] == 5
    assert schema_info2["tables"]["orders"]["sample_data"] == []
    mock_conn2.rollback.assert_called_once()


def test_split_schema_cols_ignores_stray_closing_parens():
    cols = split_schema_cols("bad_col) VARCHAR, amount DECIMAL(10, 2), active BOOLEAN")
    assert cols == ["bad_col) VARCHAR", "amount DECIMAL(10, 2)", "active BOOLEAN"]


def test_detect_dialect_supports_all_configured_backends():
    cases = {
        "postgresql://u:p@host/db": SQLDialect.POSTGRESQL,
        "mariadb://u:p@host/db": SQLDialect.MYSQL,
        "mssql+pyodbc://u:p@host/db": SQLDialect.MSSQL,
        "duckdb:///local.duckdb": SQLDialect.DUCKDB,
        "parquet:///data.parquet": SQLDialect.DUCKDB,
        "delta:///path": SQLDialect.DELTALAKE,
        "awsathena+rest://athena.us-east-1.amazonaws.com/db": SQLDialect.ATHENA,
        "snowflake://u:p@acc/db": SQLDialect.SNOWFLAKE,
        "bigquery://proj/dataset": SQLDialect.BIGQUERY,
        "trino://u@host:8080/cat": SQLDialect.TRINO,
        "clickhouse://host:9000/db": SQLDialect.CLICKHOUSE,
        "oracle://u:p@host:1521/orcl": SQLDialect.ORACLE,
        "sqlite:///test.db": SQLDialect.SQLITE,
    }
    for url, expected in cases.items():
        assert detect_dialect(url) == expected, f"Failed for {url}"


def test_federation_apply_dialect_row_limit_strips_semicolon():
    assert _apply_dialect_row_limit("SELECT id FROM users;", 50, "sqlite:///a.db") == "SELECT id FROM users LIMIT 50"
    assert (
        _apply_dialect_row_limit("SELECT id FROM users ;  ", 10, "oracle://u:p@h/db")
        == "SELECT id FROM users FETCH FIRST 10 ROWS ONLY"
    )
    assert (
        _apply_dialect_row_limit("SELECT id FROM users;", 5, "mssql+pyodbc://u:p@h/db")
        == "SELECT TOP 5 id FROM users"
    )


def test_federation_combine_result_sets_empty_with_columns_and_single_nan():
    orch = CrossDatabaseOrchestrator(manager=MagicMock())

    # Single source with NaN cleans to None
    single = [SubqueryExecutionResult(database="a", rows=[{"id": 1, "val": float("nan")}])]
    rows, attr = orch._combine_result_sets(single, join_keys=["id"])
    assert attr == {"a": ["id", "val"]}
    assert rows == [{"id": 1, "val": None}]

    # Multi-source where second DataFrame is empty but retains uppercase join column & payload columns
    df1 = pd.DataFrame([{"id": 1, "spend": 100}])
    df2 = pd.DataFrame(columns=["ID", "tier"])
    merged, multi_attr = orch._combine_result_sets(
        {"pg": df1, "sf": df2},
        join_keys=["id"],
        join_type="left",
    )
    assert "pg_spend" in merged.columns
    assert "sf_tier" in merged.columns
    assert "id" in merged.columns
    assert multi_attr["sf"] == ["id", "tier"] or multi_attr["sf"] == ["id", "sf_tier"]


def test_astream_query_ignores_closed_loop_runtime_error():
    from teshq.api import TeshQuery
    from teshq.events import EventType, QueryEvent

    fake_engine = MagicMock()

    def slow_query(*args, **kwargs):
        cb = kwargs.get("event_callback")
        if cb:
            cb(QueryEvent(event_type=EventType.PLAN_READY, stage="plan", message="ok"))
        return MagicMock(success=True, sql="SELECT 1", rows=[], parameters={})

    fake_engine.query.side_effect = slow_query

    async def _run():
        client = TeshQuery.__new__(TeshQuery)
        client._engine = fake_engine
        stream = client.astream_query("count users")
        first = await anext(stream)
        assert first.event_type == EventType.PLAN_READY
        await stream.aclose()

    asyncio.run(_run())


def test_benchmark_compare_execution_results_handles_nan_and_inf():
    assert compare_execution_results(
        [{"a": float("nan"), "b": Decimal("NaN")}],
        [{"a": float("nan"), "b": float("nan")}],
    )
    assert compare_execution_results(
        [{"a": float("inf")}],
        [{"a": Decimal("Infinity")}],
    )
    assert not compare_execution_results(
        [{"a": float("nan")}],
        [{"a": 0}],
    )


def test_local_llm_unclosed_fence_and_alias_join_fixes():
    schema = (
        "TABLE users(user_id PK, name VARCHAR)\n"
        "TABLE orders(order_id PK, user_id FK→users.user_id, total REAL)\n"
        "\n"
        "JOINS:\n"
        "orders.user_id → users.user_id\n"
    )
    plan = QueryPlan(tables=["users", "orders"], filters=[], aggregations=[], joins_needed=[])

    # 1. Unclosed markdown fence preserves final line
    rt = MagicMock()
    rt.generate.return_value = GenerationResult(
        text="```sql\nSELECT user_id, name\nFROM users",
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        latency_ms=1.0,
    )
    from teshq.core.inference import InferenceConfig

    client = LocalLLMClient(runtime=rt, config=InferenceConfig(model_path="x.gguf"))
    sql_res = client.generate_sql("list users", schema, plan)
    assert "FROM users" in sql_res.query

    # 2. CTE prefix preserved when expanding SELECT *
    rt.generate.return_value = GenerationResult(
        text="WITH active AS (SELECT user_id FROM users) SELECT * FROM users",
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        latency_ms=1.0,
    )
    cte_res = client.generate_sql("show all users", schema, plan)
    assert cte_res.query.startswith("WITH active AS")
    assert "SELECT user_id, name FROM users" in cte_res.query

    # 3. Unknown cross-table alias with NO FK path should NOT rewrite u.ghost to undefined alias
    isolated_schema = "TABLE users(user_id PK, name VARCHAR)\nTABLE audit(log_id PK, note VARCHAR)\n"
    rt.generate.return_value = GenerationResult(
        text="SELECT u.note FROM users u",
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        latency_ms=1.0,
    )
    iso_plan = QueryPlan(tables=["users"], filters=[], aggregations=[], joins_needed=[])
    iso_res = client.generate_sql("show notes", isolated_schema, iso_plan)
    assert "aud1" not in iso_res.query


def test_cli_logger_writes_to_file_and_masks_secrets(tmp_path):
    cfg = CLILoggerConfig()
    cfg.enabled_by_default = True
    cfg.log_directory = tmp_path

    cli_logger = CLILogger("testcmd", config=cfg)
    assert cli_logger.setup_file_logging(log_flag=True) is True
    cli_logger.log_command_start({"db_url": "postgresql://u:s3cr3t@host/db", "api_key": "secret-key"})
    cli_logger.log_configuration_change("GEMINI_API_KEY", "oldsecret", "newsecret")
    cli_logger.cleanup()

    log_content = Path(cli_logger.log_file_path).read_text(encoding="utf-8")
    assert "Command started" in log_content
    assert "Configuration changed" in log_content
    assert "s3cr3t" not in log_content
    assert "secret-key" not in log_content
    assert "oldsecret" not in log_content
    assert "newsecret" not in log_content


def test_configure_global_logger_updates_singleton_in_place(tmp_path):
    from teshq.utils import logging as log_mod

    imported_ref = log_mod.logger
    orig_cli = imported_ref.enable_cli_output
    orig_path = imported_ref.log_file_path
    try:
        target_log = str(tmp_path / "custom.log")
        returned = log_mod.configure_global_logger(enable_cli_output=True, log_file_path=target_log)
        assert returned is imported_ref
        assert imported_ref.enable_cli_output is True
        assert imported_ref.log_file_path == target_log
    finally:
        log_mod.configure_global_logger(enable_cli_output=orig_cli, log_file_path=orig_path)


def test_query_result_to_payload_boolean_and_leading_null():
    rows = [
        {"is_active": True, "score": None, "city": "NYC"},
        {"is_active": False, "score": 95, "city": "LA"},
    ]
    payload = QueryResult(rows, "SELECT is_active, score, city FROM t").to_payload()
    types_by_name = {c["name"]: c["type"] for c in payload["columns"]}
    assert types_by_name["is_active"] == "boolean"
    assert types_by_name["score"] == "numeric"
    assert types_by_name["city"] == "string"


def test_save_secret_cleans_up_temp_file_on_replace_failure(tmp_path, monkeypatch):
    from teshq.config import settings as settings_mod

    secrets_file = tmp_path / ".teshq.env"
    monkeypatch.setattr(settings_mod, "TESHQ_DIR", tmp_path, raising=False)
    monkeypatch.setattr(settings_mod, "SECRETS_FILE", secrets_file)
    monkeypatch.setattr(settings_mod, "ensure_teshq_dir", lambda: tmp_path)

    with patch.object(os, "replace", side_effect=OSError("disk full")):
        assert settings_mod.save_secret("GEMINI_API_KEY", "test-secret") is False

    leftovers = list(tmp_path.glob(".teshq.env.tmp.*"))
    assert leftovers == []


def test_introspect_missing_sqlite_fails_without_creating_file(tmp_path):
    from typer.testing import CliRunner
    from teshq.cli.main import app as main_app

    missing = tmp_path / "does_not_exist.sqlite"
    runner = CliRunner()
    res = runner.invoke(main_app, ["introspect", "--db-url", f"sqlite:///{missing}"])
    assert res.exit_code == 1
    assert "not found" in res.output.lower()
    assert not missing.exists()


def test_introspect_cli_flags_summary_json_and_cache_isolation(tmp_path, monkeypatch):
    import json
    import sqlite3
    from typer.testing import CliRunner
    import teshq.config.paths as paths_mod
    import teshq.core.introspect as introspect_mod
    from teshq.cli.main import app as main_app

    default_db = tmp_path / "default.sqlite"
    other_db = tmp_path / "other.sqlite"
    for p, tbl in [(default_db, "alpha"), (other_db, "beta")]:
        with sqlite3.connect(p) as con:
            con.execute(f"CREATE TABLE {tbl} (id INTEGER PRIMARY KEY, label TEXT);")
            con.execute(f"INSERT INTO {tbl} VALUES (1, 'row1');")

    schema_dir = tmp_path / "schema_store"
    monkeypatch.setattr(paths_mod, "TESHQ_DIR", tmp_path)
    monkeypatch.setattr(paths_mod, "SCHEMA_DIR", schema_dir)
    monkeypatch.setattr(introspect_mod, "SCHEMA_DIR", schema_dir)
    monkeypatch.setattr(introspect_mod, "ensure_teshq_dir", lambda: schema_dir.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(introspect_mod, "get_db_url", lambda: f"sqlite:///{default_db}")

    import teshq.cli.db as db_cli_mod
    monkeypatch.setattr(db_cli_mod, "SCHEMA_DIR", schema_dir)
    monkeypatch.setattr(db_cli_mod, "get_configured_database_url", lambda: f"sqlite:///{default_db}")

    runner = CliRunner()
    # 1. Default introspect populates shared schema_dir and prints inline schema tree
    res_def = runner.invoke(main_app, ["introspect", "--all"])
    assert res_def.exit_code == 0
    assert "alpha" in res_def.stdout
    assert "label (TEXT)" in res_def.stdout
    assert "PK" in res_def.stdout
    assert "schema_full.txt" in res_def.stdout
    shared_json = schema_dir / "schema.json"
    assert "alpha" in json.loads(shared_json.read_text(encoding="utf-8"))["tables"]

    # 2. Explicit non-default DB introspect with --no-detect-relationships --samples preserves shared schema_dir
    res_other = runner.invoke(
        main_app,
        ["introspect", "--db-url", f"sqlite:///{other_db}", "--no-detect-relationships", "--samples"],
    )
    assert res_other.exit_code == 0
    assert "beta" in res_other.stdout
    assert "alpha" in json.loads(shared_json.read_text(encoding="utf-8"))["tables"]

    # 3. --json emits valid JSON schema payload
    res_json = runner.invoke(main_app, ["introspect", "--db-url", f"sqlite:///{other_db}", "--json"])
    assert res_json.exit_code == 0
    payload = json.loads(res_json.stdout)
    assert "beta" in payload["tables"]

    # 4. Conflicting --db-url and --connection exits with code 1
    res_conflict = runner.invoke(main_app, ["introspect", "--db-url", f"sqlite:///{other_db}", "-c", "ecommerce"])
    assert res_conflict.exit_code == 1


def test_query_event_to_sse_handles_string_and_enum_event_type():
    from teshq.events import CancellationToken, EventType, QueryCancelledError, QueryEvent

    evt_enum = QueryEvent(event_type=EventType.PLAN_READY, stage="planning", message="ready")
    assert evt_enum.to_sse().startswith("event: plan_ready\ndata: ")

    evt_raw = QueryEvent(event_type="custom_stage", stage="custom", message="ok")
    sse = evt_raw.to_sse()
    assert sse.startswith("event: custom_stage\ndata: ")
    assert '"event_type": "custom_stage"' in sse

    token = CancellationToken()
    token.cancel("user aborted")
    assert token.is_cancelled is True
    assert token.reason == "user aborted"
    try:
        token.check_cancelled()
        raise AssertionError("Expected QueryCancelledError")
    except QueryCancelledError as exc:
        assert "user aborted" in str(exc)


def test_save_config_deletes_none_keys_and_creates_nested_parents(tmp_path, monkeypatch):
    import yaml
    from teshq.config import loader as loader_mod
    from teshq.config import secrets as secrets_mod
    from teshq.config import settings as settings_mod

    nested_dir = tmp_path / "custom" / "nested"
    cfg_file = nested_dir / "config.yaml"
    env_file = nested_dir / ".env"

    monkeypatch.setattr(settings_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(settings_mod, "SECRETS_FILE", env_file)
    monkeypatch.setattr(secrets_mod, "SECRETS_FILE", env_file)
    monkeypatch.setattr(settings_mod, "ensure_teshq_dir", lambda: tmp_path)
    monkeypatch.setattr(secrets_mod, "ensure_teshq_dir", lambda: tmp_path)
    monkeypatch.delenv("SUBSCRIBER_EMAIL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    assert loader_mod.save_config({"SUBSCRIBER_EMAIL": "u@example.com", "SUBSCRIBER_ID": "sub-1", "GEMINI_API_KEY": "k1"})
    data = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert data["SUBSCRIBER_EMAIL"] == "u@example.com"
    assert "GEMINI_API_KEY=k1" in env_file.read_text(encoding="utf-8")

    # Passing None clears entries from config.yaml and .env instead of no-oping
    assert loader_mod.save_config({"SUBSCRIBER_EMAIL": None, "SUBSCRIBER_ID": None, "GEMINI_API_KEY": None})
    cleared_data = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert "SUBSCRIBER_EMAIL" not in cleared_data
    assert "SUBSCRIBER_ID" not in cleared_data
    assert "GEMINI_API_KEY=" not in env_file.read_text(encoding="utf-8")


def test_teshquery_save_configuration_skips_none_fields(tmp_path, monkeypatch):
    from teshq.api import TeshQuery
    from teshq.config import loader as loader_mod
    from teshq.config import secrets as secrets_mod
    from teshq.config import settings as settings_mod

    env_file = tmp_path / ".env"
    cfg_file = tmp_path / "config.yaml"
    monkeypatch.setattr(settings_mod, "SECRETS_FILE", env_file)
    monkeypatch.setattr(settings_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(secrets_mod, "SECRETS_FILE", env_file)
    monkeypatch.setattr(settings_mod, "ensure_teshq_dir", lambda: tmp_path)
    monkeypatch.setattr(secrets_mod, "ensure_teshq_dir", lambda: tmp_path)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///existing.db")

    assert loader_mod.save_config({"DATABASE_URL": "sqlite:///existing.db"})
    client = TeshQuery(db_url="sqlite:///existing.db", gemini_api_key="g-key")
    client.db_url = None
    assert client.save_configuration() is True
    assert "DATABASE_URL=sqlite:///existing.db" in env_file.read_text(encoding="utf-8")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)


def test_local_llm_ignores_column_names_inside_string_literals():
    schema = (
        "TABLE orders (id INTEGER PRIMARY KEY, status TEXT)\n"
        "TABLE items (id INTEGER PRIMARY KEY, order_id INTEGER, quantity INTEGER)\n"
        "JOINS:\n"
        "items.order_id → orders.id"
    )
    runtime = MagicMock()
    runtime.generate.return_value = GenerationResult(
        text="SELECT id FROM orders WHERE status = 'quantity'",
        prompt_tokens=10,
        completion_tokens=8,
        total_tokens=18,
        latency_ms=5.0,
    )
    client = LocalLLMClient(runtime=runtime, config=MagicMock(), db_url="sqlite:///local.db")
    plan = QueryPlan(tables=["orders"], filters=["status = 'quantity'"], aggregations=[], joins_needed=[])
    res = client.generate_sql("orders with status quantity", schema, plan)
    assert "JOIN items" not in res.query


def test_query_result_to_parquet_delegates_to_save_to_parquet(tmp_path, monkeypatch):
    captured = {}

    def fake_save_parquet(df, filename, index=False, **kwargs):
        captured["df"] = df
        captured["filename"] = filename
        captured["index"] = index
        captured["kwargs"] = kwargs

    import teshq.utils.save as save_mod

    monkeypatch.setattr(save_mod, "save_to_parquet", fake_save_parquet)
    target = tmp_path / "sub" / "out.parquet"
    returned = QueryResult([{"id": 1}], "SELECT 1").to_parquet(target, compression="snappy")
    assert returned == str(target)
    assert captured["filename"] == str(target)
    assert captured["index"] is False
    assert captured["kwargs"] == {"compression": "snappy"}


def test_add_logging_option_preserves_wrapped_metadata():
    from teshq.cli.logging import add_logging_option

    @add_logging_option
    def sample_cmd(name: str, _cli_logger=None) -> str:
        """Sample command docstring."""
        return f"hi {name}"

    assert sample_cmd.__name__ == "sample_cmd"
    assert sample_cmd.__doc__ == "Sample command docstring."
    assert hasattr(sample_cmd, "__wrapped__")
    assert sample_cmd(name="tesh") == "hi tesh"


def test_bench_compare_handles_runner_error_and_escapes_local_extra(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from typer.testing import CliRunner
    import teshq.cli.bench as bench_mod

    monkeypatch.setattr(
        bench_mod,
        "get_settings",
        lambda: SimpleNamespace(
            database_url=f"sqlite:///{tmp_path / 'b.db'}",
            azure_openai_api_key=None,
            gemini_api_key="k",
        ),
    )
    monkeypatch.setattr(
        bench_mod,
        "_detect_local_and_cloud_backends",
        lambda s: (False, "missing pip install teshq\\[local]", "google"),
    )
    monkeypatch.setattr(bench_mod, "BenchmarkRunner", MagicMock(side_effect=OSError("bad questions path")))

    runner = CliRunner()
    res_cmp = runner.invoke(bench_mod.app, ["compare", "--db-url", f"sqlite:///{tmp_path / 'b.db'}"])
    assert res_cmp.exit_code == 1
    assert "teshq[local]" in res_cmp.output
    assert "Failed to initialize cloud benchmark runner" in res_cmp.output

    res_bad_prov = runner.invoke(bench_mod.app, ["run", "--provider", "invalid-prov"])
    assert res_bad_prov.exit_code == 1
    assert "Invalid --provider" in res_bad_prov.output


def test_local_status_ignores_directory_model_path_and_handles_json_error(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from typer.testing import CliRunner
    import teshq.cli.local as local_mod

    model_dir = tmp_path / "models_dir"
    model_dir.mkdir()
    monkeypatch.setattr(local_mod, "_is_llama_cpp_installed", lambda: False)
    monkeypatch.setattr(local_mod, "_list_installed_local_models", lambda: [])
    monkeypatch.setattr(local_mod, "get_settings", lambda: SimpleNamespace(local_model_path=str(model_dir)))

    runner = CliRunner()
    res = runner.invoke(local_mod.app, ["status", "--json"])
    assert res.exit_code == 0
    parsed = json.loads(res.stdout)
    assert parsed["configured_model"]["exists"] is False

    monkeypatch.setattr(local_mod, "detect_hardware", MagicMock(side_effect=RuntimeError("hw fail")))
    res_err = runner.invoke(local_mod.app, ["status", "--json"])
    assert res_err.exit_code == 1
    assert json.loads(res_err.stdout) == {"error": "hw fail"}


def test_save_to_sqlite_validates_before_creating_file_and_honors_dot_slash(tmp_path, monkeypatch):
    import pytest
    from teshq.utils.save import resolve_output_path, save_to_sqlite

    monkeypatch.chdir(tmp_path)
    resolved_dot, _ = resolve_output_path(query_text="q", ext="csv", custom_path="./local_out.csv")
    assert resolved_dot == (tmp_path / "local_out.csv").resolve()

    bad_db = tmp_path / "nested" / "should_not_exist.sqlite"
    with pytest.raises(ValueError, match="Unsafe table name"):
        save_to_sqlite(pd.DataFrame({"id": [1]}), db_path=str(bad_db), table_name="users; DROP TABLE x")
    assert not bad_db.exists()

    with pytest.raises(ValueError, match="Invalid if_exists"):
        save_to_sqlite(pd.DataFrame({"id": [1]}), db_path=str(bad_db), table_name="users", if_exists="drop")
    assert not bad_db.exists()
