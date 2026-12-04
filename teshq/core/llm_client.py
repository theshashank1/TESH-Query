"""
Unified LLM Client Abstraction for TESH-Query.

Provides a common interface (LLMClient) for both cloud backends (Gemini, Azure)
and the local in-process GGUF inference backend.
"""

import re
from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Protocol, Set, Tuple
from teshq.core.models import QueryPlan, SQLQuery
from teshq.core.planner import QueryPlanner
from teshq.core.sql_gen import SQLGenerator

from teshq.core.inference import InferenceRuntime, InferenceConfig
from teshq.core.grammar import get_sql_grammar
from teshq.core.dialect import SQLDialect, detect_dialect, get_dialect_display_name, get_dialect_rules
from teshq.core.schema_graph import split_schema_cols
from teshq.utils.logging import logger


class LLMClient(Protocol):
    """Unified protocol defining operations for generating query plans and SQL."""

    def generate_plan(self, nl_query: str, schema: str, callbacks: Optional[List[Any]] = None) -> QueryPlan:
        """Produce a structured QueryPlan (Stage 1)."""
        ...

    def generate_sql(
        self,
        nl_query: str,
        schema: str,
        plan: QueryPlan,
        error_hint: Optional[str] = None,
        callbacks: Optional[List[Any]] = None
    ) -> SQLQuery:
        """Produce a structured SQLQuery statement (Stage 2)."""
        ...

    def get_token_tracker(self) -> Dict[str, int]:
        """Return the accumulated token usage counters."""
        ...


class CloudLLMClient(LLMClient):
    """
    Wraps cloud providers (Gemini, Azure OpenAI) using LangChain.
    Runs the canonical two-stage (Plan -> Generate) workflow.
    """
    def __init__(self, planner: QueryPlanner, sql_gen: SQLGenerator):
        self._planner = planner
        self._sql_gen = sql_gen
        self._prompt_tokens = 0
        self._completion_tokens = 0

    def generate_plan(self, nl_query: str, schema: str, callbacks: Optional[List[Any]] = None) -> QueryPlan:
        return self._planner.plan(nl_query, schema, callbacks=callbacks)

    def generate_sql(
        self,
        nl_query: str,
        schema: str,
        plan: QueryPlan,
        error_hint: Optional[str] = None,
        callbacks: Optional[List[Any]] = None
    ) -> SQLQuery:
        return self._sql_gen.generate(nl_query, schema, plan, error_hint=error_hint, callbacks=callbacks)

    def get_token_tracker(self) -> Dict[str, int]:
        # Tokens are tracked via LangChain callbacks in the query engine
        return {}


# _detect_dialect and _dialect_hints are now centralized in teshq.core.dialect


def format_date_difference(dialect: SQLDialect, expr1: str, expr2: str) -> str:
    """Format dialect-appropriate expression for difference in days between two date/time expressions (expr2 - expr1)."""
    if dialect == SQLDialect.SQLITE:
        return f"CAST(julianday({expr2}) - julianday({expr1}) AS INTEGER)"
    elif dialect == SQLDialect.POSTGRESQL:
        return f"DATE_PART('day', {expr2} - {expr1})"
    elif dialect == SQLDialect.MYSQL:
        return f"DATEDIFF({expr2}, {expr1})"
    elif dialect == SQLDialect.MSSQL:
        return f"DATEDIFF(day, {expr1}, {expr2})"
    elif dialect == SQLDialect.ORACLE:
        return f"({expr2} - {expr1})"
    return f"DATEDIFF({expr2}, {expr1})"


_GENERIC_COLUMN_WORDS: Set[str] = {
    "name", "date", "id", "type", "status", "code", "desc", "description",
    "value", "time", "created", "updated", "at", "by", "num", "number", "first", "second",
    "day", "days", "month", "months", "year", "years", "hour", "hours", "week", "weeks",
    "total", "sum", "avg", "average", "count", "min", "max", "all",
}
_TIME_AND_METRIC_WORDS: Set[str] = {
    "than", "more", "less", "gap", "difference", "day", "days",
    "month", "months", "year", "years", "top", "first", "second",
    "last", "limit", "within", "over", "under", "between",
}
_NUMERIC_TYPE_PATTERNS: Set[str] = {
    "INT", "INTEGER", "DECIMAL", "NUMERIC", "REAL", "FLOAT", "DOUBLE",
    "MONEY", "BIGINT", "SMALLINT", "TINYINT", "NUMBER",
}
_NUMERIC_NAME_HINTS: Tuple[str, ...] = (
    "amount", "total", "price", "cost", "quantity", "qty",
    "sales", "revenue", "balance", "fee", "val", "value",
    "rate", "weight", "volume", "hours", "salary",
)
_SQL_KEYWORDS: Set[str] = {
    "SELECT", "FROM", "JOIN", "AS", "ON", "WHERE", "AND", "OR", "CAST",
    "INTEGER", "DATE", "GROUP", "BY", "ORDER", "LIMIT", "DESC", "ASC",
    "HAVING", "CASE", "WHEN", "THEN", "ELSE", "END", "NULL", "NOT", "IS",
    "IN", "BETWEEN", "LIKE", "ILIKE", "EXISTS", "UNION", "ALL", "DISTINCT",
    "SUM", "COUNT", "AVG", "MIN", "MAX",
}
_CLAUSE_KEYWORDS: Set[str] = {
    "ON", "WHERE", "JOIN", "INNER", "LEFT", "RIGHT", "FULL",
    "CROSS", "NATURAL", "GROUP", "ORDER", "LIMIT", "SET", "USING", "AND",
}
_NON_ARG_KW = (
    "FROM|AS|WHERE|GROUP|ORDER|HAVING|LIMIT|OFFSET|FETCH|JOIN|INNER|OUTER|"
    "LEFT|RIGHT|FULL|CROSS|ON|AND|OR|CASE|WHEN|THEN|ELSE|END|BY|IN|IS|NULL|"
    "DESC|ASC|UNION|SELECT|INTO|OVER|DISTINCT"
)
_DURATION_PHRASES: Tuple[str, ...] = (
    "number of days", "number of months", "number of years", "number of hours", "number of weeks",
)
_DATE_KEYWORDS: Tuple[str, ...] = ("date", "time", "created", "timestamp", "datetime", "updated", "day", "dt")


