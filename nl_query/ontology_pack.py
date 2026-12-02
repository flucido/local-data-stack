"""
ontology_pack.py — Concept-first prompt packer over the compiled ontology bundle.

Replaces the BM25-pruned DDL half of the two-hop prompt with a certified,
budget-capped context block. Given a user question, the packer runs four
passes in budget order (Python port of desktop/src/ontology_pruner.rs,
source spec §6.1):

  1. Concepts  (<= 220 tokens) — FTS-match certified concepts via
     concepts_fts (porter unicode61): a concept qualifies only with
     >= MIN_TOKEN_OVERLAPS distinct question-token hits (stopword
     glue dropped), then packs best bm25() first, capped at
     MAX_CONCEPTS
  2. Joins     (<= 100 tokens) — exact join edges whose endpoints are both
     in the active table set (required tables + the bundle-resolved
     school dim when the question mentions a school)
  3. Columns   (<= 370 tokens) — active-table columns prioritized by
     concept-SQL mention > role key > dim/flag > rest, select_ok enforced
     (key columns are packed for join context but never rendered)
  4. Footer    (<=  60 tokens) — the k-anonymity policy rules, emitted last

The packed block follows the §4.4 shape:

    [METRICS]
    - Chronic Absenteeism Rate (unit: rate_0_1, k>=5):
      SQL: SUM(CASE WHEN is_chronic_absent THEN 1 ELSE 0 END) * 1.0 / ...
      REQUIRED FILTER: eligible_days >= 31

    [TABLES]
    - schema.table (alias): col (TYPE; values: 'a','b'), col (TYPE)

    [JOINS]
    - att.school_code = sch.school_code

    [RULES]
    - DuckDB SQL only. Suppress groups with COUNT(DISTINCT student_id_hash) < 5.
    - Place HAVING before ORDER BY/LIMIT: SELECT … GROUP BY x HAVING COUNT(DISTINCT student_id_hash) >= 5 ORDER BY …

A question with no concept match returns fallback=True with an empty
prompt_block — the caller substitutes the legacy BM25-pruned DDL in that
case (no BM25 logic lives here). Passing the caller's pruned table set
(pruned_tables=...) loads the bundle's column rows for the bundle-covered
tables among it into the fallback context (a deliberate divergence, final-
review I3): the guard's restricted-column check then stays live for
fallback questions over curated tables — the context never grows
matched_concepts or a prompt block, and the matched path ignores the
parameter entirely.

FTS matching (final-review C1(b), a deliberate divergence from the
Rust reference, which OR-matches every token): stopword glue drops out
of the OR query — the review's list (from/by/in/to/has/show/the/of/
at/for/each/and/or/a) plus the generic warehouse nouns that matched
concept text vacuously on the holdout (student(s), count(s), level) —
and a concept qualifies only when >= MIN_TOKEN_OVERLAPS distinct
question tokens hit its FTS text (per-token MATCH queries, so the
porter tokenizer runs on both sides and the stemming parity is exact).
One shared token ("school" -> "out-of-school suspension", "from" ->
"Distance from Standard") is not a concept match; a question whose
tokens are all glue, or that shares fewer than two tokens with every
concept, falls back to the BM25 DDL by design.

Usage:
    pack = OntologyPack("data/ontology_bundle.db")
    ctx = pack.pack_for_query("chronic absenteeism rate by school")
    block = ctx.prompt_block if not ctx.fallback else bm25_pruned_ddl
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

# ── Token budgets (source spec §4.3 / §6.1) ─────────────────────────────

BUDGET_CONCEPTS = 220
BUDGET_JOINS = 100
BUDGET_COLUMNS = 370
BUDGET_FOOTER = 60
MAX_CONCEPTS = 3

# ── FTS matching (final-review C1(b)) ───────────────────────────────────

# Common question glue dropped from the OR query and the overlap count.
# The first row is the review's list; the second row is the generic
# warehouse-question vocabulary that matched certified concept text
# vacuously over the holdout ("chronically absent STUDENTS", "absence
# COUNT", "Student LEVEL" labels) — dropping them leaves every real
# concept question >= 2 overlaps on its distinctive tokens.
FTS_STOPWORDS: frozenset[str] = frozenset(
    {
        "from",
        "by",
        "in",
        "to",
        "has",
        "show",
        "the",
        "of",
        "at",
        "for",
        "each",
        "and",
        "or",
        "a",
        "student",
        "students",
        "count",
        "counts",
        "level",
    }
)

# A concept qualifies only with this many distinct question-token hits
# against its FTS text (porter-stemmed on both sides).
MIN_TOKEN_OVERLAPS = 2

# Anchors rendered inline per column (the compiler caps at the same value).
MAX_ANCHORS_PER_COL = 8

# School dimension activated when the question mentions a school-ish word.
# The dim resolves from the bundle at open time (see resolve_school_dim):
# prefer the reference-pinned name (Rust parity for bundles that curate
# it), then any table whose unqualified name starts with dim_school — the
# certified bundle curates main_core.dim_schools. A bundle with no school
# dim activates nothing (no phantom tables).
SCHOOL_DIM_TABLE = "main_core.dim_school"
SCHOOL_DIM_PREFIX = "dim_school"
SCHOOL_KEYWORDS = ("school", "campus", "site", "elementary", "middle", "high")


# ── Packed result (the contract consumed by the guards and harness) ────


@dataclass
class PackedContext:
    """Certified context packed for one user question."""

    bundle_version: str
    k_anonymity_min: int
    matched_concepts: list[dict[str, Any]]
    joins: list[dict[str, Any]]
    columns: list[dict[str, Any]]
    prompt_block: str
    estimated_tokens: int
    fallback: bool


# ── Helpers (§6.1 ports) ────────────────────────────────────────────────


def _estimate_tokens(text: str) -> int:
    """Fast token estimate (~3.8 chars/token); matches compile_ontology."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 3.8))


