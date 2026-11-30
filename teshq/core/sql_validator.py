"""
SQL Validation Layer for TESH-Query v2.

Enforces safety rules before any SQL is executed. Raises ValidationError
for any query that violates the rules. Never executes invalid SQL.

Uses sqlparse AST-based parsing for DDL/DML detection to avoid regex
bypass via clever casing, embedded comments, or whitespace tricks.
SELECT * and positional-param checks use targeted regex, but only after
string literals are stripped so false positives (e.g. WHERE url LIKE '%s%')
are not triggered.
"""

import re
from typing import List, Optional

import sqlparse
from sqlparse.sql import Statement

from teshq.core.validation import ValidationError


# Destructive statement types that must never be executed.
# sqlparse returns these as the stmt.get_type() value.
_BLOCKED_STATEMENT_TYPES = frozenset(
    {
        "DROP",
        "TRUNCATE",
        "ALTER",
        "CREATE",
        "ATTACH",
        "DETACH",
        "GRANT",
        "REVOKE",
        "EXEC",
        "EXECUTE",
        "COPY",
        "SHUTDOWN",
        "INSERT",
        "MERGE",
        "UPSERT",
        "CALL",
        "PRAGMA",
        "VACUUM",
        "REINDEX",
    }
)

# DDL/DML keyword tokens we block via AST token inspection when
# get_type() returns None or "UNKNOWN" (e.g. multi-keyword statements or CTEs).
_BLOCKED_KEYWORDS = frozenset(
    {
        "DROP",
        "TRUNCATE",
        "ALTER",
        "CREATE",
        "REPLACE",
        "ATTACH",
        "DETACH",
        "GRANT",
        "REVOKE",
        "EXEC",
        "EXECUTE",
        "COPY",
        "SHUTDOWN",
        "INSERT",
        "MERGE",
        "UPSERT",
        "CALL",
        "PRAGMA",
        "VACUUM",
        "REINDEX",
    }
)

# Keywords blocked only when they appear as the statement's top-level verb
# (or DDL/DML command), so UPDATE t SET col = :v WHERE ... remains allowed.
_TOP_LEVEL_BLOCKED_VERBS = frozenset({"SET", "LOAD", "IMPORT", "EXPORT"})

# Standalone non-SELECT verbs allowed by legacy callers when constrained with WHERE
_CONDITIONAL_DML_VERBS = frozenset({"DELETE", "UPDATE"})

# Regex for SELECT * check — AST wildcard check is primary; regex retained as belt-and-suspenders.
_SELECT_STAR_PATTERN = re.compile(r"\bSELECT\s+(?:ALL\s+|DISTINCT\s+)?\*", re.IGNORECASE)

# Named-param pattern (used to verify correct param style)
_NAMED_PARAM_PATTERN = re.compile(r":[a-zA-Z_][a-zA-Z0-9_]*")

# Positional-param pattern — applied ONLY on the SQL *after* string literals
# have been stripped to avoid false positives like WHERE url LIKE '%s%'.
_POSITIONAL_PARAM_PATTERN = re.compile(r"\?|\$\d+|%s")

# Regex that strips single-quoted string literals (handles '' escaping)
_STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")


def _strip_string_literals(sql: str) -> str:
    """Remove all single-quoted string literals from *sql*."""
    return _STRING_LITERAL_RE.sub("''", sql)


def _iter_significant_tokens(stmt: Statement):
    """Yield (token, depth) for non-whitespace, non-comment flattened tokens."""
    from sqlparse import tokens as T

    depth = 0
    for token in stmt.flatten():
        if token.is_whitespace:
            continue
        if token.ttype is not None and (token.ttype in T.Comment or str(token.ttype).startswith("Token.Comment")):
            continue
        val = token.value or ""
        if val == "(":
            yield token, depth
            depth += 1
        elif val == ")":
            depth = max(0, depth - 1)
            yield token, depth
        else:
            yield token, depth


