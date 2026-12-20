import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple, cast

from sqlalchemy import MetaData, Table, create_engine, func, inspect, select, text
from sqlalchemy.engine import Connection

from teshq.config.paths import SCHEMA_DIR, ensure_teshq_dir
from teshq.config.loader import get_database_url as get_db_url
from teshq.utils.logging import logger

_SENSITIVE_COLUMN_PATTERN = re.compile(
    r"(?i)(password|passwd|pwd|hash|salt|secret|token|auth|api[_-]?key|private[_-]?key|"
    r"ssn|social[_-]?security|credit[_-]?card|card[_-]?num|cvv|pin)"
)


def _split_qualified(name: str) -> Tuple[Optional[str], str]:
    """Split 'schema.table' → (schema, table) or (None, table)."""
    if "." in name:
        parts = name.rsplit(".", 1)
        return parts[0], parts[1]
    return None, name


_SYSTEM_SCHEMAS = {
    "information_schema",
    "pg_catalog",
    "pg_toast",
    "pg_internal",
    "sys",
    "system",
    "sysaux",
    "outln",
    "dbsnmp",
    "ctxsys",
    "mdsys",
    "ordsys",
    "orddata",
    "xdb",
    "wmsys",
    "audsys",
    "lbacsys",
    "ojvmsys",
    "olapsys",
    "dvsys",
    "appqossys",
    "flows_files",
    "gsmadmin_internal",
    "mysql",
    "performance_schema",
    "ndbinfo",
    "snowflake",
    "snowflake_sample_data",
    "guest",
    "cdc",
}

_SCHEMA_SCOPED_DIALECTS = frozenset({
    "MYSQL", "SNOWFLAKE", "DATABRICKS", "BIGQUERY", "TRINO", "PRESTO", "ATHENA", "CLICKHOUSE",
})


def _is_system_schema(schema_name: str) -> bool:
    """Return True when *schema_name* is an internal DB system schema or role namespace."""
    low = (schema_name or "").strip().lower()
    if low in _SYSTEM_SCHEMAS:
        return True
    return low.startswith(("pg_temp_", "pg_toast_temp_", "db_", "apex_"))


def _create_introspect_engine(resolved_url: str, schema_name: Optional[str]) -> Tuple[str, Any, Any]:
    """Validate SQLite file paths, detect SQL dialect, and initialize SQLAlchemy engine."""
    from sqlalchemy.engine import make_url as _make_url
    from teshq.core.connectors import SQLiteConnector, UnifiedDatabaseConnector
    from teshq.core.dialect import SQLDialect, detect_dialect

    dialect = detect_dialect(resolved_url)
    if dialect == SQLDialect.SQLITE:
        resolved_url = SQLiteConnector().normalize_url(resolved_url)
        sqlite_path = _make_url(resolved_url).database or ""
        is_memory = sqlite_path in ("", ":memory:") or "mode=memory" in resolved_url.lower()
        if not is_memory and not os.path.exists(sqlite_path):
            raise FileNotFoundError(f"SQLite database file not found: {sqlite_path}")

    from teshq.core.readonly import build_sqlite_readonly_creator, enforce_engine_readonly, is_sqlite_memory_url

    try:
        engine = UnifiedDatabaseConnector.create_engine(resolved_url, {"echo": False})
    except (ValueError, ImportError):
        if dialect == SQLDialect.SQLITE and not is_sqlite_memory_url(resolved_url):
            engine = create_engine(
                resolved_url,
                echo=False,
                creator=build_sqlite_readonly_creator(resolved_url),
            )
        else:
            engine = create_engine(resolved_url, echo=False)
        engine = enforce_engine_readonly(engine, resolved_url)
    return resolved_url, dialect, engine


def _reflect_metadata_with_engine(engine: Any, schema_name: Optional[str]) -> MetaData:
    """Connect and reflect metadata safely, falling back gracefully on dialect quirks."""
    metadata = MetaData()
    try:
        with engine.connect() as connection:
            try:
                if schema_name:
                    metadata.reflect(bind=connection, schema=schema_name)
                else:
                    metadata.reflect(bind=connection)
            except Exception as reflect_err:
                logger.warning(
                    f"Bulk metadata reflection incomplete or unsupported by dialect: {reflect_err}. "
                    "Proceeding with inspector-based table and view reflection."
                )
    except Exception as exc:
        _safe_dispose(engine)
        raise ConnectionError(f"Failed to connect to database or reflect metadata: {exc}") from exc
    return metadata


