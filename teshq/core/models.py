"""
Core Pydantic models for TESH-Query v2.

These are the canonical data structures shared between the CLI layer,
the core engine, and the public SDK API. No CLI or database imports
belong here — pure data models only.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# LLM / SQL Generation
# ---------------------------------------------------------------------------


class QueryPlan(BaseModel):
    """Stage 1 output: structured plan describing what the SQL query should do."""

    tables: List[str]
    filters: List[str]
    aggregations: List[str]
    joins_needed: List[str]


class SQLQuery(BaseModel):
    """Structured output from the LLM SQL generator."""

    query: str = Field(..., description="The SQL statement with :named_params placeholders")
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="Named parameter values matching placeholders in `query`",
    )

    def is_read_only(self) -> bool:
        """Return True if the query is a single read-only SELECT/VALUES statement (prevents multi-statement/CTE bypass)."""
        if not self.query or not self.query.strip():
            return False

        import sqlparse
        from sqlparse import tokens as T

        parsed = sqlparse.parse(self.query)
        active_stmts = []
        for stmt in parsed:
            sig = []
            depth = 0
            for tok in stmt.flatten():
                if tok.is_whitespace:
                    continue
                if tok.ttype is not None and (tok.ttype in T.Comment or str(tok.ttype).startswith("Token.Comment")):
                    continue
                if tok.value == ";":
                    continue
                val = tok.value or ""
                if val == "(":
                    sig.append((tok, depth))
                    depth += 1
                elif val == ")":
                    depth = max(0, depth - 1)
                    sig.append((tok, depth))
                else:
                    sig.append((tok, depth))
            if sig:
                active_stmts.append((stmt, sig))

        if len(active_stmts) != 1:
            return False

        stmt, sig = active_stmts[0]

        # Reject mutating/DDL/DML statements anywhere outside literals/comments
        disallowed = {
            "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE",
            "MERGE", "UPSERT", "ATTACH", "DETACH", "GRANT", "REVOKE", "EXEC",
            "EXECUTE", "COPY", "SHUTDOWN", "CALL", "PRAGMA", "VACUUM", "REINDEX",
        }
        for tok, _ in sig:
            if tok.ttype is not None and (tok.ttype in T.Literal or str(tok.ttype).startswith("Token.Literal")):
                continue
            val_u = (getattr(tok, "normalized", None) or tok.value or "").strip().upper()
            if val_u == "REPLACE" and tok.ttype is T.Keyword.DML:
                return False
            if val_u in disallowed and (
                tok.ttype in (T.Keyword, T.Keyword.DDL, T.Keyword.DML, T.Keyword.CTE)
                or val_u in {"PRAGMA", "CALL", "EXEC", "EXECUTE", "ATTACH", "DETACH", "SHUTDOWN", "VACUUM", "REINDEX"}
            ):
                return False

        # Find the main top-level verb (skipping leading WITH CTE bodies)
        top = [(tok, idx) for idx, (tok, depth) in enumerate(sig) if depth == 0]
        if not top:
            return False

        first_u = (getattr(top[0][0], "normalized", None) or top[0][0].value or "").strip().upper()
        if first_u in ("SELECT", "VALUES"):
            return True
        if first_u == "WITH":
            for tok, depth in sig[1:]:
                if depth == 0:
                    val_u = (getattr(tok, "normalized", None) or tok.value or "").strip().upper()
                    if val_u in ("SELECT", "VALUES"):
                        return True
                    if tok.ttype in (T.Keyword.DML, T.Keyword.DDL):
                        return False
        return False


# ---------------------------------------------------------------------------
# Schema Introspection
# ---------------------------------------------------------------------------


class ColumnInfo(BaseModel):
    """Metadata about a single database column."""

    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    foreign_key: Optional[str] = Field(
        None,
        description="Referenced table.column, e.g. 'users.id'",
    )
    default: Optional[str] = None


class TableInfo(BaseModel):
    """Metadata about a single database table."""

    name: str
    columns: List[ColumnInfo] = Field(default_factory=list)
    row_count_estimate: Optional[int] = None

    def compressed_repr(self) -> str:
        """
        Return a compact, token-efficient schema line for LLM consumption.

        Example: "TABLE users (id INT PK, name TEXT NN, email TEXT NN)"
        """
        col_parts = []
        for col in self.columns:
            flags = []
            if col.primary_key:
                flags.append("PK")
            if not col.nullable:
                flags.append("NN")
            if col.foreign_key:
                flags.append(f"FK→{col.foreign_key}")
            suffix = " " + " ".join(flags) if flags else ""
            col_parts.append(f"{col.name} {col.type}{suffix}")
        return f"TABLE {self.name} ({', '.join(col_parts)})"


class SchemaInfo(BaseModel):
    """Full database schema snapshot."""

    tables: Dict[str, TableInfo] = Field(default_factory=dict)
    dialect: str = "unknown"
    database_name: Optional[str] = None

    def to_compressed_text(self) -> str:
        """
        Convert schema to a compact text representation for LLM prompts.

        Reduces token usage by 60–80% vs raw JSON schema.
        """
        lines = []
        if self.database_name:
            lines.append(f"# Database: {self.database_name} ({self.dialect})")
        for table in self.tables.values():
            lines.append(table.compressed_repr())
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Query Execution
# ---------------------------------------------------------------------------


class QueryResult(BaseModel):
    """The full result of a TESH-Query execution."""

    sql: str = Field(..., description="The SQL that was actually executed")
    parameters: Dict[str, Any] = Field(default_factory=dict)
    rows: List[Dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    columns: List[str] = Field(default_factory=list)
    execution_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def cost_estimate_usd(self) -> float:
        """Rough cost estimate using gemini-2.0-flash-lite pricing."""
        INPUT_COST_PER_1K = 0.000075
        OUTPUT_COST_PER_1K = 0.0003
        return (self.prompt_tokens / 1000 * INPUT_COST_PER_1K) + (
            self.completion_tokens / 1000 * OUTPUT_COST_PER_1K
        )

    def is_empty(self) -> bool:
        return self.row_count == 0