def _content_tokens(user_query: str) -> list[str]:
    """Lowercased alnum/_ tokens (len >= 2) with FTS_STOPWORDS dropped.

    The same token stream build_fts5_or_query joins and the per-token
    qualification queries count, so the OR query and the overlap gate
    always agree on what counts as evidence.
    """
    tokens: list[str] = []
    current: list[str] = []
    for ch in user_query:
        if ch.isalnum() or ch == "_":
            current.append(ch)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return [
        token.lower() for token in tokens if len(token) >= 2 and token.lower() not in FTS_STOPWORDS
    ]


def build_fts5_or_query(user_query: str) -> str | None:
    """Build the FTS5 OR query: quoted content tokens of the question.

    Mirrors build_fts5_or_query in the Rust reference — punctuation and
    short tokens are dropped, the rest are lowercased, double-quoted,
    and joined with " OR " — with one deliberate divergence: FTS_STOPWORDS
    (final-review C1(b)) drop out too, so question glue like "from" can
    never match "Distance from Standard" on its own. Returns None when no
    usable token remains.
    """
    quoted = [f'"{token}"' for token in _content_tokens(user_query)]
    return " OR ".join(quoted) if quoted else None


def mentions_school(question: str) -> bool:
    """True when the question mentions a school-level keyword (§6.1)."""
    q = question.lower()
    return any(keyword in q for keyword in SCHOOL_KEYWORDS)


def resolve_school_dim(tables: set[str]) -> list[str]:
    """Resolve the school-dim table(s) to activate on a school mention.

    Preference order (deterministic): the reference-pinned name when the
    bundle curates it (Rust parity), then any table whose unqualified name
    starts with dim_school (e.g. the certified main_core.dim_schools),
    sorted by name. A bundle without a school dim resolves to nothing — no
    phantom table is ever activated.
    """
    if SCHOOL_DIM_TABLE in tables:
        return [SCHOOL_DIM_TABLE]
    return sorted(
        table for table in tables if table.rsplit(".", 1)[-1].startswith(SCHOOL_DIM_PREFIX)
    )