def _singularize(word: str) -> str:
    """Apply basic English singularization to a token or table name."""
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if word.endswith("s") and len(word) > 3 and not word.endswith("ss"):
        return word[:-1]
    return word


def _strip_sql_string_literals(sql: str) -> str:
    """Replace single-quoted string literals with placeholders before identifier matching."""
    return re.sub(r"'(?:''|[^'])*'", "''", sql)


def _parse_schema_lines(schema: str) -> Tuple[Dict[str, List[str]], List[str]]:
    """Parse compressed ``TABLE name (cols...)`` and FK join lines from a schema string."""
    schema_tables: Dict[str, List[str]] = {}
    schema_joins: List[str] = []
    for raw_line in schema.splitlines():
        line = raw_line.strip()
        if line.startswith("TABLE "):
            match = re.match(r"TABLE\s+([a-zA-Z0-9_.]+)\s*\((.*?)\)", line)
            if match:
                schema_tables[match.group(1)] = split_schema_cols(match.group(2))
        elif "→" in line:
            schema_joins.append(line)
    return schema_tables, schema_joins


def _parse_join_line(join_line: str) -> Optional[Tuple[str, str, str, str]]:
    """Split a ``left → right`` schema edge into ``(left_table, left_col, right_table, right_col)``."""
    parts = join_line.split("→")
    if len(parts) != 2:
        return None
    left, right = parts[0].strip(), parts[1].strip()
    if "." not in left or "." not in right:
        return None
    t_left, c_left = left.rsplit(".", 1)
    t_right, c_right = right.rsplit(".", 1)
    return t_left, c_left, t_right, c_right


def _extract_query_tokens(nl_query: str) -> Tuple[str, str, Set[str], str, str]:
    """Return ``(query_lower, clean_query, query_words, subject_word, subject_sing)``."""
    query_lower = nl_query.lower()
    clean_query = re.sub(r"[^\w\s]", " ", query_lower)
    query_words = set(clean_query.split())
    for word in list(query_words):
        query_words.add(_singularize(word))
    subject_match = re.match(r"(?:identify|find|list|show|get|display|select)\s+(?:all\s+)?([a-zA-Z_]+)", clean_query)
    subject_word = subject_match.group(1) if subject_match else ""
    return query_lower, clean_query, query_words, subject_word, _singularize(subject_word)


def _score_column_relevance(col_name: str, query_lower: str, query_words: Set[str]) -> int:
    """Compute keyword relevance contribution for a single column name."""
    col_phrase = col_name.replace("_", " ")
    if col_name not in _GENERIC_COLUMN_WORDS and (col_name in query_lower or col_phrase in query_lower):
        return 15
    return sum(
        5 for cw in col_name.split("_")
        if len(cw) > 2 and cw in query_words and cw not in _GENERIC_COLUMN_WORDS
    )


def _score_schema_tables(
    schema_tables: Dict[str, List[str]],
    query_lower: str,
    query_words: Set[str],
    subject_word: str,
    subject_sing: str,
) -> Dict[str, int]:
    """Rank schema tables by name, subject, and column token overlap with the natural query."""
    scores: Dict[str, int] = {}
    for t_name, cols in schema_tables.items():
        t_base = t_name.split(".")[-1] if "." in t_name else t_name
        t_singular = _singularize(t_base)
        t_base_words = set(t_base.replace("_", " ").lower().split())
        score = 0
        if t_name in query_words or t_base in query_words or t_singular in query_words or (t_base_words & query_words):
            score += 20
        if subject_word and (t_base == subject_word or t_singular == subject_sing or t_singular == subject_word):
            score += 15
        for col_item in cols:
            score += _score_column_relevance(col_item.split()[0], query_lower, query_words)
        if score > 0:
            scores[t_name] = score
    return scores


def _match_entity_id_col(entity: str, t_name: str, cols: List[str]) -> Optional[str]:
    """Find a matching entity identifier column on ``t_name`` if present."""
    cand_set = [f"{entity}_id", f"{entity}_no", f"{entity}_code", f"{entity}_num", f"{entity}_key"]
    if entity in {t_name.lower(), _singularize(t_name).lower()}:
        cand_set.append("id")
    for col_item in cols:
        c_name = col_item.split()[0]
        if any(c_name == cand or c_name.startswith(f"{cand} ") for cand in cand_set):
            return c_name
    return None


