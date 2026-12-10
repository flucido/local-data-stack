"""
ontology_guards.py — Pre-tool DuckDB SQL AST guard over the packed ontology.

Validates the small model's hop-1 SQL BEFORE it reaches DuckDB, rejecting
schema hallucinations and privacy violations with repair-hint feedback the
existing self-healing retry loop feeds back to the model (Python port of
source spec §6.2 sql_guard.rs; sqlglot's duckdb dialect replaces sqlparser):

  1. Parse        — exactly one read-only SELECT / WITH ... SELECT statement
  2. Tables       — every FROM/JOIN table must be in the active subgraph
                    (the packed columns' tables + extra_allowed_tables);
                    CTE names are skipped, and a bare name resolves against
                    the active set (schema-qualified names must match exactly)
  3. Projections  — SELECT * (and alias.*) blocked; direct projections of
                    restricted/hashed columns blocked, keyed by BARE column
                    name (cross-table collisions accepted — Rust parity);
                    aggregates such as COUNT(DISTINCT col) pass untouched
  4. Filters      — every matched concept whose required_tables intersect
                    the query's referenced tables must have its
                    required_filters appear in the query text
                    (normalized lowercase whitespace-collapsed string
                    containment — Rust parity)
  5. k-anonymity  — a concept with requires_k_suppression (scoped like the
                    filters) demands an outer (or CTE) HAVING COUNT(...) >= k,
                    accepting the COUNT(...) > k-1 shape as well

Violation kinds (exact strings, mirroring the Rust enums):
    parse_error, non_read_only_statement, unauthorized_table,
    restricted_column_projection, wildcard_projection_blocked,
    missing_required_filter, missing_k_anonymity_suppression

The guard is pure AST + string analysis: it never executes SQL, opens the
warehouse, or runs BM25. GuardResult.to_slm_feedback() renders each
violation as `- [kind] message Fix: repair_hint` for the retry prompt.

Usage:
    result = validate_hop1_sql(raw_hop1_sql, packed_ctx)
    if not result.is_valid:
        feedback = result.to_slm_feedback()  # -> append_tool_turn retry

Part 2 — post-tool result guard + Hop-2 GenUI validator (§6.3
post_tool_guard.rs; the Rust RecordBatch guard maps to pandas
per-column min/max + row-count checks on the DataFrame
compute_result_summary already returns — this module never opens the
warehouse or re-executes anything either):

  6. Cohorts      — when a scoped concept requires k suppression, a
                    cohort-count column (count / student_n / cohort /
                    bare n) whose integer minimum is > 0 but < k_min is
                    a k_anonymity_breach (the Rust's min_val > 0 guard:
                    zero means no cohort, not a breach); only
                    integer-typed columns are checked (Rust
                    min_integer_value downcast parity)
  7. Rate bounds  — the scoped concepts' units pick the bound a rate
                    column (rate / pct / percent / ratio) must respect:
                    rate_0_1 -> [0, 1.0001], pct_0_100 -> [0, 100.001],
                    every other unit unbounded (the Rust's single
                    rate_0_1 bound, generalized per the plan); only
                    float-typed columns are checked
  8. Provenance   — every result carries bundle_version, concept_ids,
                    source_tables (deduplicated, sorted), k_anonymity_min,
                    row_count, generated_at_utc, validated_by
  9. Hop-2 GenUI  — validate_hop2_genui NEVER raises: the payload must
                    be a dict with an archetype (or component) string
                    among the six registered React archetypes, and —
                    when concepts matched — in some concept's
                    genui_archetypes, unless it is DataTable/FilterBar
                    (always allowed)

Part-2 violation kinds (exact strings, mirroring the Rust enums):
    k_anonymity_breach, rate_out_of_bounds, invalid_genui_json,
    unknown_archetype, disallowed_archetype_for_metric

Part-2 usage:
    post = validate_result_rows(df, packed_ctx)
    post = validate_result_rows(df, packed_ctx, query_tables=executed_sql_tables)
    ok, hop2_errors = validate_hop2_genui(payload, packed_ctx)

Deliberate divergences from the Rust references (same precedent as the
accepted pct_0_100 bounds and bundle-resolved school dim; each gets a
line in the design doc's port notes):

  - pct_0_100 unit-keyed rate bounds: the Rust's single rate_0_1
    bound, generalized per the plan so percent-scaled mart concepts
    do not false-positive.
  - Table-scoped concept demands (final-review C1): the Rust applies
    every matched concept's required_filters / k-suppression to every
    query; here they apply only when the concept's required_tables
    intersect the tables the query references (pre-tool: the parsed
    statement; post-tool: the executed SQL's tables, passed by the
    caller via query_tables because a DataFrame cannot reveal its
    sources — None keeps the Rust's fail-closed shape). Empirically
    necessary: conjunctive demands rejected the gold SQL of 28/30
    holdout questions, including every mart-stratum gold.
  - referenced_tables(): exported so the post-tool caller and the A/B
    replay compute the executed SQL's tables the same way this guard
    does (subqueries included, CTE names skipped).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import sqlglot
from ontology_pack import PackedContext
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

if TYPE_CHECKING:
    import pandas as pd

# sqlglot error messages carry the highlighted SQL echo after the
# description line; only the description + line/col position is kept.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")

# Always-restricted pseudonymized/raw student identifier columns even when a
# view aliases `student_id_hash AS student_key` (e.g., v_chronic_absenteeism_risk).
_ALWAYS_RESTRICTED_COLS: frozenset[str] = frozenset(
    {"student_key", "student_id_raw", "student_id", "first_name", "last_name", "date_of_birth"}
)

# Table-valued functions permitted inside FROM/JOIN positions. Every other
# table function (query_table, query, duckdb_tables, read_parquet, ...) is
# rejected as unauthorized_table.
_ALLOWED_TABLE_FUNCTIONS: frozenset[str] = frozenset({"unnest"})

_SQL_COMMENT_RE = re.compile(r"--[^\n]*|/\*[\s\S]*?\*/")


# ── Public contract (§6.2) ──────────────────────────────────────────────


@dataclass
class GuardViolation:
    """One guard finding, sized for the retry loop's feedback text."""

    kind: str
    message: str
    repair_hint: str


@dataclass
class GuardResult:
    """Outcome of validating one hop-1 SQL statement."""

    is_valid: bool
    violations: list[GuardViolation]

    def to_slm_feedback(self) -> str:
        """Render `- [kind] message Fix: repair_hint` lines for the SLM."""
        return "\n".join(f"- [{v.kind}] {v.message} Fix: {v.repair_hint}" for v in self.violations)


# ── The guard ──────────────────────────────────────────────────────────


