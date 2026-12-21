"""
TESH-Query Programmatic API

This module provides a clean, easy-to-use interface for programmatic access to
TESH-Query functionality without needing to use the CLI.

Example usage:
    import teshq

    # Google Gemini (default)
    client = teshq.TeshQuery(
        db_url="postgresql://user:pass@host:port/dbname",
        gemini_api_key="your-api-key"
    )

    # Azure OpenAI
    client = teshq.TeshQuery(
        db_url="postgresql://user:pass@host:port/dbname",
        provider="azure",
        azure_api_key="your-azure-key",
        azure_endpoint="https://your-resource.openai.azure.com/",
        azure_deployment="gpt-4o",
    )

    schema = client.introspect_database()
    result = client.query("show me all users who registered last month")

    # Get results as a pandas DataFrame (recommended for data science)
    df = client.query_df("top 10 products by revenue")
    df.to_csv("report.csv", index=False)

    # Access SQL alongside results
    adv = client.query_advanced("monthly revenue by region")
    print(adv.query)   # SQL string
    df = adv.dataframe  # pandas DataFrame

    sql_info = client.generate_sql("count all active users")
    print(sql_info['query'])
"""

from __future__ import annotations

from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple,
    Union,
)


if TYPE_CHECKING:
    import pandas as pd
    from teshq.events import CancellationToken, QueryEvent
    from teshq.session import TeshChatSession


from .config.paths import SCHEMA_DIR
from .core.engine import TeshEngine
from .core.introspect import introspect_db, save_schema_to_files
from .config.loader import get_config, save_config
from .core.connection import connection_manager
from .utils.health import HealthChecker
from .utils.output import QueryResult
from .telemetry.events import track_feature