def _extract_id_filters(
    query_lower: str,
    schema_tables: Dict[str, List[str]],
    table_scores: Dict[str, int],
    filters: List[str],
) -> Set[str]:
    """Extract numeric entity ID predicates (e.g. 'region 1' -> 'region_id = 1')."""
    id_filter_entities: Set[str] = set()
    for entity, num_val in re.findall(r"\b([a-zA-Z_]+)\s+(\d+)\b", query_lower):
        if entity in _TIME_AND_METRIC_WORDS:
            continue
        for t_name, cols in schema_tables.items():
            matched_col = _match_entity_id_col(entity, t_name, cols)
            if not matched_col:
                continue
            filter_expr = f"{matched_col} = {num_val}"
            if filter_expr not in filters:
                filters.append(filter_expr)
            table_scores[t_name] = table_scores.get(t_name, 0) + 20
            id_filter_entities.add(entity)
            break
    return id_filter_entities


def _has_explicit_non_id_col(cols: List[str], query_lower: str) -> bool:
    """Return True when any non-ID column in ``cols`` appears in ``query_lower``."""
    for c in cols:
        c_name = c.split()[0]
        if c_name != "id" and not c_name.endswith("_id"):
            if c_name in query_lower or c_name.replace("_", " ") in query_lower:
                return True
    return False


def _secondary_table_needed(
    t_name: str,
    score: int,
    schema_tables: Dict[str, List[str]],
    primary_table: str,
    primary_col_words: Set[str],
    id_filter_entities: Set[str],
    query_lower: str,
    query_words: Set[str],
) -> bool:
    """Decide whether a secondary scored table is needed beyond primary-table FKs."""
    t_base = t_name.split(".")[-1] if "." in t_name else t_name
    t_sing = _singularize(t_base)
    has_fk_id = any(f"{t_sing}_id" in c or f"{t_sing}_no" in c for c in schema_tables[primary_table])
    if t_sing in id_filter_entities and has_fk_id and not _has_explicit_non_id_col(schema_tables[t_name], query_lower):
        return False
    if t_base in query_words or t_sing in query_words:
        return True
    for col in schema_tables[t_name]:
        c_name = col.split()[0]
        if c_name.endswith("_id") or c_name == "id":
            continue
        if c_name not in _GENERIC_COLUMN_WORDS and (c_name in query_lower or c_name.replace("_", " ") in query_lower):
            return True
        new_words = [
            w for w in c_name.split("_")
            if len(w) > 2 and w in query_words and w not in _GENERIC_COLUMN_WORDS and w not in primary_col_words
        ]
        if new_words and score >= 15:
            return True
    return False


def _select_plan_tables(
    table_scores: Dict[str, int],
    schema_tables: Dict[str, List[str]],
    id_filter_entities: Set[str],
    query_lower: str,
    query_words: Set[str],
) -> List[str]:
    """Select the ordered candidate tables needed for the local query plan."""
    sorted_tables = sorted(table_scores.items(), key=lambda x: x[1], reverse=True)
    if not sorted_tables:
        return []
    primary_table = sorted_tables[0][0]
    tables = [primary_table]
    primary_col_names = [c.split()[0] for c in schema_tables[primary_table]]
    primary_col_words = {w for c in primary_col_names for w in c.split("_")}
    for t_name, sc in sorted_tables[1:]:
        if _secondary_table_needed(
            t_name, sc, schema_tables, primary_table, primary_col_words,
            id_filter_entities, query_lower, query_words,
        ) and t_name not in tables:
            tables.append(t_name)
    return tables


def _find_date_col(
    t_list: List[str],
    schema_tables: Dict[str, List[str]],
    query_words: Set[str],
) -> Optional[Tuple[str, str]]:
    """Find the highest-relevance date/timestamp column across ``t_list``."""
    candidates: List[Tuple[int, str, str]] = []
    for table in t_list:
        for col_def in schema_tables.get(table, []):
            cn = col_def.split()[0]
            if any(dk in cn.lower() for dk in _DATE_KEYWORDS) or any(
                dt in col_def.upper() for dt in ("DATE", "TIME", "TIMESTAMP")
            ):
                match_score = sum(1 for token in cn.split("_") if token.lower() in query_words)
                candidates.append((match_score, table, cn))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1], candidates[0][2]


def _append_date_gap_filter(
    query_lower: str,
    query_words: Set[str],
    dialect: SQLDialect,
    tables: List[str],
    schema_tables: Dict[str, List[str]],
    filters: List[str],
) -> None:
    """Append date-difference filter hints when the prompt asks for date gaps."""
    gap_match = re.search(
        r"(?:(?:gap|difference|interval)\s+(?:of\s+)?(?:more\s+than|>|greater\s+than|at\s+least)\s*(\d+)\s*days?)"
        r"|(?:(?:more\s+than|>|greater\s+than)\s*(\d+)\s*days?\s+(?:apart|between|gap|difference))",
        query_lower,
    )
    if not gap_match:
        return
    days_threshold = gap_match.group(1) or gap_match.group(2)
    dt_target = _find_date_col(tables, schema_tables, query_words) or _find_date_col(
        list(schema_tables.keys()), schema_tables, query_words
    )
    if not dt_target:
        filters.append(f"difference between consecutive dates > {days_threshold} days")
        return
    dt_table, d_col = dt_target
    diff_expr = format_date_difference(dialect, f"{dt_table}1.{d_col}", f"{dt_table}2.{d_col}")
    filters.append(f"{diff_expr} > {days_threshold}")
    if "consecutive" in query_words or "two consecutive" in query_lower:
        filters.append(f"{dt_table}1.{d_col} < {dt_table}2.{d_col}")


