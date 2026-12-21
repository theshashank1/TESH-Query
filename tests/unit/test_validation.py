"""
Comprehensive tests for input validation system.

Tests all validation functions to ensure production-ready input handling.
"""

import os
import tempfile
import time
from unittest.mock import MagicMock, patch

from teshq.core.validation import (
    CLIValidator,
    ConfigValidator,
    ValidationError,
    resolve_llm_provider,
    validate_environment,
    validate_production_readiness,
)


class TestConfigValidator:
    """Test configuration validation functionality."""

    def test_validate_database_url_valid_sqlite(self):
        """Test valid SQLite database URL."""
        is_valid, message = ConfigValidator.validate_database_url("sqlite:///test.db")
        assert is_valid
        assert "Valid sqlite database URL format" in message

    def test_validate_database_url_valid_postgresql(self):
        """Test valid PostgreSQL database URL."""
        url = "postgresql://user:password@localhost:5432/testdb"
        is_valid, message = ConfigValidator.validate_database_url(url)
        assert is_valid
        assert "Valid postgresql database URL format" in message

    def test_validate_database_url_invalid_empty(self):
        """Test invalid empty database URL."""
        is_valid, message = ConfigValidator.validate_database_url("")
        assert not is_valid
        assert "cannot be empty" in message

    def test_validate_database_url_valid_oracle(self):
        """Test valid Oracle database URL (now supported)."""
        is_valid, message = ConfigValidator.validate_database_url("oracle://user:pass@host:1521/db")
        assert is_valid
        assert "Valid oracle database URL format" in message

    def test_validate_database_url_generic_scheme(self):
        """Test generic database scheme (now supported via fallback)."""
        is_valid, message = ConfigValidator.validate_database_url("unsupported://user@host/db")
        assert is_valid
        assert "Valid unsupported database URL format" in message

    def test_validate_database_url_missing_hostname(self):
        """Test missing hostname for non-SQLite database."""
        is_valid, message = ConfigValidator.validate_database_url("postgresql:///testdb")
        assert not is_valid
        assert "must include hostname" in message

    def test_validate_database_url_compound_oracle_scheme(self):
        """Test valid compound Oracle scheme with driver name (oracle+cx_oracle)."""
        is_valid, message = ConfigValidator.validate_database_url("oracle+cx_oracle://user:pass@localhost:1521/XEPDB1")
        assert is_valid
        assert "Valid oracle database URL format" in message

    def test_validate_database_url_duckdb(self):
        """Test valid DuckDB file and in-memory URLs."""
        is_valid, msg = ConfigValidator.validate_database_url("duckdb:///my.duckdb")
        assert is_valid
        assert "Valid duckdb database URL format" in msg

        is_valid_mem, msg_mem = ConfigValidator.validate_database_url("duckdb:///:memory:")
        assert is_valid_mem
        assert "Valid duckdb database URL format" in msg_mem

    def test_validate_database_url_all_sqlalchemy_dialects(self):
        """Test validation across diverse SQLAlchemy-supported databases."""
        dialects = [
            ("cockroachdb://root@localhost:26257/defaultdb", "cockroachdb"),
            ("snowflake://user:pass@account/db/schema", "snowflake"),
            ("bigquery://my-project/my_dataset", "bigquery"),
            ("clickhouse://default:@localhost:8123/default", "clickhouse"),
            ("trino://user@localhost:8080/hive/default", "trino"),
            ("teradatasql://user:pass@host/database", "teradatasql"),
            ("sap+hana://user:pass@host:30015/db", "sap"),
            ("mysql+pymysql://user:pass@localhost:3306/db", "mysql"),
            ("postgresql+psycopg2://user:pass@localhost:5432/db", "postgresql"),
        ]
        for url, expected_type in dialects:
            valid, msg = ConfigValidator.validate_database_url(url)
            assert valid, f"Expected {url} to be valid, got: {msg}"
            assert expected_type in msg.lower()

    def test_validate_gemini_api_key_valid(self):
        """Test valid Gemini API key format."""
        valid_key = "AIza" + "A" * 35  # 39 characters total
        is_valid, message = ConfigValidator.validate_gemini_api_key(valid_key)
        assert is_valid
        assert "Valid Gemini API key format" in message

    def test_validate_gemini_api_key_invalid_format(self):
        """Test invalid Gemini API key format."""
        is_valid, message = ConfigValidator.validate_gemini_api_key("invalid_key")
        assert not is_valid
        assert "Invalid Gemini API key format" in message

    def test_validate_gemini_api_key_empty(self):
        """Test empty Gemini API key."""
        is_valid, message = ConfigValidator.validate_gemini_api_key("")
        assert not is_valid
        assert "cannot be empty" in message

    def test_validate_file_path_valid(self):
        """Test valid file path."""
        with tempfile.TemporaryDirectory() as temp_dir:
            test_path = os.path.join(temp_dir, "test_file.txt")
            is_valid, message = ConfigValidator.validate_file_path(test_path)
            assert is_valid
            assert "Valid path" in message

    def test_validate_file_path_must_exist_missing(self):
        """Test file path that must exist but doesn't."""
        is_valid, message = ConfigValidator.validate_file_path("/nonexistent/path.txt", must_exist=True)
        assert not is_valid
        assert "does not exist" in message

    def test_validate_config_complete_valid(self):
        """Test complete valid configuration."""
        config = {
            "DATABASE_URL": "sqlite:///test.db",
            "GEMINI_API_KEY": "AIza" + "A" * 35,
            "OUTPUT_PATH": "/tmp/output",
            "FILE_STORE_PATH": "/tmp/files",
        }

        with patch.object(ConfigValidator, "validate_file_path", return_value=(True, "Valid path")):
            errors = ConfigValidator.validate_config(config)
            assert len(errors) == 0

    def test_validate_config_missing_required(self):
        """Test configuration missing required fields."""
        config = {}
        errors = ConfigValidator.validate_config(config)
        assert len(errors) >= 2  # DATABASE_URL and GEMINI_API_KEY required
        assert any("DATABASE_URL" in error for error in errors)
        assert any("GEMINI_API_KEY" in error for error in errors)

    def test_validate_config_invalid_values(self):
        """Test configuration with invalid values."""
        config = {
            "DATABASE_URL": "invalid_url",
            "GEMINI_API_KEY": "invalid_key",
        }
        errors = ConfigValidator.validate_config(config)
        assert len(errors) >= 2
        assert any("DATABASE_URL" in error for error in errors)
        assert any("GEMINI_API_KEY" in error for error in errors)

    @patch("teshq.core.validation.UnifiedDatabaseConnector.test_connection")
    def test_validate_database_connection_success(self, mock_test_connection):
        """Test successful database connection."""
        mock_test_connection.return_value = (True, "Connection successful. Database version: 1.0")

        is_connected, message = ConfigValidator.validate_database_connection("sqlite:///test.db")
        assert is_connected
        assert "successful" in message

    @patch("teshq.core.validation.UnifiedDatabaseConnector.test_connection")
    def test_validate_database_connection_failure(self, mock_test_connection):
        """Test failed database connection."""
        mock_test_connection.return_value = (False, "Connection failed: could not connect")

        is_connected, message = ConfigValidator.validate_database_connection("postgresql://invalid")
        assert not is_connected
        assert "failed" in message