def _connect_and_reflect_metadata(
    db_url: Optional[str],
    schema_name: Optional[str],
) -> Tuple[str, Any, MetaData, Any, Any]:
    """Validate SQLite paths, build engine, reflect metadata, and return inspector."""
    resolved_url = db_url if db_url is not None else get_db_url()
    if not resolved_url:
        raise ValueError("Database URL not provided and get_db_url() did not return one.")

    resolved_url, dialect, engine = _create_introspect_engine(resolved_url, schema_name)
    metadata = _reflect_metadata_with_engine(engine, schema_name)
    try:
        inspector = inspect(engine)
    except Exception:
        _safe_dispose(engine)
        raise

    return resolved_url, dialect, metadata, engine, inspector


def _safe_dispose(engine: Any) -> None:
    """Dispose SQLAlchemy engine safely without masking upstream errors."""
    try:
        engine.dispose()
    except Exception:
        pass


def _resolve_target_schemas(
    inspector: Any,
    dialect: Any,
    schema_name: Optional[str],
) -> Tuple[List[Optional[str]], Optional[str]]:
    """Determine list of schemas to introspect and the default schema name."""
    try:
        default_schema = inspector.default_schema_name
    except Exception:
        default_schema = None

    if schema_name is not None:
        return [schema_name], default_schema
    dialect_key = (getattr(dialect, "name", None) or str(dialect or "")).upper()
    if dialect_key in _SCHEMA_SCOPED_DIALECTS and default_schema:
        return [default_schema], default_schema
    try:
        user_schemas = [s for s in inspector.get_schema_names() if not _is_system_schema(s)]
        if len(user_schemas) > 1:
            return user_schemas, default_schema  # type: ignore[return-value]
    except Exception:
        pass
    return [None], default_schema


def _collect_schema_tables(
    inspector: Any,
    schemas_to_introspect: List[Optional[str]],
    default_schema: Optional[str],
) -> List[str]:
    """Enumerate tables and views across target schemas with non-default schema qualification."""
    all_tables: List[str] = []
    for s in schemas_to_introspect:
        try:
            raw_tables = sorted(inspector.get_table_names(schema=s))
        except Exception as exc:
            logger.warning(f"Could not retrieve table names for schema '{s}': {exc}")
            raw_tables = []
        try:
            raw_views = sorted(inspector.get_view_names(schema=s))
        except Exception:
            raw_views = []

        is_default = (
            s is None
            or s == default_schema
            or (default_schema and (s.endswith(f".{default_schema}") or s == f"memory.{default_schema}"))
        )
        for name in raw_tables + [v for v in raw_views if v not in raw_tables]:
            qualified = name if (is_default or not s) else f"{s}.{name}"
            if qualified not in all_tables:
                all_tables.append(qualified)
    return all_tables


def _inspect_table_columns(inspector: Any, table_name: str, tbl_schema: Optional[str], tbl_raw: str) -> List[Dict[str, Any]]:
    """Inspect column definitions for a table with unqualified fallback."""
    try:
        columns = inspector.get_columns(tbl_raw, schema=tbl_schema)
        if not columns and tbl_schema:
            columns = inspector.get_columns(tbl_raw)
        return columns
    except Exception as exc:
        logger.warning(f"Could not get columns for table {table_name}: {exc}")
        try:
            return inspector.get_columns(tbl_raw)
        except Exception:
            return []


def _inspect_table_pk_columns(inspector: Any, table_name: str, tbl_schema: Optional[str], tbl_raw: str) -> List[str]:
    """Return constrained primary-key column names for a table safely."""
    try:
        pk_constraint = inspector.get_pk_constraint(tbl_raw, schema=tbl_schema)
        return pk_constraint.get("constrained_columns", [])
    except Exception as exc:
        logger.warning(f"Could not get PK constraint for table {table_name}: {exc}")
        return []


def _record_table_foreign_keys(
    inspector: Any,
    table_name: str,
    tbl_schema: Optional[str],
    tbl_raw: str,
    default_schema: Optional[str],
    table_info: Dict[str, Any],
    schema_info: Dict[str, Any],
) -> None:
    """Populate foreign key metadata and explicit relationship entries for a table."""
    try:
        fks = inspector.get_foreign_keys(tbl_raw, schema=tbl_schema)
    except Exception as exc:
        logger.warning(f"Could not get foreign keys for table {table_name}: {exc}")
        return

    for fk in fks:
        referred_schema = fk.get("referred_schema")
        referred_table = fk["referred_table"]
        if referred_schema and referred_schema != default_schema:
            referred_table = f"{referred_schema}.{referred_table}"
        table_info["foreign_keys"].append(
            {
                "constrained_columns": fk["constrained_columns"],
                "referred_table": referred_table,
                "referred_columns": fk["referred_columns"],
                "name": fk.get("name"),
            }
        )
        for i, constrained_col in enumerate(fk["constrained_columns"]):
            referred_col = (
                fk["referred_columns"][i] if i < len(fk["referred_columns"]) else fk["referred_columns"][0]
            )  # type: ignore
            schema_info["relationships"]["explicit"].append(
                {
                    "from_table": table_name,
                    "from_column": constrained_col,
                    "to_table": referred_table,
                    "to_column": referred_col,
                    "relationship_type": "many-to-one",
                }
            )