def _json_list(raw: str | None) -> list[str]:
    """Parse a JSON-list bundle column, defaulting to [] on bad input."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _render_column(col: dict[str, Any]) -> str:
    """One pruned column: `col (TYPE)` or `col (TYPE; values: 'a','b')`."""
    if col["anchors"]:
        vals = ",".join(f"'{a}'" for a in col["anchors"][:MAX_ANCHORS_PER_COL])
        return f"{col['col_name']} ({col['col_type']}; values: {vals})"
    return f"{col['col_name']} ({col['col_type']})"


def _format_hop1_block(
    concepts: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    joins: list[dict[str, Any]],
    footer: str,
    k_anonymity_min: int,
) -> str:
    """Render the packed block in the §4.4 shape (METRICS/TABLES/JOINS/RULES)."""
    out: list[str] = []

    if concepts:
        out.append("[METRICS]")
        for c in concepts:
            k_note = f", k>={k_anonymity_min}" if c["requires_k_suppression"] else ""
            out.append(f"- {c['label']} (unit: {c['unit']}{k_note}):")
            out.append(f"  SQL: {c['sql_expr']}")
            if c["required_filters"]:
                out.append(f"  REQUIRED FILTER: {' AND '.join(c['required_filters'])}")
        out.append("")

    if columns:
        out.append("[TABLES]")
        by_table: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for col in columns:
            by_table.setdefault((col["table_name"], col["table_alias"]), []).append(col)
        for (table, alias), cols in sorted(by_table.items()):
            rendered = [_render_column(c) for c in cols if c["select_ok"]]
            out.append(f"- {table} ({alias}):")
            out.append(f"  {', '.join(rendered)}")
        out.append("")

    if joins:
        out.append("[JOINS]")
        out.extend(f"- {j['join_sql']}" for j in joins)
        out.append("")

    out.append(footer)
    return "\n".join(out)


# ── The packer ──────────────────────────────────────────────────────────


class OntologyPack:
    """Read-only packer over a compiled ontology_bundle.db (Task 1 artifact).

    The school dim is resolved from the bundle's tables at open time
    (see resolve_school_dim), so a school mention activates the dim the
    bundle actually curates.
    """

    _CONCEPTS_SQL = """
        SELECT c.id, c.kind, c.label, c.sql_expr, c.required_tables_json,
               c.required_filters_json, c.unit, c.requires_k_suppression,
               c.genui_archetypes_json, c.token_est
        FROM concepts_fts f
        JOIN concepts c ON c.id = f.concept_id
        WHERE concepts_fts MATCH ?
        ORDER BY bm25(concepts_fts)
        LIMIT 10
    """
    _JOINS_SQL = "SELECT left_table, right_table, join_sql, cardinality, token_est FROM joins"
    _COLUMNS_SQL = (
        "SELECT table_name, table_alias, col_name, col_type, role, pii, "
        "select_ok, anchors_json, token_est FROM columns"
    )
    # One concept-id set per question token (the qualification gate's
    # per-token probe — porter stems both sides inside FTS5).
    _TOKEN_SQL = "SELECT concept_id FROM concepts_fts WHERE concepts_fts MATCH ?"

    def __init__(self, db_path: str) -> None:
        """Open the compiled bundle read-only.

        Raises FileNotFoundError when db_path is missing, and surfaces
        sqlite3.DatabaseError (read-only open, nothing modified) when the
        file exists but is not a valid SQLite bundle.
        """
        path = Path(db_path)
        if not path.exists():
            raise FileNotFoundError(f"ontology bundle not found: {db_path}")

        conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
        try:
            self._bundle_version = self._read_meta(conn, "bundle_version", "unknown")
            k_raw = self._read_meta(conn, "k_anonymity_min", "5")
            try:
                self._k_anonymity_min = int(k_raw)
            except ValueError:
                self._k_anonymity_min = 5
            bundle_tables = {
                row[0] for row in conn.execute("SELECT DISTINCT table_name FROM columns")
            }
            self._school_dim_tables = resolve_school_dim(bundle_tables)
        except sqlite3.DatabaseError:
            conn.close()
            raise
        self._conn = conn

    @staticmethod
    def _read_meta(conn: sqlite3.Connection, key: str, default: str) -> str:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def pack_for_query(
        self,
        question: str,
        pruned_tables: list[str] | None = None,
    ) -> PackedContext:
        """Pack the certified context block for one user question.

        The four passes run in budget order (concepts, joins, columns,
        footer); each pass stops at its own token budget. A question with
        no concept match returns fallback=True with an empty prompt_block —
        the caller then substitutes the BM25-pruned DDL.

        pruned_tables (final-review I3): the BM25-pruned table names the
        model actually saw. On a no-concept-match the fallback context
        loads the bundle's column rows for the bundle-covered tables among
        them — still fallback=True, empty matched_concepts, empty
        prompt_block, zero estimated tokens — so the guard's
        restricted-column check keeps firing in fallback mode. None (the
        default) keeps the bare fallback context: without the pruned set
        the packer cannot know what the model saw. The matched path
        ignores pruned_tables (its active set comes from the concepts).
        """
        concepts, used_concepts = self._select_concepts(question, BUDGET_CONCEPTS)
        if not concepts:
            return PackedContext(
                bundle_version=self._bundle_version,
                k_anonymity_min=self._k_anonymity_min,
                matched_concepts=[],
                joins=[],
                columns=self._fallback_columns(pruned_tables),
                prompt_block="",
                estimated_tokens=0,
                fallback=True,
            )

        total_tokens = used_concepts

        active_tables = {table for c in concepts for table in c["required_tables"]}
        if mentions_school(question):
            active_tables.update(self._school_dim_tables)

        joins, used_joins = self._select_joins(active_tables, BUDGET_JOINS)
        total_tokens += used_joins
        active_tables.update(j["left_table"] for j in joins)
        active_tables.update(j["right_table"] for j in joins)

        columns, used_columns = self._select_columns(active_tables, concepts, BUDGET_COLUMNS)
        total_tokens += used_columns

        footer = (
            "[RULES]\n- DuckDB SQL only. Suppress groups with "
            f"COUNT(DISTINCT student_id_hash) < {self._k_anonymity_min}."
            "\n- Place HAVING before ORDER BY/LIMIT: SELECT … GROUP BY x "
            f"HAVING COUNT(DISTINCT student_id_hash) >= {self._k_anonymity_min} "
            "ORDER BY …"
        )
        total_tokens += min(BUDGET_FOOTER, _estimate_tokens(footer))

        prompt_block = _format_hop1_block(concepts, columns, joins, footer, self._k_anonymity_min)

        return PackedContext(
            bundle_version=self._bundle_version,
            k_anonymity_min=self._k_anonymity_min,
            matched_concepts=concepts,
            joins=joins,
            columns=columns,
            prompt_block=prompt_block,
            estimated_tokens=total_tokens,
            fallback=False,
        )

    @staticmethod
    def _row_to_column(row: tuple) -> dict[str, Any]:
        """One packed column dict from a bundle columns-row select."""
        return {
            "table_name": row[0],
            "table_alias": row[1],
            "col_name": row[2],
            "col_type": row[3],
            "role": row[4],
            "pii": row[5],
            "select_ok": bool(row[6]),
            "anchors": _json_list(row[7]),
            "token_est": max(1, row[8]),
        }

    def _fallback_columns(self, pruned_tables: list[str] | None) -> list[dict[str, Any]]:
        """Bundle column rows for the bundle-covered tables in the pruned set.

        Final-review I3: the guard's restricted-column check keys by bare
        name off ctx.columns, so loading these rows keeps that check live
        for a no-concept-match question — without growing
        matched_concepts, the prompt block, or the token estimate. Bare
        pruned names resolve by suffix, the same way the guard's
        allowlist resolves bare table references.
        """
        if not pruned_tables:
            return []
        wanted = {str(name).lower() for name in pruned_tables}
        suffixes = {name.rsplit(".", 1)[-1] for name in wanted}
        columns: list[dict[str, Any]] = []
        for row in self._conn.execute(self._COLUMNS_SQL):
            table = row[0].lower()
            if table not in wanted and table.rsplit(".", 1)[-1] not in suffixes:
                continue
            columns.append(self._row_to_column(row))
        return columns

    def _select_concepts(self, question: str, budget: int) -> tuple[list[dict[str, Any]], int]:
        """Pass 1: FTS-match certified concepts, best bm25 first, in budget.

        Qualification (final-review C1(b)): a concept must be hit by >=
        MIN_TOKEN_OVERLAPS distinct question tokens — counted with one
        MATCH query per content token, so the FTS5 porter tokenizer
        stems both sides exactly the way the index does. A concept hit
        by a single shared token never qualifies, whatever its bm25
        rank; a question with no qualifying concept falls back to the
        BM25 DDL at the caller.
        """
        fts_query = build_fts5_or_query(question)
        if fts_query is None:
            return [], 0

        overlap_counts: dict[str, int] = {}
        for token in _content_tokens(question):
            for (concept_id,) in self._conn.execute(self._TOKEN_SQL, (f'"{token}"',)):
                overlap_counts[concept_id] = overlap_counts.get(concept_id, 0) + 1
        qualified = {
            concept_id for concept_id, hits in overlap_counts.items() if hits >= MIN_TOKEN_OVERLAPS
        }
        if not qualified:
            return [], 0

        selected: list[dict[str, Any]] = []
        used = 0
        for row in self._conn.execute(self._CONCEPTS_SQL, (fts_query,)).fetchall():
            if row[0] not in qualified:
                continue
            if len(selected) >= MAX_CONCEPTS:
                break
            concept = {
                "id": row[0],
                "kind": row[1],
                "label": row[2],
                "sql_expr": row[3],
                "required_tables": _json_list(row[4]),
                "required_filters": _json_list(row[5]),
                "unit": row[6] or "count",
                "requires_k_suppression": bool(row[7]),
                "genui_archetypes": _json_list(row[8]),
                "token_est": max(1, row[9]),
            }
            if used + concept["token_est"] <= budget:
                used += concept["token_est"]
                selected.append(concept)
        return selected, used

    def _select_joins(
        self, active_tables: set[str], budget: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Pass 2: exact join edges with both endpoints active, in budget."""
        if len(active_tables) < 2:
            return [], 0

        selected: list[dict[str, Any]] = []
        used = 0
        for left, right, sql, cardinality, token_est in self._conn.execute(self._JOINS_SQL):
            if left not in active_tables or right not in active_tables:
                continue
            est = max(1, token_est)
            if used + est <= budget:
                used += est
                selected.append(
                    {
                        "left_table": left,
                        "right_table": right,
                        "join_sql": sql,
                        "cardinality": cardinality,
                        "token_est": est,
                    }
                )
        return selected, used

    def _select_columns(
        self, active_tables: set[str], concepts: list[dict[str, Any]], budget: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Pass 3: pruned columns for the active tables, in budget.

        Priority: mentioned in matched concept SQL (0) > role key (1) >
        dim/flag (2) > rest (3); ties break on token_est (stable in table
        order). select_ok is enforced — except key columns, which are
        packed for join context but never rendered.
        """
        if not active_tables:
            return [], 0

        concept_sql_blob = " ".join(
            f"{c['sql_expr']} {' '.join(c['required_filters'])}" for c in concepts
        )

        candidates: list[tuple[int, dict[str, Any]]] = []
        for row in self._conn.execute(self._COLUMNS_SQL):
            if row[0] not in active_tables:
                continue
            col = self._row_to_column(row)
            if col["col_name"] in concept_sql_blob:
                priority = 0
            elif col["role"] == "key":
                priority = 1
            elif col["role"] in ("dim", "flag"):
                priority = 2
            else:
                priority = 3
            candidates.append((priority, col))

        candidates.sort(key=lambda item: (item[0], item[1]["token_est"]))

        selected: list[dict[str, Any]] = []
        used = 0
        for _, col in candidates:
            if not col["select_ok"] and col["role"] != "key":
                continue
            if used + col["token_est"] <= budget:
                used += col["token_est"]
                selected.append(col)
        return selected, used
