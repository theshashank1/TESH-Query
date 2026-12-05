from __future__ import annotations

import importlib
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional, Tuple, Union

if TYPE_CHECKING:
    import pandas as pd

from teshq.utils.logging import logger


# ── Stop words stripped from NL queries when generating file slugs ─────────
_STOP_WORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "shall",
    "should", "may", "might", "must", "can", "could",
    "i", "me", "my", "we", "our", "you", "your",
    "show", "give", "get", "find", "list", "display", "tell", "print",
    "fetch", "retrieve", "return", "select", "query",
    "all", "each", "every", "any", "some", "many", "much", "few",
    "from", "in", "on", "at", "to", "for", "of", "with", "by",
    "and", "or", "but", "not", "no", "if", "then", "than", "that",
    "this", "these", "those", "it", "its", "what", "which", "who",
    "how", "where", "when", "why", "please", "just", "also",
})


def get_default_output_dir() -> Path:
    """
    Return the default output directory for query exports.

    Uses ``.teshq/outputs/`` relative to the current working directory.
    Creates the directory (and parent ``.teshq/``) if they don't exist.

    Returns:
        Path: The output directory (guaranteed to exist).
    """
    output_dir = Path.cwd() / ".teshq" / "outputs"
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir


def generate_query_slug(query_text: Optional[str], max_words: int = 4) -> str:
    """
    Convert a natural-language query into a short, filesystem-safe slug.

    Examples::

        "Show all customer table names"  → "customer_table_names"
        "top 10 orders by revenue"       → "top_10_orders_revenue"
        ""                               → "query_results"

    Args:
        query_text: The natural-language query string.
        max_words:  Maximum number of meaningful words to keep.

    Returns:
        A lowercase, underscore-separated slug (3–5 words typically).
    """
    if not query_text or not query_text.strip():
        return "query_results"

    # Lowercase and strip non-alphanumeric (keep spaces and digits)
    text = re.sub(r"[^a-z0-9\s]", "", query_text.lower())
    words = text.split()

    # Remove stop words but keep numbers (e.g. "top 10")
    meaningful = [w for w in words if w not in _STOP_WORDS or w.isdigit()]

    if not meaningful:
        # All words were stop words — fall back to first few raw words
        meaningful = words[:max_words] if words else ["query_results"]

    slug = "_".join(meaningful[:max_words])
    # Clamp slug length to avoid excessively long filenames
    return slug[:60] if slug else "query_results"


def _format_resolved_path(resolved: Path) -> Tuple[Path, str]:
    """Return ``(resolved_absolute_path, relative_display_path)``."""
    abs_resolved = resolved.resolve()
    try:
        rel_display = str(resolved.relative_to(Path.cwd()))
    except ValueError:
        rel_display = str(resolved)
    return abs_resolved, rel_display


def resolve_output_path(
    query_text: Optional[str] = None,
    ext: str = "csv",
    custom_path: Optional[str] = None,
) -> Tuple[Path, str]:
    """
    Resolve the final output file path for an export operation.

    Priority logic:

    1. **custom_path with directories** (e.g. ``reports/q1.csv`` or ``./q1.csv``)
       → honoured as-is (parent dirs created automatically).
    2. **custom_path bare filename** (e.g. ``my_report.csv``)
       → placed inside ``.teshq/outputs/my_report.csv``.
    3. **No custom_path**
       → auto-generates ``<slug>_<YYYYMMDD_HHMMSS>.<ext>``
       inside ``.teshq/outputs/``.

    Args:
        query_text:  The natural-language query (used for slug generation).
        ext:         File extension without dot (``csv``, ``xlsx``, ``db``).
        custom_path: User-supplied filename or path (from ``/export csv name``
                     or ``--save-csv name``).

    Returns:
        Tuple of (resolved_absolute_path, clean_relative_display_path).
    """
    ext = ext.lstrip(".")

    if custom_path:
        p = Path(custom_path)
        has_explicit_dir = (
            str(p.parent) not in (".", "")
            or custom_path.startswith("./")
            or custom_path.startswith(".\\")
        )
        if has_explicit_dir:
            p.parent.mkdir(parents=True, exist_ok=True)
            return p.resolve(), str(p)
        return _format_resolved_path(get_default_output_dir() / p)

    slug = generate_query_slug(query_text)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return _format_resolved_path(get_default_output_dir() / f"{slug}_{timestamp}.{ext}")


