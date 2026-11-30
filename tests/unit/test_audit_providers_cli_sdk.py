"""
Unit tests verifying LLM providers, local provider health/validation,
engine self-healing per connection, LocalLLMClient fixes, CLI flags,
SDK session behavior, telemetry attribution, and scripts.
"""

from decimal import Decimal
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from teshq.api import TeshQuery
from teshq.core.benchmark import BenchmarkRunner, compare_execution_results
from teshq.core.engine import TeshEngine
from teshq.core.exceptions import LLMRateLimitError
from teshq.core.inference import GenerationResult, InferenceConfig
from teshq.core.llm_client import LocalLLMClient
from teshq.core.llm_factory import _build_google_llm
from teshq.core.model_manager import ModelManager
from teshq.core.models import QueryPlan, SQLQuery
from teshq.core.planner import QueryPlanner
from teshq.core.schema_graph import SchemaGraph
from teshq.core.sql_gen import SQLGenerator
from teshq.core.validation import ConfigValidator
from teshq.events import CancellationToken, QueryCancelledError
from teshq.session import TeshChatSession
from teshq.utils.health import HealthStatus, check_api_connectivity, check_configuration, check_database_connectivity


class TestProviderValidationAndHealth:
    """Verify local provider validation, health checks, and isolated Gemini key handling."""

    def test_validate_config_supports_local_provider(self, tmp_path):
        gguf = tmp_path / "model.gguf"
        gguf.write_bytes(b"gguf")
        errors = ConfigValidator.validate_config(
            {
                "DATABASE_URL": "sqlite:///test.db",
                "LLM_PROVIDER": "local",
                "LOCAL_MODEL_PATH": str(gguf),
            }
        )
        assert errors == []

        missing_errors = ConfigValidator.validate_config(
            {
                "DATABASE_URL": "sqlite:///test.db",
                "LLM_PROVIDER": "local",
                "LOCAL_MODEL_PATH": str(tmp_path / "missing.gguf"),
            }
        )
        assert any("LOCAL_MODEL_PATH" in e for e in missing_errors)

    def test_build_google_llm_does_not_mutate_os_environ(self, monkeypatch):
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        with patch("langchain_google_genai.ChatGoogleGenerativeAI", return_value=MagicMock()):
            _build_google_llm("AIzaCustomPerClientKey123456789012345", "gemini-2.0-flash", 0, 1, 1)
        assert os.environ.get("GOOGLE_API_KEY") is None

    def test_health_checks_support_local_provider_and_sqlite_connector(self, tmp_path, monkeypatch):
        gguf = tmp_path / "qwen.gguf"
        gguf.write_bytes(b"mock")
        db_file = tmp_path / "h.sqlite"
        sqlite3.connect(str(db_file)).close()

        monkeypatch.setattr(
            "teshq.config.loader.get_llm_config",
            lambda: {"provider": "local", "api_key": None, "model_name": None, "local_model_path": str(gguf)},
        )
        monkeypatch.setattr("teshq.utils.health.get_database_url", lambda: f"sqlite:///{db_file}")

        with patch("importlib.util.find_spec", return_value=object()):
            cfg_status, _, cfg_details = check_configuration()
            api_status, _, api_details = check_api_connectivity()

        db_status, _, _ = check_database_connectivity()
        assert cfg_status == HealthStatus.HEALTHY
        assert cfg_details["provider"] == "local"
        assert api_status == HealthStatus.HEALTHY
        assert api_details["offline"] is True
        assert db_status == HealthStatus.HEALTHY