class TestCLIValidator:
    """Test CLI input validation functionality."""

    def test_validate_natural_language_query_valid(self):
        """Test valid natural language query."""
        query = "Show me all users with age greater than 25"
        is_valid, message = CLIValidator.validate_natural_language_query(query)
        assert is_valid
        assert "Valid natural language query" in message

    def test_validate_natural_language_query_empty(self):
        """Test empty query."""
        is_valid, message = CLIValidator.validate_natural_language_query("")
        assert not is_valid
        assert "cannot be empty" in message

    def test_validate_natural_language_query_too_short(self):
        """Test query that is too short."""
        is_valid, message = CLIValidator.validate_natural_language_query("Hi")
        assert not is_valid
        assert "at least 3 characters" in message

    def test_validate_natural_language_query_too_long(self):
        """Test query that is too long."""
        long_query = "x" * 1001
        is_valid, message = CLIValidator.validate_natural_language_query(long_query)
        assert not is_valid
        assert "too long" in message

    def test_validate_natural_language_query_sql_injection(self):
        """Test query with potential SQL injection."""
        dangerous_query = "Show users; DROP TABLE users; --"
        is_valid, message = CLIValidator.validate_natural_language_query(dangerous_query)
        assert not is_valid
        assert "dangerous SQL patterns" in message

    def test_validate_natural_language_query_advanced_injection(self):
        """Test query with advanced injection patterns like ATTACH, pg_read_file, sys_eval."""
        queries = [
            "Show users; ATTACH DATABASE '/tmp/db' AS evil; --",
            "Show users; GRANT ALL PRIVILEGES ON users TO attacker; --",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT sys_eval('whoami')",
        ]
        for q in queries:
            is_valid, message = CLIValidator.validate_natural_language_query(q)
            assert not is_valid, f"Query '{q}' should have been flagged as dangerous"
            assert "dangerous SQL patterns" in message

    def test_validate_output_format_valid(self):
        """Test valid output formats."""
        valid_formats = ["csv", "excel", "sqlite", "json", "table"]
        for format_type in valid_formats:
            is_valid, message = CLIValidator.validate_output_format(format_type)
            assert is_valid, f"Format {format_type} should be valid"

    def test_validate_output_format_invalid(self):
        """Test invalid output format."""
        is_valid, message = CLIValidator.validate_output_format("invalid_format")
        assert not is_valid
        assert "Invalid output format" in message

    def test_validate_save_path_csv_valid(self):
        """Test valid CSV save path."""
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = os.path.join(temp_dir, "output.csv")
            is_valid, message = CLIValidator.validate_save_path(csv_path, "csv")
            assert is_valid

    def test_validate_save_path_wrong_extension(self):
        """Test save path with wrong extension."""
        is_valid, message = CLIValidator.validate_save_path("output.txt", "csv")
        assert not is_valid
        assert "doesn't match format" in message

    def test_validate_save_path_empty(self):
        """Test empty save path."""
        is_valid, message = CLIValidator.validate_save_path("", "csv")
        assert not is_valid
        assert "cannot be empty" in message


