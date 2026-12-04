"""Unit tests for the Google Material + Apple HIG Terminal Studio GUI & UX enhancements."""

from io import StringIO
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from rich.console import Console
from typer.testing import CliRunner

from teshq.cli.main import app as root_app
from teshq.cli.tui import StudioState, TerminalStudio, render_studio_screen
from teshq.cli.ui.banner import build_contextual_prompts
from teshq.cli.ui.cards import render_error_card
from teshq.core.connection import connection_manager
from teshq.core.exceptions import ReadOnlyEnforcementError
from teshq.core.introspect import introspect_db


def _render_to_str(renderable, width: int = 120) -> str:
    buf = StringIO()
    Console(file=buf, width=width, force_terminal=False).print(renderable)
    return buf.getvalue()


class TestTerminalStudioScreensAndResponsiveness:
    """Verify Material surfaces, responsive narrow collapse, and all 6 workspace renders."""

    def test_studio_renders_all_views_wide_and_narrow(self, monkeypatch):
        for width in (120, 80):
            monkeypatch.setattr(
                "teshq.cli.tui.shutil.get_terminal_size",
                lambda fallback=(100, 32), w=width: SimpleNamespace(columns=w, lines=32),
            )
            for view in ("ask", "databases", "schema", "setup", "insights", "hub"):
                state = StudioState(active_view=view)
                rendered = _render_to_str(render_studio_screen(state), width=width)
                assert "TESH·Query Studio" in rendered
                assert "Read-Only" in rendered
                if width >= 96:
                    assert "WORKSPACES" in rendered
                else:
                    assert "[1 Ask & Query]" in rendered

    def test_contextual_prompts_use_actual_tables_and_fallback_cleanly(self):
        generic = build_contextual_prompts(None)
        assert len(generic) == 3
        contextual = build_contextual_prompts(["athletes", "medals"])
        assert any("athletes" in p for p in contextual)
        assert any("medals" in p for p in contextual)

    def test_error_card_recognizes_read_only_protection(self):
        err = ReadOnlyEnforcementError("DML/DDL/admin mutation keyword forbidden in read-only mode")
        text = _render_to_str(render_error_card(err, context="Query"), width=100)
        assert "Read-Only Protection Blocked Mutation" in text
        assert "SELECT" in text


class TestTerminalStudioNavigationAndActions:
    """Verify keyboard state transitions, DB cycling, schema preview, query run, and export."""

    def test_navigation_keys_mode_toggles_and_quit_sequence(self):
        keys = iter(["2", "3", "6", "ESC", "d", "l", "l", "q"])
        studio = TerminalStudio(input_reader=lambda: next(keys, "q"))
        studio.run()
        assert studio.state.running is False
        assert studio.state.dry_run is True
        assert studio.state.route_mode == "local"

    def test_tab_cycles_connections_and_schema_preview_runs_live_sqlite(self, tmp_path, monkeypatch):
        db1 = tmp_path / "shop.sqlite"
        con = sqlite3.connect(str(db1))
        con.execute("CREATE TABLE products (id INTEGER PRIMARY KEY, sku TEXT, price REAL)")
        con.execute("INSERT INTO products VALUES (1, 'ITEM-1', 19.99)")
        con.commit()
        con.close()

        db2 = tmp_path / "hr.sqlite"
        con2 = sqlite3.connect(str(db2))
        con2.execute("CREATE TABLE staff (id INTEGER PRIMARY KEY, full_name TEXT)")
        con2.commit()
        con2.close()

        monkeypatch.setattr("teshq.cli.tui.console.clear", lambda: None)
        connection_manager.clear_all()
        try:
            connection_manager.add_connection("shop", f"sqlite:///{db1}", is_default=True)
            connection_manager.add_connection("hr", f"sqlite:///{db2}")
            introspect_db(db_url=f"sqlite:///{db1}", include_sample_data=True)

            keys = iter(["TAB", "3", "p", "q"])
            studio = TerminalStudio(input_reader=lambda: next(keys, "q"))
            studio.run()

            assert studio.state.active_connection == "shop"
            assert studio.state.preview_table == "products"
            assert studio.state.preview_rows == [{"id": 1, "sku": "ITEM-1", "price": 19.99}]
        finally:
            connection_manager.clear_all()

    def test_ask_query_execution_and_hub_spotlight_dispatch(self, monkeypatch):
        monkeypatch.setattr("teshq.cli.tui.console.clear", lambda: None)

        fake_engine = SimpleNamespace(
            _dialect="SQLite",
            query=lambda q, dry_run=False: SimpleNamespace(
                sql="SELECT id, name FROM users LIMIT 5",
                rows=[{"id": 1, "name": "Alice"}],
                parameters={},
            ),
        )
        studio = TerminalStudio(initial_view="ask")
        with patch("teshq.core.engine.TeshEngine", return_value=fake_engine):
            studio._run_ask_question(preset="top 5 users")

        assert studio.state.last_sql == "SELECT id, name FROM users LIMIT 5"
        assert studio.state.last_rows == [{"id": 1, "name": "Alice"}]
        assert studio.state.last_error is None

        rendered = _render_to_str(render_studio_screen(studio.state), width=120)
        assert "Alice" in rendered
        assert "SELECT id, name FROM users" in rendered