class TeshQuery:
    """
    Main programmatic interface for TESH-Query.

    Supports Google Gemini and Azure OpenAI providers. Both are selected
    automatically from config or can be passed explicitly.
    """

    @staticmethod
    def _resolve_initial_db_url(
        engine: Optional[Any],
        db_url: Optional[str],
        connection_name: Optional[str],
        config: Dict[str, Any],
    ) -> Optional[str]:
        """Resolve DB URL from custom BYOE engine, explicit URL, named connection, or config."""
        if engine is not None and not db_url:
            if not hasattr(engine, "url"):
                return str(engine)
            try:
                return engine.url.render_as_string(hide_password=False)
            except Exception:
                return str(engine.url)
        if db_url:
            return db_url
        if connection_name:
            return connection_manager.get_named_connection(connection_name).db_url
        return config.get("DATABASE_URL") or None

    def _validate_init_configuration(self) -> None:
        """Verify required DB and provider credentials at initialization time."""
        has_auth = bool(self.azure_api_key or self.gemini_api_key or self._provider == "local")
        if not self.db_url and self._custom_engine is None and not has_auth:
            raise ValueError(
                "Database URL is required (or provide engine=). "
                "Provide it via db_url=, engine=, or configure with: teshq config --db"
            )
        if self._provider == "azure":
            required = (
                (self.azure_api_key, "azure_api_key (or AZURE_OPENAI_API_KEY)"),
                (self.azure_endpoint, "azure_endpoint (or AZURE_OPENAI_ENDPOINT)"),
                (self.azure_deployment, "azure_deployment (or AZURE_OPENAI_DEPLOYMENT)"),
            )
            missing = [label for value, label in required if not value]
            if missing:
                raise ValueError(
                    "Azure OpenAI requires: " + ", ".join(missing) + ". "
                    "Configure with: teshq config --azure"
                )
        elif self._provider != "local" and not self.gemini_api_key:
            raise ValueError(
                "Gemini API key is required. Provide via gemini_api_key= or: teshq config --gemini"
            )

    def __init__(
        self,
        db_url: Optional[str] = None,
        # Bring-Your-Own-Engine & Business Context
        engine: Optional[Any] = None,
        business_context: Optional[Union[Dict[str, str], str]] = None,
        connection_name: Optional[str] = None,
        # Google Gemini params
        gemini_api_key: Optional[str] = None,
        gemini_model: Optional[str] = None,
        # Azure OpenAI params
        provider: Optional[str] = None,
        azure_api_key: Optional[str] = None,
        azure_endpoint: Optional[str] = None,
        azure_deployment: Optional[str] = None,
        azure_api_version: Optional[str] = None,
        # Misc
        auto_save_config: bool = False,
    ):
        """
        Initialize the TeshQuery client.

        Args:
            db_url: Database connection URL.
            engine: Optional pre-configured SQLAlchemy Engine instance (BYOE).
            business_context: Optional business rules, formulas, or glossary dict.
            gemini_api_key: Google Gemini API key.
            gemini_model: Gemini model name (default: from config or 'gemini-2.0-flash-lite').
            provider: 'google' or 'azure'. Auto-detected from credentials if not set.
            azure_api_key: Azure OpenAI API key.
            azure_endpoint: Azure OpenAI resource endpoint URL.
            azure_deployment: Azure OpenAI deployment/model name.
            azure_api_version: Azure OpenAI API version (default: '2024-02-01').
            auto_save_config: Whether to persist provided credentials to config files.
        """
        config = get_config()
        self._custom_engine = engine
        self._connection_name = connection_name
        self.business_context = business_context
        self.db_url = self._resolve_initial_db_url(engine, db_url, connection_name, config)

        self._provider = provider or ("azure" if azure_api_key else None) or config.get("LLM_PROVIDER") or "google"
        self.gemini_api_key = gemini_api_key or config.get("GEMINI_API_KEY") or None
        self.gemini_model = gemini_model or config.get("GEMINI_MODEL") or "gemini-2.0-flash-lite"

        self.azure_api_key = azure_api_key or config.get("AZURE_OPENAI_API_KEY") or None
        self.azure_endpoint = azure_endpoint or config.get("AZURE_OPENAI_ENDPOINT") or None
        self.azure_deployment = azure_deployment or config.get("AZURE_OPENAI_DEPLOYMENT") or None
        self.azure_api_version = azure_api_version or config.get("AZURE_OPENAI_API_VERSION") or "2024-10-21"
        self.auto_save_config = auto_save_config

        self._validate_init_configuration()
        if self._custom_engine is not None:
            from teshq.core.readonly import enforce_engine_readonly

            enforce_engine_readonly(self._custom_engine, self.db_url)
        self._engine: Optional[TeshEngine] = None
        self._schema_cache = None

        if self.auto_save_config:
            self.save_configuration()

    def save_configuration(self) -> bool:
        """Persist current configuration to config files (secrets to .env, rest to config.yaml)."""
        config_data: Dict[str, Optional[str]] = {
            "LLM_PROVIDER": self._provider,
        }
        if self.db_url:
            config_data["DATABASE_URL"] = self.db_url
        if self._provider == "azure":
            azure_fields = {
                "AZURE_OPENAI_API_KEY": self.azure_api_key,
                "AZURE_OPENAI_ENDPOINT": self.azure_endpoint,
                "AZURE_OPENAI_DEPLOYMENT": self.azure_deployment,
                "AZURE_OPENAI_API_VERSION": self.azure_api_version,
            }
            config_data.update({k: v for k, v in azure_fields.items() if v is not None})
        elif self._provider != "local":
            if self.gemini_api_key is not None:
                config_data["GEMINI_API_KEY"] = self.gemini_api_key
            if self.gemini_model is not None:
                config_data["GEMINI_MODEL"] = self.gemini_model
        return save_config(config_data)

    # ------------------------------------------------------------------
    # Named Multi-Database Connection API
    # ------------------------------------------------------------------

    def add_connection(
        self,
        name: str,
        db_url: str,
        is_default: bool = False,
        description: str = "",
        overwrite: bool = False,
        persist: bool = False,
    ) -> Any:
        """
        Add and register a named database connection.

        Args:
            name: Unique connection identifier (e.g. 'ecommerce', 'analytics').
            db_url: Connection URL or URI.
            is_default: Whether to mark this as default connection.
            description: Optional description of this database.
            overwrite: Whether to overwrite if connection with name already exists.
            persist: Whether to save connection to ~/.teshq/connections.yaml.

        Returns:
            The created DatabaseConnection instance.
        """
        conn = connection_manager.add_connection(
            name=name,
            db_url=db_url,
            is_default=is_default,
            description=description,
            overwrite=overwrite,
            persist=persist,
        )
        if not self.db_url or is_default or overwrite:
            if not self.db_url or is_default:
                self.db_url = conn.db_url
            self._engine = None
            self._schema_cache = None
        return conn

    def get_connection(self, name: Optional[str] = None) -> Any:
        """Retrieve a registered named database connection."""
        return connection_manager.get_named_connection(name)

    def list_connections(self) -> List[Dict[str, Any]]:
        """List all registered named database connections with masked credentials."""
        return connection_manager.list_connections()

    def remove_connection(self, name: str, persist: bool = False) -> None:
        """Remove a named database connection and dispose its resources."""
        try:
            removed_url = connection_manager.get_named_connection(name).db_url
        except Exception:
            removed_url = None
        connection_manager.remove_connection(name, persist=persist)
        if connection_manager._default_connection_name:
            self.db_url = connection_manager.get_named_connection(
                connection_manager._default_connection_name
            ).db_url
        elif not connection_manager._connections and self.db_url == removed_url:
            self.db_url = get_config().get("DATABASE_URL") or None
        self._engine = None
        self._schema_cache = None

    def test_named_connection(self, name: str) -> Tuple[bool, str]:
        """Test a named database connection, returning (success, message)."""
        return connection_manager.test_named_connection(name)

    def set_default_connection(self, name: str, persist: bool = False) -> None:
        """Set the default named database connection."""
        connection_manager.set_default_connection(name, persist=persist)
        self.db_url = connection_manager.get_named_connection(name).db_url
        self._engine = None
        self._schema_cache = None

    @property
    def engine(self) -> TeshEngine:
        """Lazily create and return the TeshEngine instance."""
        if self._engine is None:
            effective_url = self.db_url
            if not effective_url and connection_manager._connections:
                try:
                    effective_url = connection_manager.get_named_connection(None).db_url
                except Exception:
                    pass

            common_kwargs = {
                "engine": self._custom_engine,
                "business_context": self.business_context,
                "connection_name": self._connection_name,
            }
            if self._provider == "azure":
                self._engine = TeshEngine(
                    db_url=effective_url,
                    provider="azure",
                    api_key=self.azure_api_key,
                    model_name=self.azure_deployment,
                    azure_endpoint=self.azure_endpoint,
                    azure_deployment=self.azure_deployment,
                    azure_api_version=self.azure_api_version,
                    **common_kwargs,
                )
            elif self._provider == "local":
                self._engine = TeshEngine(
                    db_url=effective_url,
                    provider="local",
                    **common_kwargs,
                )
            else:
                self._engine = TeshEngine(
                    db_url=effective_url,
                    provider="google",
                    api_key=self.gemini_api_key,
                    model_name=self.gemini_model,
                    **common_kwargs,
                )
        return self._engine

    def test_connection(self, connection: Optional[str] = None) -> bool:
        """Test the database connection. Returns True if successful."""
        target = connection or self.db_url
        if not target and connection_manager._connections:
            try:
                target = connection_manager.get_named_connection(None).db_url
            except Exception:
                return False
        return connection_manager.test_connection(target or "")

    def introspect_database(
        self,
        connection: Optional[str] = None,
        detect_relationships: bool = True,
        include_indexes: bool = True,
        include_sample_data: bool = False,
        sample_size: int = 3,
        save_to_files: bool = False,
        output_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Introspect the database schema.

        Returns a dict containing tables, columns, relationships, and a data_model_summary string.
        """
        track_feature(
            "TeshQuery.introspect_database",
            detect_relationships=detect_relationships,
            include_indexes=include_indexes,
            include_sample_data=include_sample_data,
            save_to_files=save_to_files,
        )

        target_url = self.db_url
        if connection:
            target_url = connection_manager.get_named_connection(connection).db_url
        elif not target_url and connection_manager._connections:
            target_url = connection_manager.get_named_connection(None).db_url

        schema_info = introspect_db(
            db_url=target_url,
            detect_relationships=detect_relationships,
            include_indexes=include_indexes,
            include_sample_data=include_sample_data,
            sample_size=sample_size,
        )

        self._schema_cache = schema_info

        if save_to_files:
            save_dir = output_dir if output_dir is not None else str(SCHEMA_DIR)
            save_schema_to_files(
                schema_info,
                output_dir=save_dir,
                json_filename="schema.json",
                text_filename="schema.txt",
            )

        return schema_info

    def generate_sql(
        self,
        natural_language_query: str,
        connection: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Generate SQL from natural language without executing it (dry-run).

        Returns dict with keys: 'query' (SQL string) and 'parameters' (dict).
        """
        result = self.engine.query(natural_language_query, dry_run=True, connection=connection)
        if not result.success:
            raise RuntimeError(f"SQL generation failed: {result.error}")
        return {"query": result.sql, "parameters": result.parameters}

    def execute_query(
        self,
        sql_query: str,
        parameters: Optional[Dict[str, Any]] = None,
        connection: Optional[str] = None,
        read_only: bool = True,
    ) -> QueryResult:
        """Execute a validated SQL query and return a QueryResult."""
        from teshq.core.dialect import detect_dialect
        from teshq.core.models import SQLQuery
        from teshq.core.query import execute_sql_query
        from teshq.core.sql_validator import validate_sql
        from teshq.core.validation import ValidationError

        target_url = self.db_url
        if connection:
            target_url = connection_manager.get_named_connection(connection).db_url
        elif not target_url and connection_manager._connections:
            target_url = connection_manager.get_named_connection(None).db_url

        if not target_url:
            raise ValueError("Database URL is required. Set DATABASE_URL or configure a named connection.")

        dialect = str(detect_dialect(target_url))
        validate_sql(sql_query, dialect=dialect)
        if read_only and not SQLQuery(query=sql_query, parameters=parameters or {}).is_read_only():
            raise ValidationError(
                "Only read-only SELECT/WITH queries are allowed when read_only=True.",
                field="sql",
            )

        exec_engine_name = "default"
        if self._custom_engine is not None and not connection:
            from teshq.core.readonly import enforce_engine_readonly

            enforce_engine_readonly(self._custom_engine, target_url)
            exec_engine_name = self._connection_name or "default"
            connection_manager._engines[f"{exec_engine_name}:{target_url}"] = self._custom_engine

        raw_results = execute_sql_query(
            db_url=target_url,
            query=sql_query,
            parameters=parameters or {},
            engine_name=connection or exec_engine_name,
        )
        return QueryResult(
            results=raw_results,
            query=sql_query,
            parameters=parameters,
        )

    @staticmethod
    def _format_file_export_output(df: "pd.DataFrame", output_format: str, output_path: Optional[str]) -> str:
        """Render or write file-based query output formats uniformly."""
        if output_format == "csv":
            if output_path:
                df.to_csv(output_path, index=False)
                return output_path
            return df.to_csv(index=False)
        if output_format == "jsonl":
            if output_path:
                from teshq.utils.save import save_to_jsonl
                save_to_jsonl(df, output_path)
                return output_path
            return df.to_json(orient="records", lines=True)
        if not output_path:
            raise ValueError(f"output_path is required when output_format='{output_format}'.")
        if output_format == "excel":
            from teshq.utils.save import save_to_excel
            save_to_excel(df, output_path)
        else:
            from teshq.utils.save import save_to_parquet
            save_to_parquet(df, output_path)
        return output_path

    @staticmethod
    def _format_query_output(
        result: QueryResult,
        output_format: str,
        output_path: Optional[str],
        return_sql: bool,
    ) -> Any:
        """Format a QueryResult into the requested return structure or exported file."""
        if output_format in ("arrow", "polars"):
            payload_val = getattr(result, output_format)
            if return_sql:
                return {"sql": result.query, "parameters": result.parameters, output_format: payload_val}
            return payload_val
        if output_format in ("csv", "excel", "parquet", "jsonl"):
            return TeshQuery._format_file_export_output(result.dataframe, output_format, output_path)
        if output_format == "dict":
            return result.to_dict(include_sql=True) if return_sql else result.results
        df = result.dataframe
        return {"sql": result.query, "parameters": result.parameters, "dataframe": df} if return_sql else df

    def query(
        self,
        natural_language_query: str,
        output_format: str = "dataframe",
        output_path: Optional[str] = None,
        return_sql: bool = False,
        cancellation_token: Optional[CancellationToken] = None,
        event_callback: Optional[Callable[[Any], None]] = None,
        context: Optional[str] = None,
        connection: Optional[str] = None,
        **kwargs,
    ) -> Any:
        """
        Full pipeline: generate SQL from natural language then execute it.

        Args:
            natural_language_query: Question in plain English.
            output_format: "dataframe" (default), "dict", "arrow", "polars", "csv", or "excel".
            output_path: File path to save if format is "csv" or "excel".
            return_sql: If True, include SQL in the response.
            cancellation_token: Optional CancellationToken to abort query execution.
            event_callback: Optional callback receiving QueryEvent instances.
            context: Optional domain or business context string.
            connection: Optional named database connection to target.

        Returns:
            - ``pd.DataFrame`` when ``output_format="dataframe"``.
            - ``List[Dict]`` when ``output_format="dict"``.
            - ``pyarrow.Table`` when ``output_format="arrow"``.
            - ``polars.DataFrame`` when ``output_format="polars"``.
            - CSV string or saved file path when ``output_format="csv"``.
            - Saved file path when ``output_format="excel"``.
        """
        if kwargs.get("return_dataframe") is True:
            output_format = "dataframe"

        track_feature(
            "TeshQuery.query",
            query_length_bucket=min(len(natural_language_query) // 50 * 50, 500),
            return_sql=return_sql,
            output_format=output_format,
        )

        engine_result = self.engine.query(
            natural_language_query,
            dry_run=False,
            cancellation_token=cancellation_token,
            event_callback=event_callback,
            context=context,
            connection=connection,
        )
        if not engine_result.success:
            raise RuntimeError(f"Query failed: {engine_result.error}")

        result = QueryResult(
            results=engine_result.rows,
            query=engine_result.sql,
            parameters=engine_result.parameters,
            natural_language_query=natural_language_query,
        )
        return self._format_query_output(result, output_format, output_path, return_sql)

    def query_df(
        self,
        natural_language_query: str,
        connection: Optional[str] = None,
        cancellation_token: Optional[Any] = None,
        event_callback: Optional[Callable[[Any], None]] = None,
        context: Optional[str] = None,
        **kwargs,
    ) -> "pd.DataFrame":
        """
        Convert a natural language question directly into a pandas DataFrame.
        """
        track_feature(
            "TeshQuery.query_df",
            query_length_bucket=min(len(natural_language_query) // 50 * 50, 500),
        )

        engine_result = self.engine.query(
            natural_language_query,
            dry_run=False,
            cancellation_token=cancellation_token,
            event_callback=event_callback,
            context=context,
            connection=connection,
        )
        if not engine_result.success:
            raise RuntimeError(f"Query failed: {engine_result.error}")

        result = QueryResult(
            results=engine_result.rows,
            query=engine_result.sql,
            parameters=engine_result.parameters,
            natural_language_query=natural_language_query,
        )
        return result.dataframe

    def query_arrow(
        self,
        natural_language_query: str,
        connection: Optional[str] = None,
        cancellation_token: Optional[Any] = None,
        context: Optional[str] = None,
        **kwargs,
    ) -> Any:
        """
        Convert a natural language question directly into an Apache PyArrow Table.

        Zero-copy data exchange format ideal for ML pipelines, Parquet serialization,
        and distributed computing.
        """
        result = self.query_advanced(
            natural_language_query,
            connection=connection,
            cancellation_token=cancellation_token,
            context=context,
            **kwargs,
        )
        return result.arrow

    def query_polars(
        self,
        natural_language_query: str,
        connection: Optional[str] = None,
        cancellation_token: Optional[Any] = None,
        context: Optional[str] = None,
        **kwargs,
    ) -> Any:
        """
        Convert a natural language question directly into a Polars DataFrame.

        High-performance multi-threaded DataFrame format ideal for modern data engineering.
        """
        result = self.query_advanced(
            natural_language_query,
            connection=connection,
            cancellation_token=cancellation_token,
            context=context,
            **kwargs,
        )
        return result.polars

    def query_advanced(
        self,
        natural_language_query: str,
        connection: Optional[str] = None,
        schema: Optional[str] = None,
        schema_file: Optional[Union[str, Path]] = None,
        cancellation_token: Optional[Any] = None,
        event_callback: Optional[Callable[[Any], None]] = None,
        context: Optional[str] = None,
        on_progress: Optional[Callable[[int, str, Optional[str]], None]] = None,
        **kwargs: Any,
    ) -> QueryResult:
        """
        Full pipeline returning the rich ``QueryResult`` object.
        """
        from teshq.core.schema_graph import SchemaGraph

        schema_graph: Optional[SchemaGraph] = None
        if schema:
            schema_graph = SchemaGraph.from_text(schema)
        elif schema_file:
            schema_graph = SchemaGraph.from_schema_file(str(schema_file))

        engine_result = self.engine.query(
            natural_language_query,
            dry_run=False,
            schema_graph=schema_graph,
            cancellation_token=cancellation_token,
            event_callback=event_callback,
            context=context,
            on_progress=on_progress,
            connection=connection,
        )
        if not engine_result.success:
            raise RuntimeError(f"Query failed: {engine_result.error}")

        return QueryResult(
            results=engine_result.rows,
            query=engine_result.sql,
            parameters=engine_result.parameters,
            natural_language_query=natural_language_query,
        )

    def stream_query(
        self,
        natural_language_query: str,
        cancellation_token: Optional[Any] = None,
        context: Optional[str] = None,
        connection: Optional[str] = None,
    ) -> Iterator["QueryEvent"]:
        """
        Execute a query while synchronously streaming fine-grained QueryEvent instances.

        Enables client applications and streaming services to report live
        state transitions (planning, SQL synthesis, validation, execution).
        """
        import queue
        import threading
        from teshq.events import EventType, QueryEvent

        event_queue: queue.Queue[Optional[QueryEvent]] = queue.Queue()

        def _on_event(evt: QueryEvent) -> None:
            event_queue.put(evt)

        def _worker() -> None:
            try:
                self.engine.query(
                    natural_language_query,
                    dry_run=False,
                    cancellation_token=cancellation_token,
                    event_callback=_on_event,
                    context=context,
                    connection=connection,
                )
            except Exception as exc:
                event_queue.put(QueryEvent(event_type=EventType.ERROR, stage="error", message=str(exc)))
            finally:
                event_queue.put(None)

        worker_thread = threading.Thread(target=_worker, daemon=True)
        worker_thread.start()

        while True:
            evt = event_queue.get()
            if evt is None:
                break
            yield evt

    async def astream_query(
        self,
        natural_language_query: str,
        cancellation_token: Optional[Any] = None,
        context: Optional[str] = None,
        connection: Optional[str] = None,
    ) -> AsyncIterator["QueryEvent"]:
        """
        Execute a query while asynchronously streaming fine-grained QueryEvent instances.

        Enables asynchronous event consumers and streaming services to process live progress.
        """
        import asyncio
        from teshq.events import EventType, QueryEvent

        event_queue: asyncio.Queue[Optional[QueryEvent]] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _safe_put(item: Optional[QueryEvent]) -> None:
            try:
                loop.call_soon_threadsafe(event_queue.put_nowait, item)
            except RuntimeError:
                pass

        def _on_event(evt: QueryEvent) -> None:
            _safe_put(evt)

        def _worker() -> None:
            try:
                self.engine.query(
                    natural_language_query,
                    dry_run=False,
                    cancellation_token=cancellation_token,
                    event_callback=_on_event,
                    context=context,
                    connection=connection,
                )
            except Exception as exc:
                _on_event(QueryEvent(event_type=EventType.ERROR, stage="error", message=str(exc)))
            finally:
                _safe_put(None)

        loop.run_in_executor(None, _worker)

        while True:
            evt = await event_queue.get()
            if evt is None:
                break
            yield evt

    def create_session(self, session_id: Optional[str] = None) -> "TeshChatSession":
        """
        Create a new stateful multi-turn conversational session.
        """
        from teshq.session import TeshChatSession
        return TeshChatSession(client=self, session_id=session_id)

    def get_schema_tree(self) -> Dict[str, Any]:
        """
        Get a structured hierarchical schema tree of database tables and columns.

        Returns:
            A dictionary containing database name and a list of tables with column metadata.
        """
        schema_info = self.introspect_database()
        db_name = "database"
        if self.db_url:
            db_name = self.db_url.split("/")[-1].split("?")[0] or "database"

        tables_data = []
        for table_name, table_meta in schema_info.get("tables", {}).items():
            cols = []
            for col in table_meta.get("columns", []):
                cols.append({
                    "name": col.get("name"),
                    "type": str(col.get("type", "TEXT")),
                    "is_pk": bool(col.get("primary_key", False)),
                    "is_fk": bool(col.get("foreign_key", False)),
                    "nullable": bool(col.get("nullable", True)),
                })
            tables_data.append({
                "name": table_name,
                "columns": cols,
                "row_count": table_meta.get("row_count"),
            })

        return {
            "database": db_name,
            "dialect": str(getattr(self.engine, "_dialect", "generic")),
            "tables": tables_data,
        }

    def query_cross_db(
        self,
        natural_language_query: str,
        target_connections: Optional[List[str]] = None,
        subqueries: Optional[List[Any]] = None,
        join_keys: Optional[List[str]] = None,
        join_type: str = "outer",
        dry_run: bool = False,
        full_schema: bool = False,
    ) -> Any:
        """
        Execute a cross-database query combining results across multiple connections.

        Args:
            natural_language_query: Question spanning multiple databases.
            target_connections: Optional list of named connections to query.
            subqueries: Optional list of SubquerySpec objects for explicit execution.
            join_keys: Common join keys across subquery results (e.g. ['month']).
            join_type: Join method ('outer', 'inner', 'left').
            dry_run: If True, validate plans without executing SQL.
            full_schema: If True, include all tables in LLM synthesis per database.

        Returns:
            CrossDatabaseResult object containing combined DataFrame, subquery results,
            and source attribution.
        """
        from teshq.core.federation import CrossDatabaseOrchestrator
        orchestrator = CrossDatabaseOrchestrator(connection_manager)
        if subqueries is not None:
            plan = orchestrator.plan_query(
                nl_query=natural_language_query,
                target_connections=target_connections,
                predefined_subqueries=subqueries,
                join_keys=join_keys,
                join_type=join_type,
            )
        else:
            plan = orchestrator.synthesize_plan(
                nl_query=natural_language_query,
                engine=self.engine,
                target_connections=target_connections,
                join_keys=join_keys,
                join_type=join_type,
                full_schema=full_schema,
            )
        return orchestrator.execute_plan(plan, dry_run=dry_run)

    def health_check(self) -> Dict[str, Any]:
        """Run system health checks. Returns a health report dict."""
        track_feature("TeshQuery.health_check")
        return HealthChecker().run_all_checks()

    # ------------------------------------------------------------------
    # Async API
    # ------------------------------------------------------------------

    async def aquery(
        self,
        natural_language_query: str,
        output_format: str = "dataframe",
        return_sql: bool = False,
        cancellation_token: Optional[CancellationToken] = None,
        event_callback: Optional[Callable[[Any], None]] = None,
        context: Optional[str] = None,
        connection: Optional[str] = None,
        **kwargs,
    ) -> Any:
        """Async counterpart of :meth:`query`.

        Runs the full NL → SQL → execute pipeline without blocking the
        event loop (delegates to a thread-pool executor internally).

        Args:
            natural_language_query: Question in plain English.
            output_format: "dataframe" (default), "dict", "arrow", "polars", "csv", or "excel".
            return_sql: If True, include SQL in the response.
            cancellation_token: Optional CancellationToken to abort query execution.
            event_callback: Optional callback receiving QueryEvent instances.
            context: Optional domain or business context string.
            connection: Optional named database connection to target.

        Returns:
            - ``pd.DataFrame`` when ``output_format="dataframe"``.
            - ``List[Dict]`` when ``output_format="dict"``.
            - ``pyarrow.Table`` when ``output_format="arrow"``.
            - ``polars.DataFrame`` when ``output_format="polars"``.
            - CSV string or saved file path when ``output_format="csv"``.
            - Saved file path when ``output_format="excel"``.
        """
        import asyncio

        loop = asyncio.get_running_loop()
        query_kwargs = {
            "output_format": output_format,
            "return_sql": return_sql,
            **kwargs,
        }
        if cancellation_token is not None:
            query_kwargs["cancellation_token"] = cancellation_token
        if event_callback is not None:
            query_kwargs["event_callback"] = event_callback
        if context is not None:
            query_kwargs["context"] = context
        if connection is not None:
            query_kwargs["connection"] = connection

        return await loop.run_in_executor(
            None,
            lambda: self.query(natural_language_query, **query_kwargs),
        )


# ---------------------------------------------------------------------------
# Module-level convenience functions
# ---------------------------------------------------------------------------

def introspect(db_url: str, **kwargs) -> Dict[str, Any]:
    """
    Quick database introspection without LLM — no API key required.
    """
    track_feature("teshq.api.introspect")
    schema_info = introspect_db(db_url=db_url, **kwargs)
    return schema_info


def query(
    natural_language_query: str,
    db_url: str,
    output_format: str = "dataframe",
    output_path: Optional[str] = None,
    gemini_api_key: Optional[str] = None,
    provider: Optional[str] = None,
    azure_api_key: Optional[str] = None,
    azure_endpoint: Optional[str] = None,
    azure_deployment: Optional[str] = None,
    **kwargs,
) -> Any:
    """Quick query execution convenience function."""
    track_feature("teshq.api.query", query_length_bucket=min(len(natural_language_query) // 50 * 50, 500))
    client = TeshQuery(
        db_url=db_url,
        gemini_api_key=gemini_api_key,
        provider=provider,
        azure_api_key=azure_api_key,
        azure_endpoint=azure_endpoint,
        azure_deployment=azure_deployment,
    )
    return client.query(natural_language_query, output_format=output_format, output_path=output_path, **kwargs)


def health_check() -> Dict[str, Any]:
    """Quick health check — no credentials required."""
    track_feature("teshq.api.health_check")
    return HealthChecker().run_all_checks()
