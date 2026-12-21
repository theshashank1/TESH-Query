"""
TeshEngine — Main AI SQL Compiler Orchestrator for TESH-Query v2.

Wires together schema loading, pruning, two-stage LLM generation,
validation, normalization, execution, and telemetry.
"""

import atexit
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import weakref

from teshq.core.exceptions import (
    LLMRateLimitError,
    SchemaIntrospectionError,
    SelfHealingExhaustedError,
    SQLGenerationError,
    TeshqConfigurationError,
    classify_llm_error,
)

from teshq.core.introspect import introspect_db
from teshq.core.models import QueryPlan, SQLQuery
from teshq.core.planner import QueryPlanner, build_planner
from teshq.core.query import execute_sql_query
from teshq.core.schema_graph import SchemaGraph
from teshq.core.retriever import SchemaRetriever
from teshq.core.sql_gen import SQLGenerator, build_sql_generator
from teshq.core.sql_normalizer import normalize_sql
from teshq.core.sql_validator import validate_sql
from teshq.core.token_counter import DEFAULT_TOKEN_THRESHOLD, exceeds_threshold
from teshq.telemetry.events import track_query_event
from teshq.config import paths as _config_paths
from teshq.config.loader import get_database_url, get_llm_config
from teshq.config.paths import SCHEMA_DIR
from teshq.utils.logging import logger
from teshq.core.retry import RetryConfig, calculate_delay, is_retryable
from teshq.core.validation import ValidationError
from teshq.core.inference import InferenceRuntime, InferenceConfig
from teshq.core.llm_client import LLMClient

_INITIAL_SCHEMA_DIR = SCHEMA_DIR


def _active_schema_dir() -> Path:
    """Resolve schema directory dynamically while honoring module or paths monkeypatches."""
    return SCHEMA_DIR if SCHEMA_DIR != _INITIAL_SCHEMA_DIR else _config_paths.SCHEMA_DIR


def _local_db_file_mtime(db_url: str) -> Optional[float]:
    """Return filesystem mtime for file-backed SQLite/DuckDB URLs, or None."""
    if not db_url or ":///" not in db_url:
        return None
    scheme, rest = db_url.split(":///", 1)
    backend = scheme.split("+", 1)[0].lower()
    if backend not in ("sqlite", "duckdb"):
        return None
    raw_path = rest.split("?", 1)[0]
    if not raw_path or raw_path == ":memory:":
        return None
    try:
        return os.path.getmtime(raw_path)
    except OSError:
        return None


@dataclass
class QueryResult:
    """Result of a TeshEngine query execution."""

    nl_query: str
    plan: Optional[QueryPlan]
    sql: str
    parameters: Dict[str, Any]
    rows: List[Dict[str, Any]]
    dry_run: bool
    plan_latency_ms: int
    sql_latency_ms: int
    exec_latency_ms: int
    schema_preview: str = ""
    error: Optional[str] = None
    success: bool = True
    total_tokens: int = 0
    cost_estimate_usd: float = 0.0