def validate_hop1_sql(
    sql: str,
    ctx: PackedContext,
    extra_allowed_tables: list[str] | None = None,
) -> GuardResult:
    """Validate one hop-1 SQL string against the packed ontology context.

    extra_allowed_tables carries the BM25-pruned tables in fallback mode
    (empty packed columns) so a no-concept-match question never runs
    against an empty allowlist. Pure AST + string analysis — the SQL is
    never executed.
    """
    violations: list[GuardViolation] = []

    try:
        # sqlglot.parse (not parse_one) so a multi-statement string maps
        # to the Rust statement-count violation instead of a parse error;
        # a lone None statement is sqlglot's shape for empty input.
        statements = [stmt for stmt in sqlglot.parse(sql, dialect="duckdb") if stmt is not None]
    except (ParseError, TokenError) as err:
        return GuardResult(
            is_valid=False,
            violations=[
                GuardViolation(
                    kind="parse_error",
                    message=f"DuckDB SQL parse error: {_parse_error_message(err)}",
                    repair_hint="Return a single valid DuckDB SELECT statement.",
                )
            ],
        )

    if len(statements) != 1:
        violations.append(
            GuardViolation(
                kind="non_read_only_statement",
                message=f"Expected 1 SQL statement, found {len(statements)}.",
                repair_hint="Emit exactly one read-only SELECT query.",
            )
        )
        return GuardResult(is_valid=False, violations=violations)

    statement = statements[0]
    if not isinstance(statement, exp.Query):
        violations.append(
            GuardViolation(
                kind="non_read_only_statement",
                message=f"Disallowed statement type: {type(statement).__name__}",
                repair_hint="Only read-only SELECT queries are permitted.",
            )
        )
        return GuardResult(is_valid=False, violations=violations)

    _disallowed_query_nodes = tuple(
        cls
        for name in ("Pivot", "Unpivot", "Summarize", "Describe", "Show", "Command")
        if (cls := getattr(exp, name, None)) is not None
    )
    if _disallowed_query_nodes:
        bad_node = statement.find(*_disallowed_query_nodes)
        if bad_node is not None:
            violations.append(
                GuardViolation(
                    kind="non_read_only_statement",
                    message=f"Disallowed query construct: {type(bad_node).__name__}",
                    repair_hint="Use standard SELECT queries against listed warehouse tables only.",
                )
            )
            return GuardResult(is_valid=False, violations=violations)

    # Active subgraph: the packed columns' tables plus the fallback-mode
    # extras; restricted-column map keyed by bare name (AND across
    # same-named columns) exactly like the Rust.
    allowed_tables: set[str] = {col["table_name"].lower() for col in ctx.columns}
    if extra_allowed_tables:
        allowed_tables.update(name.lower() for name in extra_allowed_tables)

    col_select_ok: dict[str, bool] = dict.fromkeys(_ALWAYS_RESTRICTED_COLS, False)
    for col in ctx.columns:
        key = col["col_name"].lower()
        col_select_ok[key] = col_select_ok.get(key, True) and col["select_ok"]

    # Walk EVERY Select in the AST (including derived tables, JOIN subqueries,
    # scalar subqueries, CTE bodies, and set-operation branches) for table and
    # projection checks so subqueries cannot exfiltrate blocked tables or
    # restricted columns (SEC-4).
    all_selects: list[exp.Select] = list(statement.find_all(exp.Select))

    outer_selects: list[exp.Select] = []
    _collect_selects(statement, outer_selects)

    cte_map: dict[str, exp.CTE] = {}
    for cte in statement.find_all(exp.CTE):
        cte_map[cte.alias.lower()] = cte
    cte_names: set[str] = set(cte_map.keys())

    for select in all_selects:
        _check_tables(select, allowed_tables, cte_names, violations)

    # Propagate restricted-column taint across CTE/derived-table aliases so
    # `SELECT t.sid FROM (SELECT student_id_hash AS sid ...)` cannot launder a
    # restricted column past outer projection checks.
    effective_col_select_ok = _propagate_restricted_aliases(all_selects, col_select_ok)
    outer_select_ids = {id(s) for s in outer_selects}
    outer_safe_agg_cols = _collect_outer_safe_agg_cols(outer_selects)
    outer_aggregates = _outer_is_aggregating(outer_selects)

    for select in all_selects:
        if id(select) in outer_select_ids:
            _check_projections(select, effective_col_select_ok, violations)
        else:
            _check_inner_projections(
                select,
                effective_col_select_ok,
                outer_safe_agg_cols,
                outer_aggregates,
                violations,
            )

    # Catch any exp.Table nested outside standard Select FROM/JOIN slots.
    existing_unauth_msgs = {v.message for v in violations if v.kind == "unauthorized_table"}
    for tbl in statement.find_all(exp.Table):
        extra_v: list[GuardViolation] = []
        _validate_table_factor(tbl, allowed_tables, cte_names, extra_v)
        for v in extra_v:
            if v.message not in existing_unauth_msgs:
                existing_unauth_msgs.add(v.message)
                violations.append(v)

    # Identify CTEs actually reachable from the outer query body so unused
    # decoy CTEs cannot satisfy required_filters or k-anonymity demands.
    active_cte_names = _reachable_ctes(outer_selects, cte_map)
    active_roots: list[exp.Expression] = list(outer_selects) + [
        cte_map[cname].this for cname in active_cte_names if cte_map[cname].this is not None
    ]
    active_selects: list[exp.Select] = []
    seen_select_ids: set[int] = set()
    for root in active_roots:
        for sel in root.find_all(exp.Select):
            if id(sel) not in seen_select_ids:
                seen_select_ids.add(id(sel))
                active_selects.append(sel)

    # Table-scoped concept demands (final-review C1): a matched
    # concept's required_filters / k-suppression apply only when its
    # required_tables intersect the tables this query references.
    known_tables = allowed_tables | _concept_tables(ctx.matched_concepts)
    referenced = _collect_referenced_tables(statement, known_tables, cte_names)
    scoped_concepts = _scoped_concepts(ctx.matched_concepts, referenced)

    _check_required_filters(sql, active_selects, scoped_concepts, violations)
    _check_mart_grain_aggregation(outer_selects, referenced, violations)
    _check_temporal_join_keys(statement, referenced, violations)
    _check_discipline_join_fanout(outer_selects, violations)

    needs_k = any(concept["requires_k_suppression"] for concept in scoped_concepts)
    if needs_k and not _statement_enforces_k_min(
        outer_selects,
        cte_map,
        scoped_concepts,
        known_tables,
        ctx.k_anonymity_min,
    ):
        violations.append(
            GuardViolation(
                kind="missing_k_anonymity_suppression",
                message=(
                    "Query invokes a suppressed metric without a k >= "
                    f"{ctx.k_anonymity_min} cohort guard."
                ),
                repair_hint=(
                    "Place HAVING COUNT(DISTINCT student_id_hash) >= "
                    f"{ctx.k_anonymity_min} directly after GROUP BY, before "
                    "ORDER BY/LIMIT: SELECT … GROUP BY x HAVING COUNT(DISTINCT "
                    f"student_id_hash) >= {ctx.k_anonymity_min} ORDER BY …"
                ),
            )
        )

    return GuardResult(is_valid=not violations, violations=violations)


# ── Helpers (§6.2 ports) ────────────────────────────────────────────────


def _parse_error_message(err: Exception) -> str:
    """First line of a sqlglot error, ANSI underline codes stripped.

    sqlglot appends the highlighted SQL echo (with terminal escapes)
    after the description line; the echo is noise for the SLM, so only
    the description + line/col position is kept.
    """
    text = _ANSI_ESCAPE_RE.sub("", str(err))
    return text.splitlines()[0] if text else str(err)


def _collect_selects(node: exp.Expression | None, out: list[exp.Select]) -> None:
    """Collect Select nodes like the Rust collect_selects walk.

    Covers the outer query body (set-operation branches, parenthesized
    queries); the caller adds each CTE body. FROM/JOIN subqueries and
    scalar subqueries are not walked (Rust parity: only the outer body
    and CTEs are checked).
    """
    if isinstance(node, exp.Select):
        out.append(node)
    elif isinstance(node, exp.Union | exp.Except | exp.Intersect):
        _collect_selects(node.args.get("this"), out)
        _collect_selects(node.args.get("expression"), out)
    elif isinstance(node, exp.Subquery):
        _collect_selects(node.args.get("this"), out)


# ── Table scoping (final-review C1) ─────────────────────────────────────


def referenced_tables(sql: str) -> list[str]:
    """Sorted full table names one SQL string references.

    The whole tree is walked — subqueries and derived tables included,
    unlike the Rust select walk — and CTE names are skipped. Unparseable
    or non-query input returns [] (callers degrade to their conservative
    shape). model_inference passes the result to validate_result_rows so
    the post-tool guard scopes concept demands by the tables the
    executed SQL actually touched.
    """
    try:
        statements = [stmt for stmt in sqlglot.parse(sql, dialect="duckdb") if stmt is not None]
    except (ParseError, TokenError):
        return []
    if len(statements) != 1:
        return []
    statement = statements[0]
    if not isinstance(statement, exp.Query):
        return []
    cte_names = {cte.alias.lower() for cte in statement.find_all(exp.CTE)}
    return sorted(_collect_referenced_tables(statement, set(), cte_names))


