"""Lightweight environment summary and clipboard helpers for TESH-Query UI & CLI."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple


_LOCAL_MODEL_LABELS: Tuple[Tuple[str, str], ...] = (
    ("qwen2.5-coder-1.5b", "Qwen2.5-Coder 1.5B"),
    ("qwen2.5-coder-3b", "Qwen2.5-Coder 3B"),
    ("qwen2.5-coder-7b", "Qwen2.5-Coder 7B"),
)
_TABLE_COUNT_RE = re.compile(r"^--\s*(\d+)\s+table\(s\)", re.MULTILINE)


def _resolve_local_model_label() -> str:
    """Determine a short display label for the configured local GGUF model."""
    models_dir = Path.home() / ".teshq" / "models"
    if not models_dir.exists():
        return "Local (Local GGUF)"

    ggufs = sorted(models_dir.glob("*.gguf"))
    if not ggufs:
        return "Local (Local GGUF)"

    stem = ggufs[0].stem
    for needle, label in _LOCAL_MODEL_LABELS:
        if needle in stem:
            return f"Local ({label})"
    return f"Local ({stem[:20]})"


def _resolve_llm_display_name(settings: Any, provider_override: Optional[str]) -> str:
    """Resolve the display name for the active LLM provider."""
    prov = (provider_override or settings.llm_provider or "google").lower()
    if prov == "azure":
        return "Azure OpenAI"
    if prov == "local":
        return _resolve_local_model_label()
    return settings.gemini_model or "Gemini 2.0 Flash"


def _resolve_db_url_from_config(connection: Optional[str]) -> Optional[str]:
    """Resolve active database URL using named connections or default config."""
    if connection:
        from teshq.core.connection import connection_manager
        return connection_manager.get_named_connection(connection).db_url

    from teshq.config.loader import get_database_url
    db_url = get_database_url()
    if db_url:
        return db_url

    try:
        from teshq.core.connection import connection_manager
        return connection_manager.get_named_connection(None).db_url
    except Exception:
        return None


def _read_table_count_from_json(json_path: Path) -> Optional[int]:
    """Read table count from a schema JSON payload if valid and non-empty."""
    if not json_path.exists():
        return None
    try:
        with open(json_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        tables_dict = data.get("tables", {}) if isinstance(data, dict) else {}
        return len(tables_dict) if tables_dict else None
    except Exception:
        return None


def _read_table_count_from_txt(schema_path: Path) -> Optional[int]:
    """Read table count from minimal or legacy schema text files."""
    if not schema_path.exists():
        return None
    content = schema_path.read_text(encoding="utf-8", errors="ignore")
    header_match = _TABLE_COUNT_RE.search(content)
    if header_match:
        return int(header_match.group(1))
    tables = [line for line in content.splitlines() if line.startswith(("TABLE ", "Table "))]
    return len(tables) if tables else None


def _count_cached_tables(db_url: Optional[str]) -> Optional[int]:
    """Count cached schema tables from per-DB/global schema.json, schema.txt, or cache files."""
    from teshq.config.paths import SCHEMA_DIR, get_db_schema_path, get_schema_path

    json_candidates: List[Path] = []
    txt_candidates: List[Path] = []
    if db_url:
        per_db_dir = get_db_schema_path(db_url).parent
        json_candidates.append(per_db_dir / "schema.json")
        txt_candidates.append(per_db_dir / "schema.txt")
    json_candidates.append(get_schema_path("schema.json"))
    txt_candidates.append(get_schema_path("schema.txt"))

    for path in json_candidates:
        if (count := _read_table_count_from_json(path)) is not None:
            return count

    for path in txt_candidates:
        if (count := _read_table_count_from_txt(path)) is not None:
            return count

    if not SCHEMA_DIR.exists():
        return None

    pattern = (
        f"schema_cache_*_{hashlib.md5(db_url.encode()).hexdigest()}.json"
        if db_url
        else "schema_cache_*.json"
    )
    for candidate in sorted(SCHEMA_DIR.glob(pattern), key=os.path.getmtime, reverse=True):
        if (count := _read_table_count_from_json(candidate)) is not None:
            return count
    return None


def get_env_summary(
    connection: Optional[str] = None,
    provider_override: Optional[str] = None,
) -> Tuple[str, str, str, Optional[int]]:
    """Gather lightweight environment status for the Studio HUD and --no-ui summary."""
    db_type = "Database"
    db_status = "Not Connected"
    llm_name = "Gemini 2.0"
    table_count: Optional[int] = None
    db_url: Optional[str] = None

    try:
        from teshq.config.loader import get_settings
        settings = get_settings()
        llm_name = _resolve_llm_display_name(settings, provider_override)
        db_url = _resolve_db_url_from_config(connection)
        if db_url:
            from teshq.core.dialect import SQLDialect, detect_dialect
            dialect = detect_dialect(db_url)
            db_type = dialect.value if dialect != SQLDialect.GENERIC else "SQL DB"
            db_status = "Connected"
    except Exception:
        pass

    try:
        table_count = _count_cached_tables(db_url)
    except Exception:
        pass

    return db_status, db_type, llm_name, table_count


_get_env_summary = get_env_summary


def copy_to_clipboard(text: str) -> bool:
    """Copy text to system clipboard across Windows, macOS, and Linux."""
    if not text:
        return False

    platform_cmds: Dict[str, List[List[str]]] = {
        "win32": [["clip"]],
        "darwin": [["pbcopy"]],
    }
    candidates = platform_cmds.get(
        sys.platform,
        [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]],
    )

    payload = text.encode("utf-8")
    for cmd in candidates:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            proc.communicate(payload, timeout=5)
            if proc.returncode == 0:
                return True
        except Exception:
            continue
    return False