def _format_agg(
    func: str,
    t_name: str,
    c_name: str,
    tables: List[str],
    schema_tables: Dict[str, List[str]],
) -> str:
    """Format an aggregate expression, qualifying column name when ambiguous across ``tables``."""
    count = sum(1 for t in tables if any(c.split()[0] == c_name for c in schema_tables.get(t, [])))
    return f"{func}({t_name}.{c_name})" if count > 1 else f"{func}({c_name})"


def _find_explicit_metric_agg(
    clean_query: str,
    agg_op: str,
    tables: List[str],
    schema_tables: Dict[str, List[str]],
    aggregations: List[str],
) -> bool:
    """Locate an explicit ``<agg> of <metric>`` target column and append its expression."""
    metric_match = re.search(
        r"(?:total|sum\s+of|average\s+of|avg\s+of|mean\s+of|max\s+of|highest\s+of|min\s+of|lowest\s+of)\s+([a-zA-Z_]+)",
        clean_query,
    )
    if not metric_match:
        return False
    m_word = metric_match.group(1)
    m_sing = m_word[:-1] if m_word.endswith("s") and len(m_word) > 3 else m_word
    if m_word in _GENERIC_COLUMN_WORDS or m_word in {t.lower() for t in tables}:
        return False
    ordered_tables = tables + [t for t in schema_tables if t not in tables]
    for t_name in ordered_tables:
        for col_def in schema_tables[t_name]:
            c_name = col_def.split()[0]
            if c_name.endswith("_id") or c_name == "id":
                continue
            c_tokens = c_name.split("_")
            if m_word in c_tokens or m_sing in c_tokens or c_name in (m_word, m_sing):
                aggregations.append(_format_agg(agg_op, t_name, c_name, tables, schema_tables))
                return True
    return False


def _col_matches_query_numeric(col_def: str, query_words: Set[str], use_type_hint: bool) -> bool:
    """Check whether a non-key column looks numeric and matches query tokens."""
    c_name = col_def.split()[0]
    if c_name.endswith("_id") or c_name == "id":
        return False
    if use_type_hint:
        if " PK" in col_def or " FK" in col_def:
            return False
        c_parts = col_def.split(None, 1)
        c_type_str = c_parts[1].upper() if len(c_parts) > 1 else ""
        if not any(nt in c_type_str for nt in _NUMERIC_TYPE_PATTERNS):
            return False
    elif not any(hint in c_name.lower() for hint in _NUMERIC_NAME_HINTS):
        return False
    has_tok = any(w in c_name.split("_") for w in query_words if len(w) > 2 and w not in _GENERIC_COLUMN_WORDS)
    return c_name in query_words or has_tok


def _find_numeric_agg_fallback(
    agg_op: str,
    tables: List[str],
    schema_tables: Dict[str, List[str]],
    query_words: Set[str],
    aggregations: List[str],
) -> None:
    """Fall back to schema-type or column-name numeric heuristics when no explicit metric matched."""
    for use_type_hint in (True, False):
        for t_name in tables:
            for col_def in schema_tables[t_name]:
                if _col_matches_query_numeric(col_def, query_words, use_type_hint=use_type_hint):
                    aggregations.append(_format_agg(agg_op, t_name, col_def.split()[0], tables, schema_tables))
                    return


def _infer_aggregations(
    query_lower: str,
    clean_query: str,
    query_words: Set[str],
    tables: List[str],
    schema_tables: Dict[str, List[str]],
) -> List[str]:
    """Infer SQL aggregation hints from the natural-language prompt and schema."""
    aggregations: List[str] = []
    has_count_phrase = (
        bool(re.search(r"\b(?:how\s+many|count|number\s+of)\b", query_lower))
        and not any(p in query_lower for p in _DURATION_PHRASES)
    )
    if has_count_phrase:
        aggregations.append("COUNT(*)")

    agg_op = "SUM"
    if any(w in query_words for w in ("average", "avg", "mean")):
        agg_op = "AVG"
    elif any(w in query_words for w in ("max", "maximum", "highest", "most", "peak")):
        agg_op = "MAX"
    elif any(w in query_words for w in ("min", "minimum", "lowest", "least", "cheapest")):
        agg_op = "MIN"

    found_agg = _find_explicit_metric_agg(clean_query, agg_op, tables, schema_tables, aggregations)
    if not found_agg and not has_count_phrase and (
        "total" in query_words or "sum" in query_words or agg_op != "SUM"
    ):
        _find_numeric_agg_fallback(agg_op, tables, schema_tables, query_words, aggregations)
    return aggregations


def _bfs_shortest_path(adj: Dict[str, Dict[str, str]], start: str, target: str) -> Optional[List[str]]:
    """Find shortest join path between ``start`` and ``target`` tables via BFS."""
    queue: deque = deque([[start]])
    visited = {start}
    while queue:
        path = queue.popleft()
        node = path[-1]
        if node == target:
            return path
        for nbr in adj.get(node, {}):
            if nbr not in visited:
                visited.add(nbr)
                queue.append(path + [nbr])
    return None