def _collect_referenced_tables(
    statement: exp.Expression,
    known_tables: set[str],
    cte_names: set[str],
) -> set[str]:
    """Full lowercased table names the statement references.

    The pre-tool guard resolves bare names against `known_tables` (the
    active allowlist plus the concepts' required tables) with the same
    suffix resolution the allowlist check applies; qualified names count
    as written.
    """
    referenced: set[str] = set()
    for table in statement.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            continue
        parts = [part for part in (table.catalog, table.db, table.name) if part]
        full_name = ".".join(part.lower() for part in parts)
        if not full_name or full_name in cte_names:
            continue
        referenced.add(full_name)
        if len(parts) == 1:
            referenced.update(name for name in known_tables if name.rsplit(".", 1)[-1] == full_name)
    return referenced


def _concept_tables(concepts: list[dict]) -> set[str]:
    """The concepts' required_tables, lowercased."""
    return {str(table).lower() for concept in concepts for table in concept["required_tables"]}


def _scoped_concepts(concepts: list[dict], tables: set[str]) -> list[dict]:
    """The concepts whose required_tables intersect `tables` (C1)."""
    return [concept for concept in concepts if _concept_tables([concept]) & tables]


def _check_tables(
    select: exp.Select,
    allowed_tables: set[str],
    cte_names: set[str],
    violations: list[GuardViolation],
) -> None:
    """Every FROM/JOIN table factor must be in the active subgraph."""
    from_clause = select.args.get("from_")
    if isinstance(from_clause, exp.From):
        _validate_table_factor(from_clause.this, allowed_tables, cte_names, violations)
    for join in select.args.get("joins") or []:
        _validate_table_factor(join.this, allowed_tables, cte_names, violations)


def _validate_table_factor(
    factor: exp.Expression | None,
    allowed_tables: set[str],
    cte_names: set[str],
    violations: list[GuardViolation],
) -> None:
    """Check one FROM/JOIN relation.

    Rejects unauthorized tables and disallowed table-valued functions
    (query_table, query, duckdb_tables, read_parquet, ...). Derived tables
    (Subquery) are validated when their inner Select nodes are walked.
    """
    if factor is None or isinstance(factor, exp.Subquery):
        return
    if isinstance(factor, exp.Table):
        if isinstance(factor.this, exp.Func | exp.Anonymous):
            fn_name = _table_func_name(factor.this)
            if fn_name not in _ALLOWED_TABLE_FUNCTIONS:
                violations.append(
                    GuardViolation(
                        kind="unauthorized_table",
                        message=f"Table function `{fn_name}` is not permitted in warehouse queries.",
                        repair_hint="Use only the tables listed under [TABLES].",
                    )
                )
            return
        if not isinstance(factor.this, exp.Identifier):
            return
        parts = [part for part in (factor.catalog, factor.db, factor.name) if part]
        full_name = ".".join(part.lower() for part in parts)
        if full_name in cte_names:
            return
        if full_name in allowed_tables:
            return
        if len(parts) == 1 and any(
            table.rsplit(".", 1)[-1] == full_name for table in allowed_tables
        ):
            return
        allowed_list = ", ".join(sorted(allowed_tables))
        repair_hint = (
            f"Use only permitted warehouse tables: {allowed_list}."
            if allowed_list
            else "Use only the tables listed under [TABLES]."
        )
        violations.append(
            GuardViolation(
                kind="unauthorized_table",
                message=f"Table `{full_name}` is not in the active ontology subgraph.",
                repair_hint=repair_hint,
            )
        )
        return
    if isinstance(factor, exp.Func | exp.Anonymous):
        fn_name = _table_func_name(factor)
        if fn_name not in _ALLOWED_TABLE_FUNCTIONS:
            violations.append(
                GuardViolation(
                    kind="unauthorized_table",
                    message=f"Table function `{fn_name}` is not permitted in warehouse queries.",
                    repair_hint="Use only the tables listed under [TABLES].",
                )
            )


def _table_func_name(func: exp.Expression) -> str:
    if isinstance(func, exp.Anonymous):
        return str(func.name or "unknown").lower()
    if isinstance(func, exp.Func):
        return str(func.sql_name() or type(func).__name__).lower()
    return type(func).__name__.lower()


def _select_relation_bindings(select: exp.Select, col_select_ok: dict[str, bool]) -> set[str]:
    """Aliases and bare table names bound in `select`'s own FROM/JOIN scope
    (excluding names that are known selectable columns when not used as an alias)."""
    bindings: set[str] = set()
    explicit_aliases: set[str] = set()
    factors: list[exp.Expression] = []
    from_clause = select.args.get("from_")
    if isinstance(from_clause, exp.From) and from_clause.this is not None:
        factors.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if join.this is not None:
            factors.append(join.this)
    for factor in factors:
        alias = str(factor.alias or "").strip().lower()
        if alias:
            explicit_aliases.add(alias)
        if isinstance(factor, exp.Table) and isinstance(factor.this, exp.Identifier):
            tname = factor.name.lower()
            if tname and tname not in col_select_ok:
                bindings.add(tname)
    return bindings | explicit_aliases


def _is_filter_semijoin_select(select: exp.Select) -> bool:
    """True when `select` is a boolean semi-join subquery inside `IN (SELECT ...)`
    or `EXISTS (SELECT ...)` — it filters rows and never returns columns."""
    parent = select.parent
    if isinstance(parent, exp.Subquery):
        grandparent = parent.parent
        if isinstance(grandparent, exp.In | exp.Exists):
            return True
    if isinstance(parent, exp.In | exp.Exists):
        return True
    return False


def _expr_tainted_by_restricted(
    expr: exp.Expression,
    col_select_ok: dict[str, bool],
) -> bool:
    """True if `expr` references a restricted column outside safe non-window aggregates."""

    def _walk(node: exp.Expression | None, *, in_window: bool = False) -> bool:
        if node is None or isinstance(node, exp.Subquery | exp.Select):
            return False
        if isinstance(node, exp.Window):
            return any(_walk(child, in_window=True) for child in node.iter_expressions())
        if not in_window and isinstance(node, _SAFE_CARDINALITY_AGGS):
            return False
        if isinstance(node, exp.Column):
            col_name = node.name.lower()
            return bool(col_name) and col_select_ok.get(col_name) is False
        return any(_walk(child, in_window=in_window) for child in node.iter_expressions())

    return _walk(expr)


def _propagate_restricted_aliases(
    all_selects: list[exp.Select],
    col_select_ok: dict[str, bool],
) -> dict[str, bool]:
    """Propagate restricted-column taint through aliases in inner selects/CTEs."""
    effective = dict(col_select_ok)
    for _ in range(5):
        changed = False
        for select in all_selects:
            for item in select.expressions:
                if not isinstance(item, exp.Alias):
                    continue
                alias_name = str(item.alias or "").strip().lower()
                if not alias_name or not effective.get(alias_name, True):
                    continue
                if _expr_tainted_by_restricted(item.this, effective):
                    effective[alias_name] = False
                    changed = True
        if not changed:
            break
    return effective


