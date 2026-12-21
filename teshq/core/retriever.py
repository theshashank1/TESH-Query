"""
Schema Retriever for TESH-Query v2.

Implements a vector-similarity-based schema retrieval pipeline that
selects only the Top-K most relevant tables for a given user query.
This keeps the LLM context window small even for schemas with 100+
tables.

The retriever builds an in-memory index from column descriptors in a
:class:`SchemaGraph` and scores each table against the user query
using TF-IDF cosine similarity (no external embedding service needed).

Usage::

    from teshq.core.retriever import SchemaRetriever

    retriever = SchemaRetriever(schema_graph)
    tables = retriever.retrieve("show monthly revenue by region", top_k=5)
    compressed = schema_graph.compressed_schema(tables)
"""

from __future__ import annotations

import math
import re
from collections import Counter

from typing import Dict, List, Optional

from teshq.core.schema_graph import SchemaGraph
from teshq.utils.logging import logger

# Re-use stop-words from schema_pruner to keep the two modules in sync
from teshq.core.schema_pruner import _STOP_WORDS

_ALPHA_TOKEN_RE = re.compile(r"[a-z]+")


def _tokenize(text: str) -> List[str]:
    """Split *text* into lowercase alpha tokens, excluding stop-words.

    Splits snake_case identifiers and handles simple plurals so that natural
    language queries match schema identifiers accurately.
    """
    clean_text = text.replace("_", " ").lower()
    raw_tokens = [
        tok
        for tok in _ALPHA_TOKEN_RE.findall(clean_text)
        if tok not in _STOP_WORDS and len(tok) > 1
    ]
    tokens: List[str] = []
    for tok in raw_tokens:
        tokens.append(tok)
        if tok.endswith("ies") and len(tok) > 3:
            singular = tok[:-3] + "y"
            if singular not in _STOP_WORDS and singular not in tokens:
                tokens.append(singular)
        elif tok.endswith("s") and len(tok) > 3 and not tok.endswith("ss"):
            singular = tok[:-1]
            if singular not in _STOP_WORDS and singular not in tokens:
                tokens.append(singular)
    return tokens