def _build_join_graph(schema_joins: List[str]) -> Tuple[Dict[str, Dict[str, str]], List[Tuple[str, str, str, str]]]:
    """Build adjacency map and parsed FK tuples from schema join lines."""
    adj: Dict[str, Dict[str, str]] = defaultdict(dict)
    parsed_edges: List[Tuple[str, str, str, str]] = []
    for j_line in schema_joins:
        edge = _parse_join_line(j_line)
        if not edge:
            continue
        t_left, c_left, t_right, c_right = edge
        parsed_edges.append(edge)
        cond = f"{t_left}.{c_left} = {t_right}.{c_right}"
        adj[t_left][t_right] = cond
        adj[t_right][t_left] = cond
    return adj, parsed_edges


def _bridge_plan_joins(tables: List[str], schema_joins: List[str]) -> List[str]:
    """Expand ``tables`` with FK bridge tables and return connecting join predicates."""
    if len(tables) <= 1:
        return []
    adj, parsed_edges = _build_join_graph(schema_joins)
    initial_count = len(tables)
    for i in range(initial_count):
        for j in range(i + 1, initial_count):
            for node in _bfs_shortest_path(adj, tables[i], tables[j]) or ():
                if node not in tables:
                    tables.append(node)

    joins: List[str] = []
    for t_left, c_left, t_right, c_right in parsed_edges:
        if t_left in tables and t_right in tables:
            cond = f"{t_left}.{c_left} = {t_right}.{c_right}"
            if cond not in joins:
                joins.append(cond)
    return joins


def _build_sql_system_prompt(dialect: SQLDialect) -> str:
    """Build the strict rule prompt for local grammar-constrained SQL generation."""
    dialect_str = get_dialect_display_name(dialect)
    rules = get_dialect_rules(dialect)
    prompt = (
        f"You are a strict text-to-SQL assistant targeting a {dialect_str} database. "
        "CRITICAL RULES:\n"
        f"1. Generate ONLY a valid {dialect_str} SQL statement.\n"
        "2. Use ONLY the exact table and column names provided in the schema below. "
        "Do NOT invent or guess column names.\n"
        f"3. Do not use syntax or functions from other database engines. "
        f"Use only {dialect_str}-compatible syntax.\n"
        "4. Do not include markdown formatting or explanations.\n"
        "5. Select ONLY the columns the user explicitly asked for. Do not add unrequested ID columns.\n"
        "   EXCEPTION: When the user asks to 'show all', 'list all', or 'display all' from a table "
        "without specifying particular columns, include ALL columns from the primary table. "
        "NEVER emit SELECT * — always list explicit column names (e.g. SELECT region_id, region_name FROM regions).\n"
        "6. When using aggregate functions (SUM, COUNT, AVG, MIN, MAX), ALWAYS enclose the argument "
        "in parentheses, for example: SUM(column_name) or COUNT(column_name). "
        "NEVER write a function name without parentheses (e.g. NEVER write SUM column).\n"
        "7. When the user asks to show or rank items by a metric (e.g. 'by price (mrp)'), "
        "include BOTH the item name and the metric column in the SELECT clause.\n"
        "8. Only JOIN tables that are strictly necessary to answer the query. "
        "If all requested columns and filter conditions exist in a single table, do NOT join other tables.\n"
        "9. When an entity is specified with a number/digit (e.g. 'region 1', 'customer 5'), "
        "filter on that entity's integer ID column (e.g. region_id = 1). "
        "NEVER apply an entity ID filter to numbers representing durations, days, limits, or thresholds "
        "(e.g. '90 days' is a duration, NOT an entity ID).\n"
        "10. Do NOT add LIMIT unless the user explicitly requested a limit, top N, or first N rows.\n"
        "11. Embed literal values directly in the SQL. Do NOT use :param_name bind parameters.\n"
        "12. When JOINing tables, use ONLY the FK→ relationships shown in the schema.\n"
        "13. If you give a table an alias in FROM or JOIN (e.g., order_items oi), "
        "use that alias for all its columns (e.g., oi.quantity). "
        "NEVER use the full table name once an alias is defined.\n"
        "14. If you JOIN the same table more than once, give each instance a unique alias "
        "(e.g., orders o1, orders o2 or orders1, orders2). "
        "If the query plan references orders1 and orders2, alias them accordingly "
        "(e.g., FROM orders orders1 JOIN orders orders2 ON ...).\n"
        "15. If you select a column from a table (e.g. alias.column or table.column), "
        "that table MUST be included in the FROM or JOIN clause. "
        "NEVER select a column from a table that is not joined in FROM."
    )
    if rules:
        prompt += f"\n16. Follow these {dialect_str} rules precisely:\n{rules}"
    return prompt


def _focus_schema_for_plan(schema: str, plan: Optional[QueryPlan]) -> str:
    """Filter full schema output down to planned tables and edges connecting them."""
    if not (plan and plan.tables):
        return schema
    focused_lines: List[str] = []
    for line in schema.splitlines():
        if line.startswith("TABLE "):
            match = re.match(r"TABLE\s+([a-zA-Z0-9_.]+)", line)
            if match and match.group(1) in plan.tables:
                focused_lines.append(line)
            continue
        edge = _parse_join_line(line)
        if edge and edge[0] in plan.tables and edge[2] in plan.tables:
            if "JOINS:" not in focused_lines:
                focused_lines.extend(["", "JOINS:"])
            focused_lines.append(line)
    return "\n".join(focused_lines) if focused_lines else schema