def _collect_outer_safe_agg_cols(outer_selects: list[exp.Select]) -> set[str]:
    """Bare column names consumed inside safe non-window cardinality aggregates
    (COUNT / APPROX_COUNT_DISTINCT) in the outer query's SELECT or HAVING clauses."""
    id_aggs = tuple(
        cls for name in ("Count", "ApproxDistinct") if (cls := getattr(exp, name, None)) is not None
    )
    agg_cols: set[str] = set()

    def _walk(node: exp.Expression | None, *, in_window: bool = False) -> None:
        if node is None or isinstance(node, exp.Subquery | exp.Select):
            return
        if isinstance(node, exp.Window):
            for child in node.iter_expressions():
                _walk(child, in_window=True)
            return
        if not in_window and isinstance(node, id_aggs):
            for col in node.find_all(exp.Column):
                name = col.name.lower()
                if name:
                    agg_cols.add(name)
            return
        for child in node.iter_expressions():
            _walk(child, in_window=in_window)

    for select in outer_selects:
        for expr in select.expressions:
            _walk(expr)
        having = select.args.get("having")
        if having is not None:
            _walk(having)
    return agg_cols


def _outer_is_aggregating(outer_selects: list[exp.Select]) -> bool:
    """True when every outer SELECT aggregates rows (GROUP BY or safe aggregate
    expression such as COUNT(*), AVG(...), SUM(...))."""
    if not outer_selects:
        return False
    for select in outer_selects:
        if select.args.get("group") is not None:
            continue
        has_agg = any(expr.find(_SAFE_CARDINALITY_AGGS) is not None for expr in select.expressions)
        if not has_agg:
            return False
    return True


def _select_group_by_cols(select: exp.Select) -> set[str]:
    """Bare lowercase column names referenced in `select`'s GROUP BY clause."""
    group = select.args.get("group")
    if group is None:
        return set()
    return {col.name.lower() for col in group.find_all(exp.Column) if col.name}


def _check_inner_projections(
    select: exp.Select,
    col_select_ok: dict[str, bool],
    outer_safe_agg_cols: set[str],
    outer_aggregates: bool,
    violations: list[GuardViolation],
) -> None:
    """Check projections on CTEs / derived tables / subqueries.

    - Wildcards (`SELECT *`, `COLUMNS(...)`) are always blocked.
    - Semi-join filter subqueries (`WHERE x IN (SELECT student_id_hash ...)`,
      `EXISTS (...)`) never project result columns and are permitted.
    - A bare/aliased restricted column passed up from an inner derived table or
      CTE solely so the outer query can compute `COUNT(DISTINCT ...)` — or as
      the `GROUP BY` grain key of a per-student CTE whose outer query aggregates
      rows (e.g. `COUNT(*) ... GROUP BY tier`) — is permitted. The outer query's
      `_check_projections` (with tainted-alias propagation) still blocks any
      direct or laundered projection of restricted columns.
    """
    relation_bindings = _select_relation_bindings(select, col_select_ok)
    is_semijoin = _is_filter_semijoin_select(select)
    inner_group_cols = _select_group_by_cols(select) if outer_aggregates else set()
    for item in select.expressions:
        expr = item.this if isinstance(item, exp.Alias) else item
        if _is_wildcard_projection(expr):
            violations.append(
                GuardViolation(
                    kind="wildcard_projection_blocked",
                    message="SELECT * is blocked to prevent leaking non-selectable columns.",
                    repair_hint="Explicitly list only permitted columns in the SELECT clause.",
                )
            )
            continue
        if is_semijoin:
            continue
        # Allow intermediate restricted key handoff when consumed by an outer
        # COUNT/APPROX_COUNT_DISTINCT or used solely as the inner GROUP BY grain
        # key beneath an aggregating outer query.
        if isinstance(expr, exp.Column):
            raw_col = expr.name.lower()
            projected_name = (
                str(item.alias or "").strip().lower() if isinstance(item, exp.Alias) else raw_col
            )
            if projected_name and projected_name in outer_safe_agg_cols:
                continue
            if outer_aggregates and raw_col and raw_col in inner_group_cols:
                continue
        _check_direct_column_projection(expr, col_select_ok, relation_bindings, violations)


def _check_projections(
    select: exp.Select,
    col_select_ok: dict[str, bool],
    violations: list[GuardViolation],
) -> None:
    """SELECT * (and alias.* / COLUMNS(...)) is blocked; direct or struct-wrapped
    restricted columns hit the bare-name restricted check (Rust check_projections)."""
    relation_bindings = _select_relation_bindings(select, col_select_ok)
    for item in select.expressions:
        expr = item.this if isinstance(item, exp.Alias) else item
        if _is_wildcard_projection(expr):
            violations.append(
                GuardViolation(
                    kind="wildcard_projection_blocked",
                    message="SELECT * is blocked to prevent leaking non-selectable columns.",
                    repair_hint="Explicitly list only permitted columns in the SELECT clause.",
                )
            )
        else:
            _check_direct_column_projection(expr, col_select_ok, relation_bindings, violations)


def _is_wildcard_projection(expr: exp.Expression) -> bool:
    """A bare Star, alias.*, or DuckDB COLUMNS(...) dynamic projection."""
    if isinstance(expr, exp.Star):
        return True
    if isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star):
        return True
    cols_cls = getattr(exp, "Columns", None)
    if cols_cls is not None and (isinstance(expr, cols_cls) or expr.find(cols_cls) is not None):
        return True
    return False


_SAFE_CARDINALITY_AGGS: tuple[type[exp.Expression], ...] = tuple(
    cls
    for name in ("Count", "ApproxDistinct", "Sum", "Avg")
    if (cls := getattr(exp, name, None)) is not None
)


def _check_direct_column_projection(
    expr: exp.Expression,
    col_select_ok: dict[str, bool],
    relation_bindings: set[str],
    violations: list[GuardViolation],
) -> None:
    """Block a restricted/hashed column projected directly, via whole-row table
    struct reference (`SELECT stu`, `to_json(stu)`), via window functions, via
    value-returning aggregates (`STRING_AGG`, `ARRAY_AGG`, `MIN`, `MAX`, `ANY_VALUE`),
    or wrapped in non-aggregate expressions (COALESCE, UPPER, CAST, CASE).

    Only true numeric/cardinality aggregates (`COUNT`, `APPROX_COUNT_DISTINCT`,
    `SUM`, `AVG`) outside `OVER (...)` windows are exempted.
    """
    seen: set[str] = set()
    wildcard_flagged = False

    def _walk(node: exp.Expression | None, *, in_window: bool = False) -> None:
        nonlocal wildcard_flagged
        if node is None or isinstance(node, exp.Subquery | exp.Select):
            return
        if isinstance(node, exp.Window):
            for child in node.iter_expressions():
                _walk(child, in_window=True)
            return
        if not in_window and isinstance(node, _SAFE_CARDINALITY_AGGS):
            return
        if isinstance(node, exp.Star):
            if not wildcard_flagged:
                wildcard_flagged = True
                violations.append(
                    GuardViolation(
                        kind="wildcard_projection_blocked",
                        message="Wildcard expression is blocked to prevent leaking non-selectable columns.",
                        repair_hint="Explicitly list only permitted columns in the SELECT clause.",
                    )
                )
            return
        if isinstance(node, exp.Column):
            if isinstance(node.this, exp.Star):
                if not wildcard_flagged:
                    wildcard_flagged = True
                    violations.append(
                        GuardViolation(
                            kind="wildcard_projection_blocked",
                            message="SELECT * is blocked to prevent leaking non-selectable columns.",
                            repair_hint="Explicitly list only permitted columns in the SELECT clause.",
                        )
                    )
                return
            name = node.name.lower()
            if not node.table and name in relation_bindings and f"__rel__:{name}" not in seen:
                seen.add(f"__rel__:{name}")
                violations.append(
                    GuardViolation(
                        kind="restricted_column_projection",
                        message=f"Whole-row projection of table/alias `{name}` is blocked.",
                        repair_hint="Explicitly list only permitted columns in the SELECT clause.",
                    )
                )
                return
            if col_select_ok.get(name) is False and name not in seen:
                seen.add(name)
                if node.table:
                    repair_hint = f"Aggregate `{name}` instead of selecting it directly."
                else:
                    repair_hint = (
                        f"Aggregate `{name}` (e.g., COUNT(DISTINCT {name})) "
                        "instead of selecting it directly."
                    )
                violations.append(
                    GuardViolation(
                        kind="restricted_column_projection",
                        message=(
                            f"Direct projection of restricted/hashed column `{name}` is blocked."
                        ),
                        repair_hint=repair_hint,
                    )
                )
            return
        for child in node.iter_expressions():
            _walk(child, in_window=in_window)

    _walk(expr)