def _reflect_single_table(
    inspector: Any,
    table_name: str,
    default_schema: Optional[str],
    include_indexes: bool,
    schema_info: Dict[str, Any],
    primary_keys_registry: Dict[str, List[str]],
) -> None:
    """Collect columns, keys, foreign keys, and indexes for a single table."""
    tbl_schema, tbl_raw = _split_qualified(table_name)
    pk_columns = _inspect_table_pk_columns(inspector, table_name, tbl_schema, tbl_raw)
    primary_keys_registry[table_name] = pk_columns

    columns = _inspect_table_columns(inspector, table_name, tbl_schema, tbl_raw)
    table_info: Dict[str, Any] = {
        "columns": [
            {
                "name": col["name"],
                "type": str(col["type"]),
                "nullable": col["nullable"],
                "default": (str(col.get("default")) if col.get("default") is not None else None),
                "is_primary_key": col["name"] in pk_columns,
                "comment": col.get("comment", ""),
            }
            for col in columns
        ],
        "primary_keys": pk_columns,
        "foreign_keys": [],
        "indexes": [],
        "sample_data": [],
        "row_count": 0,
        "description": "",
    }
    _record_table_foreign_keys(inspector, table_name, tbl_schema, tbl_raw, default_schema, table_info, schema_info)

    if include_indexes:
        try:
            table_info["indexes"] = [
                {"name": idx["name"], "columns": idx["column_names"], "unique": idx["unique"]}
                for idx in inspector.get_indexes(tbl_raw, schema=tbl_schema)
            ]
        except Exception as exc:
            logger.warning(f"Could not get indexes for table {table_name}: {exc}")

    schema_info["tables"][table_name] = table_info


def _save_introspected_schema_caches(schema_info: Dict[str, Any], db_url: str, schema_mode: str) -> None:
    """Persist introspected schema outputs to shared default and per-database cache dirs."""
    from teshq.config.paths import get_db_schema_path
    from teshq.core.connectors import SQLiteConnector
    from teshq.core.dialect import SQLDialect, detect_dialect

    ensure_teshq_dir()
    configured_url = get_db_url()
    norm_configured = (
        SQLiteConnector().normalize_url(configured_url)
        if configured_url and detect_dialect(configured_url) == SQLDialect.SQLITE
        else configured_url
    )
    if not norm_configured or db_url == norm_configured:
        save_schema_to_files(schema_info, str(SCHEMA_DIR), "schema.json", "schema.txt", mode=schema_mode)
    if db_url:
        db_schema_path = get_db_schema_path(db_url)
        save_schema_to_files(
            schema_info,
            str(db_schema_path.parent),
            "schema.json",
            "schema.txt",
            mode=schema_mode,
        )


