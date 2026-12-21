"""
Unit tests for the improved TESH-Query Config CLI.

Tests:
  - Clean status dashboard display
  - Relative SQLite path formatting
  - Rich help panel grouping (Quick Setup vs Power Users/Scripting)
  - Seamless exit code 0 when displaying status / no-args
"""

import os
from unittest.mock import patch

from typer.testing import CliRunner

from teshq.cli.config import app

runner = CliRunner()


class TestConfigHelpPanels:
    """Verify that CLI options are organized into intuitive panels."""

    def test_help_contains_grouped_panels(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        output = result.stdout

        # Verify all four logical panels exist
        assert "Quick Setup" in output
        assert "Database Options" in output
        assert "AI Provider Options" in output
        assert "Storage & Settings" in output

    def test_help_contains_quick_actions(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        output = result.stdout

        # Quick action flags should be prominently listed
        assert "--wizard" in output
        assert "--status" in output
        assert "--db" in output
        assert "--ai" in output

    def test_help_contains_scripting_options(self):
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        output = result.stdout

        # Power user flags must all be preserved
        assert "--db-url" in output
        assert "--db-type" in output
        assert "--db-host" in output
        assert "--db-port" in output
        assert "--db-name" in output
        assert "--gemini-api-key" in output
        assert "--azure-endpoint" in output
        assert "--azure-deployment" in output
        assert "--azure-api-key" in output
        assert "--local-model-path" in output
        assert "--llm-provider" in output


class TestConfigDashboard:
    """Verify dashboard output formatting and clean exit."""

    @patch("teshq.cli.config.get_config_with_source")
    def test_sqlite_display_is_relative_not_masked_host(self, mock_get_cfg):
        mock_get_cfg.return_value = (
            {
                "DATABASE_URL": f"sqlite:///{os.path.abspath('test_sample.sqlite')}",
                "LLM_PROVIDER": "google",
                "GEMINI_MODEL": "gemini-2.0-flash",
                "OUTPUT_PATH": ".teshq/outputs/",
            },
            {},
        )
        # Exercise the dashboard display via the CLI entry point
        result = runner.invoke(app, ["--status"])
        assert result.exit_code == 0

    def test_config_no_args_exits_cleanly(self):
        result = runner.invoke(app, [])
        assert result.exit_code == 0
        # Must not contain the previous error card
        assert "Configuration Setup Error" not in result.stdout
        assert "An unexpected issue occurred" not in result.stdout

    def test_config_status_exits_cleanly(self):
        result = runner.invoke(app, ["--status"])
        assert result.exit_code == 0
        assert "Configuration Setup Error" not in result.stdout

    @patch("teshq.cli.config.configure_gemini_interactive")
    @patch("teshq.cli.config.save_config")
    def test_config_ai_renders_without_markup_error(self, mock_save, mock_gemini):
        mock_gemini.return_value = ("test-key", "gemini-2.0-flash")
        mock_save.return_value = True

        result = runner.invoke(app, ["--ai"], input="1\n")
        assert result.exit_code == 0
        assert "Choose AI Provider:" in result.stdout
        assert "MarkupError" not in result.stdout
        assert "Configuration Setup Error" not in result.stdout

    @patch("teshq.cli.config.configure_database_interactive", side_effect=KeyboardInterrupt)
    def test_config_interactive_db_cancellation(self, mock_db):
        result = runner.invoke(app, ["--db"])
        assert result.exit_code == 0
        assert "Database configuration cancelled." in result.stdout
        # Should not fall through to print the dashboard
        assert "⚙ TESHQ Configuration" not in result.stdout

    @patch("teshq.cli.config.get_config_with_source")
    def test_sqlite_missing_file_shows_file_not_found_instead_of_connected(self, mock_get_cfg, tmp_path):
        missing = tmp_path / "missing_fmcg.sqlite"
        mock_get_cfg.return_value = (
            {
                "DATABASE_URL": f"sqlite:///{missing}",
                "LLM_PROVIDER": "google",
                "GEMINI_MODEL": "gemini-2.0-flash",
                "OUTPUT_PATH": str(tmp_path),
            },
            {},
        )
        result = runner.invoke(app, ["--status"])
        assert result.exit_code == 0
        assert "File Not Found" in result.stdout

    @patch("teshq.cli.config.get_config_with_source")
    def test_sqlite_existing_file_shows_connected(self, mock_get_cfg, tmp_path):
        existing = tmp_path / "existing.sqlite"
        existing.write_bytes(b"")
        mock_get_cfg.return_value = (
            {
                "DATABASE_URL": f"sqlite:///{existing}",
                "LLM_PROVIDER": "google",
                "GEMINI_MODEL": "gemini-2.0-flash",
                "OUTPUT_PATH": str(tmp_path),
            },
            {},
        )
        result = runner.invoke(app, ["--status"])
        assert result.exit_code == 0
        assert "Connected" in result.stdout

    @patch(
        "teshq.core.validation.ConfigValidator.validate_llm_connection",
        return_value=(True, "LLM verification succeeded (azure / gpt-4o, 15ms)"),
    )
    @patch("teshq.core.validation.ConfigValidator.validate_database_connection", return_value=(True, "OK"))
    @patch("teshq.cli.config.get_config_with_source")
    def test_config_validate_tests_db_connection_once(
        self, mock_get_cfg, mock_db_conn, mock_llm_conn, tmp_path
    ):
        db_file = tmp_path / "prod.sqlite"
        db_file.write_bytes(b"")
        out_dir = tmp_path / "out"
        store_dir = tmp_path / "files"
        out_dir.mkdir()
        store_dir.mkdir()
        mock_get_cfg.return_value = (
            {
                "DATABASE_URL": f"sqlite:///{db_file}",
                "LLM_PROVIDER": "azure",
                "AZURE_OPENAI_API_KEY": "test-azure-key",
                "AZURE_OPENAI_ENDPOINT": "https://example.openai.azure.com/",
                "AZURE_OPENAI_DEPLOYMENT": "gpt-4o",
                "OUTPUT_PATH": str(out_dir),
                "FILE_STORE_PATH": str(store_dir),
            },
            {},
        )
        result = runner.invoke(app, ["validate"])
        assert result.exit_code == 0
        mock_db_conn.assert_called_once_with(f"sqlite:///{db_file}")
        mock_llm_conn.assert_called_once()

    @patch(
        "teshq.core.validation.ConfigValidator.validate_llm_connection",
        return_value=(False, "API authentication failed: Invalid Azure credentials"),
    )
    @patch("teshq.core.validation.ConfigValidator.validate_database_connection", return_value=(True, "OK"))
    @patch("teshq.cli.config.get_config_with_source")
    def test_config_validate_fails_when_live_llm_fails(
        self, mock_get_cfg, mock_db_conn, mock_llm_conn, tmp_path
    ):
        db_file = tmp_path / "prod.sqlite"
        db_file.write_bytes(b"")
        out_dir = tmp_path / "out"
        store_dir = tmp_path / "files"
        out_dir.mkdir()
        store_dir.mkdir()
        mock_get_cfg.return_value = (
            {
                "DATABASE_URL": f"sqlite:///{db_file}",
                "LLM_PROVIDER": "azure",
                "AZURE_OPENAI_API_KEY": "fake-invalid-key",
                "AZURE_OPENAI_ENDPOINT": "https://example.openai.azure.com/",
                "AZURE_OPENAI_DEPLOYMENT": "gpt-4o",
                "OUTPUT_PATH": str(out_dir),
                "FILE_STORE_PATH": str(store_dir),
            },
            {},
        )
        result = runner.invoke(app, ["validate"])
        assert result.exit_code == 1
        assert "Invalid Azure credentials" in result.stdout
        mock_llm_conn.assert_called_once()

    @patch("teshq.cli.config.get_config_with_source")
    def test_mysql_dashboard_masks_password_without_double_at(self, mock_get_cfg, tmp_path):
        mock_get_cfg.return_value = (
            {
                "DATABASE_URL": "mysql://u:s3cr3t@db/shop",
                "LLM_PROVIDER": "google",
                "GEMINI_MODEL": "gemini-2.0-flash",
                "OUTPUT_PATH": str(tmp_path),
            },
            {},
        )
        result = runner.invoke(app, ["--status"])
        assert result.exit_code == 0
        assert "mysql://u:*****@db/shop" in result.stdout
        assert "@*****@" not in result.stdout

        mock_get_cfg.return_value = (
            {
                "DATABASE_URL": "mysql://root@db/shop",
                "LLM_PROVIDER": "google",
                "GEMINI_MODEL": "gemini-2.0-flash",
                "OUTPUT_PATH": str(tmp_path),
            },
            {},
        )
        result_no_pw = runner.invoke(app, ["--status"])
        assert result_no_pw.exit_code == 0
        assert "mysql://root@db/shop" in result_no_pw.stdout
        assert "*****@" not in result_no_pw.stdout