def _extract_main_top_level_tokens(stmt: Statement):
    """
    Return depth-0 significant tokens belonging to the main statement,
    skipping any leading WITH (...) CTE definitions so CTE smuggling cannot
    hide DROP/INSERT or fake a WHERE clause on an outer DELETE/UPDATE.
    """
    all_sig = list(_iter_significant_tokens(stmt))
    top = [(tok, idx) for idx, (tok, depth) in enumerate(all_sig) if depth == 0 and tok.value != ";"]
    if not top:
        return []

    first_val = (getattr(top[0][0], "normalized", None) or top[0][0].value or "").strip().upper()
    if first_val != "WITH":
        return [tok for tok, _ in top]

    # Walk past WITH [RECURSIVE] name [(cols)] AS (...) [, name2 AS (...)]
    i = 1
    n = len(all_sig)
    while i < n:
        tok, depth = all_sig[i]
        val_u = (getattr(tok, "normalized", None) or tok.value or "").strip().upper()
        if depth == 0 and val_u in ("SELECT", "VALUES", "DELETE", "UPDATE", "INSERT", "DROP", "TRUNCATE",
                                    "ALTER", "CREATE", "REPLACE", "MERGE", "UPSERT", "GRANT", "REVOKE",
                                    "EXEC", "EXECUTE", "COPY", "SHUTDOWN", "ATTACH", "DETACH", "CALL",
                                    "PRAGMA", "VACUUM", "REINDEX", "SET"):
            break
        i += 1
    return [tok for tok, depth in all_sig[i:] if depth == 0 and tok.value != ";"]


def _get_first_keyword(stmt: Statement) -> str:
    """Return the normalized main statement verb (skipping leading CTEs and comments)."""
    main_tokens = _extract_main_top_level_tokens(stmt)
    if main_tokens:
        tok = main_tokens[0]
        return (getattr(tok, "normalized", None) or tok.value or "").strip().upper()

    from sqlparse import tokens as T

    for token, _ in _iter_significant_tokens(stmt):
        val = (getattr(token, "normalized", None) or token.value or "").strip().upper()
        if not val:
            continue
        if token.ttype in (T.Keyword.DML, T.Keyword.DDL):
            return val
        if val in _BLOCKED_KEYWORDS:
            return val
    return ""


def _requires_where(stmt: Statement) -> bool:
    """Return True if the main statement verb is DELETE or UPDATE."""
    kw = _get_first_keyword(stmt)
    return kw in _CONDITIONAL_DML_VERBS


def _has_where_clause(stmt: Statement) -> bool:
    """Return True if the outer main statement contains a WHERE keyword."""
    from sqlparse import tokens as T

    for token in _extract_main_top_level_tokens(stmt):
        if token.ttype is T.Keyword and (token.normalized or token.value).upper() == "WHERE":
            return True
    return False


def _has_disallowed_wildcard(stmt: Statement) -> bool:
    """
    Detect wildcard `*` projections (SELECT *, SELECT DISTINCT *, SELECT u.*,
    SELECT /* c */ *, SELECT id, *) while permitting aggregate calls like COUNT(*).
    """
    from sqlparse import tokens as T

    toks = [tok for tok, _ in _iter_significant_tokens(stmt)]
    for i, tok in enumerate(toks):
        if tok.ttype is T.Literal.String or (tok.ttype is not None and tok.ttype in T.Literal.String):
            continue
        if tok.ttype is T.Wildcard:
            is_func_arg = (
                i >= 2
                and toks[i - 1].value == "("
                and i + 1 < len(toks)
                and toks[i + 1].value == ")"
                and toks[i - 2].ttype not in (T.Keyword, T.Keyword.DML, T.Keyword.CTE, T.Operator, T.Punctuation)
                and not (toks[i - 2].value or "").endswith(".")
            )
            if not is_func_arg:
                return True
    return False