class SchemaRetriever:
    """Vector-similarity retriever over a :class:`SchemaGraph`.

    Builds a lightweight TF-IDF index from each table's name and column
    descriptors, then ranks tables by cosine similarity to the user query.
    """

    def __init__(self, schema_graph: SchemaGraph) -> None:
        self._graph = schema_graph
        # table_name → term-frequency vector (dict of token → count)
        self._tf: Dict[str, Counter] = {}
        # token → number of tables containing it
        self._df: Counter = Counter()
        self._num_tables: int = 0
        self._idf_cache: Dict[str, float] = {}
        self._doc_weights: Dict[str, Dict[str, float]] = {}
        self._doc_norms: Dict[str, float] = {}
        self._build_index()

    # ------------------------------------------------------------------
    # Index construction
    # ------------------------------------------------------------------

    def _build_index(self) -> None:
        """Build inverted index and precompute IDF weights and document norms."""
        self._num_tables = len(self._graph.tables)
        for table_name, col_descriptors in self._graph.tables.items():
            # Combine table name with all column descriptors
            doc_text = f"{table_name} " + " ".join(col_descriptors)
            tokens = _tokenize(doc_text)
            tf = Counter(tokens)
            self._tf[table_name] = tf
            for tok in tf:
                self._df[tok] += 1

        self._idf_cache = {
            tok: math.log((1 + self._num_tables) / (1 + df)) + 1
            for tok, df in self._df.items()
            if df > 0
        }
        for table_name, tf in self._tf.items():
            weights = {tok: count * self._idf_cache.get(tok, 0.0) for tok, count in tf.items()}
            self._doc_weights[table_name] = weights
            self._doc_norms[table_name] = math.sqrt(sum(w * w for w in weights.values()))

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    def _estimate_table_tokens(self, table_name: str) -> int:
        """Estimate the token count for a table in the compressed representation."""
        if table_name not in self._graph.tables:
            return 0
        cols_str = ", ".join(self._graph.tables[table_name])
        repr_str = f"TABLE {table_name}({cols_str})\n"
        return max(1, len(repr_str) // 4)

    def _select_seed_tables(self, nl_query: str, top_k: int) -> List[str]:
        """Rank schema tables against ``nl_query`` or fall back to most connected tables."""
        query_tokens = _tokenize(nl_query)
        if not query_tokens:
            logger.debug("No meaningful tokens in query — falling back to most connected tables")
            return self._graph.most_connected_tables(limit=top_k)
        query_tf = Counter(query_tokens)
        q_weights = {term: count * self._idf(term) for term, count in query_tf.items()}
        q_norm = math.sqrt(sum(w * w for w in q_weights.values()))
        if q_norm == 0:
            return self._graph.most_connected_tables(limit=top_k)

        scores: Dict[str, float] = {}
        for table_name, doc_weights in self._doc_weights.items():
            d_norm = self._doc_norms.get(table_name, 0.0)
            if d_norm == 0:
                continue
            dot = sum(qw * doc_weights.get(term, 0.0) for term, qw in q_weights.items())
            if dot > 0:
                scores[table_name] = dot / (q_norm * d_norm)

        if not scores:
            logger.debug("No tables matched query — falling back to most connected tables")
            return self._graph.most_connected_tables(limit=top_k)
        return sorted(scores, key=lambda t: scores[t], reverse=True)[:top_k]

    def _expand_fk_neighbors(self, candidates: List[str]) -> List[str]:
        """Append FK-connected neighbor tables without duplicating seed tables."""
        expanded: List[str] = list(candidates)
        for table in candidates:
            for neighbor in self._graph.neighbors(table):
                if neighbor not in expanded:
                    expanded.append(neighbor)
        return expanded

    def _prune_by_token_budget(self, candidates: List[str], budget_tokens: int) -> List[str]:
        """Keep ordered candidates within ``budget_tokens``, forcing at least the top table."""
        selected_tables: List[str] = []
        current_tokens = 0
        for table in candidates:
            table_tokens = self._estimate_table_tokens(table) + 5
            if current_tokens + table_tokens <= budget_tokens:
                selected_tables.append(table)
                current_tokens += table_tokens
            elif not selected_tables:
                selected_tables.append(table)
                current_tokens += table_tokens
                logger.warning(
                    f"Forcing first table {table} despite exceeding token budget ({current_tokens} > {budget_tokens})"
                )
        logger.info(
            f"Retrieved {len(selected_tables)}/{len(candidates)} tables "
            f"within budget of {budget_tokens} tokens (est: {current_tokens})"
        )
        return selected_tables

    def retrieve(
        self,
        nl_query: str,
        top_k: int = 10,
        expand_neighbors: bool = True,
        budget_tokens: Optional[int] = None,
    ) -> List[str]:
        """Return the *top_k* most relevant table names for *nl_query*.

        Args:
            nl_query: User's natural-language query.
            top_k: Maximum number of directly matched tables.
            expand_neighbors: If ``True``, also include FK-connected
                neighbours of matched tables (does not count towards
                *top_k* cap).
            budget_tokens: Optional maximum estimated token count for the retrieved schema.

        Returns:
            Ordered list of table names (most relevant first).
        """
        candidates = self._select_seed_tables(nl_query, top_k)
        if expand_neighbors:
            candidates = self._expand_fk_neighbors(candidates)
        if budget_tokens is None:
            return candidates
        return self._prune_by_token_budget(candidates, budget_tokens)

    # ------------------------------------------------------------------
    # Scoring helpers
    # ------------------------------------------------------------------

    def _idf(self, token: str) -> float:
        """Inverse document frequency with smoothing."""
        if token in self._idf_cache:
            return self._idf_cache[token]
        df = self._df.get(token, 0)
        if df == 0:
            return 0.0
        val = math.log((1 + self._num_tables) / (1 + df)) + 1
        self._idf_cache[token] = val
        return val

    def _cosine_score(self, query_tokens: List[str], doc_tf: Counter) -> float:
        """TF-IDF cosine similarity between *query_tokens* and a doc vector."""
        query_tf = Counter(query_tokens)
        dot = 0.0
        query_norm_sq = 0.0
        doc_norm_sq = 0.0

        for term, q_count in query_tf.items():
            idf = self._idf(term)
            q_weight = q_count * idf
            query_norm_sq += q_weight ** 2
            d_count = doc_tf.get(term, 0)
            if d_count:
                dot += q_weight * (d_count * idf)

        for term, d_count in doc_tf.items():
            d_weight = d_count * self._idf(term)
            doc_norm_sq += d_weight ** 2

        if query_norm_sq == 0 or doc_norm_sq == 0:
            return 0.0
        return dot / (math.sqrt(query_norm_sq) * math.sqrt(doc_norm_sq))
