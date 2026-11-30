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
from teshq.config.loader import get_database_url, get_llm_config
from teshq.config.paths import SCHEMA_DIR
from teshq.utils.logging import logger
from teshq.core.retry import RetryConfig, calculate_delay, is_retryable
from teshq.core.validation import ValidationError
from teshq.core.inference import InferenceRuntime, InferenceConfig
from teshq.core.llm_client import LLMClient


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
        # Load provider config from settings (caller overrides win)
        cfg = get_llm_config()

        self._connection_name = connection_name
        self._custom_engine = engine
        if engine is not None and not db_url:
            if hasattr(engine, "url"):
                try:
                    self._db_url = engine.url.render_as_string(hide_password=False)
                except Exception:
                    self._db_url = str(engine.url)
            else:
                self._db_url = str(engine)
        elif db_url:
            self._db_url = db_url
        elif connection_name:
            try:
                from teshq.core.connection import connection_manager
                self._db_url = connection_manager.get_named_connection(connection_name).db_url
            except Exception:
                self._db_url = get_database_url()
        else:
            self._db_url = get_database_url()

        if not self._db_url:
            try:
                from teshq.core.connection import connection_manager
                def_conn = connection_manager.get_named_connection(None)
                self._db_url = def_conn.db_url
                self._connection_name = def_conn.name
            except Exception:
                pass

        if not self._db_url:
            raise TeshqConfigurationError(
                "Database URL is not configured",
                detail="Set DATABASE_URL via 'teshq config --db' or pass db_url / engine / connection directly.",
            )

        # Register custom engine in connection manager so queries reuse it
        if self._custom_engine is not None:
            from teshq.core.connection import connection_manager
            reg_name = self._connection_name or "default"
            connection_manager._engines[f"{reg_name}:{self._db_url}"] = self._custom_engine

        self._business_context = business_context

        # Detect dialect early so it's available throughout the engine
        from teshq.core.dialect import detect_dialect
        self._dialect = detect_dialect(self._db_url)

        self._provider = provider or cfg["provider"]
        self._api_key = api_key or cfg.get("api_key")
        self._model_name = model_name or cfg.get("model_name")
        self._azure_endpoint = azure_endpoint or cfg.get("azure_endpoint")
        self._azure_deployment = azure_deployment or cfg.get("azure_deployment")
        self._azure_api_version = azure_api_version or cfg.get("azure_api_version")

        # Local backend parameters
        self._local_model_path = cfg.get("model_path")
        if not self._local_model_path:
            models_dir = Path.home() / ".teshq" / "models"
            if models_dir.exists():
                ggufs = sorted(models_dir.glob("*.gguf"))
                if ggufs:
                    self._local_model_path = str(ggufs[0])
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

    def _get_schema_graph_for_connection(self, conn_name: str, db_url: str) -> SchemaGraph:
        """Load and cache the SchemaGraph for a specific named connection."""
        cache_key = f"{conn_name}:{db_url}"
        if cache_key in self._schema_graphs:
            return self._schema_graphs[cache_key]

        db_hash = hashlib.md5(db_url.encode()).hexdigest()
        cache_file = SCHEMA_DIR / f"schema_cache_{conn_name}_{db_hash}.json"
        legacy_cache_file = SCHEMA_DIR / f"schema_cache_{db_hash}.json"

        # Check connection-specific cache first, then legacy cache if default
        for candidate in (cache_file, legacy_cache_file if conn_name == "default" else None):
            if candidate and candidate.exists() and (time.time() - os.path.getmtime(candidate) < 86400):
                try:
                    logger.debug("Loading schema from disk cache", cache_file=str(candidate))
                    with open(candidate, "r", encoding="utf-8") as f:
                        schema_info = json.load(f)
                    graph = SchemaGraph.from_introspected(schema_info)
                    self._schema_graphs[cache_key] = graph
                    return graph
                except Exception as e:
                    logger.warning("Failed to load schema cache, falling back to introspection", error=str(e))

        logger.info("Loading schema from database…", connection=conn_name)
        try:
            schema_info = introspect_db(db_url=db_url)
        except Exception as e:
            raise SchemaIntrospectionError(
                f"Failed to introspect database schema for connection '{conn_name}'",
                detail=str(e),
            ) from e

        # Save to connection-specific cache
        try:
            SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
            temp_cache_file = cache_file.with_name(f".{cache_file.name}.tmp.{os.getpid()}")
            with open(temp_cache_file, "w", encoding="utf-8") as f:
                json.dump(schema_info, f)
            try:
                os.chmod(temp_cache_file, 0o600)
            except Exception:
                pass
            os.replace(temp_cache_file, cache_file)
            logger.debug("Schema cached to disk", cache_file=str(cache_file))
        except Exception as e:
            logger.warning("Failed to write schema cache", error=str(e))

        graph = SchemaGraph.from_introspected(schema_info)
        self._schema_graphs[cache_key] = graph
        return graph

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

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
        from teshq.core.connection import connection_manager
        if connection:
            active_conn = connection_manager.get_named_connection(connection)
            current_db_url = active_conn.db_url
            current_dialect = active_conn.dialect
            active_conn_name = connection
        else:
            current_db_url = self._db_url
            current_dialect = self._dialect
            active_conn_name = self._connection_name or "default"

        def _emit_event(evt_type: str, stage: str, message: str, data: Optional[Dict[str, Any]] = None) -> None:
            if event_callback:
                try:
                    from teshq.events import QueryEvent, EventType
                    evt_enum = EventType(evt_type) if evt_type in EventType._value2member_map_ else evt_type
                    event_callback(QueryEvent(event_type=evt_enum, stage=stage, message=message, data=data))
                except Exception:
                    pass

        def _notify(step: int, name: str, detail: Optional[str] = None) -> None:
            if cancellation_token:
                cancellation_token.check_cancelled()
            if on_progress:
                try:
                    on_progress(step, name, detail)
                except Exception:
                    pass
            stage_names = ["parsing", "schema", "table_selection", "sql_gen", "validation", "execution"]
            stage_str = stage_names[step] if step < len(stage_names) else "general"
            _emit_event("stage_started", stage=stage_str, message=name, data={"detail": detail})

        # Check early cancellation
        if cancellation_token:
            cancellation_token.check_cancelled()

        _notify(0, "Parsing natural language", "analyzing request intent")

        # Resolve effective query with business context
        combined_context_parts = []
        if getattr(self, "_business_context", None):
            if isinstance(self._business_context, dict):
                ctx_items = [f"{k}: {v}" for k, v in self._business_context.items()]
                combined_context_parts.append("Business Rules / Glossary:\n" + "\n".join(ctx_items))
            else:
                combined_context_parts.append(f"Business Rules:\n{self._business_context}")
        if context:
            combined_context_parts.append(f"Query Context:\n{context}")

        effective_query = nl_query
        if combined_context_parts:
            effective_query = "\n\n".join(combined_context_parts) + f"\n\nRequest: {nl_query}"

        plan_ms = 0
        sql_ms = 0
        exec_ms = 0
        success = True
        error_type = None
        rows: List[Dict[str, Any]] = []
        sql_text = ""
        parameters: Dict[str, Any] = {}
        plan = None
        error: Optional[str] = None
        schema_str = ""

        from langchain_core.callbacks.base import BaseCallbackHandler

        class TokenTracker(BaseCallbackHandler):
            def __init__(self):
                self.prompt_tokens = 0
                self.completion_tokens = 0

            def on_llm_end(self, response, **kwargs):
                if not response.generations:
                    return
                for gen in response.generations:
                    for chunk in gen:
                        usage = getattr(getattr(chunk, "message", None), "usage_metadata", None)
                        if usage:
                            self.prompt_tokens += usage.get("input_tokens", 0)
                            self.completion_tokens += usage.get("output_tokens", 0)

        tracker = TokenTracker()

        try:
            _notify(1, "Analyzing schema", f"reading schema graph for '{active_conn_name}'")
            graph = schema_graph or self._get_schema_graph_for_connection(active_conn_name, current_db_url)

            # Retrieve the most relevant tables via TF-IDF cosine similarity.
            _notify(2, "Selecting relevant tables", "ranking schema entities")
            retriever_key = f"{active_conn_name}:{current_db_url}"
            if schema_graph is not None:
                retriever = SchemaRetriever(schema_graph)
            elif retriever_key in self._retrievers:
                retriever = self._retrievers[retriever_key]
            else:
                retriever = SchemaRetriever(graph)
                self._retrievers[retriever_key] = retriever

            # Prune tables and format schema string based on active provider
            if full_schema:
                relevant_tables = graph.get_all_tables()
                if self._provider == "local":
                    schema_str = graph.compressed_schema_within_budget(relevant_tables, 2500)
                else:
                    schema_str = graph.compressed_schema(relevant_tables)
            elif self._provider == "local":
                budget_tokens = 2500
                relevant_tables = retriever.retrieve(effective_query, top_k=10, budget_tokens=budget_tokens)
                schema_str = graph.compressed_schema_within_budget(relevant_tables, budget_tokens)
            else:
                relevant_tables = retriever.retrieve(effective_query, top_k=10)
                schema_str = graph.compressed_schema(relevant_tables)

                if exceeds_threshold(schema_str, DEFAULT_TOKEN_THRESHOLD) and len(relevant_tables) > 1:
                    keep = max(1, int(len(relevant_tables) * 0.6))
                    relevant_tables = relevant_tables[:keep]
                    schema_str = graph.compressed_schema(relevant_tables)

            _notify(2, "Selecting relevant tables", f"matched {len(relevant_tables)} table(s)")
            if connection:
                sql_gen = self._get_sql_gen_for_connection(current_dialect, current_db_url)
                if self._provider == "local":
                    client = self._get_llm_client()
                else:
                    from teshq.core.llm_client import CloudLLMClient
                    client = CloudLLMClient(self._get_planner(), sql_gen)
            else:
                client = self._get_llm_client()

            provider_label = (
                "Azure OpenAI"
                if self._provider == "azure"
                else ("Local GGUF" if self._provider == "local" else "Gemini")
            )

            # — Stage 1: Query Planning —
            _notify(3, "Generating SQL", f"planning query with {provider_label}")
            t0 = time.time()
            plan = client.generate_plan(effective_query, schema_str, callbacks=[tracker])
            plan_ms = int((time.time() - t0) * 1000)
            _emit_event("plan_ready", stage="planning", message="Query plan generated", data={"plan": str(plan)})

            # Check cancellation between stages
            if cancellation_token:
                cancellation_token.check_cancelled()

            # — Stage 2: SQL Generation —
            _notify(3, "Generating SQL", f"synthesizing SQL query ({provider_label})")
            t0 = time.time()
            sql_result: SQLQuery = client.generate_sql(effective_query, schema_str, plan, callbacks=[tracker])
            sql_ms = int((time.time() - t0) * 1000)

            sql_text = sql_result.query
            parameters = sql_result.parameters or {}
            _emit_event(
                "sql_ready",
                stage="sql_gen",
                message="SQL synthesized",
                data={"sql": sql_text, "parameters": parameters},
            )

            # Guard against empty SQL from the LLM
            if not sql_text or not sql_text.strip():
                raise SQLGenerationError(
                    "SQL generation failed",
                    detail="The LLM returned an empty query. Try rephrasing your request.",
                )

            self._last_nl_query = effective_query
            self._last_schema_str = schema_str
            self._last_plan = plan

            # Validate
            _notify(4, "Validating query", "verifying AST & safety rules")
            validate_sql(sql_text, dialect=str(current_dialect))
            _emit_event("validated", stage="validation", message="SQL verified successfully")

            # Normalize
            sql_text = normalize_sql(sql_text)

            # Check cancellation before execution
            if cancellation_token:
                cancellation_token.check_cancelled()

            # Execute (unless dry run)
            if not dry_run:
                dialect_label = str(current_dialect).upper()
                _notify(5, "Executing against database", f"running on {active_conn_name} ({dialect_label})")
                _emit_event(
                    "exec_started",
                    stage="execution",
                    message=f"Running against {active_conn_name} ({dialect_label})",
                    data={"sql": sql_text},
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
                _notify(5, "Executing against database", f"returned {len(rows)} row(s)")
                _emit_event(
                    "rows_ready",
                    stage="execution",
                    message=f"Fetched {len(rows)} row(s)",
                    data={"row_count": len(rows)},
                )
            else:
                _notify(5, "Executing against database", "dry run (skipped)")
                _emit_event("finished", stage="execution", message="Dry run completed")

            _emit_event(
                "finished",
                stage="completed",
                message="Query executed successfully",
                data={"rows_count": len(rows), "sql": sql_text},
            )

        except Exception as e:
            if sql_text:
                try:
                    setattr(e, "sql", sql_text)
                    setattr(e, "parameters", parameters)
                except Exception:
                    pass
            error = str(e)
            error_type = type(e).__name__
            success = False
            from teshq.events import QueryCancelledError
            if isinstance(e, QueryCancelledError):
                _emit_event("cancelled", stage="cancelled", message=str(e))
            else:
                _emit_event("error", stage="error", message=str(e), data={"error_type": error_type})
            if not isinstance(e, ValidationError):
                logger.error("TeshEngine query failed", error=e)
            raise

        finally:
            prompt_tokens = tracker.prompt_tokens
            completion_tokens = tracker.completion_tokens
            if self._provider == "local" and self._llm_client:
                local_tokens = self._llm_client.get_token_tracker()
                if not prompt_tokens and local_tokens.get("prompt_tokens"):
                    prompt_tokens = local_tokens["prompt_tokens"]
                    completion_tokens = local_tokens["completion_tokens"]

            telemetry_model = (
                self._azure_deployment
                if self._provider == "azure"
                else (self._model_name or "local-gguf")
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

        from teshq.telemetry.pricing import TokenPricingCalculator

        computed_tokens = prompt_tokens + completion_tokens
        cost_estimate = TokenPricingCalculator.calculate_cost(
            self._provider or "google",
            self._model_name or "",
            prompt_tokens,
            completion_tokens,
        )
        if cost_estimate is None and self._provider == "google":
            cost_estimate = (prompt_tokens / 1000 * 0.000075) + (completion_tokens / 1000 * 0.0003)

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
            cost_estimate_usd=cost_estimate or 0.0,
        )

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

        # --- Transient DB retry with exponential backoff ---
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
                return execute_sql_query(db_url=target_db_url, query=sql, parameters=parameters), sql, parameters
            except Exception as exc:
                if is_retryable(exc, db_retry_cfg) and attempt < db_retry_cfg.max_attempts:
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
                    last_db_error = exc
                    continue
                last_db_error = exc
                break

        first_error = last_db_error
        if first_error is None:
            raise RuntimeError("Unexpected state: no error captured after retry loop")

        logger.warning(
            "SQL execution failed — attempting self-healing retry",
            error=first_error,
            sql=sql[:200],
        )

        # Self-heal only if we have the context needed to regenerate
        if not (self._last_nl_query and self._last_schema_str and self._last_plan):
            logger.error("Cannot self-heal: missing query context — re-raising original error")
            raise first_error

        # Iterative self-healing: allow multiple rounds so the model can converge.
        max_heal_rounds = 3
        error_history: List[str] = [str(first_error)]

        for heal_round in range(1, max_heal_rounds + 1):
            try:
                if cancellation_token:
                    cancellation_token.check_cancelled()
                logger.warning(
                    f"Self-healing round {heal_round}/{max_heal_rounds}",
                    error=error_history[-1],
                )

                # Build cumulative error hint so the model sees ALL past mistakes
                if len(error_history) == 1:
                    combined_hint = error_history[0]
                else:
                    parts = []
                    for i, err in enumerate(error_history, 1):
                        parts.append(f"Attempt {i} error: {err}")
                    combined_hint = (
                        "\n".join(parts)
                        + "\nYou keep making different errors. Study the schema carefully — "
                        "you may need to JOIN multiple tables to access all required columns."
                    )

                from teshq.core.dialect import detect_dialect
                curr_dialect = detect_dialect(target_db_url)
                if self._provider != "local" and target_db_url != self._db_url:
                    from teshq.core.llm_client import CloudLLMClient
                    client = CloudLLMClient(
                        self._get_planner(),
                        self._get_sql_gen_for_connection(curr_dialect, target_db_url),
                    )
                else:
                    client = self._get_llm_client()

                healed_sql_result = self._generate_with_rate_limit_backoff(
                    client,
                    self._last_nl_query,
                    self._last_schema_str,
                    self._last_plan,
                    error_hint=combined_hint,
                    cancellation_token=cancellation_token,
                    callbacks=callbacks,
                )
                healed_sql = healed_sql_result.query
                healed_params = (
                    healed_sql_result.parameters
                    if healed_sql_result.parameters is not None
                    else {}
                )

                validate_sql(healed_sql, dialect=str(curr_dialect))
                healed_sql = normalize_sql(healed_sql)

                logger.info(
                    f"Self-healing round {heal_round} generated new SQL — retrying execution",
                    sql=healed_sql[:200],
                )
                return (
                    execute_sql_query(db_url=target_db_url, query=healed_sql, parameters=healed_params),
                    healed_sql,
                    healed_params,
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