def introspect_db(
    db_url: Optional[str] = None,
    detect_relationships: bool = True,
    include_indexes: bool = True,
    include_sample_data: bool = False,
    sample_size: int = 3,
    schema_mode: str = "minimal",
    schema_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Introspect a database and produce a structured schema description suitable for LLM query generation.

    Parameters:
        db_url (Optional[str]): Database connection URL; if None, get_db_url() will be used.
        detect_relationships (bool): Detect implicit relationships by naming conventions when True.
        include_indexes (bool): Include index metadata when True.
        include_sample_data (bool): Include example rows for each table when True.
        sample_size (int): Maximum number of sample rows to retrieve per table when sample data is enabled.
        schema_name (Optional[str]): Specific database schema to introspect (e.g. 'public', 'dbo', 'hr').
            If None, the default schema is used. For multi-schema databases (PostgreSQL, SQL Server, Oracle),
            tables from non-default schemas are stored with schema-qualified names (e.g. 'hr.employees').

    Returns:
        Dict[str, Any]: Schema information containing tables (column, PK, FK, index, sample,
        row count), relationships (explicit and implicit), data_model_summary, and dialect.

    Raises:
        ValueError: If no database URL is provided and get_db_url() returns none.
        ConnectionError: If connecting to the database or reflecting metadata fails.
        RuntimeError: If retrieving the list of table names fails.
    """
    resolved_url, dialect, metadata, engine, inspector = _connect_and_reflect_metadata(db_url, schema_name)
    schema_info: Dict[str, Any] = {
        "tables": {},
        "relationships": {"explicit": [], "implicit": []},
        "data_model_summary": "",
        "dialect": str(dialect),
    }

    schemas_to_introspect, default_schema = _resolve_target_schemas(inspector, dialect, schema_name)
    try:
        all_tables = _collect_schema_tables(inspector, schemas_to_introspect, default_schema)
    except Exception as exc:
        _safe_dispose(engine)
        raise RuntimeError(f"Failed to retrieve table names: {exc}") from exc

    primary_keys_registry: Dict[str, List[str]] = {}
    for table_name in all_tables:
        _reflect_single_table(
            inspector, table_name, default_schema, include_indexes, schema_info, primary_keys_registry
        )

    if detect_relationships:
        detect_implicit_relationships(schema_info, all_tables, primary_keys_registry)

    try:
        with engine.connect() as connection:
            collect_stats_and_samples(
                connection, metadata, all_tables, schema_info, include_sample_data, sample_size
            )
        generate_table_descriptions(schema_info, include_indexes)
        schema_info["data_model_summary"] = generate_data_model_summary(all_tables, schema_info)
        _save_introspected_schema_caches(schema_info, resolved_url, schema_mode)
    finally:
        _safe_dispose(engine)

    return schema_info


def _extract_fk_name_root(col_name: str) -> str:
    """Extract target table root from a typical foreign-key column naming convention."""
    lower = col_name.lower()
    if lower.endswith("_id"):
        return col_name[:-3]
    if lower.endswith("id") and len(col_name) > 2 and col_name[-2].islower():
        return col_name[:-2]
    return ""


def _match_implicit_target_table(
    table_name: str,
    col_name: str,
    potential_root: str,
    all_tables: List[str],
    primary_keys_registry: Dict[str, List[str]],
    explicit_rels: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Find a matching referenced table for an implicit FK column name."""
    root_lower = potential_root.lower()
    plural_lower = f"{root_lower}s"
    for other_table in all_tables:
        pks = primary_keys_registry.get(other_table)
        if not pks or (other_table == table_name and col_name in pks):
            continue
        _, base_other = _split_qualified(other_table)
        singular_other = base_other[:-1] if base_other.lower().endswith("s") else base_other
        if root_lower not in {base_other.lower(), singular_other.lower()} and plural_lower != base_other.lower():
            continue
        if any(
            rel["from_table"] == table_name and rel["from_column"] == col_name and rel["to_table"] == other_table
            for rel in explicit_rels
        ):
            return None
        return {
            "from_table": table_name,
            "from_column": col_name,
            "to_table": other_table,
            "to_column": pks[0],
            "relationship_type": "potential-many-to-one",
            "confidence": "medium",
        }
    return None


def detect_implicit_relationships(
    schema_info: Dict[str, Any],
    all_tables: List[str],
    primary_keys_registry: Dict[str, List[str]],
) -> None:
    """
    Detect implicit relationships based on naming conventions.

    Args:
        schema_info: The schema information dictionary to update
        all_tables: List of all table names
        primary_keys_registry: Dictionary mapping table names to their primary keys
    """
    explicit_rels = schema_info["relationships"]["explicit"]
    for table_name in all_tables:
        for col in schema_info["tables"][table_name]["columns"]:
            potential_root = _extract_fk_name_root(col["name"])
            if not potential_root:
                continue
            rel = _match_implicit_target_table(
                table_name, col["name"], potential_root, all_tables, primary_keys_registry, explicit_rels
            )
            if rel:
                schema_info["relationships"]["implicit"].append(rel)


def _safe_rollback(connection: Any) -> None:
    """Roll back failed queries safely so Postgres-style connections stay usable."""
    try:
        connection.rollback()
    except Exception:
        pass


def _resolve_autoload_table(connection: Connection, metadata: MetaData, table_name: str) -> Optional[Table]:
    """Return cached or autoloaded SQLAlchemy Table object, or None on reflection failure."""
    if table_name in metadata.tables:
        return cast(Table, metadata.tables[table_name])
    try:
        tbl_schema, tbl_raw = _split_qualified(table_name)
        return Table(tbl_raw, metadata, autoload_with=connection, schema=tbl_schema)
    except Exception:
        _safe_rollback(connection)
        return None


def _count_table_rows(connection: Connection, table_name: str, table_obj: Optional[Table]) -> Any:
    """Count rows for a table or view with graceful rollback on database error."""
    if table_obj is None:
        try:
            preparer = connection.dialect.identifier_preparer
            quoted_table = ".".join(preparer.quote(part) for part in table_name.split("."))
            cnt = connection.execute(text(f"SELECT COUNT(*) FROM {quoted_table}")).scalar()
            return cnt if cnt is not None else 0
        except Exception:
            _safe_rollback(connection)
            return "Unknown"
    try:
        stmt = select(func.count().label("total_rows")).select_from(table_obj)
        row_count_val = connection.execute(stmt).scalar_one_or_none()
        return row_count_val if row_count_val is not None else 0
    except Exception as exc:
        _safe_rollback(connection)
        logger.warning(f"Error getting row count for {table_name}: {exc}")
        return "Unknown"


def _sanitize_sample_value(col_name: str, value: Any) -> Any:
    """Mask sensitive values and coerce non-JSON scalars for safe schema output."""
    if value is None:
        return None
    if _SENSITIVE_COLUMN_PATTERN.search(col_name):
        return "********"
    try:
        json.dumps(value)
        return value
    except (TypeError, OverflowError):
        return str(value)


def _fetch_table_sample_rows(
    connection: Connection,
    table_name: str,
    table_obj: Table,
    sample_size: int,
) -> List[Dict[str, Any]]:
    """Fetch and sanitize up to ``sample_size`` sample rows for ``table_obj``."""
    try:
        result = connection.execute(select(table_obj).limit(sample_size))
        return [
            {str(col_key): _sanitize_sample_value(str(col_key), val) for col_key, val in row._asdict().items()}
            for row in result
        ]
    except Exception as exc:
        _safe_rollback(connection)
        logger.warning(f"Error getting sample data for {table_name}: {exc}")
        return []


def collect_stats_and_samples(
    connection: Connection,
    metadata: MetaData,
    all_tables: List[str],
    schema_info: Dict[str, Any],
    include_sample_data: bool,
    sample_size: int,
) -> None:
    """
    Collect statistics and sample data from each table.

    Args:
        connection: SQLAlchemy connection
        metadata: SQLAlchemy metadata
        all_tables: List of all table names
        schema_info: The schema information dictionary to update
        include_sample_data: Whether to include sample data
        sample_size: Number of rows to sample
    """
    for table_name in all_tables:
        current_table_info = schema_info["tables"].get(table_name, {})
        if not current_table_info:
            continue
        table_obj = _resolve_autoload_table(connection, metadata, table_name)
        current_table_info["row_count"] = _count_table_rows(connection, table_name, table_obj)
        if (
            table_obj is not None
            and include_sample_data
            and isinstance(current_table_info["row_count"], int)
            and current_table_info["row_count"] > 0
        ):
            current_table_info["sample_data"] = _fetch_table_sample_rows(
                connection, table_name, table_obj, sample_size
            )


def generate_table_descriptions(schema_info: Dict[str, Any], include_indexes: bool) -> None:
    """
    Generate descriptive text for each table in the schema.

    Args:
        schema_info: The schema information dictionary to update
        include_indexes: Whether to include index information
    """
    for table_name, table_data in schema_info["tables"].items():
        columns_desc_parts = []
        for col in table_data["columns"]:
            pk_marker = " (PK)" if col["is_primary_key"] else ""
            nullable_info = "" if col["nullable"] else " NOT NULL"
            default_info = f" (default: {col['default']})" if col["default"] is not None else ""
            comment_info = f" /* {col['comment']} */" if col["comment"] else ""
            columns_desc_parts.append(f"{col['name']}: {col['type']}{nullable_info}{pk_marker}{default_info}{comment_info}")

        fk_descs_parts = []
        for fk in table_data["foreign_keys"]:
            fk_descs_parts.append(
                f"{', '.join(fk['constrained_columns'])} → {fk['referred_table']}({', '.join(fk['referred_columns'])})"
            )

        description = f"Table '{table_name}'"
        if table_data["row_count"] != "Unknown":
            description += f" (approx. {table_data['row_count']} rows)"
        description += f"\n  Columns: {'; '.join(columns_desc_parts)}"

        if fk_descs_parts:
            description += f"\n  Foreign Keys (Explicit): {'; '.join(fk_descs_parts)}"

        if include_indexes and table_data["indexes"]:  # Check include_indexes again
            idx_descs_parts = []
            for idx in table_data["indexes"]:
                unique_marker = " (UNIQUE)" if idx["unique"] else ""
                idx_descs_parts.append(f"{idx['name']} on ({', '.join(idx['columns'])}){unique_marker}")
            if idx_descs_parts:  # Only add if there are indexes to describe
                description += f"\n  Indexes: {'; '.join(idx_descs_parts)}"
        schema_info["tables"][table_name]["description"] = description


def generate_data_model_summary(all_tables: List[str], schema_info: Dict[str, Any]) -> str:
    """
    Generate a text summary of the data model.

    Args:
        all_tables: List of all table names
        schema_info: The schema information dictionary

    Returns:
        A string containing the summary
    """
    tables_summary_list = []
    for table_name_key in all_tables:  # Use sorted list for consistent order
        table_detail = schema_info["tables"][table_name_key]
        pk_cols_str = ", ".join(table_detail["primary_keys"]) if table_detail["primary_keys"] else "None"
        row_count_str = table_detail["row_count"]
        tables_summary_list.append(
            f"- {table_name_key} ({len(table_detail['columns'])} cols, PK: {pk_cols_str}, ~{row_count_str} rows)"
        )

    relationships_summary_list = []
    if schema_info["relationships"]["explicit"]:
        relationships_summary_list.append("\n  Explicit Relationships:")
        for rel in schema_info["relationships"]["explicit"]:
            relationships_summary_list.append(
                f"  - {rel['from_table']}.{rel['from_column']} → {rel['to_table']}.{rel['to_column']}"
            )
    if schema_info["relationships"]["implicit"]:
        relationships_summary_list.append("\n  Implicit Relationships (Detected by Naming Convention):")
        for rel in schema_info["relationships"]["implicit"]:
            relationships_summary_list.append(
                f"  - {rel['from_table']}.{rel['from_column']} → {rel['to_table']}.{rel['to_column']} (Type: {rel.get('relationship_type', 'N/A')}, Confidence: {rel.get('confidence', 'N/A')})"  # noqa: E501
            )  # noqa: E501

    if not relationships_summary_list:  # If both explicit and implicit are empty
        relationships_summary_list.append("\n  No relationships defined or detected.")

    return "\n".join(
        [
            "DATABASE STRUCTURE SUMMARY",
            f"Total tables: {len(all_tables)}",
            f"Tables: {', '.join(all_tables) if all_tables else 'No tables found.'}",
            "\nTABLE DETAILS:",
            ("\n".join(tables_summary_list) if tables_summary_list else "  No table details available."),
            *relationships_summary_list,  # Unpack the list of relationship strings
        ]
    )


def _build_minimal_fk_lookup(schema_info: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """Build ``table -> {col: referred_table.referred_col}`` map for inline minimal annotations."""
    fk_cols: Dict[str, Dict[str, str]] = {}
    for table_name, tdata in schema_info.get("tables", {}).items():
        fk_cols[table_name] = {}
        for fk in tdata.get("foreign_keys", []):
            for col_name, ref_col in zip(fk["constrained_columns"], fk["referred_columns"]):
                fk_cols[table_name][col_name] = f"{fk['referred_table']}.{ref_col}"
    return fk_cols


def _format_minimal_column(col: Dict[str, Any], fk_ref: Optional[str]) -> str:
    """Format one compact minimal-schema column descriptor."""
    flags: List[str] = []
    if col.get("is_primary_key"):
        flags.append("PK")
    if not col.get("nullable", True):
        flags.append("NOT NULL")
    if fk_ref:
        flags.append(f"FK->{fk_ref}")
    flag_str = " " + " ".join(flags) if flags else ""
    return f"{col['name']} {col['type']}{flag_str}"


def format_schema_minimal(schema_info: Dict[str, Any]) -> str:
    """
    Format schema as compact DDL-style text — optimised for minimal LLM token usage.

    Keeps everything SQL generation needs:
      - All table names, column names, types
      - NOT NULL constraints
      - Primary key markers
      - All explicit foreign keys (shown as inline arrows)
      - Explicit JOIN relationships section

    Strips noise:
      - Row counts, index names, implicit relationship confidence tags
      - Verbose headers and separator lines
      - Default values, column comments, nullable=True info (positive-only: only NOT NULL shown)

    Example output line::
        orders(id INT PK, customer_id INT NOT NULL, amount REAL, status TEXT NOT NULL)
        -- FK: orders.customer_id -> customers.id
    """
    tables = schema_info.get("tables", {})
    lines: List[str] = [f"-- {len(tables)} table(s)"]
    fk_cols = _build_minimal_fk_lookup(schema_info)

    for table_name, tdata in sorted(tables.items()):
        col_parts = [_format_minimal_column(col, fk_cols[table_name].get(col["name"])) for col in tdata["columns"]]
        lines.append(f"{table_name}({', '.join(col_parts)})")

    explicit_rels = schema_info.get("relationships", {}).get("explicit", [])
    if explicit_rels:
        lines.append("-- JOINS:")
        seen = set()
        for rel in explicit_rels:
            entry = f"  {rel['from_table']}.{rel['from_column']} -> {rel['to_table']}.{rel['to_column']}"
            if entry not in seen:
                lines.append(entry)
                seen.add(entry)

    return "\n".join(lines)


def _format_detail_column_line(col_info: Dict[str, Any]) -> str:
    """Format one verbose text line describing a single column."""
    line = f"- {col_info['name']} ({col_info['type']})"
    if not col_info.get("nullable", True):
        line += ", NOT NULL"
    if col_info.get("is_primary_key"):
        line += ", Primary Key"
    if col_info.get("default") is not None:
        line += f", Default: {col_info['default']}"
    if col_info.get("comment"):
        line += f" /* {col_info['comment']} */"
    return line


def _format_table_detail_lines(table_name: str, table_data: Dict[str, Any]) -> List[str]:
    """Render full human-readable section lines for a single introspected table."""
    lines = [
        f"Table: {table_name}",
        "-" * (len(table_name) + 7),
        f"Row count: {table_data.get('row_count', 'Unknown')}",
        "",
        "Columns:",
    ]
    cols = table_data.get("columns")
    if cols:
        lines.extend(_format_detail_column_line(col_info) for col_info in cols)
    else:
        lines.append("- (No column information available)")

    if table_data.get("foreign_keys"):
        lines.append("\nForeign Keys:")
        for fk in table_data["foreign_keys"]:
            lines.append(
                f"- {', '.join(fk['constrained_columns'])} → "
                f"{fk['referred_table']}({', '.join(fk['referred_columns'])})"
            )

    if table_data.get("indexes"):
        lines.append("\nIndexes:")
        for idx in table_data["indexes"]:
            unique_str = "UNIQUE " if idx.get("unique") else ""
            lines.append(f"- {idx['name']}: {unique_str}({', '.join(idx['columns'])})")

    lines.append("\n" + "-" * 50 + "\n")
    return lines


def _format_relationships_output_lines(schema_info: Dict[str, Any]) -> List[str]:
    """Render explicit and inferred relationship sections for full text output."""
    lines: List[str] = []
    explicit_rels = schema_info.get("relationships", {}).get("explicit", [])
    if explicit_rels:
        lines.append("EXPLICIT RELATIONSHIPS:")
        lines.extend(f"- {r['from_table']}.{r['from_column']} → {r['to_table']}.{r['to_column']}" for r in explicit_rels)
        lines.append("")
    implicit_rels = schema_info.get("relationships", {}).get("implicit", [])
    if implicit_rels:
        lines.append("INFERRED RELATIONSHIPS:")
        lines.extend(
            f"- {r['from_table']}.{r['from_column']} → {r['to_table']}.{r['to_column']} "
            f"(Type: {r.get('relationship_type', 'N/A')}, Confidence: {r.get('confidence', 'N/A')})"
            for r in implicit_rels
        )
        lines.append("")
    return lines


def format_schema_outputs(schema_info: Dict[str, Any], pretty_json: bool = True) -> Dict[str, str]:
    """
    Formats the schema information into JSON and a human-readable text format.

    Args:
        schema_info: The complete schema information dictionary
        pretty_json: Whether to format the JSON with indentation

    Returns:
        Dictionary with json_output and text_output strings
    """
    json_output = json.dumps(
        schema_info,
        indent=2 if pretty_json else None,
        ensure_ascii=False,
        default=str,
    )
    text_lines = ["DATABASE SCHEMA", "=" * 50, ""]
    if schema_info.get("data_model_summary"):
        text_lines.append(schema_info["data_model_summary"])
        text_lines.append("\n" + "=" * 50 + "\n")
    if schema_info.get("tables"):
        text_lines.extend(["DETAILED TABLE INFORMATION:", ""])
        for table_name, table_data in sorted(schema_info["tables"].items()):
            text_lines.extend(_format_table_detail_lines(table_name, table_data))
    text_lines.extend(_format_relationships_output_lines(schema_info))
    return {"json_output": json_output, "text_output": "\n".join(text_lines).strip()}


def _write_atomic_schema_file(target_path: str, content: str, label: str) -> Optional[str]:
    """Atomically write schema output content to ``target_path`` with 0o600 permissions."""
    try:
        temp_path = f"{target_path}.tmp.{os.getpid()}"
        with open(temp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
        try:
            os.chmod(temp_path, 0o600)
        except Exception:
            pass
        os.replace(temp_path, target_path)
        return target_path
    except IOError as exc:
        print(f"Error writing {label}: {exc}")
        return None


def save_schema_to_files(
    schema_info: Dict[str, Any],
    output_dir: str = ".",
    json_filename: str = "schema.json",
    text_filename: str = "schema.txt",
    mode: str = "minimal",
) -> Tuple[str, str]:
    """
    Saves the schema information to JSON and text files.

    When mode='minimal' (default):
      - schema.json  — full structured data (for programmatic use)
      - schema.txt   — compact DDL-style minimal text (used by LLM queries by default)

    When mode='full':
      - schema.json     — full structured data
      - schema.txt      — compact minimal text (still the default for queries)
      - schema_full.txt — verbose text with row counts, indexes, relationships
        (use with `teshq query --full-schema` for highest SQL accuracy)

    Args:
        schema_info: The schema information dictionary
        output_dir: Directory to save the files in
        json_filename: Name for the JSON file
        text_filename: Name for the minimal text file
        mode: 'minimal' (default) or 'full' (also saves schema_full.txt)

    Returns:
        Tuple of (json_file_path, minimal_text_file_path)
    """
    os.makedirs(output_dir, exist_ok=True)
    json_output = json.dumps(schema_info, indent=2, ensure_ascii=False, default=str)
    json_path = _write_atomic_schema_file(os.path.join(output_dir, json_filename), json_output, "JSON file")
    text_path = _write_atomic_schema_file(
        os.path.join(output_dir, text_filename), format_schema_minimal(schema_info), "minimal schema file"
    )
    if mode == "full":
        outputs = format_schema_outputs(schema_info, pretty_json=False)
        _write_atomic_schema_file(
            os.path.join(output_dir, "schema_full.txt"), outputs["text_output"], "full schema file"
        )
    return json_path, text_path  # type: ignore


def main(
    db_url: Optional[str] = None,
    output_dir: str = ".",
    detect_relationships: bool = True,
    include_indexes: bool = True,
    include_sample_data: bool = False,
    sample_size: int = 3,
) -> Dict[str, Any]:
    """
    Main function to introspect a database and save schema information to files.

    Args:
        db_url: Database connection URL
        output_dir: Directory to save output files
        detect_relationships: Whether to detect implicit relationships
        include_indexes: Whether to include index information
        include_sample_data: Whether to include sample data
        sample_size: Number of rows to sample if include_sample_data is True

    Returns:
        The schema information dictionary
    """
    print("Starting database introspection...")

    try:
        # Introspect the database
        schema_info = introspect_db(
            db_url=db_url,
            detect_relationships=detect_relationships,
            include_indexes=include_indexes,
            include_sample_data=include_sample_data,
            sample_size=sample_size,
        )

        # Save to files
        json_path, text_path = save_schema_to_files(schema_info, output_dir=output_dir)

        if json_path and text_path:
            print("Schema information saved to:")
            print(f"  - JSON: {json_path}")
            print(f"  - Text: {text_path}")

        return schema_info

    except Exception as e:
        print(f"Error during database introspection: {e}")
        raise


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Database Schema Introspection Tool")
    parser.add_argument("--db-url", help="Database connection URL")
    parser.add_argument("--output-dir", default=".", help="Directory to save output files")
    parser.add_argument(
        "--no-detect-relationships",
        action="store_false",
        dest="detect_relationships",
        help="Disable implicit relationship detection",
    )
    parser.add_argument(
        "--no-indexes",
        action="store_false",
        dest="include_indexes",
        help="Exclude index information",
    )
    parser.add_argument(
        "--include-sample-data",
        action="store_true",
        help="Include sample data from each table",
    )
    parser.add_argument(
        "--sample-size",
        type=int,
        default=3,
        help="Number of rows to sample from each table",
    )

    args = parser.parse_args()

    main(
        db_url=args.db_url,
        output_dir=args.output_dir,
        detect_relationships=args.detect_relationships,
        include_indexes=args.include_indexes,
        include_sample_data=args.include_sample_data,
        sample_size=args.sample_size,
    )
