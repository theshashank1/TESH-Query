"""
Schema Intelligence Layer for TESH-Query v2.

Converts introspected schema into a relational graph with FK relationships
and generates compressed, token-efficient schema summaries for LLM prompts.
"""

import json
import re
from typing import Any, Dict, List, Optional, Set

from pydantic import BaseModel

_TABLE_DEF_RE = re.compile(
    r"TABLE\s+([`\"\[]?[a-zA-Z0-9_.\-]+[`\"\]]?(?:\.[`\"\[]?[a-zA-Z0-9_.\-]+[`\"\]]?){0,2})\s*\((.*)\)",
    re.IGNORECASE,
)


def split_schema_cols(cols_str: str) -> List[str]:
    """Parse column definitions from schema string, respecting nested parentheses for types like DECIMAL(10, 2)."""
    cols = []
    current = []
    depth = 0
    for char in cols_str:
        if char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            depth = max(0, depth - 1)
            current.append(char)
        elif char == "," and depth == 0:
            cols.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if current:
        cols.append("".join(current).strip())
    return [c for c in cols if c]


class JoinEdge(BaseModel):
    """Represents a foreign-key join relationship between two tables."""

    left_table: str
    right_table: str
    left_column: str
    right_column: str


_FALLBACK_BUDGET_COL_HINTS = (
    "name", "status", "date", "created", "type", "amount",
    "total", "price", "quantity", "cost", "count",
)


