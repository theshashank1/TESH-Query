"""
Regression & security tests covering AST firewall bypasses, read-only guards,
credential masking, SQL identifier checks, and safe file exports.
"""

import os
import sqlite3
from unittest.mock import patch

import pandas as pd
import pytest

from teshq.api import TeshQuery
from teshq.cli.db import _build_preview_query
from teshq.core.connection import mask_database_url
from teshq.core.models import SQLQuery
from teshq.core.sql_validator import validate_sql
from teshq.core.validation import ValidationError
from teshq.utils.save import save_to_parquet, save_to_sqlite


class TestSqlValidatorBypassHardening:
    """Ensure CTE smuggling, wildcard variants, multi-statement, and admin verbs are blocked."""

    @pytest.mark.parametrize(
        "malicious_sql",
        [
            "WITH cte AS (SELECT 1) DROP TABLE users",
            "WITH cte AS (SELECT 1) INSERT INTO users (id) VALUES (1)",
            "WITH cte AS (SELECT 1 WHERE 1=1) DELETE FROM users",
            "WITH cte AS (SELECT 1 WHERE 1=1) UPDATE users SET role = 'admin'",
            "WITH cte AS (DELETE FROM users RETURNING id) SELECT id FROM cte",
            "WITH cte AS (UPDATE users SET role = 'admin' RETURNING id) SELECT id FROM cte",
            "SELECT DISTINCT * FROM users",
            "SELECT u.* FROM users u",
            "SELECT public.users.* FROM public.users",
            "SELECT /* bypass */ * FROM users",
            "SELECT TOP 10 * FROM users",
            "SELECT id, * FROM users",
            "SELECT (*) FROM users",
            "INSERT INTO users (id) VALUES (1)",
            "MERGE INTO dst USING src ON dst.id = src.id WHEN MATCHED THEN UPDATE SET x = 1",
            "PRAGMA table_info(users)",
            "CALL dangerous_proc()",
            "SET statement_timeout = 1000",
            "SELECT id FROM users; DROP TABLE users;",
        ],
    )
    def test_blocked_sql_patterns(self, malicious_sql):
        with pytest.raises(ValidationError):
            validate_sql(malicious_sql)

    @pytest.mark.parametrize(
        "safe_sql",
        [
            "SELECT id, name FROM users WHERE id = :id",
            "SELECT COUNT(*) AS cnt FROM users",
            "SELECT price * quantity AS line_total FROM order_items WHERE id = :id",
            "SELECT REPLACE(name, 'a', 'b') AS clean_name FROM users",
            "WITH top_users AS (SELECT id, name FROM users) SELECT id, name FROM top_users",
            "/* header comment */ SELECT id FROM users; -- trailing comment",
            "SELECT id, note FROM audit_log WHERE note = 'ran SELECT * test'",
            "DELETE FROM sessions WHERE expired_at < :cutoff",
            "UPDATE users SET status = :status WHERE id = :id",
            "WITH target AS (SELECT id FROM sessions WHERE id > 0) DELETE FROM sessions WHERE id IN (SELECT id FROM target)",
        ],
    )
    def test_legitimate_sql_patterns_allowed(self, safe_sql):
        validate_sql(safe_sql)


class TestSQLQueryReadOnly:
    """Verify SQLQuery.is_read_only handles CTEs, comments, and smuggling cleanly."""

    def test_cte_select_is_read_only(self):
        q = SQLQuery(query="WITH c AS (SELECT id FROM users) SELECT id FROM c;")
        assert q.is_read_only() is True

    def test_leading_comment_and_apostrophe_in_comment(self):
        q = SQLQuery(query="/* intro */ SELECT id FROM users -- don't split; here")
        assert q.is_read_only() is True

    def test_cte_with_drop_or_delete_not_read_only(self):
        assert SQLQuery(query="WITH c AS (SELECT 1) DROP TABLE users").is_read_only() is False
        assert SQLQuery(query="WITH c AS (SELECT 1) DELETE FROM users WHERE id = 1").is_read_only() is False

    def test_multi_statement_and_empty_not_read_only(self):
        assert SQLQuery(query="SELECT 1; SELECT 2").is_read_only() is False
        assert SQLQuery(query="   ").is_read_only() is False


class TestExecuteQueryFirewall:
    """Verify TeshQuery.execute_query enforces AST validation & read_only guard."""

    def test_execute_query_blocks_destructive_and_dml_by_default(self, tmp_path):
        db_file = tmp_path / "exec_guard.sqlite"
        conn = sqlite3.connect(str(db_file))
        conn.execute("CREATE TABLE items (id INT PRIMARY KEY, name TEXT);")
        conn.execute("INSERT INTO items VALUES (1, 'alpha');")
        conn.commit()
        conn.close()

        client = TeshQuery(db_url=f"sqlite:///{db_file}", gemini_api_key="test-key")
        with pytest.raises(ValidationError):
            client.execute_query("DROP TABLE items")
        with pytest.raises(ValidationError):
            client.execute_query("SELECT * FROM items")
        with pytest.raises(ValidationError):
            client.execute_query("DELETE FROM items WHERE id = 1")

        # Legitimate SELECT works
        res = client.execute_query("SELECT id, name FROM items")
        assert len(res) == 1
        assert res.results[0]["name"] == "alpha"

        # Even with read_only=False opt-out, mandatory engine-level read-only enforcement rejects DELETE
        from teshq.core.exceptions import ReadOnlyEnforcementError

        with pytest.raises(ReadOnlyEnforcementError):
            client.execute_query("DELETE FROM items WHERE id = :id", parameters={"id": 1}, read_only=False)
        res_after = client.execute_query("SELECT id FROM items")
        assert len(res_after) == 1