def _coerce_dataframe(df: Union[pd.DataFrame, Any]) -> pd.DataFrame:
    """Coerce tabular data inputs into a Pandas DataFrame."""
    import pandas as pd

    return df if isinstance(df, pd.DataFrame) else pd.DataFrame(df)


def _execute_file_export(
    df: Union[pd.DataFrame, Any],
    filename: str,
    format_label: str,
    writer_fn: Callable[[pd.DataFrame, str], None],
    log_path_key: str = "file_path",
    extra_start_ctx: Optional[Dict[str, Any]] = None,
    extra_success_ctx: Optional[Dict[str, Any]] = None,
) -> None:
    """Ensure parent dirs, save DataFrame via ``writer_fn``, set 0o600 permissions, and log."""
    target = str(filename).strip()
    if not target:
        raise ValueError("Output file path cannot be empty.")

    frame = _coerce_dataframe(df)
    start_ctx: Dict[str, Any] = {log_path_key: target, "row_count": len(frame)}
    if extra_start_ctx:
        start_ctx.update(extra_start_ctx)

    try:
        logger.info(f"Saving data to {format_label}", **start_ctx)
        parent_dir = os.path.dirname(target)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        writer_fn(frame, target)
        try:
            os.chmod(target, 0o600)
        except Exception:
            pass

        success_ctx = dict(start_ctx)
        if extra_success_ctx:
            success_ctx.update(extra_success_ctx)
        success_ctx["file_size_bytes"] = os.path.getsize(target)
        success_msg = (
            "Data successfully saved to SQLite database"
            if format_label == "SQLite"
            else f"Data successfully saved to {format_label}"
        )
        logger.success(success_msg, **success_ctx)
    except Exception as exc:
        logger.error(f"Error saving to {format_label}", error=exc, **start_ctx)
        raise


def save_to_csv(df: Union[pd.DataFrame, Any], filename: str, index: bool = False, **kwargs):
    """
    Saves a Pandas DataFrame to a CSV file with restricted permissions (0o600).

    Args:
        df: The DataFrame (or list/dict of records) to save.
        filename: The name of the CSV file (e.g., "output.csv").
        index: Whether to write the DataFrame index as a column. Defaults to False.
        **kwargs: Additional arguments to pass to df.to_csv().
    """
    _execute_file_export(
        df,
        filename,
        "CSV",
        lambda frame, target: frame.to_csv(target, index=index, **kwargs),
    )


def save_to_excel(df: Union[pd.DataFrame, Any], filename: str, sheet_name: str = "Sheet1", index: bool = False, **kwargs):
    """
    Saves a Pandas DataFrame to an Excel file with restricted permissions (0o600).

    Args:
        df: The DataFrame (or list/dict of records) to save.
        filename: The name of the Excel file (e.g., "output.xlsx").
        sheet_name: The name of the sheet within the Excel file. Defaults to "Sheet1".
        index: Whether to write the DataFrame index as a column. Defaults to False.
        **kwargs: Additional arguments to pass to df.to_excel().
    """
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        raise ImportError(
            "Excel export requires 'openpyxl'. Install it with: pip install openpyxl"
        ) from None

    _execute_file_export(
        df,
        filename,
        "Excel",
        lambda frame, target: frame.to_excel(target, sheet_name=sheet_name, index=index, **kwargs),
        extra_start_ctx={"sheet_name": sheet_name},
    )