_MART_SCHOOL_GRAIN_COLS: frozenset[str] = frozenset(
    {"school_name", "cds_code", "school_code", "school_id"}
)
_MART_COARSE_DIM_COLS: frozenset[str] = frozenset(
    {
        "academic_year",
        "reporting_category",
        "reporting_category_label",
        "district_name",
        "county_name",
        "aggregate_level",
        "aggregate_level_label",
    }
)
_MART_METRIC_PREFIXES: tuple[str, ...] = (
    "ca_",
    "su_",
    "ex_",
    "en_",
    "ar_",
    "hs_",
    "frpm_",
    "sbac_",
    "elpac_",
    "ela_curr",
    "rs_",
)


_DEMOGRAPHICS_CELL_COLS: frozenset[str] = frozenset(
    {"gender", "ethnicity", "primary_race", "school_id"}
)
_DEMOGRAPHICS_METRIC_COLS: frozenset[str] = frozenset(
    {"student_count", "active_count", "avg_age", "min_age", "max_age", "active_rate"}
)
_ACADEMIC_YEAR_TABLES: frozenset[str] = frozenset(
    {"dim_students", "fact_attendance", "fact_discipline"}
)
_FANOUT_SENSITIVE_METRICS: frozenset[str] = frozenset(
    {
        "attendance_rate",
        "absence_rate",
        "days_absent",
        "days_present",
        "days_enrolled",
        "gpa_points",
    }
)


def _suggest_mart_agg_expr(col: str) -> str:
    if col.endswith("_pct") or "rate" in col or "status" in col or "score" in col:
        return f"ROUND(AVG({col}), 2) AS avg_{col}"
    return f"SUM({col}) AS total_{col}"


def _suggest_demo_agg_expr(col: str) -> str:
    if col == "min_age":
        return "MIN(min_age) AS min_age"
    if col == "max_age":
        return "MAX(max_age) AS max_age"
    if col in ("avg_age", "active_rate"):
        return f"ROUND(AVG({col}), 2) AS {col}"
    return f"SUM({col}) AS total_{col}"


def _ordered_unagg_cols(select: exp.Select, agg_types: tuple) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for expr in select.expressions:
        if expr.find(agg_types) is None:
            for col in expr.find_all(exp.Column):
                name = col.name.lower() if col.name else ""
                if name and name not in seen:
                    seen.add(name)
                    out.append(name)
    return out


def _check_mart_grain_aggregation(
    outer_selects: list[exp.Select],
    referenced: set[str],
    violations: list[GuardViolation],
) -> None:
    """Catch unaggregated fanout queries (including putting metric columns into
    GROUP BY) over multi-grain summary tables:
    `mart_cde_school_accountability` (school × year × reporting_category) and
    `dim_student_demographics` (grade × school × gender × race × flags).
    """
    agg_types = tuple(
        cls
        for name in ("AggFunc", "Count", "ApproxDistinct", "Sum", "Avg", "Min", "Max", "Window")
        if (cls := getattr(exp, name, None)) is not None
    )

    if any(t.endswith("mart_cde_school_accountability") for t in referenced):
        for select in outer_selects:
            if select.args.get("distinct") is not None:
                continue
            projected_cols = {
                col.name.lower()
                for expr in select.expressions
                for col in expr.find_all(exp.Column)
                if col.name
            }
            if projected_cols & _MART_SCHOOL_GRAIN_COLS:
                continue
            unagg_ordered = _ordered_unagg_cols(select, agg_types)
            dim_cols = [c for c in unagg_ordered if c in _MART_COARSE_DIM_COLS]
            metric_cols = [c for c in unagg_ordered if c.startswith(_MART_METRIC_PREFIXES)]
            if dim_cols and metric_cols:
                dims_csv = ", ".join(dim_cols)
                agg_csv = ", ".join(_suggest_mart_agg_expr(m) for m in metric_cols)
                metrics_bt = ", ".join(f"`{m}`" for m in metric_cols)
                violations.append(
                    GuardViolation(
                        kind="unaggregated_mart_grain",
                        message=(
                            f"Column(s) {metrics_bt} on "
                            "`main_analytics.mart_cde_school_accountability` are unaggregated "
                            "without `school_name`/`cds_code`."
                        ),
                        repair_hint=(
                            f"Rewrite SELECT as `SELECT {dims_csv}, {agg_csv}` and add "
                            f"`GROUP BY {dims_csv}` before ORDER BY (do not put metric columns "
                            "in GROUP BY)."
                        ),
                    )
                )
                return

    if any(t.endswith("dim_student_demographics") for t in referenced):
        for select in outer_selects:
            if select.args.get("distinct") is not None:
                continue
            projected_cols = {
                col.name.lower()
                for expr in select.expressions
                for col in expr.find_all(exp.Column)
                if col.name
            }
            if projected_cols & _DEMOGRAPHICS_CELL_COLS:
                continue
            unagg_ordered = _ordered_unagg_cols(select, agg_types)
            metric_cols = [c for c in unagg_ordered if c in _DEMOGRAPHICS_METRIC_COLS]
            if "grade_level" in projected_cols and metric_cols:
                agg_csv = ", ".join(_suggest_demo_agg_expr(m) for m in metric_cols)
                metrics_bt = ", ".join(f"`{m}`" for m in metric_cols)
                violations.append(
                    GuardViolation(
                        kind="unaggregated_mart_grain",
                        message=(
                            f"Column(s) {metrics_bt} on `main_core.dim_student_demographics` "
                            "are unaggregated when summarizing by `grade_level`."
                        ),
                        repair_hint=(
                            f"Rewrite SELECT as `SELECT grade_level, {agg_csv}` and add "
                            "`GROUP BY grade_level` before ORDER BY (do not put metric columns "
                            "in GROUP BY)."
                        ),
                    )
                )
                return


def _check_discipline_join_fanout(
    outer_selects: list[exp.Select],
    violations: list[GuardViolation],
) -> None:
    """Catch multi-incident row fanout when directly JOINing `fact_discipline`
    to `fact_attendance` or `fact_academic_records` while aggregating attendance/GPA."""
    agg_nodes = tuple(cls for name in ("Avg", "Sum") if (cls := getattr(exp, name, None)))
    if not agg_nodes:
        return
    for select in outer_selects:
        direct_tables = {name.rsplit(".", 1)[-1] for name, _ in _direct_from_join_names(select)}
        if "fact_discipline" not in direct_tables:
            continue
        if not (direct_tables & {"fact_attendance", "fact_academic_records"}):
            continue
        for expr in select.expressions:
            for agg in expr.find_all(agg_nodes):
                cols = {col.name.lower() for col in agg.find_all(exp.Column) if col.name}
                if cols & _FANOUT_SENSITIVE_METRICS:
                    violations.append(
                        GuardViolation(
                            kind="discipline_join_fanout",
                            message=(
                                "Directly JOINing `main_core.fact_discipline` while averaging or "
                                "summing attendance/GPA rows double-counts students who have "
                                "multiple discipline incidents."
                            ),
                            repair_hint=(
                                "Filter with a semi-join instead of JOINing fact_discipline "
                                "directly: WHERE a.student_id_hash IN (SELECT DISTINCT "
                                "student_id_hash FROM main_core.fact_discipline WHERE "
                                "academic_year = 'YYYY-YYYY' AND suspension_days > 0)."
                            ),
                        )
                    )
                    return