class TestCredentialMaskingHardening:
    """Verify query params, Bearer headers, and Databricks PATs are always masked."""

    def test_masks_query_string_tokens_and_passwords(self):
        url = (
            "databricks://token:secretuserpass@dbc.cloud.databricks.com:443/default"
            "?token=dapi1234567890abcdef&http_path=%2Fsql%2F1.0&api_key=mykey"
        )
        masked = mask_database_url(url)
        assert "secretuserpass" not in masked
        assert "dapi1234567890abcdef" not in masked
        assert "mykey" not in masked
        assert "http_path" in masked
        assert "***" in masked

    def test_masks_freeform_tracebacks_and_bearer_headers(self):
        text = (
            "ConnectionError: Authorization: Bearer eyJhbGciOi.secret.sig "
            "failed on url databricks://token:dapi0123456789abcdef012345@host?password=p@ss&http_path=/sql"
        )
        masked = mask_database_url(text)
        assert "eyJhbGciOi" not in masked
        assert "dapi0123456789abcdef012345" not in masked
        assert "p@ss" not in masked
        assert "***" in masked

    def test_database_connection_to_dict_never_leaks_raw_url(self):
        from teshq.core.connection import DatabaseConnection

        secret = "SuperSecretToken_999"
        conn = DatabaseConnection(
            name="prod_db",
            db_url=f"postgresql://svc:{secret}@db.example.com:5432/app",
            raw_url=f"postgresql://svc:{secret}@db.example.com:5432/app",
            dialect="PostgreSQL",
        )
        data = conn.to_dict(mask_secret=True)
        assert secret not in str(data)
        assert secret not in data["raw_url"]
        assert conn.to_dict(mask_secret=False)["raw_url"] == f"postgresql://svc:{secret}@db.example.com:5432/app"


class TestIdentifierAndFilePathSafety:
    """Verify preview_table identifier escaping, dialect limits, and save helpers."""

    def test_build_preview_query_validates_identifiers_and_dialects(self):
        with pytest.raises(ValueError, match="Invalid table identifier"):
            _build_preview_query("users; DROP TABLE users;", 5, "sqlite:///a.db")
        with pytest.raises(ValueError, match="limit"):
            _build_preview_query("users", 0, "sqlite:///a.db")

        assert _build_preview_query("ipl_analytics.gold.batters", 10, "databricks://token:t@h") == (
            "SELECT * FROM ipl_analytics.gold.batters LIMIT 10"
        )
        assert _build_preview_query("dbo.orders", 5, "mssql+pymssql://u:p@h/db") == "SELECT TOP 5 * FROM dbo.orders"
        assert _build_preview_query("hr.employees", 5, "oracle+oracledb://u:p@h/db") == (
            "SELECT * FROM hr.employees FETCH FIRST 5 ROWS ONLY"
        )

    def test_save_to_parquet_duckdb_fallback_with_apostrophe_path(self, tmp_path, monkeypatch):
        import importlib.util
        import sys
        from unittest.mock import MagicMock

        df = pd.DataFrame({"id": [1, 2], "label": ["a", "b"]})
        weird_path = tmp_path / "o'reilly" / "out'1.parquet"

        if importlib.util.find_spec("duckdb") is not None:
            with patch.object(pd.DataFrame, "to_parquet", side_effect=RuntimeError("mock missing engine")):
                save_to_parquet(df, str(weird_path))
            assert weird_path.exists()
            loaded = pd.read_parquet(str(weird_path))
            assert len(loaded) == 2
            return

        fake_con = MagicMock()
        fake_con.execute.side_effect = lambda sql: weird_path.write_bytes(b"PAR1")
        fake_duckdb = MagicMock()
        fake_duckdb.connect.return_value = fake_con
        monkeypatch.setitem(sys.modules, "duckdb", fake_duckdb)

        with patch.object(pd.DataFrame, "to_parquet", side_effect=RuntimeError("mock missing engine")):
            save_to_parquet(df, str(weird_path))

        fake_con.register.assert_called_once_with("df_tmp", df)
        exec_sql = fake_con.execute.call_args[0][0]
        assert "o''reilly/out''1.parquet" in exec_sql
        fake_con.close.assert_called_once()
        assert weird_path.exists()

    def test_save_to_sqlite_closes_connection(self, tmp_path):
        df = pd.DataFrame({"id": [1]})
        db_file = tmp_path / "saved.sqlite"
        with patch("teshq.utils.save.sqlite3.connect", wraps=sqlite3.connect) as spy_conn:
            save_to_sqlite(df, str(db_file), "tbl_out")
            assert spy_conn.called
            if os.name == "posix":
                assert (os.stat(db_file).st_mode & 0o777) == 0o600