class SchemaGraph(BaseModel):
    """Relational graph representation of a database schema."""

    tables: Dict[str, List[str]]  # table -> list of column descriptors
    joins: List[JoinEdge]
    summary: str
    dialect: str = "generic"  # e.g. "SQLite", "PostgreSQL", "MySQL", ...

    @classmethod
    def from_introspected(cls, schema_info: dict) -> "SchemaGraph":
        """
        Build a SchemaGraph from the output of introspect_db().

        Args:
            schema_info: Dict returned by teshq.core.introspect.introspect_db()

        Returns:
            A populated SchemaGraph instance.
        """
        tables: Dict[str, List[str]] = {}
        joins: List[JoinEdge] = []
        dialect = schema_info.get("dialect", "generic")

        for table_name, table_data in schema_info.get("tables", {}).items():
            pk_cols = set(table_data.get("primary_keys", []))
            fk_cols: Dict[str, str] = {}
            for fk in table_data.get("foreign_keys", []):
                referred = fk["referred_table"]
                for i, constrained_col in enumerate(fk["constrained_columns"]):
                    referred_cols = fk.get("referred_columns", [])
                    referred_col = referred_cols[i] if i < len(referred_cols) else "id"
                    fk_cols[constrained_col] = f"{referred}.{referred_col}"

            col_descriptors: List[str] = []
            for col in table_data.get("columns", []):
                name = col["name"]
                col_type = str(col["type"])
                if name in pk_cols:
                    col_descriptors.append(f"{name} PK")
                elif name in fk_cols:
                    col_descriptors.append(f"{name} FK→{fk_cols[name]}")
                else:
                    col_descriptors.append(f"{name} {col_type}")

            tables[table_name] = col_descriptors

            # Build JoinEdge entries from explicit foreign keys
            for fk in table_data.get("foreign_keys", []):
                referred_table = fk["referred_table"]
                for i, constrained_col in enumerate(fk["constrained_columns"]):
                    referred_cols = fk.get("referred_columns", [])
                    referred_col = referred_cols[i] if i < len(referred_cols) else "id"
                    joins.append(
                        JoinEdge(
                            left_table=table_name,
                            right_table=referred_table,
                            left_column=constrained_col,
                            right_column=referred_col,
                        )
                    )

        summary = cls._build_summary(tables, joins)
        return cls(tables=tables, joins=joins, summary=summary, dialect=dialect)

    @staticmethod
    def _resolve_schema_file_path(path: Optional[str]):
        """Locate the first existing schema file from explicit path, DB dir, or cwd."""
        from pathlib import Path
        from teshq.config.loader import get_database_url
        from teshq.config.paths import SCHEMA_DIR, get_db_schema_path

        if path:
            return Path(path)
        candidates = []
        db_url = get_database_url()
        if db_url:
            candidates.append(get_db_schema_path(db_url).parent / "schema.json")
        candidates.extend([SCHEMA_DIR / "schema.json", Path("schema.json")])
        return next((candidate for candidate in candidates if candidate.exists()), None)

    @classmethod
    def from_schema_file(cls, path: Optional[str] = None) -> "SchemaGraph":
        """
        Load SchemaGraph from a schema.json file.
        Searches path, then database schema path, then default SCHEMA_DIR.
        """
        target_path = cls._resolve_schema_file_path(path)
        if not target_path or not target_path.exists():
            return cls(tables={}, joins=[], summary="")

        try:
            if target_path.suffix.lower() != ".json":
                return cls.from_text(target_path.read_text(encoding="utf-8"))
            with open(target_path, "r", encoding="utf-8") as fh:
                return cls.from_introspected(json.load(fh))
        except Exception as exc:
            from teshq.utils.logging import logger
            logger.warning("Failed to load schema file", path=str(target_path), error=str(exc))
            return cls(tables={}, joins=[], summary="")

    @classmethod
    def from_text(cls, schema_text: str, dialect: str = "generic") -> "SchemaGraph":
        """Parse a compressed schema text string into a SchemaGraph."""
        tables: Dict[str, List[str]] = {}
        joins: List[JoinEdge] = []
        for raw_line in (schema_text or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.upper().startswith("TABLE "):
                m = _TABLE_DEF_RE.match(line)
                if m:
                    tbl_name = m.group(1).replace("`", "").replace('"', "").replace("[", "").replace("]", "")
                    cols_blob = m.group(2).strip()
                    cols = split_schema_cols(cols_blob) if cols_blob else []
                    tables[tbl_name] = cols
            elif "→" in line or "->" in line:
                sep = "→" if "→" in line else "->"
                parts = line.split(sep, 1)
                if len(parts) == 2 and "." in parts[0] and "." in parts[1]:
                    lt, lc = parts[0].strip().rsplit(".", 1)
                    rt, rc = parts[1].strip().rsplit(".", 1)
                    joins.append(
                        JoinEdge(
                            left_table=lt,
                            right_table=rt,
                            left_column=lc,
                            right_column=rc,
                        )
                    )
        summary = cls._build_summary(tables, joins)
        return cls(tables=tables, joins=joins, summary=summary, dialect=dialect)

    def get_all_tables(self) -> List[str]:
        """Return list of all table names."""
        return list(self.tables.keys())

    def get_columns_for_table(self, table_name: str) -> List[Dict[str, Any]]:
        """Return structured column information for a table."""
        descriptors = self.tables.get(table_name, [])
        cols = []
        for desc in descriptors:
            stripped = desc.strip()
            if not stripped:
                continue
            name, _, rest = stripped.partition(" ")
            rest = rest.strip()
            tokens = rest.split()
            is_pk = "PK" in tokens
            if is_pk:
                rest_no_pk = " ".join(tok for tok in tokens if tok != "PK").strip()
                ctype = rest_no_pk if rest_no_pk and not rest_no_pk.startswith("FK→") else "TEXT"
            elif not rest or rest.startswith("FK→"):
                ctype = "TEXT"
            else:
                ctype = rest
            cols.append({"name": name, "type": ctype, "primary_key": is_pk})
        return cols

    def get_foreign_keys_for_table(self, table_name: str) -> List[Dict[str, str]]:
        """Return foreign keys where table_name is the left table."""
        fks = []
        for edge in self.joins:
            if edge.left_table == table_name:
                fks.append({
                    "constrained_column": edge.left_column,
                    "referred_table": edge.right_table,
                    "referred_column": edge.right_column,
                })
        return fks

    @staticmethod
    def _build_summary(tables: Dict[str, List[str]], joins: List[JoinEdge]) -> str:
        """Generate a one-line-per-table compressed schema summary."""
        lines: List[str] = []
        for table_name, cols in tables.items():
            cols_str = ", ".join(cols)
            lines.append(f"TABLE {table_name}({cols_str})")
        if joins:
            lines.append("")
            lines.append("JOINS:")
            for edge in joins:
                lines.append(f"{edge.left_table}.{edge.left_column} → {edge.right_table}.{edge.right_column}")
        return "\n".join(lines)

    def get_table_columns(self, table_name: str) -> List[str]:
        """Return just column names (no type descriptors) for a table.

        Args:
            table_name: Table name (supports schema-qualified like 'schema.table').

        Returns:
            List of column name strings (e.g. ["id", "name", "created_at"]).
        """
        col_descriptors = self.tables.get(table_name, [])
        return [desc.split()[0] for desc in col_descriptors if desc and desc.strip()]

    def compressed_schema(self, table_names: List[str]) -> str:
        """
        Return a compressed schema string for the given subset of tables.

        Args:
            table_names: Tables to include in the output.

        Returns:
            Compressed schema string suitable for LLM prompts.
        """
        lines: List[str] = []
        for table_name in table_names:
            if table_name in self.tables:
                cols_str = ", ".join(self.tables[table_name])
                lines.append(f"TABLE {table_name}({cols_str})")

        relevant_joins = [
            j for j in self.joins if j.left_table in table_names and j.right_table in table_names
        ]
        if relevant_joins:
            lines.append("")
            lines.append("JOINS:")
            for edge in relevant_joins:
                lines.append(f"{edge.left_table}.{edge.left_column} → {edge.right_table}.{edge.right_column}")

        return "\n".join(lines)

    @staticmethod
    def _select_level2_col(col_desc: str, query_words: Set[str]) -> Optional[str]:
        """Keep PK/FK descriptors and columns relevant to ``query_words`` (or common metrics)."""
        col_name = col_desc.split()[0]
        if " PK" in col_desc or " FK→" in col_desc:
            return col_desc
        if query_words:
            if set(col_name.lower().split("_")) & query_words:
                return col_name
            return None
        if any(hint in col_name.lower() for hint in _FALLBACK_BUDGET_COL_HINTS):
            return col_name
        return None

    def _render_budget_compressed(
        self,
        table_names: List[str],
        select_col_fn,
        fallback_first_col: bool = False,
    ) -> str:
        """Render ``table_names`` and relevant JOIN lines using ``select_col_fn`` per column."""
        lines: List[str] = []
        for table_name in table_names:
            raw_cols = self.tables.get(table_name)
            if raw_cols is None:
                continue
            compact_cols = [
                formatted for col_desc in raw_cols
                if col_desc and col_desc.strip()
                and (formatted := select_col_fn(col_desc)) is not None
            ]
            if fallback_first_col and not compact_cols and raw_cols:
                compact_cols = [raw_cols[0]]
            lines.append(f"TABLE {table_name}({', '.join(compact_cols)})")

        relevant_joins = [
            j for j in self.joins if j.left_table in table_names and j.right_table in table_names
        ]
        if relevant_joins:
            lines.extend(["", "JOINS:"])
            lines.extend(
                f"{edge.left_table}.{edge.left_column} → {edge.right_table}.{edge.right_column}"
                for edge in relevant_joins
            )
        return "\n".join(lines)

    def compressed_schema_within_budget(
        self,
        table_names: List[str],
        max_tokens: int,
        query_words: Optional[Set[str]] = None,
    ) -> str:
        """
        Generate compressed schema, shortening descriptors or dropping less critical columns if it exceeds token budget.

        Args:
            table_names: Tables to include.
            max_tokens: Approximate token budget.
            query_words: Optional set of lowercased words from the user query.
                Used in Level 2 compression to keep columns relevant to the query
                instead of relying on hardcoded column name patterns.
        """
        schema_str = self.compressed_schema(table_names)
        if len(schema_str) // 4 <= max_tokens:
            return schema_str

        level1_str = self._render_budget_compressed(
            table_names,
            lambda col_desc: col_desc if (" PK" in col_desc or " FK→" in col_desc) else col_desc.split()[0],
        )
        if len(level1_str) // 4 <= max_tokens:
            return level1_str

        _query_words = query_words or set()
        return self._render_budget_compressed(
            table_names,
            lambda col_desc: self._select_level2_col(col_desc, _query_words),
            fallback_first_col=True,
        )

    def neighbors(self, table_name: str) -> List[str]:
        """Return all tables directly FK-connected to the given table."""
        result: List[str] = []
        for edge in self.joins:
            if edge.left_table == table_name and edge.right_table not in result:
                result.append(edge.right_table)
            elif edge.right_table == table_name and edge.left_table not in result:
                result.append(edge.left_table)
        return result

    def most_connected_tables(self, limit: int = 5) -> List[str]:
        """Return the tables with the most FK connections, up to *limit*."""
        counts: Dict[str, int] = {t: 0 for t in self.tables}
        for edge in self.joins:
            counts[edge.left_table] = counts.get(edge.left_table, 0) + 1
            counts[edge.right_table] = counts.get(edge.right_table, 0) + 1
        sorted_tables = sorted(counts, key=lambda t: counts[t], reverse=True)
        return sorted_tables[:limit]