def _format_plan_context(plan: Optional[QueryPlan]) -> str:
    """Render non-empty QueryPlan sections for prompt conditioning."""
    if not plan:
        return ""
    sections = [
        ("Tables", plan.tables),
        ("Filters", plan.filters),
        ("Aggregations", plan.aggregations),
        ("Joins", plan.joins_needed),
    ]
    parts = [f"  {label}: {', '.join(items)}" for label, items in sections if items]
    return ("Query plan:\n" + "\n".join(parts) + "\n\n") if parts else ""


def _strip_markdown_sql(raw_text: str) -> str:
    """Remove optional markdown code-block fences surrounding generated SQL."""
    cleaned = raw_text.strip()
    if not cleaned.startswith("```"):
        return cleaned
    lines = cleaned.splitlines()
    if not lines or not lines[0].startswith("```"):
        return cleaned
    end_idx = len(lines) - 1 if len(lines) > 1 and lines[-1].strip().startswith("```") else len(lines)
    return "\n".join(lines[1:end_idx]).strip()


def _normalize_aggregate_calls(sql: str) -> str:
    """Repair space-separated aggregate calls like ``SUM col`` -> ``SUM(col)`` safely."""
    return re.sub(
        rf"\b(SUM|COUNT|AVG|MIN|MAX)\s+(?!(?:{_NON_ARG_KW})\b)([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)?|\*)",
        r"\1(\2)",
        sql,
        flags=re.IGNORECASE,
    )


def _normalize_unique_table_aliases(sql: str) -> str:
    """Replace full table prefixes with the single alias bound to that table in FROM/JOIN."""
    alias_counts: Dict[str, List[str]] = {}
    alias_pat = r"\b(?:FROM|JOIN)\s+([a-zA-Z0-9_]+)(?:\s+AS)?\s+([a-zA-Z0-9_]+)\b"
    for match in re.finditer(alias_pat, sql, re.IGNORECASE):
        tbl, alias = match.group(1), match.group(2)
        if alias.upper() not in _CLAUSE_KEYWORDS and tbl.lower() != alias.lower():
            alias_counts.setdefault(tbl, []).append(alias)
    for tbl, aliases in alias_counts.items():
        if len(aliases) == 1:
            sql = re.sub(rf"\b{re.escape(tbl)}\.([a-zA-Z0-9_]+)\b", rf"{aliases[0]}.\1", sql)
    return sql


def _insert_join_clause(sql_str: str, clause: str) -> str:
    """Insert ``clause`` ahead of WHERE, GROUP BY, ORDER BY, LIMIT, or statement end."""
    where_match = re.search(r"\bWHERE\b", sql_str, re.IGNORECASE)
    if where_match:
        pos = where_match.start()
        return sql_str[:pos] + clause + "\n" + sql_str[pos:]
    insert_pos = len(sql_str)
    for pat in (r"\bGROUP\s+BY\b", r"\bORDER\s+BY\b", r"\bLIMIT\b", r";"):
        kw_match = re.search(pat, sql_str, re.IGNORECASE)
        if kw_match and kw_match.start() < insert_pos:
            insert_pos = kw_match.start()
    if insert_pos < len(sql_str):
        return sql_str[:insert_pos] + clause + "\n" + sql_str[insert_pos:]
    return sql_str + "\n" + clause


def _find_target_alias(sql: str, table_lower: str) -> str:
    """Look up an alias assigned to ``table_lower`` in FROM/JOIN, defaulting to the table name."""
    alias_re = rf"\b(?:FROM|JOIN)\s+{re.escape(table_lower)}(?:\s+AS)?\s+([a-zA-Z0-9_]+)\b"
    match = re.search(alias_re, sql, re.IGNORECASE)
    if match and match.group(1).upper() not in _SQL_KEYWORDS:
        return match.group(1)
    return table_lower


def _collect_missing_column_tables(
    sql: str,
    cur_schema_tables: Dict[str, List[str]],
    from_join_tables: Set[str],
) -> Dict[Tuple[str, str], str]:
    """Find column references outside quoted literals that belong to an unjoined schema table."""
    cur_schema_tables_ci = {k.lower(): v for k, v in cur_schema_tables.items()}
    unquoted_sql = _strip_sql_string_literals(sql)
    cols_referenced = re.findall(r"\b(?:([a-zA-Z0-9_]+)\.)?([a-zA-Z0-9_]+)\b", unquoted_sql)
    missing: Dict[Tuple[str, str], str] = {}
    for prefix, col in cols_referenced:
        if col.upper() in _SQL_KEYWORDS:
            continue
        in_joined = any(
            any(c.split()[0].lower() == col.lower() for c in cur_schema_tables_ci.get(t, []))
            for t in from_join_tables
        )
        if in_joined:
            continue
        for t_name, t_cols in cur_schema_tables.items():
            if any(c.split()[0].lower() == col.lower() for c in t_cols):
                missing[(prefix, col)] = t_name
    return missing


