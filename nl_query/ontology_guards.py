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

    # Active subgraph: the packed columns' tables plus the fallback-mode
    # extras; restricted-column map keyed by bare name (AND across
    # same-named columns) exactly like the Rust.
    allowed_tables: set[str] = {col["table_name"].lower() for col in ctx.columns}
    if extra_allowed_tables:
        allowed_tables.update(name.lower() for name in extra_allowed_tables)

    col_select_ok: dict[str, bool] = {}
    for col in ctx.columns:
        key = col["col_name"].lower()
        col_select_ok[key] = col_select_ok.get(key, True) and col["select_ok"]

    # Collect the outer body's selects (set-operation branches and
    # parenthesized queries) plus every CTE body, and the CTE names to
    # skip in table checks — derived tables and scalar subqueries are
    # never walked (Rust collect_selects parity).
    all_selects: list[exp.Select] = []
    _collect_selects(statement, all_selects)

    cte_names: set[str] = set()
    for cte in statement.find_all(exp.CTE):
        cte_names.add(cte.alias.lower())
        _collect_selects(cte.this, all_selects)

    for select in all_selects:
        _check_tables(select, allowed_tables, cte_names, violations)
        _check_projections(select, col_select_ok, violations)

    # Table-scoped concept demands (final-review C1): a matched
    # concept's required_filters / k-suppression apply only when its
    # required_tables intersect the tables this query references — a
    # co-matched companion never contaminates a query over another
    # concept's tables (documented Rust divergence, see module
    # docstring).
    known_tables = allowed_tables | _concept_tables(ctx.matched_concepts)
    referenced = _collect_referenced_tables(statement, known_tables, cte_names)
    scoped_concepts = _scoped_concepts(ctx.matched_concepts, referenced)

    _check_required_filters(sql, scoped_concepts, violations)

    needs_k = any(concept["requires_k_suppression"] for concept in scoped_concepts)
    if needs_k and not any(
        _having_enforces_k_min(select, ctx.k_anonymity_min) for select in all_selects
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
    """Check one FROM/JOIN relation (Rust validate_table_factor).

    Only real table references are checked — derived tables and
    table-valued functions (read_csv, unnest, ...) fall through like
    sqlparser's TableFactor::Derived / ::TableFunction arms; the baseline
    data_engine.validate_sql still blocks file readers downstream.
    """
    if not isinstance(factor, exp.Table):
        return
    if not isinstance(factor.this, exp.Identifier):
        return
    parts = [part for part in (factor.catalog, factor.db, factor.name) if part]
    full_name = ".".join(part.lower() for part in parts)
    if full_name in cte_names:
        return
    if full_name in allowed_tables:
        return
    if len(parts) == 1 and any(table.rsplit(".", 1)[-1] == full_name for table in allowed_tables):
        # A bare name resolves against the active set; a schema-qualified
        # reference had to match exactly above.
        return
    violations.append(
        GuardViolation(
            kind="unauthorized_table",
            message=f"Table `{full_name}` is not in the active ontology subgraph.",
            repair_hint="Use only the tables listed under [TABLES].",
        )
    )


def _check_projections(
    select: exp.Select,
    col_select_ok: dict[str, bool],
    violations: list[GuardViolation],
) -> None:
    """SELECT * (and alias.*) is blocked; direct columns hit the
    bare-name restricted check (Rust check_projections)."""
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
            _check_direct_column_projection(expr, col_select_ok, violations)


def _is_wildcard_projection(expr: exp.Expression) -> bool:
    """A bare Star or a Column whose sole part is a Star (alias.*)."""
    if isinstance(expr, exp.Star):
        return True
    return isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star)


def _check_direct_column_projection(
    expr: exp.Expression,
    col_select_ok: dict[str, bool],
    violations: list[GuardViolation],
) -> None:
    """Block a restricted/hashed column projected directly.

    Keyed by BARE column name (cross-table collisions accepted — the
    Rust guard does the same). Functions (aggregates), binary
    expressions, and anything nested deeper pass untouched.
    """
    if isinstance(expr, exp.Column):
        if isinstance(expr.this, exp.Star):
            return
        name = expr.name.lower()
        if col_select_ok.get(name) is False:
            if expr.table:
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
                        f"Direct projection of restricted/hashed column " f"`{name}` is blocked."
                    ),
                    repair_hint=repair_hint,
                )
            )
    elif isinstance(expr, exp.Paren):
        _check_direct_column_projection(expr.this, col_select_ok, violations)


def _check_required_filters(
    sql: str,
    concepts: list[dict],
    violations: list[GuardViolation],
) -> None:
    """Every scoped concept's required_filters must appear in the SQL.

    Rust parity on the containment itself: lowercase, whitespace-
    collapsed string containment over the raw query text (the AST is
    not consulted — comments count). The scoping to concepts whose
    required_tables intersect the query's referenced tables is the
    documented C1 divergence.
    """
    normalized_sql = _normalize_whitespace(sql)
    for concept in concepts:
        for required_filter in concept["required_filters"]:
            if _normalize_whitespace(required_filter) not in normalized_sql:
                violations.append(
                    GuardViolation(
                        kind="missing_required_filter",
                        message=(
                            f"Metric `{concept['label']}` requires filter " f"`{required_filter}`."
                        ),
                        repair_hint=f"Include `{required_filter}` in the WHERE clause.",
                    )
                )


def _normalize_whitespace(text: str) -> str:
    """Lowercase and collapse all whitespace runs to single spaces."""
    return " ".join(text.lower().split())


def _having_enforces_k_min(select: exp.Select, k_min: int) -> bool:
    """True when the select's HAVING enforces a cohort of >= k_min."""
    having = select.args.get("having")
    return having is not None and _expr_enforces_k_min(having.this, k_min)


def _expr_enforces_k_min(expr: exp.Expression | None, k_min: int) -> bool:
    """Rust expr_enforces_k_min parity: GtEq COUNT >= k or Gt COUNT > k-1,
    OR-composed through nested ANDs / parens."""
    if isinstance(expr, exp.GTE):
        threshold = _literal_u64(expr.expression)
        return _is_count_fn(expr.this) and threshold is not None and threshold >= k_min
    if isinstance(expr, exp.GT):
        threshold = _literal_u64(expr.expression)
        return _is_count_fn(expr.this) and threshold is not None and threshold + 1 >= k_min
    if isinstance(expr, exp.And):
        return _expr_enforces_k_min(expr.this, k_min) or _expr_enforces_k_min(
            expr.expression, k_min
        )
    if isinstance(expr, exp.Paren):
        return _expr_enforces_k_min(expr.this, k_min)
    return False


def _is_count_fn(expr: exp.Expression | None) -> bool:
    """Rust is_count_fn parity: COUNT(...), or any function whose
    positional arguments include one (MAX(COUNT(x)) counts)."""
    if isinstance(expr, exp.Count):
        return True
    if isinstance(expr, exp.Func):
        return any(_is_count_fn(arg) for arg in _positional_args(expr))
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

        if needs_k and dtype_kind in "iu" and _is_cohort_count_col(name):
            min_val = int(non_null.min())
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


def _is_cohort_count_col(name: str) -> bool:
    """Rust is_cohort_count_col parity (name already lowercased)."""
    return "count" in name or "student_n" in name or "cohort" in name or name == "n"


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
    if query_tables is None:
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