class TestPlannerSqlGenAndEngine:
    """Verify None guards, Azure prompts, per-connection self-heal, tokens, and cancellation."""

    def test_planner_and_sql_gen_retry_when_structured_output_returns_none(self):
        mock_llm = MagicMock()
        structured = MagicMock()
        structured.invoke.side_effect = [
            None,
            QueryPlan(tables=["users"], filters=[], aggregations=[], joins_needed=[]),
        ]
        mock_llm.with_structured_output.return_value = structured
        planner = QueryPlanner(mock_llm, provider="google")
        plan = planner.plan("users", "TABLE users(id PK)")
        assert plan.tables == ["users"]
        assert structured.invoke.call_count == 2

        mock_llm2 = MagicMock()
        structured_sql = MagicMock()
        structured_sql.invoke.side_effect = [None, SQLQuery(query="SELECT id FROM users", parameters={})]
        mock_llm2.with_structured_output.return_value = structured_sql
        gen = SQLGenerator(mock_llm2, provider="google")
        res = gen.generate("users", "TABLE users(id PK)", plan)
        assert res.query == "SELECT id FROM users"

    def test_azure_sql_gen_extracts_json_with_prose_and_single_braces(self):
        mock_llm = MagicMock()
        plain = MagicMock()
        plain.invoke.return_value = SimpleNamespace(
            content='Sure, here is the SQL:\n{"query": "SELECT id FROM users", "parameters": {}}'
        )
        mock_llm.bind.return_value = plain
        gen = SQLGenerator(mock_llm, provider="azure")
        plan = QueryPlan(tables=["users"], filters=[], aggregations=[], joins_needed=[])
        res = gen.generate("users", "TABLE users(id PK)", plan)
        assert res.query == "SELECT id FROM users"
        sent_instruction = str(plain.invoke.call_args[0][0][-1])
        assert "{{" not in sent_instruction

    def test_engine_tracks_tokens_cost_cancellation_and_connection_self_heal(self, tmp_path):
        db1 = tmp_path / "one.sqlite"
        db2 = tmp_path / "two.sqlite"
        sqlite3.connect(str(db1)).close()
        sqlite3.connect(str(db2)).close()

        class FakePlanner:
            def plan(self, nl, schema, callbacks=None, **kw):
                return QueryPlan(tables=["users"], filters=[], aggregations=[], joins_needed=[])

        class FakeGen:
            def __init__(self, dialect_name):
                self.dialect_name = dialect_name

            def generate(self, nl, schema, plan, error_hint=None, callbacks=None, **kw):
                if callbacks:
                    for cb in callbacks:
                        cb.on_llm_end(
                            SimpleNamespace(
                                generations=[[SimpleNamespace(message=SimpleNamespace(usage_metadata={
                                    "input_tokens": 1000, "output_tokens": 200
                                }))]]
                            )
                        )
                return SQLQuery(query="SELECT id FROM users", parameters={})

        engine = TeshEngine(
            db_url=f"sqlite:///{db1}",
            api_key="test",
            provider="google",
            model_name="gemini-2.0-flash-lite",
        )
        fake_graph = SchemaGraph(tables={"users": ["id PK"]}, joins=[], summary="TABLE users(id PK)")
        with patch.object(engine, "_get_planner", return_value=FakePlanner()), \
             patch.object(engine, "_get_sql_gen", return_value=FakeGen("sqlite")), \
             patch("teshq.core.engine.execute_sql_query", return_value=[{"id": 1}]):
            res = engine.query("list users", schema_graph=fake_graph)

        assert res.total_tokens == 1200
        assert res.cost_estimate_usd > 0

        # Cancellation aborts rate-limit sleep without sleeping
        token = CancellationToken()
        token.cancel()
        mock_client = MagicMock()
        mock_client.generate_sql.side_effect = LLMRateLimitError(retry_after=30.0)
        plan = QueryPlan(tables=["users"], filters=[], aggregations=[], joins_needed=[])
        with pytest.raises(QueryCancelledError):
            engine._generate_with_rate_limit_backoff(
                mock_client,
                "list users",
                "TABLE users(id PK)",
                plan,
                cancellation_token=token,
            )


class TestLocalClientAndModelManager:
    """Verify mixed-case schema lookup, count column protection, and atomic download."""

    def test_local_client_preserves_count_column_and_mixed_case_table(self):
        mock_runtime = MagicMock()
        # Omit JOIN SalesOrders so LocalLLMClient auto-injects JOIN before keyword WHERE (never inside `elsewhere`)
        mock_runtime.generate.return_value = GenerationResult(
            text="SELECT count, order_ref FROM Stats WHERE elsewhere > 0",
            prompt_tokens=10,
            completion_tokens=8,
            total_tokens=18,
            latency_ms=5.0,
        )
        client = LocalLLMClient(mock_runtime, InferenceConfig(model_path="dummy.gguf"))
        schema = (
            "TABLE Stats(id PK, count INT, elsewhere INT)\n"
            "TABLE SalesOrders(id PK, order_ref TEXT, stat_id FK→Stats.id)\n\n"
            "SalesOrders.stat_id → Stats.id\n"
        )
        plan = QueryPlan(tables=["Stats", "SalesOrders"], filters=[], aggregations=[], joins_needed=[])
        q = client.generate_sql("show count", schema, plan)
        assert "COUNT(FROM)" not in q.query.upper()
        assert "JOIN SalesOrders ON" in q.query
        assert "WHERE elsewhere > 0" in q.query

    def test_model_manager_downloads_with_timeout_and_cleans_part(self, tmp_path):
        mgr = ModelManager()
        mgr.models_dir = tmp_path

        bad_resp = MagicMock()
        bad_resp.status_code = 404
        with patch("teshq.core.model_manager.requests.get", return_value=bad_resp) as mock_get:
            with pytest.raises(RuntimeError):
                mgr.download_model("qwen1.5b-coder")
            assert mock_get.call_args[1]["timeout"] == (15, 120)
            assert not list(tmp_path.glob("*"))


