"""
Cross-Database Query Federation Layer for TESH-Query.

Provides structured multi-database query planning, isolated subquery execution,
bounded result joining, schema disambiguation, source attribution, and deterministic
security policy enforcement across N named database connections.
"""

from __future__ import annotations

import concurrent.futures
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pandas as pd

from teshq.core.connection import DatabaseConnection, connection_manager as default_connection_manager
from teshq.core.dialect import SQLDialect, detect_dialect
from teshq.core.models import SQLQuery
from teshq.core.query import execute_sql_query
from teshq.core.sql_normalizer import normalize_sql
from teshq.core.sql_validator import validate_sql
from teshq.core.validation import ValidationError
from teshq.utils.logging import logger


def _apply_dialect_row_limit(sql: str, row_limit: int, db_url: str) -> str:
    """Append or inject a dialect-appropriate row limit if none is present."""
    clean_sql = (sql or "").strip().rstrip(";").strip()
    if not clean_sql or not row_limit or row_limit <= 0:
        return clean_sql or sql
    upper = clean_sql.upper()
    dialect = detect_dialect(db_url or "")
    if dialect == SQLDialect.MSSQL:
        if (
            re.search(r"\bTOP\s+\d+\b", upper)
            or re.search(r"\bFETCH\s+(?:FIRST|NEXT)\b", upper)
            or re.search(r"\bOFFSET\b", upper)
        ):
            return clean_sql
        return re.sub(r"(?i)^(\s*SELECT(?:\s+DISTINCT)?)\b", rf"\1 TOP {int(row_limit)}", clean_sql, count=1)
    if dialect == SQLDialect.ORACLE:
        if re.search(r"\bFETCH\s+(?:FIRST|NEXT)\b", upper) or re.search(r"\bROWNUM\b", upper):
            return clean_sql
        return f"{clean_sql} FETCH FIRST {int(row_limit)} ROWS ONLY"
    if re.search(r"\bLIMIT\b", upper) or re.search(r"\bFETCH\s+(?:FIRST|NEXT)\b", upper):
        return clean_sql
    return f"{clean_sql} LIMIT {int(row_limit)}"


def _normalize_join_key(val: Any) -> Optional[str]:
    """Canonicalize join keys so 42, 42.0, and Decimal('42.00') match while preserving NULLs."""
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(val, bool):
        return str(val).lower()
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return str(int(val)) if val.is_integer() else str(val)
    if isinstance(val, Decimal):
        if val == val.to_integral_value():
            return str(int(val))
        return str(val.normalize())
    return str(val).strip()


@dataclass
class SubquerySpec:
    """Specification for a bounded subquery targeted at a single named database."""

    database: str = ""
    sql: str = ""
    purpose: str = ""
    join_keys: List[str] = field(default_factory=list)
    parameters: Dict[str, Any] = field(default_factory=dict)
    row_limit: int = 5000
    connection_name: Optional[str] = None
    alias: str = ""

    def __post_init__(self):
        if not self.database and self.connection_name:
            self.database = self.connection_name
        elif not self.connection_name and self.database:
            self.connection_name = self.database

    def to_dict(self) -> Dict[str, Any]:
        return {
            "database": self.database,
            "sql": self.sql,
            "purpose": self.purpose,
            "join_keys": self.join_keys,
            "parameters": self.parameters,
            "row_limit": self.row_limit,
            "alias": self.alias,
        }


@dataclass
class CrossDatabasePlan:
    """Structured query plan orchestrating queries across multiple databases."""

    nl_query: str = ""
    subqueries: List[SubquerySpec] = field(default_factory=list)
    join_keys: List[str] = field(default_factory=list)
    join_type: str = "outer"  # "inner", "left", "outer", "concat"
    explanation: str = ""
    post_operations: Optional[Dict[str, Any]] = None
    plan_id: str = ""
    query_text: Optional[str] = None
    join_key: Optional[str] = None

    def __post_init__(self):
        if not self.nl_query and self.query_text:
            self.nl_query = self.query_text
        if self.join_key and not self.join_keys:
            self.join_keys = [self.join_key]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "nl_query": self.nl_query,
            "subqueries": [sq.to_dict() for sq in self.subqueries],
            "join_keys": self.join_keys,
            "join_type": self.join_type,
            "explanation": self.explanation,
            "plan_id": self.plan_id,
            "post_operations": self.post_operations or {},
        }