_SQLITE_TABLE_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_VALID_SQLITE_IF_EXISTS = frozenset({"fail", "replace", "append"})


def save_to_sqlite(
    df: Union[pd.DataFrame, Any], db_path: str, table_name: str, if_exists: str = "replace", index: bool = False, **kwargs
):
    """
    Saves a Pandas DataFrame to a SQLite database with restricted permissions (0o600).

    Args:
        df: The DataFrame (or list/dict of records) to save.
        db_path: The path to the SQLite database file (e.g., "my_database.sqlite").
        table_name: The name of the table to save the DataFrame to.
        if_exists: How to behave if the table already exists.
                   'fail': Raise a ValueError.
                   'replace': Drop the table before inserting new values.
                   'append': Insert new values to the existing table.
                   Defaults to "replace".
        index: Whether to write the DataFrame index as a column. Defaults to False.
        **kwargs: Additional arguments to pass to df.to_sql().
    """
    if not _SQLITE_TABLE_NAME_RE.match(table_name or ""):
        raise ValueError(
            f"Unsafe table name '{table_name}'. "
            "Use only letters, digits, and underscores, starting with a letter or underscore."
        )
    if if_exists not in _VALID_SQLITE_IF_EXISTS:
        raise ValueError(f"Invalid if_exists '{if_exists}'. Choose one of: fail, replace, append.")

    def _write_sqlite(frame: pd.DataFrame, target: str) -> None:
        conn = sqlite3.connect(target)
        try:
            with conn:
                frame.to_sql(table_name, conn, if_exists=if_exists, index=index, **kwargs)
        finally:
            conn.close()

    _execute_file_export(
        df,
        db_path,
        "SQLite",
        _write_sqlite,
        log_path_key="db_file_path",
        extra_start_ctx={"table_name": table_name},
        extra_success_ctx={"if_exists": if_exists},
    )


def _write_parquet_with_fallback(df: pd.DataFrame, filename: str, index: bool, **kwargs) -> None:
    """Write ``df`` to Parquet via pandas or DuckDB native fallback."""
    try:
        df.to_parquet(filename, index=index, **kwargs)
        return
    except Exception as primary_err:
        con = None
        try:
            duckdb = importlib.import_module("duckdb")
            con = duckdb.connect()
            con.register("df_tmp", df)
            safe_filename = str(filename).replace("'", "''")
            con.execute(f"COPY df_tmp TO '{safe_filename}' (FORMAT PARQUET)")
        except Exception:
            raise primary_err
        finally:
            if con is not None:
                con.close()


def save_to_parquet(df: Union[pd.DataFrame, Any], filename: str, index: bool = False, **kwargs):
    """
    Saves a Pandas DataFrame to a Parquet file with restricted permissions (0o600).

    Args:
        df: The DataFrame (or list/dict of records) to save.
        filename: The name of the Parquet file (e.g., "output.parquet").
        index: Whether to write the DataFrame index as a column. Defaults to False.
        **kwargs: Additional arguments to pass to df.to_parquet().
    """
    _execute_file_export(
        df,
        filename,
        "Parquet",
        lambda frame, target: _write_parquet_with_fallback(frame, target, index=index, **kwargs),
    )


def save_to_jsonl(df: Union[pd.DataFrame, Any], filename: str, orient: str = "records", **kwargs):
    """
    Saves a Pandas DataFrame to a JSON Lines file with restricted permissions (0o600).

    Args:
        df: The DataFrame (or list/dict of records) to save.
        filename: The name of the JSON Lines file (e.g., "output.jsonl").
        orient: Format of JSON lines. Defaults to "records".
        **kwargs: Additional arguments to pass to df.to_json().
    """
    _execute_file_export(
        df,
        filename,
        "JSON Lines",
        lambda frame, target: frame.to_json(target, orient=orient, lines=True, **kwargs),
    )