def _build_missing_join_clause(
    missing_table: str,
    edge: Tuple[str, str, str, str],
    from_join_tables: Set[str],
    sql: str,
) -> Optional[str]:
    """Construct a JOIN ON clause if ``edge`` connects ``missing_table`` to a joined table."""
    t_left, c_left, t_right, c_right = edge
    target_lower = missing_table.lower()
    if t_left.lower() == target_lower and t_right.lower() in from_join_tables:
        alias = _find_target_alias(sql, t_right.lower())
        return f"JOIN {missing_table} ON {missing_table}.{c_left} = {alias}.{c_right}"
    if t_right.lower() == target_lower and t_left.lower() in from_join_tables:
        alias = _find_target_alias(sql, t_left.lower())
        return f"JOIN {missing_table} ON {missing_table}.{c_right} = {alias}.{c_left}"
    return None


def _inject_missing_joins(
    sql: str,
    cur_schema_tables: Dict[str, List[str]],
    cur_schema_joins: List[str],
) -> str:
    """Inject JOIN clauses when referenced unquoted columns belong to unjoined tables."""
    from_join_tables = {
        m.group(1).lower()
        for m in re.finditer(r"\b(?:FROM|JOIN)\s+([a-zA-Z0-9_.]+)\b", sql, re.IGNORECASE)
    }
    missing_col_tables = _collect_missing_column_tables(sql, cur_schema_tables, from_join_tables)
    for (prefix, col), missing_table in missing_col_tables.items():
        if missing_table.lower() in from_join_tables:
            continue
        for join_line in cur_schema_joins:
            edge = _parse_join_line(join_line)
            join_clause = _build_missing_join_clause(missing_table, edge, from_join_tables, sql) if edge else None
            if not join_clause:
                continue
            sql = _insert_join_clause(sql, join_clause)
            from_join_tables.add(missing_table.lower())
            if prefix:
                sql = re.sub(rf"\b{re.escape(prefix)}\.{re.escape(col)}\b", f"{missing_table}.{col}", sql)
            break
    return sql


def _build_alias_self_join(
    actual_table: str,
    bound_table: str,
    bound_alias: str,
    new_alias: str,
    cur_schema_joins: List[str],
) -> Optional[str]:
    """Create an aliased JOIN clause linking ``actual_table`` to ``bound_table``."""
    for join_line in cur_schema_joins:
        edge = _parse_join_line(join_line)
        if not edge:
            continue
        l_tbl, l_col, r_tbl, r_col = edge
        if l_tbl.lower() == actual_table.lower() and r_tbl.lower() == bound_table.lower():
            return f"JOIN {actual_table} AS {new_alias} ON {new_alias}.{l_col} = {bound_alias}.{r_col}"
        if r_tbl.lower() == actual_table.lower() and l_tbl.lower() == bound_table.lower():
            return f"JOIN {actual_table} AS {new_alias} ON {new_alias}.{r_col} = {bound_alias}.{l_col}"
    return None


def _extract_alias_to_table_map(sql: str) -> Dict[str, str]:
    """Map FROM/JOIN aliases in ``sql`` to their bound table names."""
    alias_to_table: Dict[str, str] = {}
    for match in re.finditer(r"\b(?:FROM|JOIN)\s+([a-zA-Z0-9_.]+)(?:\s+AS)?\s+([a-zA-Z0-9_]+)\b", sql, re.IGNORECASE):
        if match.group(2).upper() not in _SQL_KEYWORDS:
            alias_to_table[match.group(2)] = match.group(1)
    return alias_to_table


def _rewrite_mismatched_col(
    sql: str,
    alias: str,
    col: str,
    bound_table: str,
    cur_schema_tables: Dict[str, List[str]],
    cur_schema_joins: List[str],
    alias_to_table: Dict[str, str],
    added_self_joins: List[str],
) -> str:
    """Attach a self-join alias when ``alias.col`` belongs to another table in the schema."""
    for actual_table, cols in cur_schema_tables.items():
        if not any(c.split()[0].lower() == col.lower() for c in cols):
            continue
        prefix_base = re.sub(r"[^a-zA-Z0-9]", "", actual_table)[:3].lower()
        new_alias = f"{prefix_base}1" if f"{prefix_base}1" not in alias_to_table else f"{prefix_base}2"
        joined_alias = False
        if new_alias not in alias_to_table:
            join_clause = _build_alias_self_join(actual_table, bound_table, alias, new_alias, cur_schema_joins)
            if join_clause:
                added_self_joins.append(join_clause)
                alias_to_table[new_alias] = actual_table
                joined_alias = True
        if joined_alias or alias_to_table.get(new_alias, "").lower() == actual_table.lower():
            sql = re.sub(rf"\b{re.escape(alias)}\.{re.escape(col)}\b", f"{new_alias}.{col}", sql)
        break
    return sql


def _fix_mismatched_aliases(
    sql: str,
    cur_schema_tables: Dict[str, List[str]],
    cur_schema_joins: List[str],
) -> str:
    """Resolve ``alias.col`` references where ``col`` belongs to a different join-reachable table."""
    cur_schema_tables_ci = {k.lower(): v for k, v in cur_schema_tables.items()}
    alias_to_table = _extract_alias_to_table_map(sql)
    added_self_joins: List[str] = []
    seen_pairs = list(dict.fromkeys(
        (m.group(1), m.group(2))
        for m in re.finditer(r"\b([a-zA-Z0-9_]+)\.([a-zA-Z0-9_]+)\b", _strip_sql_string_literals(sql))
    ))

    for alias, col in seen_pairs:
        bound_table = alias_to_table.get(alias)
        if not bound_table:
            continue
        table_cols = [c.split()[0].lower() for c in cur_schema_tables_ci.get(bound_table.lower(), [])]
        if table_cols and col.lower() not in table_cols:
            sql = _rewrite_mismatched_col(
                sql, alias, col, bound_table, cur_schema_tables,
                cur_schema_joins, alias_to_table, added_self_joins,
            )

    return _insert_join_clause(sql, "\n".join(added_self_joins)) if added_self_joins else sql