@dataclass
class SubqueryExecutionResult:
    """Execution telemetry and data for a single database subquery."""

    database: str = ""
    sql: str = ""
    rows: List[Dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    latency_ms: int = 0
    success: bool = True
    error: Optional[str] = None
    alias: str = ""
    connection_name: Optional[str] = None
    rows_returned: Optional[int] = None
    execution_time_ms: Optional[float] = None
    status: Optional[str] = None

    def __post_init__(self):
        if not self.database and self.connection_name:
            self.database = self.connection_name
        elif not self.connection_name and self.database:
            self.connection_name = self.database

        if self.rows_returned is not None and self.row_count == 0:
            self.row_count = self.rows_returned
        elif self.rows_returned is None:
            self.rows_returned = self.row_count

        if self.execution_time_ms is not None and self.latency_ms == 0:
            self.latency_ms = int(self.execution_time_ms)
        elif self.execution_time_ms is None:
            self.execution_time_ms = float(self.latency_ms)

        if not self.status:
            if self.error and "dry_run" in self.error:
                self.status = "dry_run"
            else:
                self.status = "success" if self.success else f"error: {self.error}"


class SubqueryResultsList(list):
    """List of SubqueryExecutionResult supporting connection name indexing."""

    def get(self, key: str, default=None):
        for item in self:
            if getattr(item, "database", None) == key or getattr(item, "connection_name", None) == key:
                return item
        return default

    def __getitem__(self, item):
        if isinstance(item, str):
            for obj in self:
                if getattr(obj, "database", None) == item or getattr(obj, "connection_name", None) == item:
                    return obj
            raise KeyError(f"No subquery result found for connection '{item}'")
        return super().__getitem__(item)


@dataclass
class CrossDatabaseResult:
    """Unified result of a cross-database query execution with source attribution."""

    nl_query: str
    plan: CrossDatabasePlan
    subquery_results: Any
    rows: List[Dict[str, Any]]
    dataframe: pd.DataFrame
    total_latency_ms: int
    source_attribution: Dict[str, List[str]]  # database -> list of column names
    success: bool
    partial_failure: bool = False
    error: Optional[str] = None
    dry_run: bool = False

    @property
    def plan_id(self) -> str:
        return getattr(self.plan, "plan_id", "") or "cross_db_plan"

    @property
    def status(self) -> str:
        if self.dry_run:
            return "dry_run"
        if self.partial_failure:
            return "partial_failure"
        return "success" if self.success else "error"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "nl_query": self.nl_query,
            "status": self.status,
            "success": self.success,
            "partial_failure": self.partial_failure,
            "error": self.error,
            "total_latency_ms": self.total_latency_ms,
            "row_count": len(self.rows),
            "source_attribution": self.source_attribution,
            "rows": self.rows,
        }


_BOILERPLATE_SKIP_KEYS: Set[str] = frozenset({
    "created_at", "updated_at", "deleted_at", "modified_at", "timestamp",
})


def _infer_shared_join_keys(selected_cols_by_db: Dict[str, List[str]]) -> List[str]:
    """Infer up to 2 high-signal shared join key columns appearing in >= 2 databases."""
    if len(selected_cols_by_db) < 2:
        return []

    col_db_counts: Dict[str, int] = {}
    canonical_name: Dict[str, str] = {}
    for _db, cols in selected_cols_by_db.items():
        seen_in_db: Set[str] = set()
        for col in cols:
            low = col.lower()
            if not low or low in _BOILERPLATE_SKIP_KEYS or low in seen_in_db:
                continue
            seen_in_db.add(low)
            col_db_counts[low] = col_db_counts.get(low, 0) + 1
            canonical_name.setdefault(low, col)

    shared = [name for name, cnt in col_db_counts.items() if cnt >= 2]
    if not shared:
        return []

    def _priority(key: str) -> Tuple[int, str]:
        if key.endswith("_id"):
            return (0, key)
        if key in ("email", "sku", "code", "month", "fiscal_month", "date", "region", "country"):
            return (1, key)
        if key != "id":
            return (2, key)
        return (3, key)

    shared.sort(key=_priority)
    return [canonical_name[k] for k in shared[:2]]


