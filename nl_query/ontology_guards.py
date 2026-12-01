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
  4. Filters      — every matched concept's required_filters must appear in
                    the query text (normalized lowercase whitespace-collapsed
                    string containment — Rust parity)
  5. k-anonymity  — a concept with requires_k_suppression demands an outer
                    (or CTE) HAVING COUNT(...) >= k, accepting the
                    COUNT(...) > k-1 shape as well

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
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import sqlglot
from ontology_pack import PackedContext
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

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

    _check_required_filters(sql, ctx, violations)

    needs_k = any(concept["requires_k_suppression"] for concept in ctx.matched_concepts)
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
                    "Add `HAVING COUNT(DISTINCT student_id_hash) >= "
                    f"{ctx.k_anonymity_min}` to the aggregated query."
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
    ctx: PackedContext,
    violations: list[GuardViolation],
) -> None:
    """Every matched concept's required_filters must appear in the SQL.

    Rust parity: lowercase, whitespace-collapsed string containment over
    the raw query text (the AST is not consulted — comments count).
    """
    normalized_sql = _normalize_whitespace(sql)
    for concept in ctx.matched_concepts:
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