def _check_temporal_join_keys(
    statement: exp.Expression,
    referenced: set[str],
    violations: list[GuardViolation],
) -> None:
    """Catch cross-year fanout when joining `fact_academic_records` (`school_year`)
    to multi-year student tables (`dim_students`, `fact_attendance`, `fact_discipline`,
    which use `academic_year`) without matching or filtering on `school_year`."""
    bare_refs = {t.rsplit(".", 1)[-1].lower() for t in referenced}
    if "fact_academic_records" not in bare_refs or not (bare_refs & _ACADEMIC_YEAR_TABLES):
        return
    all_cols = {col.name.lower() for col in statement.find_all(exp.Column) if col.name}
    if "academic_year" in all_cols and "school_year" not in all_cols:
        violations.append(
            GuardViolation(
                kind="missing_temporal_join_key",
                message=(
                    "Joining `main_core.fact_academic_records` (`school_year`) to a multi-year "
                    "student table (`academic_year`) without matching `school_year = academic_year` "
                    "mixes grades from multiple academic years."
                ),
                repair_hint=(
                    "Join on BOTH student_id_hash AND year (`ar.school_year = s.academic_year`) "
                    "and filter `ar.school_year = 'YYYY-YYYY'`."
                ),
            )
        )


def _check_required_filters(
    sql: str,
    active_selects: list[exp.Select],
    concepts: list[dict],
    violations: list[GuardViolation],
) -> None:
    """Every scoped concept's required_filters must appear as a conjunctive
    predicate in an active Select's WHERE/JOIN ON clause (SEC-4).

    SQL comments are never eligible; OR-disjunctions cannot satisfy a required
    filter; AST normalization accepts whitespace/quoting/commutative variants
    (e.g. `days_enrolled>=31`, `31 <= days_enrolled`, `"days_enrolled" > 30`).
    """
    conjunctive_preds: list[exp.Expression] = []
    for select in active_selects:
        where = select.args.get("where")
        if isinstance(where, exp.Where) and where.this is not None:
            conjunctive_preds.extend(_flatten_conjuncts(where.this))
        for join in select.args.get("joins") or []:
            join_kind = str(join.args.get("kind") or "").upper()
            join_side = str(join.args.get("side") or "").upper()
            on_expr = join.args.get("on")
            if (
                on_expr is not None
                and join_side not in ("LEFT", "RIGHT", "FULL")
                and join_kind != "OUTER"
            ):
                conjunctive_preds.extend(_flatten_conjuncts(on_expr))

    canonical_preds = {
        norm for pred in conjunctive_preds if (norm := _canonical_predicate(pred)) is not None
    }
    rendered_conjuncts: set[str] = set()
    for pred in conjunctive_preds:
        unwrapped = pred
        while isinstance(unwrapped, exp.Paren):
            unwrapped = unwrapped.this
        rendered_conjuncts.add(_normalize_whitespace(unwrapped.sql(dialect="duckdb")))

    for concept in concepts:
        for required_filter in concept["required_filters"]:
            if not _required_filter_satisfied(required_filter, canonical_preds, rendered_conjuncts):
                violations.append(
                    GuardViolation(
                        kind="missing_required_filter",
                        message=(
                            f"Metric `{concept['label']}` requires filter `{required_filter}`."
                        ),
                        repair_hint=f"Include `{required_filter}` in the WHERE clause.",
                    )
                )


def _flatten_conjuncts(expr: exp.Expression | None) -> list[exp.Expression]:
    """Flatten top-level AND/Paren chains only; never descend into OR/NOT."""
    if expr is None:
        return []
    if isinstance(expr, exp.Paren):
        return _flatten_conjuncts(expr.this)
    if isinstance(expr, exp.And):
        return _flatten_conjuncts(expr.this) + _flatten_conjuncts(expr.expression)
    return [expr]


_FLIP_OP = {
    ">=": "<=",
    "<=": ">=",
    ">": "<",
    "<": ">",
    "=": "=",
    "!=": "!=",
}


def _canonical_predicate(expr: exp.Expression | None) -> tuple[str, str, str] | None:
    """Normalize a simple column-vs-literal comparison to (col, op, value)."""
    if expr is None:
        return None
    while isinstance(expr, exp.Paren):
        expr = expr.this

    op_map: dict[type[exp.Expression], str] = {
        exp.GTE: ">=",
        exp.GT: ">",
        exp.LTE: "<=",
        exp.LT: "<",
        exp.EQ: "=",
        exp.NEQ: "!=",
    }
    op = op_map.get(type(expr))
    if op is None:
        return None

    left = expr.this
    right = expr.expression
    if isinstance(left, exp.Column) and isinstance(right, exp.Literal | exp.Boolean):
        col = left.name.lower()
        val = _canonical_literal(right)
    elif isinstance(right, exp.Column) and isinstance(left, exp.Literal | exp.Boolean):
        col = right.name.lower()
        op = _FLIP_OP[op]
        val = _canonical_literal(left)
    else:
        return None

    if val is None:
        return None
    # Normalize strict integer bounds (`col > 30` <-> `col >= 31`, `col < 10` <-> `col <= 9`).
    if op == ">" and _is_int_str(val):
        op, val = ">=", str(int(val) + 1)
    elif op == "<" and _is_int_str(val):
        op, val = "<=", str(int(val) - 1)
    return (col, op, val)


def _canonical_literal(node: exp.Expression) -> str | None:
    if isinstance(node, exp.Boolean):
        return "true" if node.this else "false"
    if isinstance(node, exp.Literal):
        if node.is_number:
            try:
                num = float(str(node.this))
                if num.is_integer():
                    return str(int(num))
                return str(num)
            except ValueError:
                return None
        return f"'{str(node.this).lower()}'"
    return None


def _is_int_str(text: str) -> bool:
    return text.lstrip("-").isdigit()


def _required_filter_satisfied(
    required_filter: str,
    canonical_preds: set[tuple[str, str, str]],
    rendered_conjuncts: set[str],
) -> bool:
    try:
        parsed = sqlglot.parse_one(required_filter, dialect="duckdb")
    except (ParseError, TokenError):
        parsed = None
    target = _canonical_predicate(parsed) if parsed is not None else None
    if target is not None:
        if target in canonical_preds:
            return True
        # Also allow boolean/integer equivalence for flag filters (`flag = 1` <-> `flag = true`).
        col, op, val = target
        if op == "=" and val in ("1", "true"):
            return (col, "=", "1") in canonical_preds or (col, "=", "true") in canonical_preds
        if op == "=" and val in ("0", "false"):
            return (col, "=", "0") in canonical_preds or (col, "=", "false") in canonical_preds
        return False
    # Complex filter fallback (e.g., IN (...) or IS NOT NULL): must match an actual
    # conjunctive WHERE/INNER-JOIN predicate, never a string literal or OR branch.
    if parsed is not None:
        unwrapped = parsed
        while isinstance(unwrapped, exp.Paren):
            unwrapped = unwrapped.this
        norm_parsed = _normalize_whitespace(unwrapped.sql(dialect="duckdb"))
        if norm_parsed in rendered_conjuncts:
            return True
    norm_raw = _normalize_whitespace(required_filter)
    return norm_raw in rendered_conjuncts


def _normalize_whitespace(text: str) -> str:
    """Lowercase and collapse all whitespace runs to single spaces."""
    return " ".join(text.lower().split())


def _reachable_ctes(
    outer_selects: list[exp.Select],
    cte_map: dict[str, exp.CTE],
) -> set[str]:
    """Return CTE names transitively referenced by the outer query body."""
    reachable: set[str] = set()
    frontier: list[exp.Expression] = list(outer_selects)
    while frontier:
        node = frontier.pop()
        for table in node.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier):
                continue
            if table.catalog or table.db:
                continue
            name = table.name.lower()
            if name in cte_map and name not in reachable:
                reachable.add(name)
                if cte_map[name].this is not None:
                    frontier.append(cte_map[name].this)
    return reachable