def _expand_select_star(sql: str, schema: str) -> str:
    """Replace ``SELECT * FROM tbl`` with explicit column names from ``schema``."""
    star_match = re.search(r"\bSELECT\s+\*\s+FROM\s+([a-zA-Z0-9_.]+)", sql, re.IGNORECASE)
    if not star_match:
        return sql
    table_name = star_match.group(1)
    table_match = re.search(rf"TABLE\s+{re.escape(table_name)}\s*\((.*?)\)", schema)
    if not table_match:
        return sql
    raw_cols = [c.strip().split()[0] for c in split_schema_cols(table_match.group(1)) if c.strip()]
    if not raw_cols:
        return sql
    replacement = f"SELECT {', '.join(raw_cols)} FROM {table_name}"
    return sql[:star_match.start()] + replacement + sql[star_match.end():]


class LocalLLMClient(LLMClient):
    """
    Runs in-process LLM inference using llama-cpp-python.
    Uses a grammar-constrained, single-shot generation to save local compute/tokens.
    """
    def __init__(self, runtime: InferenceRuntime, config: InferenceConfig, db_url: str = ""):
        self._runtime = runtime
        self._config = config
        self._grammar = get_sql_grammar()
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._dialect = detect_dialect(db_url)

    def generate_plan(self, nl_query: str, schema: str, callbacks: Optional[List[Any]] = None) -> QueryPlan:
        """
        Lightweight, schema-aware query planning for local backend.
        Extracts candidate tables, joins, filters, and aggregations directly from the schema and query.
        """
        schema_tables, schema_joins = _parse_schema_lines(schema)
        query_lower, clean_query, query_words, subject_word, subject_sing = _extract_query_tokens(nl_query)

        table_scores = _score_schema_tables(schema_tables, query_lower, query_words, subject_word, subject_sing)
        filters: List[str] = []
        id_filter_entities = _extract_id_filters(query_lower, schema_tables, table_scores, filters)
        tables = _select_plan_tables(table_scores, schema_tables, id_filter_entities, query_lower, query_words)

        _append_date_gap_filter(query_lower, query_words, self._dialect, tables, schema_tables, filters)
        aggregations = _infer_aggregations(query_lower, clean_query, query_words, tables, schema_tables)
        joins = _bridge_plan_joins(tables, schema_joins)

        plan = QueryPlan(tables=tables, filters=filters, aggregations=aggregations, joins_needed=joins)
        logger.info(f"Local query plan generated: tables={plan.tables}, joins={plan.joins_needed}, filters={plan.filters}")
        return plan

    def generate_sql(
        self,
        nl_query: str,
        schema: str,
        plan: QueryPlan,
        error_hint: Optional[str] = None,
        callbacks: Optional[List[Any]] = None
    ) -> SQLQuery:
        """Generates SQL using grammar constraints and custom local prompt."""
        self._runtime.load(self._config)

        system_prompt = _build_sql_system_prompt(self._dialect)
        focused_schema = _focus_schema_for_plan(schema, plan)
        plan_context = _format_plan_context(plan)

        prompt = f"Database Schema:\n{focused_schema}\n\n{plan_context}Natural Language Request: {nl_query}\n\n"
        if error_hint:
            prompt += (
                f"IMPORTANT: The previous SQL attempt failed with this error:\n{error_hint}\n"
                "You MUST fix the error. Re-read the schema above carefully and use only the exact column names listed.\n\n"
            )
        prompt += "SQL Query:"

        res = self._runtime.generate(
            prompt=prompt,
            system_prompt=system_prompt,
            max_tokens=512,
            temperature=0.0,
            grammar=self._grammar,
        )

        self._prompt_tokens += res.prompt_tokens
        self._completion_tokens += res.completion_tokens

        cleaned_query = _strip_markdown_sql(res.text)
        cleaned_query = _normalize_aggregate_calls(cleaned_query)
        cleaned_query = _normalize_unique_table_aliases(cleaned_query)

        cur_schema_tables, cur_schema_joins = _parse_schema_lines(focused_schema)
        cleaned_query = _inject_missing_joins(cleaned_query, cur_schema_tables, cur_schema_joins)
        cleaned_query = _fix_mismatched_aliases(cleaned_query, cur_schema_tables, cur_schema_joins)
        cleaned_query = _expand_select_star(cleaned_query, focused_schema)

        for cb in callbacks or ():
            if hasattr(cb, "prompt_tokens") and hasattr(cb, "completion_tokens"):
                cb.prompt_tokens += res.prompt_tokens
                cb.completion_tokens += res.completion_tokens

        return SQLQuery(query=cleaned_query, parameters={})

    def get_token_tracker(self) -> Dict[str, int]:
        return {
            "prompt_tokens": self._prompt_tokens,
            "completion_tokens": self._completion_tokens,
            "total_tokens": self._prompt_tokens + self._completion_tokens,
        }