class TestProductionReadiness:
    """Test production readiness validation."""

    def test_validate_production_readiness_valid_config(self):
        """Test production readiness with valid configuration."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            config = {
                "DATABASE_URL": "postgresql://user:pass@production-host:5432/db",
                "GEMINI_API_KEY": "AIza" + "A" * 35,
                "OUTPUT_PATH": tmp_dir,
                "FILE_STORE_PATH": tmp_dir,
            }

            with patch.object(ConfigValidator, "validate_database_connection", return_value=(True, "Success")):
                with patch.object(ConfigValidator, "validate_config", return_value=[]):
                    is_ready, issues = validate_production_readiness(config)
                    assert is_ready
                    assert len(issues) == 0

    def test_validate_production_readiness_localhost_warning(self):
        """Test production readiness with localhost database (warning)."""
        config = {
            "DATABASE_URL": "postgresql://user:pass@localhost:5432/db",
            "GEMINI_API_KEY": "AIza" + "A" * 35,
        }

        with patch.object(ConfigValidator, "validate_database_connection", return_value=(True, "Success")):
            with patch.object(ConfigValidator, "validate_config", return_value=[]):
                is_ready, issues = validate_production_readiness(config)
                assert not is_ready  # Should fail due to localhost warning
                assert any("localhost" in issue for issue in issues)

    def test_validate_production_readiness_connection_failure(self):
        """Test production readiness with connection failure."""
        config = {
            "DATABASE_URL": "postgresql://user:pass@host:5432/db",
            "GEMINI_API_KEY": "AIza" + "A" * 35,
        }

        with patch.object(ConfigValidator, "validate_database_connection", return_value=(False, "Connection failed")):
            with patch.object(ConfigValidator, "validate_config", return_value=[]):
                is_ready, issues = validate_production_readiness(config)
                assert not is_ready
                assert any("Connection failed" in issue for issue in issues)


class TestEnvironmentValidation:
    """Test environment validation for production readiness."""

    def test_validate_environment_success(self):
        """Test successful environment validation."""
        # This test assumes we're running in a proper environment
        is_valid, issues = validate_environment()
        # We expect this to pass in our test environment
        if not is_valid:
            # Print issues for debugging
            print("Environment validation issues:", issues)
        assert is_valid or len(issues) == 0  # Allow either success or no critical issues

    @patch("sys.version_info", (3, 8, 0))  # Mock Python 3.8
    def test_validate_environment_old_python(self):
        """Test environment validation with old Python version."""
        is_valid, issues = validate_environment()
        assert not is_valid
        assert any("Python version" in issue for issue in issues)


class TestValidationError:
    """Test custom ValidationError exception."""

    def test_validation_error_creation(self):
        """Test ValidationError can be created with message and field."""
        error = ValidationError("Test message", "test_field")
        assert str(error) == "Test message"
        assert error.field == "test_field"
        assert error.message == "Test message"

    def test_validation_error_no_field(self):
        """Test ValidationError can be created without field."""
        error = ValidationError("Test message")
        assert str(error) == "Test message"
        assert error.field is None
        assert error.message == "Test message"


class TestLiveLLMValidation:
    """Test live LLM connectivity verification across Azure, Google, and Local GGUF."""

    def test_resolve_llm_provider_matches_auto_detection(self):
        assert resolve_llm_provider({"LLM_PROVIDER": "azure"}) == "azure"
        assert resolve_llm_provider({"LLM_PROVIDER": "local"}) == "local"
        assert resolve_llm_provider({
            "AZURE_OPENAI_API_KEY": "k",
            "AZURE_OPENAI_ENDPOINT": "https://x",
        }) == "azure"
        assert resolve_llm_provider({"LOCAL_MODEL_PATH": "/m.gguf"}) == "local"
        assert resolve_llm_provider({"GEMINI_API_KEY": "AIza" + "A" * 35}) == "google"

    def test_validate_llm_connection_azure_sends_live_invoke(self):
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = MagicMock(content="OK")
        cfg = {
            "LLM_PROVIDER": "azure",
            "AZURE_OPENAI_API_KEY": "secret-az-key",
            "AZURE_OPENAI_ENDPOINT": "https://demo.openai.azure.com/",
            "AZURE_OPENAI_DEPLOYMENT": "DeepSeek-V4-Flash",
        }
        with patch("teshq.core.llm_factory.build_llm", return_value=mock_llm) as mock_build:
            ok, msg = ConfigValidator.validate_llm_connection(cfg, timeout=5.0)
        assert ok is True
        assert "azure" in msg.lower()
        assert "DeepSeek-V4-Flash" in msg
        mock_build.assert_called_once()
        mock_llm.invoke.assert_called_once()

    def test_validate_llm_connection_google_classifies_errors_and_redacts_secret(self):
        secret = "AIza" + "SecretKey1234567890123456789012345"
        cfg = {"LLM_PROVIDER": "google", "GEMINI_API_KEY": secret, "GEMINI_MODEL": "gemini-2.0-flash"}

        mock_401 = MagicMock()
        mock_401.invoke.side_effect = RuntimeError(f"401 Unauthorized for key {secret}")
        with patch("teshq.core.llm_factory.build_llm", return_value=mock_401):
            ok, msg = ConfigValidator.validate_llm_connection(cfg, timeout=5.0)
        assert ok is False
        assert "authentication failed" in msg.lower()
        assert secret not in msg

        mock_404 = MagicMock()
        mock_404.invoke.side_effect = RuntimeError("404 model not found")
        with patch("teshq.core.llm_factory.build_llm", return_value=mock_404):
            ok, msg = ConfigValidator.validate_llm_connection(cfg, timeout=5.0)
        assert ok is False
        assert "not found" in msg.lower()

        mock_429 = MagicMock()
        mock_429.invoke.side_effect = RuntimeError("429 ResourceExhausted quota")
        with patch("teshq.core.llm_factory.build_llm", return_value=mock_429):
            ok, msg = ConfigValidator.validate_llm_connection(cfg, timeout=5.0)
        assert ok is False
        assert "429" in msg or "quota" in msg.lower()

    def test_validate_llm_connection_handles_timeout(self):
        mock_slow = MagicMock()

        def _slow_invoke(_msgs):
            time.sleep(0.25)
            return MagicMock(content="OK")

        mock_slow.invoke.side_effect = _slow_invoke
        cfg = {
            "LLM_PROVIDER": "azure",
            "AZURE_OPENAI_API_KEY": "k",
            "AZURE_OPENAI_ENDPOINT": "https://x",
            "AZURE_OPENAI_DEPLOYMENT": "gpt-4o",
        }
        with patch("teshq.core.llm_factory.build_llm", return_value=mock_slow):
            ok, msg = ConfigValidator.validate_llm_connection(cfg, timeout=0.05)
        assert ok is False
        assert "timed out" in msg.lower()

    def test_validate_llm_connection_local_loads_generates_and_unloads(self, tmp_path):
        gguf = tmp_path / "mini.gguf"
        gguf.write_bytes(b"gguf")
        mock_runtime = MagicMock()
        mock_runtime.generate.return_value = MagicMock(text="OK", latency_ms=42.0)
        cfg = {"LLM_PROVIDER": "local", "LOCAL_MODEL_PATH": str(gguf)}
        with patch("teshq.core.validation.importlib.util.find_spec", return_value=object()), patch(
            "teshq.core.inference.InferenceRuntime", return_value=mock_runtime
        ):
            ok, msg = ConfigValidator.validate_llm_connection(cfg)
        assert ok is True
        assert "mini.gguf" in msg
        mock_runtime.load.assert_called_once()
        mock_runtime.generate.assert_called_once()
        mock_runtime.unload.assert_called_once()