def _statement_enforces_k_min(
    outer_selects: list[exp.Select],
    cte_map: dict[str, exp.CTE],
    scoped_concepts: list[dict],
    known_tables: set[str],
    k_min: int,
) -> bool:
    """Every outer query branch touching a k-suppressed concept must enforce
    k >= k_min (either directly in its own HAVING, or by reading exclusively
    from referenced CTE(s) that enforce k >= k_min). Unused decoy CTEs and
    partially-guarded UNIONs fail."""
    k_tables = _concept_tables([c for c in scoped_concepts if c["requires_k_suppression"]])
    cte_names = set(cte_map.keys())
    checked_any = False

    def _cte_enforces_k(cname: str, visiting: set[str]) -> bool:
        if cname in visiting or cname not in cte_map:
            return False
        cte_selects: list[exp.Select] = []
        _collect_selects(cte_map[cname].this, cte_selects)
        if not cte_selects:
            return False
        next_visiting = visiting | {cname}
        return all(_branch_enforces_k(s, next_visiting) for s in cte_selects)

    def _branch_enforces_k(select: exp.Select, visiting: set[str]) -> bool:
        if _having_enforces_k_min(select, k_min):
            return True
        direct_tables = _direct_from_join_names(select)
        if not direct_tables:
            return False
        # Only inherit k-suppression if every FROM/JOIN source is a referenced
        # CTE that enforces k_min (or a non-k-suppressed dimension table) AND
        # at least one referenced CTE enforces k_min.
        used_k_cte = False
        for tname, is_qualified in direct_tables:
            if not is_qualified and tname in cte_map:
                if _cte_enforces_k(tname, visiting):
                    used_k_cte = True
                else:
                    return False
            else:
                resolved = {tname}
                if not is_qualified:
                    resolved.update(t for t in known_tables if t.rsplit(".", 1)[-1] == tname)
                if resolved & k_tables:
                    return False
        return used_k_cte

    for branch in outer_selects:
        branch_refs = _collect_referenced_tables(branch, known_tables, cte_names)
        for cname in _reachable_ctes([branch], cte_map):
            if cte_map[cname].this is not None:
                branch_refs.update(
                    _collect_referenced_tables(cte_map[cname].this, known_tables, cte_names)
                )
        if not (branch_refs & k_tables):
            continue
        checked_any = True
        if not _branch_enforces_k(branch, set()):
            return False
    return checked_any


def _direct_from_join_names(select: exp.Select) -> list[tuple[str, bool]]:
    """Direct FROM/JOIN table or CTE names on one Select (not inner subqueries)."""
    names: list[tuple[str, bool]] = []
    factors: list[exp.Expression | None] = []
    from_clause = select.args.get("from_")
    if isinstance(from_clause, exp.From):
        factors.append(from_clause.this)
    for join in select.args.get("joins") or []:
        factors.append(join.this)
    for factor in factors:
        if isinstance(factor, exp.Table) and isinstance(factor.this, exp.Identifier):
            parts = [p for p in (factor.catalog, factor.db, factor.name) if p]
            if parts:
                names.append((".".join(p.lower() for p in parts), len(parts) > 1))
    return names


def _having_enforces_k_min(select: exp.Select, k_min: int) -> bool:
    """True when the select's HAVING enforces a cohort of >= k_min."""
    having = select.args.get("having")
    return having is not None and _expr_enforces_k_min(having.this, k_min)


def _expr_enforces_k_min(expr: exp.Expression | None, k_min: int) -> bool:
    """COUNT >= k, COUNT > k-1, k <= COUNT, or k-1 < COUNT, composed through
    nested ANDs / parens."""
    if isinstance(expr, exp.GTE):
        threshold = _literal_u64(expr.expression)
        return _is_count_fn(expr.this) and threshold is not None and threshold >= k_min
    if isinstance(expr, exp.GT):
        threshold = _literal_u64(expr.expression)
        return _is_count_fn(expr.this) and threshold is not None and threshold + 1 >= k_min
    if isinstance(expr, exp.LTE):
        threshold = _literal_u64(expr.this)
        return _is_count_fn(expr.expression) and threshold is not None and threshold >= k_min
    if isinstance(expr, exp.LT):
        threshold = _literal_u64(expr.this)
        return _is_count_fn(expr.expression) and threshold is not None and threshold + 1 >= k_min
    if isinstance(expr, exp.And):
        return _expr_enforces_k_min(expr.this, k_min) or _expr_enforces_k_min(
            expr.expression, k_min
        )
    if isinstance(expr, exp.Paren):
        return _expr_enforces_k_min(expr.this, k_min)
    return False


_SAFE_COUNT_WRAPPERS: tuple[type[exp.Expression], ...] = tuple(
    cls for name in ("Min", "Max", "Least") if (cls := getattr(exp, name, None)) is not None
)


def _is_count_fn(expr: exp.Expression | None) -> bool:
    """COUNT(...), APPROX_COUNT_DISTINCT(...), or MIN/MAX/LEAST over count
    expressions (rejects tautological wrappers like GREATEST(5, COUNT(*)) or
    COALESCE(5, COUNT(*)))."""
    if isinstance(expr, exp.Count | exp.ApproxDistinct):
        return True
    if isinstance(expr, _SAFE_COUNT_WRAPPERS):
        args = _positional_args(expr)
        return bool(args) and all(_is_count_fn(arg) for arg in args)
    return False


def _positional_args(func: exp.Func) -> list[exp.Expression]:
    """Positional expression args of a function node (this + expressions)."""
    args: list[exp.Expression] = []
    if func.this is not None:
        args.append(func.this)
    args.extend(func.expressions)
    return args


def _literal_u64(expr: exp.Expression | None) -> int | None:
    """Unsigned integer value of a literal, else None (Rust extract_u64)."""
    if isinstance(expr, exp.Literal) and expr.is_number:
        try:
            return int(str(expr.this))
        except ValueError:
            return None
    return None


# ── Public contract (§6.3) ──────────────────────────────────────────────


# The six registered React archetypes (desktop/ui/src/components/registry/),
# Rust REGISTERED_ARCHETYPES parity.
REGISTERED_ARCHETYPES: tuple[str, ...] = (
    "KPIGrid",
    "TimeSeriesChart",
    "CategoryBarChart",
    "BudgetVarianceChart",
    "DataTable",
    "FilterBar",
)

# Rate-column upper bounds by matched concept unit: the Rust's single
# rate_0_1 tolerance, generalized per the plan (pct_0_100 for the
# percent-scaled mart concepts; every other unit is unbounded).
_RATE_0_1_MAX = 1.0001
_PCT_0_100_MAX = 100.001

_VALIDATED_BY = "lfed-ontology-guard-py"


@dataclass
class PostToolResult:
    """Outcome of validating the executed result rows."""

    is_valid: bool
    violations: list[GuardViolation]
    provenance: dict

    def to_slm_feedback(self) -> str:
        """Render `- [kind] message Fix: repair_hint` lines for the SLM."""
        return "\n".join(_feedback_line(v.kind, v.message, v.repair_hint) for v in self.violations)


# ── The post-tool result guard (§6.3) ────────────────────────────────────