def _build_federated_subquery_prompt(
    nl_query: str,
    db_name: str,
    dialect: Any,
    all_dbs: List[str],
    join_keys: List[str],
) -> str:
    """Create a scoped single-database subquery instruction for federated synthesis."""
    other_dbs = ", ".join(d for d in all_dbs if d != db_name)
    join_hint = (
        f" Include join key column(s) ({', '.join(join_keys)}) so rows can merge cleanly."
        if join_keys
        else ""
    )
    return (
        f"Federated cross-database task across [{', '.join(all_dbs)}]. "
        f"Write ONLY the read-only {dialect} SQL subquery targeting database '{db_name}' "
        f"(ignore tables belonging only to other databases: {other_dbs}).{join_hint} "
        f"Original question: {nl_query}"
    )


class CrossDatabaseOrchestrator:
    """
    Orchestrates cross-database querying across N named connections.
    """

    DEFAULT_ROW_LIMIT = 5000
    MAX_ROW_LIMIT = 20000
    MAX_COMBINED_ROWS = 50000

    def __init__(
        self,
        manager: Optional[Any] = None,
        max_rows_per_subquery: int = DEFAULT_ROW_LIMIT,
        connection_manager: Optional[Any] = None,
    ):
        self.connection_manager = manager or connection_manager or default_connection_manager
        self.default_row_limit = max_rows_per_subquery

    def plan_query(
        self,
        nl_query: str,
        target_connections: Optional[List[str]] = None,
        predefined_subqueries: Optional[List[SubquerySpec]] = None,
        join_keys: Optional[List[str]] = None,
        join_type: str = "outer",
        explanation: str = "",
    ) -> CrossDatabasePlan:
        """
        Build a validated CrossDatabasePlan.

        Accepts explicit subqueries or infers them from candidate connection schemas.
        """
        available_names = (
            list(self.connection_manager._connections.keys())
            if hasattr(self.connection_manager, "_connections")
            else []
        )
        if not available_names and hasattr(self.connection_manager, "list_connections"):
            conns = self.connection_manager.list_connections()
            if isinstance(conns, dict):
                available_names = list(conns.keys())
            else:
                available_names = [
                    c.get("name") if isinstance(c, dict) else getattr(c, "name", str(c))
                    for c in conns
                ]

        if not available_names:
            raise KeyError("No database connections are registered in ConnectionManager.")

        conns_to_use = target_connections or available_names
        for c in conns_to_use:
            if c not in available_names:
                raise KeyError(f"Target connection '{c}' not found. Available: {available_names}")

        if predefined_subqueries:
            subqueries = predefined_subqueries
        else:
            subqueries = []
            for c in conns_to_use:
                subqueries.append(
                    SubquerySpec(
                        database=c,
                        sql="",
                        purpose=f"Query {c}",
                        join_keys=join_keys or [],
                        row_limit=self.DEFAULT_ROW_LIMIT,
                    )
                )

        return CrossDatabasePlan(
            nl_query=nl_query,
            subqueries=subqueries,
            join_keys=join_keys or [],
            join_type=join_type,
            explanation=explanation or f"Cross-database plan across: {', '.join(conns_to_use)}",
        )

    def synthesize_plan(
        self,
        nl_query: str,
        engine: Any,
        target_connections: Optional[List[str]] = None,
        join_keys: Optional[List[str]] = None,
        join_type: str = "outer",
        full_schema: bool = False,
        on_progress: Optional[Callable[[int, str, Optional[str]], None]] = None,
    ) -> CrossDatabasePlan:
        """Synthesize dialect-aware read-only SQL subqueries across N named connections."""
        from teshq.core.retriever import SchemaRetriever

        base_plan = self.plan_query(
            nl_query=nl_query,
            target_connections=target_connections,
            join_keys=join_keys,
            join_type=join_type,
        )
        conns_to_use = [sq.database for sq in base_plan.subqueries]
        graphs: Dict[str, Any] = {}
        schemas_str: Dict[str, str] = {}
        selected_cols_by_db: Dict[str, List[str]] = {}

        for idx, db_name in enumerate(conns_to_use, 1):
            if on_progress:
                on_progress(1, f"Inspecting schema ({idx}/{len(conns_to_use)})", db_name)
            conn = self.connection_manager.get_named_connection(db_name)
            graph = engine._get_schema_graph_for_connection(db_name, conn.db_url)
            graphs[db_name] = graph
            tables = (
                graph.get_all_tables()
                if full_schema
                else (SchemaRetriever(graph).retrieve(nl_query, top_k=8) or graph.get_all_tables()[:8])
            )
            schemas_str[db_name] = (
                graph.compressed_schema_within_budget(tables, 2500)
                if getattr(engine, "_provider", None) == "local"
                else graph.compressed_schema(tables)
            )
            selected_cols_by_db[db_name] = [
                col.get("name", "")
                for tbl in tables
                for col in graph.get_columns_for_table(tbl)
                if isinstance(col, dict) and col.get("name")
            ]

        effective_join_keys = list(join_keys) if join_keys else _infer_shared_join_keys(selected_cols_by_db)
        subqueries: List[SubquerySpec] = []
        for idx, db_name in enumerate(conns_to_use, 1):
            if on_progress:
                on_progress(3, f"Synthesizing subquery ({idx}/{len(conns_to_use)})", db_name)
            conn = self.connection_manager.get_named_connection(db_name)
            client = engine._get_llm_client_for_connection(conn.dialect, conn.db_url)
            scoped_prompt = _build_federated_subquery_prompt(
                nl_query, db_name, conn.dialect, conns_to_use, effective_join_keys
            )
            sub_plan = client.generate_plan(scoped_prompt, schemas_str[db_name])
            sql_res: SQLQuery = engine._generate_with_rate_limit_backoff(
                client, scoped_prompt, schemas_str[db_name], sub_plan
            )
            sql_text = normalize_sql(sql_res.query)
            validate_sql(sql_text, dialect=str(conn.dialect))
            subqueries.append(
                SubquerySpec(
                    database=db_name,
                    sql=sql_text,
                    purpose=f"Subquery for {db_name} ({conn.dialect})",
                    join_keys=effective_join_keys,
                    parameters=sql_res.parameters or {},
                    row_limit=self.default_row_limit,
                )
            )

        return CrossDatabasePlan(
            nl_query=nl_query,
            subqueries=subqueries,
            join_keys=effective_join_keys,
            join_type=join_type,
            explanation=f"Synthesized cross-database plan across: {', '.join(conns_to_use)}",
        )

    def validate_plan(self, plan: CrossDatabasePlan) -> Tuple[bool, List[str]]:
        """
        Validate all subqueries in the plan independently against target dialects.

        Ensures AST safety, read-only guarantees, parameter binding, and bounded limits.
        """
        errors: List[str] = []
        if not plan.subqueries:
            errors.append("Cross-database plan must contain at least one subquery.")
            return False, errors

        for sq in plan.subqueries:
            if not sq.sql or not sq.sql.strip():
                errors.append(f"Subquery for database '{sq.database}' has empty SQL.")
                continue

            dialect = "sqlite"
            try:
                conn = self.connection_manager.get_named_connection(sq.database)
                dialect = conn.dialect
            except Exception:
                pass

            try:
                validate_sql(sq.sql, dialect=dialect)
                if not SQLQuery(query=sq.sql).is_read_only():
                    errors.append(f"Subquery for '{sq.database}' must be a read-only SELECT/WITH query.")
            except Exception as e:
                errors.append(f"Subquery validation failed on '{sq.database}': {e}")

            if sq.row_limit is not None and sq.row_limit > self.MAX_ROW_LIMIT:
                errors.append(
                    f"Subquery for '{sq.database}' requested {sq.row_limit} rows, "
                    f"exceeding max allowed limit of {self.MAX_ROW_LIMIT}."
                )

        return (len(errors) == 0), errors

    def _build_dry_run_result(self, plan: CrossDatabasePlan, t0: float) -> CrossDatabaseResult:
        """Build a dry-run CrossDatabaseResult without executing subqueries."""
        subquery_results = SubqueryResultsList(
            SubqueryExecutionResult(
                database=sq.database,
                sql=normalize_sql(sq.sql),
                rows=[],
                row_count=0,
                latency_ms=0,
                success=True,
                error="dry_run",
                alias=sq.alias,
            )
            for sq in plan.subqueries
        )
        return CrossDatabaseResult(
            nl_query=plan.nl_query,
            plan=plan,
            subquery_results=subquery_results,
            rows=[],
            dataframe=pd.DataFrame(),
            total_latency_ms=int((time.time() - t0) * 1000),
            source_attribution={},
            success=True,
            dry_run=True,
        )

    def _execute_single_subquery(
        self,
        sq: SubquerySpec,
    ) -> Tuple[SubqueryExecutionResult, Optional[pd.DataFrame], Optional[str]]:
        """Execute a single database subquery and wrap its DataFrame result."""
        sq_t0 = time.time()
        normalized_sql = normalize_sql(sq.sql).rstrip(";").strip()
        effective_limit = (
            min(sq.row_limit, self.default_row_limit) if sq.row_limit is not None else self.default_row_limit
        )
        try:
            conn: DatabaseConnection = self.connection_manager.get_named_connection(sq.database)
            normalized_sql = _apply_dialect_row_limit(normalized_sql, effective_limit, conn.db_url)
            rows = execute_sql_query(
                db_url=conn.db_url,
                query=normalized_sql,
                parameters=sq.parameters,
                engine_name=sq.database,
            )
            if effective_limit and len(rows) > effective_limit:
                rows = rows[:effective_limit]
            sub_res = SubqueryExecutionResult(
                database=sq.database,
                sql=normalized_sql,
                rows=rows,
                row_count=len(rows),
                latency_ms=int((time.time() - sq_t0) * 1000),
                success=True,
                alias=sq.alias,
            )
            return sub_res, pd.DataFrame(rows), None
        except Exception as exc:
            logger.error("Cross-database subquery failed", database=sq.database, error=str(exc))
            sub_res = SubqueryExecutionResult(
                database=sq.database,
                sql=normalized_sql,
                rows=[],
                row_count=0,
                latency_ms=int((time.time() - sq_t0) * 1000),
                success=False,
                error=str(exc),
                alias=sq.alias,
            )
            return sub_res, None, str(exc)

    def _run_subqueries(
        self, subqueries: List[SubquerySpec]
    ) -> List[Tuple[SubqueryExecutionResult, Optional[pd.DataFrame], Optional[str]]]:
        """Run subqueries sequentially (<=1) or concurrently across named connections."""
        if len(subqueries) <= 1:
            return [self._execute_single_subquery(sq) for sq in subqueries]
        max_workers = min(len(subqueries), 8)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(self._execute_single_subquery, sq) for sq in subqueries]
            return [f.result() for f in futures]

    def execute_plan(
        self,
        plan: CrossDatabasePlan,
        dry_run: bool = False,
        allow_partial_failures: bool = True,
    ) -> CrossDatabaseResult:
        """Execute subqueries and combine their intermediate results in memory."""
        t0 = time.time()
        is_valid, validation_errors = self.validate_plan(plan)
        if not is_valid and not dry_run:
            raise ValidationError(f"Plan validation failed: {'; '.join(validation_errors)}")
        if dry_run:
            return self._build_dry_run_result(plan, t0)

        subquery_results = SubqueryResultsList()
        source_dfs: Dict[str, pd.DataFrame] = {}
        failed_sources: List[str] = []

        for sq, (sub_res, df, err) in zip(plan.subqueries, self._run_subqueries(plan.subqueries)):
            subquery_results.append(sub_res)
            if err is not None:
                failed_sources.append(sq.database)
                if not allow_partial_failures:
                    return CrossDatabaseResult(
                        nl_query=plan.nl_query,
                        plan=plan,
                        subquery_results=subquery_results,
                        rows=[],
                        dataframe=pd.DataFrame(),
                        total_latency_ms=int((time.time() - t0) * 1000),
                        source_attribution={},
                        success=False,
                        error=f"Subquery for database '{sq.database}' failed: {err}",
                    )
            elif df is not None:
                source_dfs[sq.database] = df

        if len(failed_sources) == len(plan.subqueries):
            err_msg = "; ".join(f"{s.database}: {s.error}" for s in subquery_results if s.error)
            return CrossDatabaseResult(
                nl_query=plan.nl_query,
                plan=plan,
                subquery_results=subquery_results,
                rows=[],
                dataframe=pd.DataFrame(),
                total_latency_ms=int((time.time() - t0) * 1000),
                source_attribution={},
                success=False,
                partial_failure=False,
                error=f"All cross-database subqueries failed: {err_msg}",
            )

        combined_df, source_attribution = self._combine_result_sets(
            source_dfs=source_dfs,
            join_keys=plan.join_keys,
            join_type=plan.join_type,
        )
        combined_rows = combined_df.replace({pd.NA: None, float("nan"): None}).to_dict(orient="records")
        has_partial_failure = len(failed_sources) > 0
        return CrossDatabaseResult(
            nl_query=plan.nl_query,
            plan=plan,
            subquery_results=subquery_results,
            rows=combined_rows,
            dataframe=combined_df,
            total_latency_ms=int((time.time() - t0) * 1000),
            source_attribution=source_attribution,
            success=True,
            partial_failure=has_partial_failure,
            error=f"Partial failure on sources: {', '.join(failed_sources)}" if has_partial_failure else None,
        )

    @staticmethod
    def _normalize_source_dfs(source_dfs: Any) -> Tuple[Dict[str, pd.DataFrame], bool]:
        """Coerce subquery result lists or dicts into ``({source_name: DataFrame}, was_list)``."""
        if not isinstance(source_dfs, (list, tuple)):
            return source_dfs, False
        dfs: Dict[str, pd.DataFrame] = {}
        for item in source_dfs:
            db_name = getattr(item, "connection_name", None) or getattr(item, "database", "source")
            dfs[db_name] = pd.DataFrame(getattr(item, "rows", []))
        return dfs, True

    @staticmethod
    def _prepare_source_df(
        db_name: str,
        df: pd.DataFrame,
        join_keys: List[str],
    ) -> Tuple[pd.DataFrame, List[str]]:
        """Normalize join-key casing/values and disambiguate non-key columns per source."""
        if df.empty and df.columns.empty:
            return df.copy(), []
        clean = df.copy()
        new_columns = {}
        for col in clean.columns:
            matched_key = next((k for k in join_keys if k.lower() == str(col).lower()), None)
            if matched_key:
                new_columns[col] = matched_key
                if not clean.empty:
                    clean[col] = clean[col].map(_normalize_join_key)
            else:
                new_columns[col] = f"{db_name}_{col}"
        clean = clean.rename(columns=new_columns)
        return clean, [new_columns[c] for c in df.columns]

    def _merge_prepared_dfs(
        self,
        cleaned_dfs: Dict[str, pd.DataFrame],
        join_keys: List[str],
        pd_how: str,
    ) -> pd.DataFrame:
        """Merge prepared per-source DataFrames with row-count safety capping."""
        merged_df: Optional[pd.DataFrame] = None
        max_combined = getattr(self, "MAX_COMBINED_ROWS", 50000)
        for df in cleaned_dfs.values():
            if merged_df is None:
                merged_df = df
                continue
            common_keys = [k for k in join_keys if k in merged_df.columns and k in df.columns]
            if common_keys:
                merged_df = pd.merge(merged_df, df, on=common_keys, how=pd_how)
            else:
                merged_df = pd.concat([merged_df.reset_index(drop=True), df.reset_index(drop=True)], axis=1)
            if len(merged_df) > max_combined:
                logger.warning(
                    "Cross-database join result exceeded memory threshold; capped to prevent OOM",
                    row_count=len(merged_df),
                    max_allowed=max_combined,
                )
                merged_df = merged_df.iloc[:max_combined]
        return merged_df if merged_df is not None else pd.DataFrame()

    def _combine_result_sets(
        self,
        source_dfs: Any,
        join_keys: Optional[List[str]] = None,
        join_key: Optional[str] = None,
        join_type: str = "outer",
    ) -> Tuple[Any, Dict[str, List[str]]]:
        """
        Merge/join multiple intermediate DataFrames on common join keys.

        Disambiguates non-join columns with source prefixes, coerces key types,
        and builds column-level source attribution metadata.
        """
        attribution: Dict[str, List[str]] = {}
        resolved_keys = [join_key] if (join_key and not join_keys) else (join_keys or [])
        normalized_dfs, is_subquery_results = self._normalize_source_dfs(source_dfs)

        if not normalized_dfs:
            return ([] if is_subquery_results else pd.DataFrame()), attribution

        if len(normalized_dfs) == 1:
            db_name, df = next(iter(normalized_dfs.items()))
            cleaned = df.replace({pd.NA: None, float("nan"): None})
            attribution[db_name] = list(cleaned.columns)
            return (cleaned.to_dict(orient="records") if is_subquery_results else cleaned), attribution

        cleaned_dfs: Dict[str, pd.DataFrame] = {}
        for db_name, df in normalized_dfs.items():
            clean_df, attributed_cols = self._prepare_source_df(db_name, df, resolved_keys)
            cleaned_dfs[db_name] = clean_df
            attribution[db_name] = attributed_cols

        pd_how = "outer" if join_type in ("outer", "full") else ("inner" if join_type == "inner" else "left")
        final_df = self._merge_prepared_dfs(cleaned_dfs, resolved_keys, pd_how)
        final_df = final_df.replace({pd.NA: None, float("nan"): None})
        if is_subquery_results:
            return final_df.to_dict(orient="records"), attribution
        return final_df, attribution
