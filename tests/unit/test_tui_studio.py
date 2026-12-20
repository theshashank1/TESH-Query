"""Unit tests for the OpenCode-style Terminal Studio GUI & color theme."""

from io import StringIO
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from rich.console import Console
from typer.testing import CliRunner

from teshq.cli.main import app as root_app
from teshq.cli.tui import StudioState, TerminalStudio, render_studio_screen
from teshq.cli.ui.banner import build_contextual_prompts
from teshq.cli.ui.cards import render_error_card
from teshq.cli.ui.theme import Colors
from teshq.core.connection import connection_manager
from teshq.core.exceptions import ReadOnlyEnforcementError
from teshq.core.introspect import introspect_db


def _render_to_str(renderable, width: int = 120, height: int = 30) -> str:
    buf = StringIO()
    Console(file=buf, width=width, height=height, force_terminal=False).print(renderable, end="")
    return buf.getvalue()


class TestTerminalStudioScreensAndResponsiveness:
    """Verify OpenCode theme, responsive sidebar/tab layout, and all 6 workspace renders."""

    def test_opencode_theme_tokens_and_wide_narrow_layouts(self, monkeypatch):
        assert Colors.PRIMARY == "#fab283"
        assert Colors.AI_ACCENT == "#9d7cd8"
        assert Colors.SUCCESS == "#7fd88f"
        assert Colors.BG_VOID == "#0a0a0a"
        assert Colors.BG_BASE == "#141414"

        for width, height in ((120, 30), (80, 24)):
            monkeypatch.setattr(
                "teshq.cli.tui.shutil.get_terminal_size",
                lambda fallback=(100, 32), w=width, h=height: os.terminal_size((w, h)),
            )
            for view in ("ask", "databases", "schema", "setup", "insights", "hub"):
                state = StudioState(active_view=view, toast="Ready")
                rendered = _render_to_str(render_studio_screen(state), width=width, height=height)
                assert len(rendered.splitlines()) <= height
                assert "tesh·query" in rendered
                if width >= 96:
                    assert "Read-Only" in rendered
                    assert "Context" in rendered
                    assert "Provider" in rendered
                else:
                    assert "RO" in rendered
                    assert "1:Ask" in rendered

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
    """Verify OpenCode composer typing, slash commands, DB cycling, schema preview, and export."""

    def test_navigation_keys_slash_toggles_and_quit_sequence(self):
        keys = iter([
            *"/dry", "ENTER",
            *"/local", "ENTER",
            "F2", "3", "CTRL_P", "ESC",
            *"/quit", "ENTER",
        ])
        studio = TerminalStudio(input_reader=lambda: next(keys, "QUIT"))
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

            keys = iter(["TAB", "F3", "p", "q"])
            studio = TerminalStudio(input_reader=lambda: next(keys, "QUIT"))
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
    """Verify `teshq ui`, `--no-ui`, removed redundant aliases, and Studio integrations."""

    def test_cli_ui_help_and_no_ui_summary(self):
        runner = CliRunner()

        res_ui = runner.invoke(root_app, ["ui", "--help"])
        assert res_ui.exit_code == 0
        assert "studio" in res_ui.stdout.lower()

        # Redundant aliases / duplicate commands must be removed cleanly
        for removed in ("studio", "chat", "repl"):
            res_removed = runner.invoke(root_app, [removed, "--help"])
            assert res_removed.exit_code != 0

        res_no_ui = runner.invoke(root_app, ["--no-ui"])
        assert res_no_ui.exit_code == 0
        assert "teshq ui" in res_no_ui.stdout.lower()
        assert "teshq chat" not in res_no_ui.stdout.lower()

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

    def test_escape_clears_composer_and_direct_typing_runs_query_with_numbers(self, tmp_path, monkeypatch):
        studio = TerminalStudio(initial_view="ask")
        studio.state.composer_text = "stale"
        studio.state.last_error = RuntimeError("syntax hiccup")
        studio.state.set_toast("Old toast", "error")
        studio.handle_key("ESC")
        assert studio.state.running is True
        assert studio.state.composer_text == ""
        assert studio.state.last_error is None
        assert studio.state.toast == ""

        fake_engine = SimpleNamespace(
            _dialect="SQLite",
            query=lambda q, dry_run=False: SimpleNamespace(
                sql="SELECT id FROM products LIMIT 5",
                rows=[{"id": 42}],
                parameters={},
            ),
        )
        with patch("teshq.core.engine.TeshEngine", return_value=fake_engine):
            # Typing numbers and 'q' must compose text naturally rather than firing hotkeys
            for ch in "quarterly top 5 products":
                studio.handle_key(ch)
            assert studio.state.running is True
            assert studio.state.composer_text == "quarterly top 5 products"
            studio.handle_key("ENTER")

        assert studio.state.last_nl_query == "quarterly top 5 products"
        assert studio.state.last_rows == [{"id": 42}]
        assert studio.state.query_count == 1
        assert studio.state.query_history == ["quarterly top 5 products"]

        monkeypatch.chdir(tmp_path)
        prompts = iter(["jsonl", "auto"])
        with patch("teshq.cli.tui._prompt_line", side_effect=lambda *args, **kwargs: next(prompts)):
            studio._export_last_results()
        assert "quarterly_top_5_products" in studio.state.toast
        out_files = list((tmp_path / ".teshq" / "outputs").glob("*.jsonl"))
        assert len(out_files) == 1

    def test_setup_wizard_cancellation_and_env_db_fallback(self, tmp_path, monkeypatch):
        studio = TerminalStudio(initial_view="setup")
        monkeypatch.setattr("teshq.cli.tui.console.clear", lambda: None)
        with patch("teshq.cli.config.run_quick_wizard", side_effect=KeyboardInterrupt):
            studio._run_wizard_or_setup("wizard")
        assert studio.state.running is True
        assert "cancelled" in studio.state.toast.lower()

        db_file = tmp_path / "env_default.sqlite"
        sqlite3.connect(str(db_file)).close()
        connection_manager.clear_all()
        try:
            with patch("teshq.config.loader.get_database_url", return_value=f"sqlite:///{db_file}"):
                monkeypatch.setattr(
                    "teshq.cli.tui.shutil.get_terminal_size",
                    lambda fallback=(100, 32): os.terminal_size((120, 30)),
                )
                studio.state.active_view = "databases"
                rendered = _render_to_str(render_studio_screen(studio.state), width=120, height=30)
                assert "Active Environment Database" in rendered
                studio._test_all_connections()
                assert "connected" in studio.state.toast.lower()
        finally:
            connection_manager.clear_all()

    def test_studio_handles_brackets_subscreen_errors_route_and_stale_previews(self, monkeypatch):
        from teshq.cli.tui import _prompt_line

        with patch("builtins.input", return_value="typed"):
            assert _prompt_line("Conn [/bad]", default="def[/bad]") == "typed"

        studio = TerminalStudio(initial_view="databases")
        studio.state.active_connection = "ipv6_db"
        studio.state.preview_table = "orders"
        studio.state.preview_rows = [{"id": 1}]
        studio.state.table_cursor = 2

        monkeypatch.setattr(
            "teshq.cli.tui.shutil.get_terminal_size",
            lambda fallback=(100, 32): os.terminal_size((120, 30)),
        )
        fake_conns = [
            {
                "name": "db[/bad]",
                "dialect": "postgresql",
                "is_default": True,
                "masked_url": "postgresql://u:****@[::1]:5432/app",
            }
        ]
        with patch("teshq.core.connection.connection_manager.list_connections", return_value=fake_conns):
            out = _render_to_str(render_studio_screen(studio.state), width=120, height=30)
        assert "db[/bad]" in out
        assert "[::1]:5432" in out

        with patch("teshq.cli.tui._prompt_line", return_value="y"), \
             patch("teshq.core.connection.connection_manager.remove_connection"):
            studio._delete_selected_db(connection_manager, "ipv6_db")
        assert studio.state.active_connection is None
        assert studio.state.preview_table is None
        assert studio.state.preview_rows == []
        assert studio.state.table_cursor == 0

        studio._cycle_route("invalid-route")
        assert "Invalid route" in studio.state.toast

        monkeypatch.setattr("teshq.cli.tui.console.clear", lambda: None)
        monkeypatch.setattr("teshq.cli.tui._pause_return", lambda: None)
        import typer

        studio._run_subscreen(lambda: (_ for _ in ()).throw(typer.Exit(2)), "Subtest")
        assert "exited with code 2" in studio.state.toast

        with patch("teshq.cli.tui._load_active_schema_graph", side_effect=RuntimeError("no schema")):
            studio._preview_selected_table()
        assert "Preview failed" in studio.state.toast

    def test_hub_navigation_footer_hint_and_alt_screen_no_scroll_overflow(self, monkeypatch):
        from io import StringIO
        from teshq.cli.tui import _render_footer

        studio = TerminalStudio(initial_view="hub")
        assert studio.state.hub_filter == ""
        studio.handle_key("DOWN")
        assert studio.state.hub_cursor == 1
        assert studio.state.toast == ""
        studio.handle_key("UP")
        assert studio.state.hub_cursor == 0

        footer_text = _render_footer(studio.state, width=140).plain
        assert footer_text.count("[ESC] Back") == 1

        buf = StringIO()
        monkeypatch.setattr("teshq.cli.tui.sys.stdout", buf)
        monkeypatch.setattr(
            "teshq.cli.tui.shutil.get_terminal_size",
            lambda fallback=(110, 32): os.terminal_size((120, 32)),
        )
        studio._draw_frame(use_alt_screen=True)
        out = buf.getvalue()
        assert out.startswith("\x1b[?25l\x1b[H\x1b[2J")
        assert not out.endswith("\n")
        assert "Command Palette" in out

    def test_composer_window_scroll_and_sql_results_coexist_and_noop_escape(self, monkeypatch):
        import os as _os
        import re as _re
        from teshq.cli.tui import _parse_escape_sequence

        # Named navigation/edit escapes (Delete) and unknown multi-byte CSI/SGR mouse sequences must not return ESC
        r_fd, w_fd = _os.pipe()
        try:
            _os.write(w_fd, b"[3~")
            _os.close(w_fd)
            assert _parse_escape_sequence(r_fd) == "DELETE"
        finally:
            _os.close(r_fd)

        r_fd_mouse, w_fd_mouse = _os.pipe()
        try:
            _os.write(w_fd_mouse, b"[<64;10;10M")
            _os.close(w_fd_mouse)
            assert _parse_escape_sequence(r_fd_mouse) == "NOOP"
        finally:
            _os.close(r_fd_mouse)

        r_fd2, w_fd2 = _os.pipe()
        try:
            _os.close(w_fd2)
            assert _parse_escape_sequence(r_fd2) == "ESC"
        finally:
            _os.close(r_fd2)

        studio = TerminalStudio(initial_view="ask")
        studio.state.composer_text = "Compare total revenue by category across regions for fiscal year end"
        studio.handle_key("DELETE")
        studio.handle_key("NOOP")
        assert "Compare total" in studio.state.composer_text
        studio.handle_key("CTRL_W")
        assert studio.state.composer_text.endswith("year ")
        studio.handle_key("CTRL_U")
        assert studio.state.composer_text == ""

        # Narrow screen: cursor █ stays visible on long composer text, and Results stay visible below long SQL
        studio.state.composer_text = "Compare total revenue by category across regions for this long test sentence now"
        studio.state.last_nl_query = studio.state.composer_text
        studio.state.last_sql = "\n".join(f"SELECT col_{i}" for i in range(1, 15)) + "\nFROM products"
        studio.state.last_rows = [{"id": i, "name": f"Product {i}"} for i in range(1, 10)]
        monkeypatch.setattr(
            "teshq.cli.tui.shutil.get_terminal_size",
            lambda fallback=(100, 32): _os.terminal_size((76, 22)),
        )
        plain = _re.sub(r"\x1b\[[0-9;]*m", "", _render_to_str(render_studio_screen(studio.state), width=76, height=22))
        assert "█" in plain
        assert "Results" in plain