def validate_sql(sql: str, dialect: Optional[str] = None) -> None:
    """
    Validate SQL against safety rules using sqlparse AST analysis.

    Rules enforced:
    - No multiple SQL statements in a single call
    - No DROP / TRUNCATE / ALTER / CREATE / INSERT / MERGE / CALL / PRAGMA / GRANT / COPY / SHUTDOWN statements
    - No DELETE without WHERE clause
    - No UPDATE without WHERE clause
    - No SELECT * / SELECT u.* / SELECT DISTINCT * (COUNT(*) allowed)
    - No positional parameters (?, $1, %s) — must use :param_name syntax

    The optional ``dialect`` parameter (e.g. "SQLite", "PostgreSQL", "MySQL",
    "SQL Server (T-SQL)", "Oracle") is accepted for forward compatibility.
    Currently, the safety rules above are dialect-independent — dialect-specific
    keywords like TOP, ROWNUM, ILIKE are never blocked because the validator
    only inspects structural DDL/DML patterns, not SQL function or keyword names.

    Args:
        sql: The SQL string to validate.
        dialect: Optional SQL dialect string. Reserved for future dialect-specific
            validation rules.

    Raises:
        ValidationError: If any safety rule is violated.
    """
    if not sql or not sql.strip():
        return  # Empty SQL is handled upstream as a generation failure

    from sqlparse import tokens as T

    # Parse all statements (handles multi-statement input)
    parsed: List[Statement] = sqlparse.parse(sql)
    active_statements: List[Statement] = []
    for stmt in parsed:
        sig = [tok for tok, _ in _iter_significant_tokens(stmt) if tok.value != ";"]
        if sig:
            active_statements.append(stmt)

    if len(active_statements) > 1:
        raise ValidationError(
            "Multiple SQL statements are not allowed.",
            field="sql",
        )

    for stmt in active_statements:
        stmt_type: str = (stmt.get_type() or "").upper()

        # 1. Block DDL/admin by statement type
        if stmt_type in _BLOCKED_STATEMENT_TYPES:
            raise ValidationError(
                f"{stmt_type} statements are not allowed.",
                field="sql",
            )

        # 2. Block by main verb (catches CTE smuggling like WITH ... DROP/INSERT/SET)
        first_kw = _get_first_keyword(stmt)
        if first_kw in _BLOCKED_KEYWORDS or first_kw in _TOP_LEVEL_BLOCKED_VERBS:
            raise ValidationError(
                f"{first_kw} statements are not allowed.",
                field="sql",
            )

        # 3. Inspect all AST keyword/DDL/DML tokens across the entire statement
        #    (excluding comments and string literals) so CTEs/subqueries cannot embed
        #    destructive operations while preserving functions like REPLACE(col, 'a', 'b').
        for tok, depth in _iter_significant_tokens(stmt):
            if tok.ttype is not None and (tok.ttype in T.Literal or str(tok.ttype).startswith("Token.Literal")):
                continue
            val = (getattr(tok, "normalized", None) or tok.value or "").strip().upper()
            if not val:
                continue
            if val in ("REPLACE", "INSERT"):
                if tok.ttype is T.Keyword.DML:
                    raise ValidationError(f"{val} statements are not allowed.", field="sql")
            elif depth > 0 and val in _CONDITIONAL_DML_VERBS and tok.ttype is T.Keyword.DML:
                raise ValidationError(
                    f"{val} statements inside CTEs or subqueries are not allowed.",
                    field="sql",
                )
            elif val in _BLOCKED_KEYWORDS and (
                tok.ttype in (T.Keyword, T.Keyword.DDL, T.Keyword.DML, T.Keyword.CTE)
                or val in {"PRAGMA", "CALL", "EXEC", "EXECUTE", "ATTACH", "DETACH", "SHUTDOWN", "VACUUM", "REINDEX"}
            ):
                raise ValidationError(
                    f"{val} statements are not allowed.",
                    field="sql",
                )

        # 4. DELETE / UPDATE must have an outer WHERE clause
        if _requires_where(stmt) and not _has_where_clause(stmt):
            raise ValidationError(
                f"{first_kw} without WHERE clause is not allowed.",
                field="sql",
            )

        # 5. Wildcard SELECT * check via AST tokens (catches DISTINCT *, u.*, /*c*/ *)
        if _has_disallowed_wildcard(stmt):
            raise ValidationError(
                "SELECT * is not allowed. Specify explicit column names.",
                field="sql",
            )

    # Strip single-quoted string literals before regex belt-and-suspenders checks
    # so literals like WHERE msg = 'SELECT * test' or WHERE url LIKE '%s%' do not false-positive.
    stripped = _strip_string_literals(sql)

    # 6. Fallback SELECT * check on stripped SQL
    if _SELECT_STAR_PATTERN.search(stripped):
        raise ValidationError(
            "SELECT * is not allowed. Specify explicit column names.",
            field="sql",
        )

    # 7. Positional parameters check on stripped SQL
    if _POSITIONAL_PARAM_PATTERN.search(stripped):
        raise ValidationError(
            "Positional parameters (?, $1, %s) are not allowed. Use :param_name syntax.",
            field="sql",
        )