class TestCLISubcommandAndFallbackIntegration:
    """Verify `teshq ui`, `teshq studio`, `--no-ui`, and Chat `/preview` wiring."""

    def test_cli_ui_help_and_no_ui_summary(self):
        runner = CliRunner()

        res_ui = runner.invoke(root_app, ["ui", "--help"])
        assert res_ui.exit_code == 0
        assert "studio" in res_ui.stdout.lower()

        res_studio = runner.invoke(root_app, ["studio", "--help"])
        assert res_studio.exit_code == 0

        res_no_ui = runner.invoke(root_app, ["--no-ui"])
        assert res_no_ui.exit_code == 0
        assert "teshq ui" in res_no_ui.stdout.lower()

    def test_chat_slash_preview_renders_rows(self, tmp_path, capsys):
        from teshq.cli.chat import _ReplState, _cmd_preview

        db = tmp_path / "chat_preview.sqlite"
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE orders (id INT PRIMARY KEY, total REAL)")
        con.execute("INSERT INTO orders VALUES (7, 42.5)")
        con.commit()
        con.close()

        state = _ReplState(
            connection=None,
            target_db_url=f"sqlite:///{db}",
            provider_override=None,
            db_status="Connected",
            db_type="SQLite",
            db_name="chat_preview",
            llm_name="Gemini",
            table_count=1,
        )
        _cmd_preview(["/preview", "orders"], state)
        out = capsys.readouterr().out
        assert "42.5" in out
        assert "Preview: orders" in out

    def test_studio_benchmark_runner_updates_summary(self, tmp_path):
        from teshq.core.benchmark import BenchmarkItem, BenchmarkResult

        q_yaml = tmp_path / "bench.yaml"
        q_yaml.write_text("- id: 1\n  question: 'q'\n  reference_sql: 'SELECT 1'\n", encoding="utf-8")

        fake_results = [
            BenchmarkResult(
                item=BenchmarkItem(id=1, question="q", reference_sql="SELECT 1"),
                generated_sql="SELECT 1",
                exact_match=True,
                execution_match=True,
                execution_error=None,
                latency_ms=125.0,
                prompt_tokens=10,
                completion_tokens=5,
            )
        ]

        studio = TerminalStudio(initial_view="insights")
        with patch("teshq.cli.tui._prompt_line", return_value=str(q_yaml)), patch(
            "teshq.core.benchmark.BenchmarkRunner.run", return_value=fake_results
        ):
            studio._run_benchmark_in_studio()

        assert studio.state.bench_summary == {"passed": 1, "total": 1, "avg_latency_ms": 125.0}
        assert "1/1" in studio.state.toast

    def test_bare_sqlite_path_resolution_without_scheme(self, tmp_path):
        from teshq.core.connection import _resolve_sqlite_url_if_needed

        db_file = tmp_path / "sample.sqlite"
        db_file.touch()
        no_scheme_abs = str(db_file)
        no_scheme_rel = no_scheme_abs.lstrip("/")

        resolved_abs = _resolve_sqlite_url_if_needed(no_scheme_abs)
        resolved_missing_slash = _resolve_sqlite_url_if_needed(no_scheme_rel)
        assert resolved_abs == f"sqlite:///{db_file}"
        assert resolved_missing_slash == f"sqlite:///{db_file}"