def validate_result_rows(
    df: pd.DataFrame,
    ctx: PackedContext,
    query_tables: list[str] | None = None,
) -> PostToolResult:
    """Validate the executed result DataFrame against the packed context.

    Pure per-column min/max + row-count analysis over the DataFrame
    compute_result_summary already returned (the Rust RecordBatch
    guard's mapping) — nothing is re-executed here. The provenance
    record is attached to every result, valid or not.

    query_tables carries the executed SQL's referenced tables (full
    names; bare names resolve against the concepts' required tables —
    referenced_tables() computes them). Concept-driven checks
    (k-suppression, rate bounds) then consider only the concepts whose
    required_tables intersect them, the same table scoping the pre-tool
    guard applies. None (the default) keeps the Rust's fail-closed
    shape — every matched concept's demands apply — because a bare
    DataFrame cannot reveal its source tables; callers that cannot
    supply the executed SQL's tables stay conservative.
    """
    violations: list[GuardViolation] = []

    scoped_concepts = _scoped_concepts_for_rows(ctx, query_tables)
    needs_k = any(concept["requires_k_suppression"] for concept in scoped_concepts)
    rate_bound = _rate_column_bound(scoped_concepts)

    for col_name, series in df.items():
        name = str(col_name).lower()
        dtype = getattr(series, "dtype", None)
        dtype_kind = dtype.kind if dtype is not None else None
        non_null = series.dropna()
        if non_null.empty:
            continue

        if needs_k and _is_cohort_count_col(name) and dtype_kind in "iuf":
            positive_counts: list[int] = []
            if dtype_kind in "iu":
                positive_counts = [int(v) for v in non_null if int(v) > 0]
            else:
                finite_floats = [float(v) for v in non_null if math.isfinite(float(v))]
                if finite_floats and all(v.is_integer() for v in finite_floats):
                    positive_counts = [int(v) for v in finite_floats if int(v) > 0]
            if positive_counts:
                min_val = min(positive_counts)
                if 0 < min_val < ctx.k_anonymity_min:
                    violations.append(
                        GuardViolation(
                            kind="k_anonymity_breach",
                            message=(
                                f"Column `{col_name}` contains a cohort of size {min_val} "
                                f"(minimum is {ctx.k_anonymity_min})."
                            ),
                            repair_hint=(
                                "Filter out cohorts with fewer than "
                                f"{ctx.k_anonymity_min} students before returning rows."
                            ),
                        )
                    )

        if rate_bound is not None and dtype_kind == "f" and _is_rate_col(name):
            upper, nominal_range = rate_bound
            finite = [v for v in map(float, non_null) if math.isfinite(v)]
            if finite:
                min_f, max_f = min(finite), max(finite)
                if min_f < 0.0 or max_f > upper:
                    violations.append(
                        GuardViolation(
                            kind="rate_out_of_bounds",
                            message=(
                                f"Rate column `{col_name}` has values outside "
                                f"{nominal_range} (min={min_f:.4f}, max={max_f:.4f})."
                            ),
                            repair_hint=(
                                "Compute rate as numerator * 1.0 / NULLIF(denominator, 0) "
                                "without multiplying by 100 or summing pre-computed rates."
                            ),
                        )
                    )

    provenance = {
        "bundle_version": ctx.bundle_version,
        "concept_ids": [concept["id"] for concept in ctx.matched_concepts],
        "source_tables": sorted({col["table_name"] for col in ctx.columns}),
        "k_anonymity_min": ctx.k_anonymity_min,
        "row_count": len(df),
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "validated_by": _VALIDATED_BY,
    }

    return PostToolResult(
        is_valid=not violations,
        violations=violations,
        provenance=provenance,
    )


# ── The Hop-2 GenUI validator (§6.3) ─────────────────────────────────────


def validate_hop2_genui(payload: dict, ctx: PackedContext) -> tuple[bool, list[str]]:
    """Validate the Hop-2 GenUI payload against the packed context.

    Never raises — every malformed payload (non-dict, missing
    archetype/component key, non-string value) returns
    ``(False, [message])`` so the harness degrades to its DataTable
    fallback instead of crashing. Messages are
    ``- [kind] message Fix: repair_hint`` lines, the to_slm_feedback
    shape the retry channel already consumes.
    """
    if not isinstance(payload, dict):
        return False, [
            _feedback_line(
                "invalid_genui_json",
                "Hop 2 payload is not a JSON object.",
                "Return a single valid JSON object with an `archetype` field.",
            )
        ]

    candidate = payload["archetype"] if "archetype" in payload else payload.get("component")
    archetype = candidate if isinstance(candidate, str) else None
    if archetype is None:
        return False, [
            _feedback_line(
                "invalid_genui_json",
                "Missing `archetype` string in Hop 2 GenUI payload.",
                'Include `"archetype"` set to one of the registered React components.',
            )
        ]

    errors: list[str] = []
    if archetype not in REGISTERED_ARCHETYPES:
        errors.append(
            _feedback_line(
                "unknown_archetype",
                f"Archetype `{archetype}` is not registered in desktop/ui/.",
                f"Use one of: {', '.join(REGISTERED_ARCHETYPES)}.",
            )
        )

    # DataTable/FilterBar are always allowed; concepts that declare no
    # archetypes express no preference (Rust !allowed.is_empty() parity).
    if ctx.matched_concepts and archetype not in ("DataTable", "FilterBar"):
        allowed: list[str] = []
        for concept in ctx.matched_concepts:
            for allowed_arch in concept["genui_archetypes"]:
                if allowed_arch not in allowed:
                    allowed.append(allowed_arch)
        if allowed and archetype not in allowed:
            errors.append(
                _feedback_line(
                    "disallowed_archetype_for_metric",
                    f"Archetype `{archetype}` is not permitted for the matched ontology metric(s).",
                    f"Switch `archetype` to one of: {', '.join(allowed)}.",
                )
            )

    return (not errors), errors


# ── Helpers (§6.3 ports) ─────────────────────────────────────────────────


def _feedback_line(kind: str, message: str, repair_hint: str) -> str:
    """One `- [kind] message Fix: repair_hint` line (§6.2 shape)."""
    return f"- [{kind}] {message} Fix: {repair_hint}"


_NON_COUNT_COL_TOKENS = (
    "rate",
    "pct",
    "percent",
    "ratio",
    "avg",
    "mean",
    "score",
    "gpa",
    "year",
    "grade",
    "days",
    "id",
)


def _is_cohort_count_col(name: str) -> bool:
    """Detect cohort-size columns (name already lowercased) while excluding
    rates, scores, averages, years, and identifiers."""
    if name == "n":
        return True
    if any(tok in name for tok in ("count", "student_n", "cohort", "headcount")):
        return True
    if any(excl in name for excl in _NON_COUNT_COL_TOKENS):
        return False
    return any(tok in name for tok in ("cnt", "students", "enrollment", "denom", "size"))


def _is_rate_col(name: str) -> bool:
    """Rust is_rate_col parity (name already lowercased)."""
    return "rate" in name or "pct" in name or "percent" in name or "ratio" in name


def _rate_column_bound(concepts: list[dict]) -> tuple[float, str] | None:
    """(upper bound, nominal range) rate columns must respect, from the
    scoped concepts' units — rate_0_1 (tightest) then pct_0_100; any
    other unit is unbounded (None, no rate check runs)."""
    units = {concept["unit"] for concept in concepts}
    if "rate_0_1" in units:
        return _RATE_0_1_MAX, "[0.0, 1.0]"
    if "pct_0_100" in units:
        return _PCT_0_100_MAX, "[0.0, 100.0]"
    return None


def _scoped_concepts_for_rows(ctx: PackedContext, query_tables: list[str] | None) -> list[dict]:
    """The matched concepts whose demands scope to query_tables (C1).

    None keeps every matched concept (fail-closed Rust shape); a bare
    name in query_tables resolves against the concepts' required
    tables exactly the way the pre-tool allowlist resolves bare table
    references.
    """
    if not query_tables:
        return list(ctx.matched_concepts)
    concept_tables = _concept_tables(ctx.matched_concepts)
    tables: set[str] = set()
    for name in query_tables:
        lowered = str(name).lower()
        if "." not in lowered:
            tables.update(table for table in concept_tables if table.rsplit(".", 1)[-1] == lowered)
        else:
            tables.add(lowered)
    return _scoped_concepts(ctx.matched_concepts, tables)