class TeshEngine:
    """
    Deterministic AI SQL Compiler.

    Supports Google Gemini, Azure OpenAI, and local in-process GGUF models.
    Provider is determined by the current application configuration
    (``LLM_PROVIDER`` env var or ``~/.teshq/config.yaml``).

    Flow:
      query()
        → load SchemaGraph (introspect or cached)
        → prune schema (budget-aware for local mode)
        → generate QueryPlan (stage 1 - bypassed for local mode)
        → generate SQLQuery (stage 2)
        → validate SQL
        → normalize SQL
        → execute (unless dry_run)
        → track telemetry
        → return QueryResult
    """

    @staticmethod
    def _extract_engine_url(engine: Any) -> str:
        """Render a SQLAlchemy/custom engine URL safely without masking credentials."""
        if not hasattr(engine, "url"):
            return str(engine)
        try:
            return engine.url.render_as_string(hide_password=False)
        except Exception:
            return str(engine.url)

    def _resolve_initial_db_target(
        self,
        db_url: Optional[str],
        engine: Optional[Any],
        connection_name: Optional[str],
    ) -> Tuple[str, Optional[str]]:
        """Resolve the primary database URL and optional named connection."""
        from teshq.core.connection import connection_manager

        resolved_url: Optional[str] = None
        resolved_conn = connection_name
        if engine is not None and not db_url:
            resolved_url = self._extract_engine_url(engine)
        elif db_url:
            resolved_url = db_url
        elif connection_name:
            try:
                resolved_url = connection_manager.get_named_connection(connection_name).db_url
            except Exception:
                resolved_url = get_database_url()
        else:
            resolved_url = get_database_url()

        if not resolved_url:
            try:
                def_conn = connection_manager.get_named_connection(None)
                resolved_url = def_conn.db_url
                resolved_conn = def_conn.name
            except Exception:
                pass

        if not resolved_url:
            raise TeshqConfigurationError(
                "Database URL is not configured",
                detail="Set DATABASE_URL via 'teshq config --db' or pass db_url / engine / connection directly.",
            )
        return resolved_url, resolved_conn

    @staticmethod
    def _resolve_local_model_path(configured_path: Optional[str]) -> Optional[str]:
        """Return configured local GGUF model path or auto-detect in ~/.teshq/models."""
        if configured_path:
            return configured_path
        models_dir = Path.home() / ".teshq" / "models"
        if not models_dir.exists():
            return None
        ggufs = sorted(models_dir.glob("*.gguf"))
        return str(ggufs[0]) if ggufs else None

    def __init__(
        self,
        db_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        provider: Optional[str] = None,
        # Azure-specific overrides
        azure_endpoint: Optional[str] = None,
        azure_deployment: Optional[str] = None,
        azure_api_version: Optional[str] = None,
        # Bring-Your-Own-Engine & Business Context
        engine: Optional[Any] = None,
        business_context: Optional[Any] = None,
        # Named connection override
        connection_name: Optional[str] = None,
    ):
        cfg = get_llm_config()
        self._custom_engine = engine
        self._db_url, self._connection_name = self._resolve_initial_db_target(db_url, engine, connection_name)

        if self._custom_engine is not None:
            from teshq.core.connection import connection_manager
            from teshq.core.readonly import enforce_engine_readonly

            enforce_engine_readonly(self._custom_engine, self._db_url)
            reg_name = self._connection_name or "default"
            connection_manager._engines[f"{reg_name}:{self._db_url}"] = self._custom_engine

        self._business_context = business_context
        from teshq.core.dialect import detect_dialect
        self._dialect = detect_dialect(self._db_url)

        self._provider = provider or cfg["provider"]
        self._api_key = api_key or cfg.get("api_key")
        self._model_name = model_name or cfg.get("model_name")
        self._azure_endpoint = azure_endpoint or cfg.get("azure_endpoint")
        self._azure_deployment = azure_deployment or cfg.get("azure_deployment")
        self._azure_api_version = azure_api_version or cfg.get("azure_api_version")

        self._local_model_path = self._resolve_local_model_path(cfg.get("model_path"))
        self._local_n_gpu_layers = cfg.get("n_gpu_layers", -1)
        self._local_n_ctx = cfg.get("n_ctx", 4096)
        self._local_n_threads = cfg.get("n_threads", 0)

        self._planner: Optional[QueryPlanner] = None
        self._sql_gen: Optional[SQLGenerator] = None
        self._local_runtime: Optional[InferenceRuntime] = None
        self._llm_client: Optional[LLMClient] = None
        self._schema_graph: Optional[SchemaGraph] = None
        self._schema_graphs: Dict[str, SchemaGraph] = {}
        self._retrievers: Dict[str, SchemaRetriever] = {}
        self._sql_gens: Dict[str, SQLGenerator] = {}
        self._local_clients: Dict[str, LLMClient] = {}

        # Stored during query() so _execute_with_retry can access them
        self._last_nl_query: Optional[str] = None
        self._last_schema_str: Optional[str] = None
        self._last_plan = None

        # Unload local runtime on process shutdown without pinning dead TeshEngine instances
        weak_self = weakref.ref(self)

        def _cleanup_weak() -> None:
            inst = weak_self()
            if inst is not None:
                inst._cleanup_local_runtime()

        atexit.register(_cleanup_weak)

    @property
    def db_url(self) -> Optional[str]:
        """Return the active database connection URL."""
        return self._db_url

    def _cleanup_local_runtime(self) -> None:
        """Unload local runtime on process shutdown."""
        if self._local_runtime:
            self._local_runtime.unload()
            self._local_runtime = None

    def close(self) -> None:
        """Release cached LLM clients, schema graphs, retrievers, and local runtime."""
        self._cleanup_local_runtime()
        self._local_clients.clear()
        self._sql_gens.clear()
        self._schema_graphs.clear()
        self._retrievers.clear()

    def __enter__(self) -> "TeshEngine":
        """Enter context manager for deterministic lifecycle cleanup."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        """Clean up runtime resources when leaving context manager."""
        self.close()
        return False

    # ------------------------------------------------------------------
    # Lazy initialisation helpers
    # ------------------------------------------------------------------

    def _llm_kwargs(self) -> Dict[str, Any]:
        """Collect Azure-specific keyword arguments (empty for Google)."""
        if self._provider == "azure":
            return {
                "azure_endpoint": self._azure_endpoint,
                "azure_deployment": self._azure_deployment,
                "azure_api_version": self._azure_api_version,
            }
        return {}

    def _get_planner(self) -> QueryPlanner:
        if self._planner is None:
            self._planner = build_planner(
                api_key=self._api_key,
                model_name=self._model_name,
                provider=self._provider,
                **self._llm_kwargs(),
            )
        return self._planner

    def _get_sql_gen(self) -> SQLGenerator:
        if self._sql_gen is None:
            self._sql_gen = build_sql_generator(
                api_key=self._api_key,
                model_name=self._model_name,
                provider=self._provider,
                dialect=self._dialect,
                db_url=self._db_url,
                **self._llm_kwargs(),
            )
        return self._sql_gen

    def _get_sql_gen_for_connection(self, dialect: str, db_url: str) -> SQLGenerator:
        """Get or build a cached SQLGenerator for a specific dialect and URL."""
        key = f"{dialect}:{db_url}"
        if key not in self._sql_gens:
            self._sql_gens[key] = build_sql_generator(
                api_key=self._api_key,
                model_name=self._model_name,
                provider=self._provider,
                dialect=dialect,
                db_url=db_url,
                **self._llm_kwargs(),
            )
        return self._sql_gens[key]

    def _get_llm_client_for_connection(self, dialect: Any, db_url: str) -> LLMClient:
        """Return an LLM client configured for a specific connection's dialect and DB URL."""
        if db_url == self._db_url:
            return self._get_llm_client()
        if self._provider == "local":
            key = f"{dialect}:{db_url}"
            if key not in self._local_clients:
                from teshq.core.llm_client import LocalLLMClient

                if self._local_runtime is None:
                    self._local_runtime = InferenceRuntime()
                config = InferenceConfig(
                    model_path=self._local_model_path,
                    n_ctx=self._local_n_ctx,
                    n_gpu_layers=self._local_n_gpu_layers,
                    n_threads=self._local_n_threads,
                )
                self._local_clients[key] = LocalLLMClient(self._local_runtime, config, db_url=db_url)
            return self._local_clients[key]

        from teshq.core.llm_client import CloudLLMClient
        return CloudLLMClient(self._get_planner(), self._get_sql_gen_for_connection(dialect, db_url))

    def _get_llm_client(self) -> LLMClient:
        """Return the unified LLM client interface."""
        if self._llm_client is None:
            from teshq.core.llm_client import CloudLLMClient, LocalLLMClient
            if self._provider == "local":
                if self._local_runtime is None:
                    self._local_runtime = InferenceRuntime()
                config = InferenceConfig(
                    model_path=self._local_model_path,
                    n_ctx=self._local_n_ctx,
                    n_gpu_layers=self._local_n_gpu_layers,
                    n_threads=self._local_n_threads,
                )
                self._llm_client = LocalLLMClient(self._local_runtime, config, db_url=self._db_url)
            else:
                self._llm_client = CloudLLMClient(self._get_planner(), self._get_sql_gen())
        return self._llm_client

    def _get_schema_graph(self) -> SchemaGraph:
        """Load and cache the SchemaGraph from the live database or disk cache."""
        conn_name = self._connection_name or "default"
        return self._get_schema_graph_for_connection(conn_name, self._db_url)

    @staticmethod
    def _is_fresh_schema_cache(candidate: Path, db_mtime: Optional[float]) -> Optional[Dict[str, Any]]:
        """Return cached schema dict if valid, fresh, non-empty, and newer than local DB."""
        if not candidate.exists():
            return None
        cache_mtime = os.path.getmtime(candidate)
        if time.time() - cache_mtime >= 86400:
            return None
        if db_mtime is not None and db_mtime > cache_mtime:
            return None
        try:
            with open(candidate, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:
            logger.warning("Failed to load schema cache, falling back to introspection", error=str(exc))
            return None
        return payload if isinstance(payload, dict) and payload.get("tables") else None

    @staticmethod
    def _load_schema_cache_candidates(conn_name: str, db_url: str) -> Tuple[Path, Optional[Dict[str, Any]]]:
        """Compute schema cache path and load a fresh (<24h) cached payload if available."""
        schema_dir = _active_schema_dir()
        db_hash = hashlib.md5(db_url.encode()).hexdigest()
        cache_file = schema_dir / f"schema_cache_{conn_name}_{db_hash}.json"
        legacy_cache_file = schema_dir / f"schema_cache_{db_hash}.json"
        db_mtime = _local_db_file_mtime(db_url)

        for candidate in (cache_file, legacy_cache_file if conn_name == "default" else None):
            if not candidate:
                continue
            cached = TeshEngine._is_fresh_schema_cache(candidate, db_mtime)
            if cached is not None:
                logger.debug("Loading schema from disk cache", cache_file=str(candidate))
                return cache_file, cached
        return cache_file, None

    @staticmethod
    def _write_schema_cache_file(cache_file: Path, schema_info: Dict[str, Any]) -> None:
        """Persist introspected schema JSON atomically with restricted file permissions."""
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            temp_cache_file = cache_file.with_name(f".{cache_file.name}.tmp.{os.getpid()}")
            with open(temp_cache_file, "w", encoding="utf-8") as fh:
                json.dump(schema_info, fh)
            try:
                os.chmod(temp_cache_file, 0o600)
            except Exception:
                pass
            os.replace(temp_cache_file, cache_file)
            logger.debug("Schema cached to disk", cache_file=str(cache_file))
        except Exception as exc:
            logger.warning("Failed to write schema cache", error=str(exc))

    def _get_schema_graph_for_connection(self, conn_name: str, db_url: str) -> SchemaGraph:
        """Load and cache the SchemaGraph for a specific named connection."""
        cache_key = f"{conn_name}:{db_url}"
        if cache_key in self._schema_graphs:
            return self._schema_graphs[cache_key]

        cache_file, cached_info = self._load_schema_cache_candidates(conn_name, db_url)
        if cached_info is not None:
            graph = SchemaGraph.from_introspected(cached_info)
            self._schema_graphs[cache_key] = graph
            return graph

        logger.info("Loading schema from database…", connection=conn_name)
        try:
            schema_info = introspect_db(db_url=db_url)
        except Exception as exc:
            raise SchemaIntrospectionError(
                f"Failed to introspect database schema for connection '{conn_name}'",
                detail=str(exc),
            ) from exc

        if schema_info.get("tables"):
            self._write_schema_cache_file(cache_file, schema_info)
        graph = SchemaGraph.from_introspected(schema_info)
        self._schema_graphs[cache_key] = graph
        return graph

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _resolve_query_target(self, connection: Optional[str]) -> Tuple[str, Any, str]:
        """Resolve ``(db_url, dialect, connection_name)`` for an individual query call."""
        if not connection:
            return self._db_url, self._dialect, (self._connection_name or "default")
        from teshq.core.connection import connection_manager

        active_conn = connection_manager.get_named_connection(connection)
        return active_conn.db_url, active_conn.dialect, connection

    def _build_effective_query(self, nl_query: str, context: Optional[str]) -> str:
        """Prepend business glossary and per-query context to ``nl_query`` when configured."""
        combined_context_parts: List[str] = []
        business_context = getattr(self, "_business_context", None)
        if business_context:
            if isinstance(business_context, dict):
                ctx_items = [f"{k}: {v}" for k, v in business_context.items()]
                combined_context_parts.append("Business Rules / Glossary:\n" + "\n".join(ctx_items))
            else:
                combined_context_parts.append(f"Business Rules:\n{business_context}")
        if context:
            combined_context_parts.append(f"Query Context:\n{context}")
        if not combined_context_parts:
            return nl_query
        return "\n\n".join(combined_context_parts) + f"\n\nRequest: {nl_query}"

    def _select_schema_context(
        self,
        graph: SchemaGraph,
        active_conn_name: str,
        current_db_url: str,
        effective_query: str,
        schema_graph: Optional[SchemaGraph],
        full_schema: bool,
    ) -> Tuple[str, List[str]]:
        """Retrieve relevant schema tables and render a token-budgeted schema string."""
        retriever_key = f"{active_conn_name}:{current_db_url}"
        if schema_graph is not None:
            retriever = SchemaRetriever(schema_graph)
        elif retriever_key in self._retrievers:
            retriever = self._retrievers[retriever_key]
        else:
            retriever = SchemaRetriever(graph)
            self._retrievers[retriever_key] = retriever

        if full_schema:
            relevant_tables = graph.get_all_tables()
            schema_str = (
                graph.compressed_schema_within_budget(relevant_tables, 2500)
                if self._provider == "local"
                else graph.compressed_schema(relevant_tables)
            )
            return schema_str, relevant_tables

        if self._provider == "local":
            budget_tokens = 2500
            relevant_tables = retriever.retrieve(effective_query, top_k=10, budget_tokens=budget_tokens)
            return graph.compressed_schema_within_budget(relevant_tables, budget_tokens), relevant_tables

        relevant_tables = retriever.retrieve(effective_query, top_k=10)
        schema_str = graph.compressed_schema(relevant_tables)
        if exceeds_threshold(schema_str, DEFAULT_TOKEN_THRESHOLD) and len(relevant_tables) > 1:
            keep = max(1, int(len(relevant_tables) * 0.6))
            relevant_tables = relevant_tables[:keep]
            schema_str = graph.compressed_schema(relevant_tables)
        return schema_str, relevant_tables

    @staticmethod
    def _emit_query_event(
        event_callback: Optional[Callable[[Any], None]],
        evt_type: str,
        stage: str,
        message: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Emit a structured QueryEvent cleanly without failing query execution."""
        if not event_callback:
            return
        try:
            from teshq.events import EventType, QueryEvent
            evt_enum = EventType(evt_type) if evt_type in EventType._value2member_map_ else evt_type
            event_callback(QueryEvent(event_type=evt_enum, stage=stage, message=message, data=data))
        except Exception:
            pass

    @staticmethod
    def _notify_progress(
        step: int,
        name: str,
        detail: Optional[str],
        cancellation_token: Optional[Any],
        on_progress: Optional[Callable[[int, str, Optional[str]], None]],
        event_callback: Optional[Callable[[Any], None]],
    ) -> None:
        """Check cancellation and invoke progress + structured stage-started callbacks."""
        if cancellation_token:
            cancellation_token.check_cancelled()
        if on_progress:
            try:
                on_progress(step, name, detail)
            except Exception:
                pass
        stage_names = ["parsing", "schema", "table_selection", "sql_gen", "validation", "execution"]
        stage_str = stage_names[step] if step < len(stage_names) else "general"
        TeshEngine._emit_query_event(event_callback, "stage_started", stage=stage_str, message=name, data={"detail": detail})

    @staticmethod
    def _create_token_tracker() -> Any:
        """Build a LangChain callback handler tracking prompt/completion token counts."""
        from langchain_core.callbacks.base import BaseCallbackHandler

        class _TokenTracker(BaseCallbackHandler):
            def __init__(self) -> None:
                self.prompt_tokens = 0
                self.completion_tokens = 0

            def on_llm_end(self, response: Any, **kwargs: Any) -> None:
                for gen in getattr(response, "generations", None) or ():
                    for chunk in gen:
                        usage = getattr(getattr(chunk, "message", None), "usage_metadata", None)
                        if usage:
                            self.prompt_tokens += usage.get("input_tokens", 0)
                            self.completion_tokens += usage.get("output_tokens", 0)

        return _TokenTracker()

    def _resolve_and_track_telemetry(
        self,
        tracker: Any,
        plan_ms: int,
        sql_ms: int,
        exec_ms: int,
        success: bool,
        error_type: Optional[str],
    ) -> Tuple[int, int]:
        """Collect provider token usage and emit telemetry counters."""
        prompt_tokens = tracker.prompt_tokens
        completion_tokens = tracker.completion_tokens
        if self._provider == "local" and self._llm_client:
            local_tokens = self._llm_client.get_token_tracker()
            if not prompt_tokens and local_tokens.get("prompt_tokens"):
                prompt_tokens = local_tokens["prompt_tokens"]
                completion_tokens = local_tokens["completion_tokens"]

        telemetry_model = (
            self._azure_deployment if self._provider == "azure" else (self._model_name or "local-gguf")
        )
        track_query_event(
            plan_ms=plan_ms,
            sql_ms=sql_ms,
            exec_ms=exec_ms,
            success=success,
            error_type=error_type if not success else None,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=telemetry_model,
            provider=self._provider,
        )
        return prompt_tokens, completion_tokens

    def _calculate_cost_usd(self, prompt_tokens: int, completion_tokens: int) -> float:
        """Estimate LLM cost in USD from token counts and configured pricing."""
        from teshq.telemetry.pricing import TokenPricingCalculator

        cost_estimate = TokenPricingCalculator.calculate_cost(
            self._provider or "google",
            self._model_name or "",
            prompt_tokens,
            completion_tokens,
        )
        if cost_estimate is None and self._provider == "google":
            cost_estimate = (prompt_tokens / 1000 * 0.000075) + (completion_tokens / 1000 * 0.0003)
        return cost_estimate or 0.0

    @staticmethod
    def _attach_error_context_and_emit(
        exc: Exception,
        sql_text: str,
        parameters: Dict[str, Any],
        event_callback: Optional[Callable[[Any], None]],
    ) -> Tuple[str, str]:
        """Attach SQL context to ``exc``, emit error/cancelled event, and log."""
        if sql_text:
            try:
                setattr(exc, "sql", sql_text)
                setattr(exc, "parameters", parameters)
            except Exception:
                pass
        error_type = type(exc).__name__
        from teshq.events import QueryCancelledError

        evt_name = "cancelled" if isinstance(exc, QueryCancelledError) else "error"
        evt_data = None if evt_name == "cancelled" else {"error_type": error_type}
        TeshEngine._emit_query_event(event_callback, evt_name, evt_name, str(exc), data=evt_data)
        if not isinstance(exc, ValidationError):
            logger.error("TeshEngine query failed", error=exc)
        return str(exc), error_type

    def _run_execution_stage(
        self,
        dry_run: bool,
        sql_text: str,
        parameters: Dict[str, Any],
        current_dialect: Any,
        active_conn_name: str,
        current_db_url: str,
        cancellation_token: Optional[Any],
        on_progress: Optional[Callable[[int, str, Optional[str]], None]],
        event_callback: Optional[Callable[[Any], None]],
        tracker: Any,
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any], int]:
        """Run stage 5 (SQL execution with retry) or emit dry-run completion."""
        if dry_run:
            self._notify_progress(
                5, "Executing against database", "dry run (skipped)", cancellation_token, on_progress, event_callback
            )
            self._emit_query_event(event_callback, "finished", "execution", "Dry run completed")
            return [], sql_text, parameters, 0

        dialect_label = str(current_dialect).upper()
        self._notify_progress(
            5,
            "Executing against database",
            f"running on {active_conn_name} ({dialect_label})",
            cancellation_token,
            on_progress,
            event_callback,
        )
        self._emit_query_event(
            event_callback,
            "exec_started",
            "execution",
            f"Running against {active_conn_name} ({dialect_label})",
            {"sql": sql_text},
        )
        t0 = time.time()
        rows, sql_text, parameters = self._execute_with_retry(
            sql_text,
            parameters,
            db_url=current_db_url,
            engine_name=active_conn_name,
            cancellation_token=cancellation_token,
            callbacks=[tracker],
        )
        exec_ms = int((time.time() - t0) * 1000)
        self._notify_progress(
            5,
            "Executing against database",
            f"returned {len(rows)} row(s)",
            cancellation_token,
            on_progress,
            event_callback,
        )
        self._emit_query_event(
            event_callback,
            "rows_ready",
            "execution",
            f"Fetched {len(rows)} row(s)",
            {"row_count": len(rows)},
        )
        return rows, sql_text, parameters, exec_ms

    def query(
        self,
        nl_query: str,
        dry_run: bool = False,
        schema_graph: Optional[SchemaGraph] = None,
        on_progress: Optional[Callable[[int, str, Optional[str]], None]] = None,
        cancellation_token: Optional[Any] = None,
        event_callback: Optional[Callable[[Any], None]] = None,
        context: Optional[str] = None,
        connection: Optional[str] = None,
        full_schema: bool = False,
    ) -> QueryResult:
        """
        Execute a natural language query end-to-end.

        Args:
            nl_query: User's natural language query.
            dry_run: If True, generate and validate SQL but do not execute.
            schema_graph: Optional pre-built SchemaGraph (for testing/caching).
            on_progress: Optional callback invoked with (step_idx, stage_name, detail)
                         to report live progress to UI.
            cancellation_token: Optional CancellationToken to abort query execution.
            event_callback: Optional callback receiving QueryEvent instances.
            context: Optional domain or business context to steer SQL synthesis.
            connection: Optional named database connection to target.

        Returns:
            A QueryResult with all relevant output.
        """
        current_db_url, current_dialect, active_conn_name = self._resolve_query_target(connection)
        if cancellation_token:
            cancellation_token.check_cancelled()

        self._notify_progress(
            0, "Parsing natural language", "analyzing request intent", cancellation_token, on_progress, event_callback
        )
        effective_query = self._build_effective_query(nl_query, context)

        plan_ms = sql_ms = exec_ms = 0
        rows: List[Dict[str, Any]] = []
        sql_text = schema_str = ""
        parameters: Dict[str, Any] = {}
        plan = None
        error: Optional[str] = None
        error_type: Optional[str] = None
        success = True
        tracker = self._create_token_tracker()

        try:
            self._notify_progress(
                1,
                "Analyzing schema",
                f"reading schema graph for '{active_conn_name}'",
                cancellation_token,
                on_progress,
                event_callback,
            )
            graph = schema_graph or self._get_schema_graph_for_connection(active_conn_name, current_db_url)

            self._notify_progress(
                2, "Selecting relevant tables", "ranking schema entities", cancellation_token, on_progress, event_callback
            )
            schema_str, relevant_tables = self._select_schema_context(
                graph, active_conn_name, current_db_url, effective_query, schema_graph, full_schema
            )
            self._notify_progress(
                2,
                "Selecting relevant tables",
                f"matched {len(relevant_tables)} table(s)",
                cancellation_token,
                on_progress,
                event_callback,
            )

            client = (
                self._get_llm_client_for_connection(current_dialect, current_db_url)
                if connection
                else self._get_llm_client()
            )
            provider_label = {"azure": "Azure OpenAI", "local": "Local GGUF"}.get(self._provider or "google", "Gemini")

            self._notify_progress(
                3,
                "Generating SQL",
                f"planning query with {provider_label}",
                cancellation_token,
                on_progress,
                event_callback,
            )
            t0 = time.time()
            plan = client.generate_plan(effective_query, schema_str, callbacks=[tracker])
            plan_ms = int((time.time() - t0) * 1000)
            self._emit_query_event(event_callback, "plan_ready", "planning", "Query plan generated", {"plan": str(plan)})

            self._notify_progress(
                3,
                "Generating SQL",
                f"synthesizing SQL query ({provider_label})",
                cancellation_token,
                on_progress,
                event_callback,
            )
            t0 = time.time()
            sql_result: SQLQuery = client.generate_sql(effective_query, schema_str, plan, callbacks=[tracker])
            sql_ms = int((time.time() - t0) * 1000)

            sql_text = sql_result.query
            parameters = sql_result.parameters or {}
            self._emit_query_event(
                event_callback, "sql_ready", "sql_gen", "SQL synthesized", {"sql": sql_text, "parameters": parameters}
            )
            if not sql_text or not sql_text.strip():
                raise SQLGenerationError(
                    "SQL generation failed",
                    detail="The LLM returned an empty query. Try rephrasing your request.",
                )

            self._last_nl_query, self._last_schema_str, self._last_plan = effective_query, schema_str, plan

            self._notify_progress(
                4, "Validating query", "verifying AST & safety rules", cancellation_token, on_progress, event_callback
            )
            validate_sql(sql_text, dialect=str(current_dialect))
            self._emit_query_event(event_callback, "validated", "validation", "SQL verified successfully")
            sql_text = normalize_sql(sql_text)

            if cancellation_token:
                cancellation_token.check_cancelled()

            rows, sql_text, parameters, exec_ms = self._run_execution_stage(
                dry_run,
                sql_text,
                parameters,
                current_dialect,
                active_conn_name,
                current_db_url,
                cancellation_token,
                on_progress,
                event_callback,
                tracker,
            )
            self._emit_query_event(
                event_callback,
                "finished",
                "completed",
                "Query executed successfully",
                {"rows_count": len(rows), "sql": sql_text},
            )
        except Exception as exc:
            success = False
            error, error_type = self._attach_error_context_and_emit(exc, sql_text, parameters, event_callback)
            raise
        finally:
            prompt_tokens, completion_tokens = self._resolve_and_track_telemetry(
                tracker, plan_ms, sql_ms, exec_ms, success, error_type
            )

        computed_tokens = prompt_tokens + completion_tokens
        cost_estimate = self._calculate_cost_usd(prompt_tokens, completion_tokens)
        return QueryResult(
            nl_query=nl_query,
            plan=plan,
            sql=sql_text,
            parameters=parameters,
            rows=rows,
            dry_run=dry_run,
            plan_latency_ms=plan_ms,
            sql_latency_ms=sql_ms,
            exec_latency_ms=exec_ms,
            schema_preview=schema_str,
            success=success,
            error=error,
            total_tokens=computed_tokens,
            cost_estimate_usd=cost_estimate,
        )

    @staticmethod
    def _execute_transient_retry(
        target_db_url: str,
        sql: str,
        parameters: Dict[str, Any],
        engine_name: str,
        cancellation_token: Optional[Any],
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[Exception]]:
        """Execute ``sql`` with exponential backoff on transient DB failures."""
        db_retry_cfg = RetryConfig(
            max_attempts=3,
            base_delay=0.5,
            max_delay=8.0,
            retryable_exceptions=[ConnectionError, TimeoutError, OSError],
        )
        last_db_error: Optional[Exception] = None
        for attempt in range(1, db_retry_cfg.max_attempts + 1):
            if cancellation_token:
                cancellation_token.check_cancelled()
            try:
                rows = execute_sql_query(
                    db_url=target_db_url,
                    query=sql,
                    parameters=parameters,
                    engine_name=engine_name,
                )
                return rows, None
            except Exception as exc:
                last_db_error = exc
                if not is_retryable(exc, db_retry_cfg) or attempt >= db_retry_cfg.max_attempts:
                    break
                delay = calculate_delay(attempt, db_retry_cfg)
                logger.warning(
                    "Transient DB error — retrying with backoff",
                    error=exc,
                    attempt=attempt,
                    delay_s=round(delay, 2),
                )
                if cancellation_token:
                    cancellation_token.check_cancelled()
                time.sleep(delay)
        return None, last_db_error

    @staticmethod
    def _build_cumulative_error_hint(error_history: List[str]) -> str:
        """Format cumulative SQL execution errors into a prompt hint for self-healing."""
        if len(error_history) == 1:
            return error_history[0]
        parts = [f"Attempt {idx} error: {err}" for idx, err in enumerate(error_history, 1)]
        return (
            "\n".join(parts)
            + "\nYou keep making different errors. Study the schema carefully — "
            "you may need to JOIN multiple tables to access all required columns."
        )

    def _run_self_heal_round(
        self,
        target_db_url: str,
        engine_name: str,
        error_history: List[str],
        heal_round: int,
        cancellation_token: Optional[Any],
        callbacks: Optional[List[Any]],
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
        """Regenerate, validate, and execute healed SQL for one self-healing iteration."""
        if cancellation_token:
            cancellation_token.check_cancelled()
        from teshq.core.dialect import detect_dialect

        curr_dialect = detect_dialect(target_db_url)
        client = (
            self._get_llm_client_for_connection(curr_dialect, target_db_url)
            if target_db_url != self._db_url
            else self._get_llm_client()
        )
        healed_sql_result = self._generate_with_rate_limit_backoff(
            client,
            self._last_nl_query or "",
            self._last_schema_str or "",
            self._last_plan,
            error_hint=self._build_cumulative_error_hint(error_history),
            cancellation_token=cancellation_token,
            callbacks=callbacks,
        )
        healed_sql = healed_sql_result.query
        healed_params = healed_sql_result.parameters if healed_sql_result.parameters is not None else {}
        validate_sql(healed_sql, dialect=str(curr_dialect))
        healed_sql = normalize_sql(healed_sql)

        logger.info(
            f"Self-healing round {heal_round} generated new SQL — retrying execution",
            sql=healed_sql[:200],
        )
        rows = execute_sql_query(
            db_url=target_db_url,
            query=healed_sql,
            parameters=healed_params,
            engine_name=engine_name,
        )
        return rows, healed_sql, healed_params

    def _execute_with_retry(
        self,
        sql: str,
        parameters: Dict[str, Any],
        db_url: Optional[str] = None,
        engine_name: str = "default",
        cancellation_token: Optional[Any] = None,
        callbacks: Optional[List[Any]] = None,
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
        """
        Execute SQL with self-healing retry and exponential backoff.

        On first execution failure:
          1. For transient DB errors (connection, timeout), retries with
             exponential backoff up to ``_DB_RETRY_CONFIG.max_attempts``.
          2. For SQL logic errors, re-invokes Stage 2 (SQLGenerator) with
             the database error message injected as an ``error_hint``.
          3. Validates and normalises the healed SQL and tries execution again.
        """
        target_db_url = db_url or self._db_url
        rows, first_error = self._execute_transient_retry(
            target_db_url, sql, parameters, engine_name, cancellation_token
        )
        if first_error is None:
            return rows or [], sql, parameters

        logger.warning("SQL execution failed — attempting self-healing retry", error=first_error, sql=sql[:200])
        if not (self._last_nl_query and self._last_schema_str and self._last_plan):
            logger.error("Cannot self-heal: missing query context — re-raising original error")
            raise first_error

        max_heal_rounds = 3
        error_history: List[str] = [str(first_error)]
        for heal_round in range(1, max_heal_rounds + 1):
            try:
                logger.warning(f"Self-healing round {heal_round}/{max_heal_rounds}", error=error_history[-1])
                return self._run_self_heal_round(
                    target_db_url, engine_name, error_history, heal_round, cancellation_token, callbacks
                )
            except Exception as retry_error:
                from teshq.events import QueryCancelledError
                if isinstance(retry_error, QueryCancelledError):
                    raise
                logger.error(
                    f"Self-healing round {heal_round} failed",
                    original_error=str(first_error),
                    retry_error=str(retry_error),
                )
                error_history.append(str(retry_error))

        raise SelfHealingExhaustedError(
            message="Self-healing retry exhausted",
            detail=str(error_history[-1]),
        ) from first_error

    # ------------------------------------------------------------------
    # LLM rate-limit-aware generation
    # ------------------------------------------------------------------

    def _generate_with_rate_limit_backoff(
        self,
        client: LLMClient,
        nl_query: str,
        schema_str: str,
        plan: QueryPlan,
        error_hint: Optional[str] = None,
        cancellation_token: Optional[Any] = None,
        callbacks: Optional[List[Any]] = None,
    ) -> SQLQuery:
        """Call client.generate_sql with exponential backoff on 429 errors."""
        max_attempts = 3
        base_delay = 2.0

        for attempt in range(1, max_attempts + 1):
            if cancellation_token:
                cancellation_token.check_cancelled()
            try:
                return client.generate_sql(
                    nl_query,
                    schema_str,
                    plan,
                    error_hint=error_hint,
                    callbacks=callbacks,
                )
            except Exception as exc:
                typed = classify_llm_error(exc)
                if isinstance(typed, LLMRateLimitError) and attempt < max_attempts:
                    delay = typed.retry_after or (base_delay * (2 ** (attempt - 1)))
                    logger.warning(
                        "LLM rate-limited — backing off",
                        attempt=attempt,
                        delay_s=round(delay, 2),
                    )
                    if cancellation_token:
                        cancellation_token.check_cancelled()
                    time.sleep(delay)
                    continue
                raise

    def get_schema_preview(
        self,
        nl_query: str,
        schema_graph: Optional[SchemaGraph] = None,
        connection: Optional[str] = None,
    ) -> str:
        """
        Return the compressed schema that would be sent to the LLM for *nl_query*.
        Does not call the LLM.
        """
        if schema_graph:
            graph = schema_graph
        elif connection:
            from teshq.core.connection import connection_manager
            conn = connection_manager.get_named_connection(connection)
            graph = self._get_schema_graph_for_connection(conn.name, conn.db_url)
        else:
            graph = self._get_schema_graph()

        retriever = SchemaRetriever(graph)
        if self._provider == "local":
            relevant_tables = retriever.retrieve(nl_query, top_k=10, budget_tokens=1500)
            return graph.compressed_schema_within_budget(relevant_tables, 1500)
        else:
            relevant_tables = retriever.retrieve(nl_query, top_k=10)
            return graph.compressed_schema(relevant_tables)

    # ------------------------------------------------------------------
    # Async API
    # ------------------------------------------------------------------

    async def aquery(
        self,
        nl_query: str,
        dry_run: bool = False,
        schema_graph: Optional[SchemaGraph] = None,
        cancellation_token: Optional[Any] = None,
        event_callback: Optional[Callable[[Any], None]] = None,
        context: Optional[str] = None,
        connection: Optional[str] = None,
    ) -> QueryResult:
        """Async counterpart of :meth:`query`.

        Runs the synchronous pipeline in a thread-pool executor to avoid
        blocking the event loop while remaining compatible with the
        existing synchronous LLM / DB drivers.
        """
        import asyncio

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: self.query(
                nl_query,
                dry_run=dry_run,
                schema_graph=schema_graph,
                cancellation_token=cancellation_token,
                event_callback=event_callback,
                context=context,
                connection=connection,
            ),
        )
