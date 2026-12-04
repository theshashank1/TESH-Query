from typing import Any, Dict, List, Optional

from teshq.config.loader import get_database_url as get_db_url
from teshq.core.connection import execute_query_with_pooling
from teshq.utils.logging import logger


def execute_sql_query(
    db_url: Optional[str],
    query: str,
    parameters: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
    engine_name: str = "default",
) -> List[Dict[str, Any]]:
    """
    Executes a SQL query against the configured database using connection pooling and structured logging.

    Args:
        db_url: The database connection URL. If None, attempts to get it from configuration.
        query (str): SQL query with named parameters like `:param`.
        parameters (dict): Dictionary of parameters to safely bind.
        api_key: Optional API key (for backward compatibility).
        engine_name: Named connection / pool identifier to reuse the right engine pool.
    Returns:
        A list of dictionaries, where each dictionary represents a row from the query result.
    """
    # Use provided db_url or get from configuration
    connection_url = db_url or get_db_url()
    if not connection_url:
        logger.error("Database URL is required but not provided or configured")
        raise ValueError("Database URL is required. Provide db_url or configure it.")

    parameters = parameters or {}

    logger.info("Executing SQL query", query_length=len(query), has_parameters=bool(parameters))
    try:
        # Use the new connection pooling system with named engine isolation
        result = execute_query_with_pooling(connection_url, query, parameters, engine_name=engine_name)

        logger.success(
            "SQL query executed successfully",
            row_count=len(result),
            query_length=len(query),
            has_parameters=bool(parameters),
        )

        return result

    except Exception as e:
        logger.error("SQL query execution failed", error=e, query_length=len(query), has_parameters=bool(parameters))
        # Re-raise the exception to maintain existing error handling behavior
        raise


if __name__ == "__main__":
    # Replace with your actual database URL for testing
    query = "SELECT 1"
    parameters = {}
    result = execute_sql_query(None, query, parameters)
    print(result)