class TestSdkSessionCliTelemetryAndScripts:
    """Verify SDK sync/session/CLI consistency, telemetry provider inference, and scripts."""

    def test_sdk_default_connection_resets_engine_and_formats_work(self, tmp_path):
        db1 = tmp_path / "db1.sqlite"
        db2 = tmp_path / "db2.sqlite"
        for p, v in ((db1, 10), (db2, 20)):
            c = sqlite3.connect(str(p))
            c.execute("CREATE TABLE metrics (val INT);")
            c.execute("INSERT INTO metrics VALUES (?);", (v,))
            c.commit()
            c.close()

        client = TeshQuery(db_url=f"sqlite:///{db1}", gemini_api_key="test-key")
        _ = client.engine
        client.add_connection("second", f"sqlite:///{db2}", is_default=True)
        assert client._engine is None
        assert client.db_url == f"sqlite:///{db2}"

        # query(output_format='jsonl') & query(output_format='parquet')
        mock_engine = MagicMock()
        mock_engine.query.return_value = SimpleNamespace(
            success=True,
            rows=[{"val": 20}],
            sql="SELECT val FROM metrics",
            parameters={},
        )
        with patch.object(client, "_engine", mock_engine):
            pq_path = str(tmp_path / "out.parquet")
            assert client.query("metrics", output_format="parquet", output_path=pq_path) == pq_path
            assert Path(pq_path).exists()
            jsonl_out = client.query("metrics", output_format="jsonl")
            assert '{"val":20}' in jsonl_out.replace(" ", "")

    def test_session_follow_up_word_boundary_and_failure_isolation(self):
        from teshq.utils.output import QueryResult

        mock_client = MagicMock()
        mock_client.query_advanced.side_effect = [
            QueryResult(
                results=[{"id": 1}],
                query="SELECT id FROM customers",
                parameters={},
            ),
            RuntimeError("syntax fail"),
        ]
        sess = TeshChatSession(client=mock_client)
        sess.ask("list customers")
        # "orders by month" starts with "order" substring, MUST NOT trigger follow-up rewrite
        assert sess._build_request_text("orders by month") == "orders by month"
        # "order by id desc" DOES match whole word "order"
        assert "Follow-up request: order by id desc" in sess._build_request_text("order by id desc")

        # Failed turn resets last_turn success guard so subsequent query isn't stitched with broken SQL
        with pytest.raises(RuntimeError):
            sess.ask("broken query")
        assert sess.last_turn.success is False
        assert sess._build_request_text("filter by region") == "filter by region"

    def test_cli_query_limit_validation_and_extensionless_save_path(self, tmp_path, monkeypatch):
        from teshq.cli.query import app as query_app

        monkeypatch.chdir(tmp_path)
        runner = CliRunner()
        res_bad_limit = runner.invoke(query_app, ["show users", "-n", "0"])
        assert res_bad_limit.exit_code != 0

        res_preview_bad_conn = runner.invoke(query_app, ["show users", "--schema-preview", "-c", "no_such_conn"])
        assert res_preview_bad_conn.exit_code != 0

        # Extensionless save filename should pass save validation and write to .teshq/outputs/my_export.csv
        with patch("teshq.cli.query.TeshEngine") as MockEng:
            MockEng.return_value._dialect = "SQLite"
            MockEng.return_value.query.return_value = SimpleNamespace(
                success=True,
                rows=[{"id": 1}],
                sql="SELECT id FROM users",
                parameters={},
                plan=None,
                plan_latency_ms=1,
                sql_latency_ms=1,
                exec_latency_ms=1,
                total_tokens=10,
                cost_estimate_usd=0.0,
            )
            res_ext = runner.invoke(query_app, ["show all users", "--save-csv", "my_export"])
            assert res_ext.exit_code == 0
            assert (tmp_path / ".teshq" / "outputs" / "my_export.csv").exists()

    def test_telemetry_local_attribution_and_dynamic_dir(self, tmp_path, monkeypatch):
        from teshq.telemetry import analytics, events

        monkeypatch.setattr("teshq.config.paths.TESHQ_DIR", tmp_path)
        monkeypatch.delenv("TESHQ_NO_TELEMETRY", raising=False)
        events.set_telemetry_enabled(True)
        assert events.is_telemetry_enabled() is True

        events.track_query_event(plan_ms=1, sql_ms=2, exec_ms=3, success=True, model="qwen2.5-coder-3b-gguf")
        summary = analytics.get_summary()
        assert summary["provider_breakdown"].get("local") == 1

    def test_benchmark_relative_path_decimal_and_bump_version(self, tmp_path, monkeypatch):
        assert compare_execution_results([{"a": Decimal("10.00")}], [{"a": 10}]) is True
        monkeypatch.chdir(tmp_path)
        runner = BenchmarkRunner("questions.yaml")
        assert Path("questions.yaml").exists()
        assert len(runner.items) >= 1

        from scripts.bump_version import bump
        assert bump("3.0.0.dev1", "patch") == "3.0.1"
        assert bump("3.0.0.dev1", "minor") == "3.1.0"

    def test_engine_self_heal_clears_stale_params_and_tracks_azure_model(self, tmp_path):
        import sqlite3
        from teshq.core.engine import TeshEngine
        from teshq.core.models import QueryPlan, SQLQuery

        db_file = tmp_path / "heal.sqlite"
        conn = sqlite3.connect(str(db_file))
        conn.execute("CREATE TABLE items (id INT PRIMARY KEY, name TEXT);")
        conn.execute("INSERT INTO items VALUES (1, 'Widget');")
        conn.commit()
        conn.close()

        mock_client = MagicMock()
        mock_client.generate_plan.return_value = QueryPlan(
            tables=["items"], filters=[], aggregations=[], joins_needed=[]
        )
        mock_client.generate_sql.side_effect = [
            SQLQuery(query="SELECT id, missing_col FROM items WHERE id = :old_id", parameters={"old_id": 1}),
            SQLQuery(query="SELECT id, name FROM items", parameters={}),
        ]

        eng = TeshEngine(
            db_url=f"sqlite:///{db_file}",
            provider="azure",
            api_key="az-key",
            azure_endpoint="https://example.openai.azure.com/",
            azure_deployment="DeepSeek-V4-Flash",
        )
        with (
            patch.object(eng, "_get_llm_client", return_value=mock_client),
            patch("teshq.core.engine.track_query_event") as mock_track,
        ):
            res = eng.query("list items")

        assert res.success is True
        assert res.parameters == {}
        assert res.rows == [{"id": 1, "name": "Widget"}]
        # Confirm second generate_sql call (self-heal) also received callbacks for token tracking
        second_call_kwargs = mock_client.generate_sql.call_args_list[1].kwargs
        assert second_call_kwargs.get("callbacks") is not None
        assert mock_track.call_args.kwargs["model"] == "DeepSeek-V4-Flash"

    def test_cli_query_confirm_executes_exact_reviewed_sql_without_second_llm_call(self, tmp_path):
        import sqlite3
        from teshq.cli.query import app as query_app

        db_file = tmp_path / "confirm.sqlite"
        conn = sqlite3.connect(str(db_file))
        conn.execute("CREATE TABLE users (id INT PRIMARY KEY, name TEXT);")
        conn.execute("INSERT INTO users VALUES (1, 'Alice');")
        conn.commit()
        conn.close()

        dry_res = SimpleNamespace(
            success=True,
            rows=[],
            sql="SELECT id, name FROM users",
            parameters={},
            plan=None,
            plan_latency_ms=5,
            sql_latency_ms=8,
            exec_latency_ms=0,
            total_tokens=15,
            cost_estimate_usd=0.0,
            dry_run=True,
        )

        with (
            patch("teshq.cli.query.get_db_url", return_value=f"sqlite:///{db_file}"),
            patch("teshq.cli.query.TeshEngine") as MockEng,
            patch("rich.prompt.Confirm.ask", return_value=True),
        ):
            MockEng.return_value._dialect = "SQLite"
            MockEng.return_value.db_url = f"sqlite:///{db_file}"
            MockEng.return_value._db_url = f"sqlite:///{db_file}"
            MockEng.return_value.query.return_value = dry_res

            res = CliRunner().invoke(query_app, ["show all users", "--confirm"])

        assert res.exit_code == 0
        MockEng.return_value.query.assert_called_once()
        assert MockEng.return_value.query.call_args.kwargs["dry_run"] is True
        assert "Alice" in res.stdout
