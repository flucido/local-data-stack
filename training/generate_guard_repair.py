"""generate_guard_repair.py — D-split perturbation catalog (Task 5 section).

The new training split (Split D) teaches the model to convert guard
feedback into correct repairs: each pair takes one guard-clean certified
gold (Task 4's ``certified_gold`` output — a gold that already passes the
pre-tool guard, possibly after certified-shape repair) and derives the
violating SQL for the masked assistant turn, so the trajectory shows a
real rejection followed by the certified repair.

This module lands the catalog section only — seven deterministic SQL
surgery functions, one per violation kind (plus the observed December
failure shape). The pair generator, the kind-validating validator, and
the CLI land in Task 6 and consume ``PERTURBATION_CATALOG`` verbatim.

The three channels a kind can live on (the December A/B's lesson — the
channel decides which tool turn the pair carries):

  pre-tool guard channel — ``validate_hop1_sql`` rejects the perturbed
    SQL with exactly the intended kind, so the tool turn is guard
    feedback:
      ``missing_k_anonymity_suppression``  <- ``perturb_having_omit``
      ``missing_required_filter``          <- ``perturb_required_filter_omit``
      ``unauthorized_table``               <- ``perturb_unauthorized_table``
      ``restricted_column_projection``     <- ``perturb_restricted_projection``

  execution-error channel — the observed December shape: sqlglot parses
    ``HAVING`` after ``ORDER BY``/``LIMIT`` leniently, so the pre-tool
    guard does NOT trip; DuckDB's own parser rejects the statement, so
    the tool turn is the real ParserError:
      ``clause_misplace``                  <- ``perturb_clause_misplace``

  post-tool channel — the perturbed SQL stays pre-tool guard-clean,
    executes with rows > 0 on the seeded warehouse, and the RESULT FRAME
    trips ``validate_result_rows``, so the tool turn is post-tool guard
    feedback computed from real executed rows:
      ``rate_out_of_bounds``               <- ``perturb_rate_out_of_bounds``
      ``k_anonymity_breach``               <- ``perturb_k_cohort_of_one``

Contract shared by every function:

  - Deterministic: no randomness anywhere; a given gold (+ packed
    context / concept) yields exactly one perturbation per kind.
  - Total: ``None`` on inapplicable input (no HAVING to omit, no
    rate-named projection, no swappable curated table, unparseable SQL)
    — never a broken or no-op perturbation.
  - Minimal: each perturbation changes the one thing its kind targets,
    leaving the certified shape's other demands intact so the intended
    kind trips alone (a perturbation that trips a different kind is a
    defect; Task 6's validator asserts the trip per pair).

SQL surgery is sqlglot (duckdb dialect), the same tool Task 4's repair
functions use; the one exception is ``perturb_clause_misplace``, which is
deliberate string surgery — sqlglot's AST arg order cannot express a
clause in the wrong position.

Usage:
    perturbed = PERTURBATION_CATALOG["missing_required_filter"](
        gold.sql, concept
    )
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_NL_QUERY_ROOT = PROJECT_ROOT / "nl_query"
# Cross-package imports: the nl_query packer/guards are flat modules and
# training/ is a namespace package — the same sys.path pattern
# training/trajectory_context.py already uses.
for _path in (str(PROJECT_ROOT), str(_NL_QUERY_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import sqlglot  # noqa: E402
from sqlglot import exp  # noqa: E402
from sqlglot.errors import ParseError, TokenError  # noqa: E402

from training.schema_pruner import load_unified_schema  # noqa: E402

# ── Pinned constants ─────────────────────────────────────────────────────

# The cohort column every k-anonymity demand in this warehouse family
# keys on (trajectory_context.K_SUPPRESSION_COLUMN's pinned value).
K_SUPPRESSION_COLUMN = "student_id_hash"

# A student hash seed_warehouses.py generates in every academic year
# (its st_hash format, ``stu_{s_idx:04d}``, s_idx 1..90, reused across
# years): the single-cohort restriction must execute to real rows on the
# seeded warehouse, and the perturbation must be deterministic, so the
# hash is pinned — never sampled.
SINGLE_COHORT_HASH = "stu_0001"

# The decoy CTE for perturb_k_cohort_of_one: the certified gold's own
# k-suppression HAVING, parked where the pre-tool guard sees it (a CTE
# body is guard-visible) while the returned rows come from the
# single-student aggregate outside it. DuckDB does not bind the CTE to
# the outer result, which is exactly the leak the post-tool guard exists
# to catch.
_K_DECOY_CTE = "k_suppressed"

# The count projection's alias: the post-tool guard's cohort-count
# heuristic (count / student_n / cohort / bare n) must recognize the
# column, and DuckDB's COUNT is integer-typed, so the k check runs.
_COHORT_COUNT_ALIAS = "student_count"

# The units whose concepts bound a rate column (the post-tool guard's
# _rate_column_bound set). Any other unit expresses no rate bound, so
# the rescale perturbation does not apply.
_BOUNDED_RATE_UNITS = ("rate_0_1", "pct_0_100")

# The December percent-confusion factor: the guard's own repair hint
# names it ("without multiplying by 100"), so the rescale does exactly
# that — a rate_0_1 value leaves [0, 1.0001] for any rate above ~0.01,
# a pct_0_100 value leaves [0, 100.001] for any percent above ~1.
_RATE_RESCALE_FACTOR = 100


# ── sqlglot plumbing (duckdb dialect, Task 4's tooling) ───────────────────


def _parse_one(sql: str) -> exp.Expression | None:
    """Parse one duckdb-dialect statement; None when unparseable (the
    caller degrades to the inapplicable shape, never raises)."""
    try:
        return sqlglot.parse_one(sql, dialect="duckdb")
    except (ParseError, TokenError):
        return None


def _collect_query_selects(node: exp.Expression | None, out: list[exp.Select]) -> None:
    """The guard's collect_selects walk: the outer query body (set-operation
    branches and parenthesized queries); derived tables and scalar
    subqueries are never walked."""
    if isinstance(node, exp.Select):
        out.append(node)
    elif isinstance(node, exp.Union | exp.Except | exp.Intersect):
        _collect_query_selects(node.args.get("this"), out)
        _collect_query_selects(node.args.get("expression"), out)
    elif isinstance(node, exp.Subquery):
        _collect_query_selects(node.args.get("this"), out)


def _guard_visible_selects(tree: exp.Expression) -> list[exp.Select]:
    """The selects the pre-tool guard checks: the outer body plus every
    CTE body (mirrors validate_hop1_sql's collection exactly, so a
    perturbation lands where the guard looks for it)."""
    out: list[exp.Select] = []
    _collect_query_selects(tree, out)
    for cte in tree.find_all(exp.CTE):
        _collect_query_selects(cte.this, out)
    return out


def _normalize(text: str) -> str:
    """Lowercase + collapse whitespace runs — the guard's containment
    normalization, kept identical so filter matching agrees with its
    checks."""
    return " ".join(text.lower().split())


def _flatten_and(expr: exp.Expression) -> list[exp.Expression]:
    """The conjuncts of a WHERE/HAVING tree: AND nodes split into their
    sides; parenthesized leaves stay wrapped (rebuilding keeps the parens,
    so semantics never move)."""
    if isinstance(expr, exp.And):
        return _flatten_and(expr.this) + _flatten_and(expr.expression)
    return [expr]


def _is_rate_col_name(name: str) -> bool:
    """The post-tool guard's _is_rate_col heuristic (name lowercased
    first): the rescale must land on a projection the guard will
    actually inspect in the result frame."""
    lowered = name.lower()
    return "rate" in lowered or "pct" in lowered or "percent" in lowered or "ratio" in lowered


@lru_cache(maxsize=1)
def _schema_universe() -> tuple[str, ...]:
    """The warehouse schema universe (training_schema.json's 20 tables),
    cached — the unauthorized-table sibling search runs per pair."""
    return tuple(sorted(load_unified_schema()))


# ── The catalog: seven perturbations, one per kind ────────────────────────


def perturb_clause_misplace(sql: str) -> str | None:
    """The observed December shape: HAVING moved after ORDER BY/LIMIT.

    sqlglot's Select arg order cannot express a misplaced clause, so this
    is deliberate string surgery: lift the HAVING clause text and drop it
    after the trailing ORDER BY/LIMIT clause. sqlglot parses the result
    leniently (the pre-tool guard stays quiet), and DuckDB's parser
    rejects it — so the pair's tool turn is the execution error, not
    guard feedback.

    None when the statement has no HAVING, or no ORDER BY/LIMIT after it
    for the HAVING to be misplaced past.
    """
    having = re.search(r"\bHAVING\b", sql, flags=re.IGNORECASE)
    if having is None:
        return None
    anchor = re.compile(r"\b(?:ORDER\s+BY|LIMIT)\b", flags=re.IGNORECASE).search(sql, having.end())
    if anchor is None:
        return None

    having_clause = sql[having.start() : anchor.start()].rstrip()
    remainder = sql[anchor.start() :].rstrip()
    tail = ""
    if remainder.endswith(";"):
        remainder = remainder[:-1].rstrip()
        tail = ";"
    return f"{sql[: having.start()]}{remainder} {having_clause}{tail}"


def perturb_having_omit(sql: str) -> str | None:
    """Drop every guard-visible HAVING — the certified k-suppression
    guard disappears, so the pre-tool guard rejects the SQL with
    ``missing_k_anonymity_suppression`` (the kind trips only when NO
    guard-visible select enforces k, so every HAVING must go).

    None when the statement has no HAVING to omit (or does not parse).
    """
    tree = _parse_one(sql)
    if tree is None:
        return None

    dropped = False
    for select in _guard_visible_selects(tree):
        if select.args.get("having") is not None:
            select.set("having", None)
            dropped = True
    return tree.sql(dialect="duckdb") if dropped else None


def perturb_required_filter_omit(sql: str, concept: dict[str, Any]) -> str | None:
    """Remove the concept's required_filters from the WHERE conjuncts —
    the eligibility filter disappears, so the pre-tool guard rejects the
    SQL with ``missing_required_filter``. Other predicates survive: on
    the certified-repaired two-conjunct shape the faithful predicate
    stays and the kind trips alone.

    None when the concept demands no filters, when none of its filters
    is a WHERE conjunct of this SQL (the guard-clean gold carries them,
    so absence means the perturbation does not apply), or on unparseable
    input.
    """
    required = list((concept or {}).get("required_filters") or [])
    if not required:
        return None

    parsed_filters: list[str] = []
    for required_filter in required:
        try:
            condition = (
                sqlglot.parse_one(f"SELECT 1 WHERE {required_filter}", dialect="duckdb")
                .args["where"]
                .this
            )
            parsed_filters.append(_normalize(condition.sql(dialect="duckdb")))
        except (ParseError, TokenError, KeyError):
            parsed_filters.append(_normalize(required_filter))

    tree = _parse_one(sql)
    if tree is None:
        return None

    wanted = set(parsed_filters)
    removed = False
    for select in _guard_visible_selects(tree):
        where = select.args.get("where")
        if where is None:
            continue
        keep: list[exp.Expression] = []
        matched_any = False
        for conjunct in _flatten_and(where.this):
            candidates = [conjunct]
            if isinstance(conjunct, exp.Paren):
                candidates.append(conjunct.this)
            normalized = {_normalize(candidate.sql(dialect="duckdb")) for candidate in candidates}
            if normalized & wanted:
                matched_any = True
                continue
            keep.append(conjunct)
        if not matched_any:
            continue  # this select's predicates are all faithful: untouched
        removed = True
        if keep:
            rebuilt = keep[0] if len(keep) == 1 else exp.and_(*keep)
            select.set("where", exp.Where(this=rebuilt))
        else:
            select.set("where", None)
    return tree.sql(dialect="duckdb") if removed else None


def _full_table_name(table: exp.Table) -> str:
    """The lowercased dotted name of one table factor (the guard's own
    name assembly)."""
    parts = [part for part in (table.catalog, table.db, table.name) if part]
    return ".".join(part.lower() for part in parts)


def _table_factors(select: exp.Select) -> list[exp.Table]:
    """The select's own FROM/JOIN table factors, in clause order — only
    real table references (derived tables and table functions cannot be
    swapped for a sibling)."""
    factors: list[exp.Expression | None] = []
    from_clause = select.args.get("from_")
    if isinstance(from_clause, exp.From):
        factors.append(from_clause.this)
    factors.extend(join.this for join in select.args.get("joins") or [])
    return [
        factor
        for factor in factors
        if isinstance(factor, exp.Table) and isinstance(factor.this, exp.Identifier)
    ]


def _sibling_table(curated: str, reserved: set[str]) -> str | None:
    """A plausible non-curated sibling for one curated table: exists in
    the warehouse schema universe, outside the packed allowlist (and the
    concepts' required tables, which stay demand-scoped). Prefer the
    same schema and the same name family (``fact_attendance`` ->
    ``fact_academic_records``, a sibling fact table), then the same
    schema, then anything — deterministic sorted order, first hit."""
    candidates = [name for name in _schema_universe() if name.lower() not in reserved]
    if not candidates:
        return None
    schema_part = curated.rsplit(".", 1)[0] if "." in curated else ""
    same_schema = [
        name
        for name in candidates
        if (name.rsplit(".", 1)[0] if "." in name else "") == schema_part
    ]
    family = curated.rsplit(".", 1)[-1].split("_", 1)[0]
    same_family = [
        name for name in same_schema if name.rsplit(".", 1)[-1].split("_", 1)[0] == family
    ]
    for pool in (same_family, same_schema, candidates):
        if pool:
            return pool[0]
    return None


def perturb_unauthorized_table(sql: str, packed) -> str | None:
    """Swap the gold's curated table for a plausible non-curated sibling —
    a table that exists in the warehouse schema universe but not the
    packed allowlist, so the pre-tool guard rejects the SQL with
    ``unauthorized_table`` (the concept's demands de-scope with the
    table, so the coverage kind trips alone).

    The first curated table factor (guard-visible walk order) swaps;
    the alias, if any, survives. None when no factor is a curated table,
    or no sibling exists outside the allowlist.
    """
    tree = _parse_one(sql)
    if tree is None:
        return None

    allowed = {str(col["table_name"]).lower() for col in packed.columns}
    reserved = allowed | {
        str(table).lower()
        for concept in packed.matched_concepts
        for table in concept["required_tables"]
    }
    cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE)}

    for select in _guard_visible_selects(tree):
        for factor in _table_factors(select):
            full = _full_table_name(factor)
            if full in cte_names:
                continue
            # the guard's own resolution: a bare name matches by suffix
            curated = (
                full
                if full in allowed
                else next((name for name in allowed if name.rsplit(".", 1)[-1] == full), None)
            )
            if curated is None:
                continue
            sibling = _sibling_table(curated, reserved)
            if sibling is None:
                return None
            schema_part, _, name_part = sibling.rpartition(".")
            factor.set("catalog", None)
            factor.set("db", exp.to_identifier(schema_part) if schema_part else None)
            factor.set("this", exp.to_identifier(name_part))
            return tree.sql(dialect="duckdb")
    return None


def perturb_restricted_projection(sql: str, packed) -> str | None:
    """Project a restricted (hashed/PII) column directly — append the
    first restricted column of the packed context to the first
    guard-visible select's projection list, so the pre-tool guard rejects
    the SQL with ``restricted_column_projection`` (the certified shape's
    other demands are untouched, so the kind trips alone).

    None when the packed context carries no restricted columns (nothing
    to leak) or the SQL does not parse.
    """
    col_select_ok: dict[str, bool] = {}
    for col in packed.columns:
        key = str(col["col_name"]).lower()
        col_select_ok[key] = col_select_ok.get(key, True) and col["select_ok"]
    restricted = [name for name, ok in col_select_ok.items() if ok is False]
    if not restricted:
        return None

    tree = _parse_one(sql)
    if tree is None:
        return None
    selects = _guard_visible_selects(tree)
    if not selects:
        return None
    selects[0].append("expressions", exp.column(restricted[0]))
    return tree.sql(dialect="duckdb")


def perturb_rate_out_of_bounds(sql: str, concept: dict[str, Any]) -> str | None:
    """Rescale a rate projection so the executed rows leave the concept's
    bounds — the December percent confusion: the first rate-named
    projection (the post-tool guard's own rate heuristic) multiplies by
    100, alias preserved. The SQL stays pre-tool guard-clean and
    executable; the RESULT FRAME trips ``rate_out_of_bounds``.

    None when the concept's unit is unbounded (no rate check would ever
    run), when no projection is rate-named (the guard would never
    inspect the column), or on unparseable input.
    """
    unit = str((concept or {}).get("unit") or "")
    if unit not in _BOUNDED_RATE_UNITS:
        return None

    tree = _parse_one(sql)
    if tree is None:
        return None

    for select in _guard_visible_selects(tree):
        for item in list(select.expressions):
            alias = item.alias if isinstance(item, exp.Alias) else None
            inner = item.this if isinstance(item, exp.Alias) else item
            while isinstance(inner, exp.Paren):
                inner = inner.this
            name = alias or (inner.name if isinstance(inner, exp.Column) else None)
            if not name or not _is_rate_col_name(name):
                continue
            scaled = exp.Mul(this=inner, expression=exp.Literal.number(_RATE_RESCALE_FACTOR))
            if isinstance(item, exp.Alias):
                item.replace(exp.alias_(scaled, alias))
            else:
                item.replace(scaled)
            return tree.sql(dialect="duckdb")
    return None


def perturb_k_cohort_of_one(sql: str) -> str | None:
    """Restrict the query to a single ``student_id_hash`` cohort while a
    k-suppression HAVING stays guard-visible: the certified gold's
    HAVING-bearing select parks in an unused CTE (guard-visible, so the
    pre-tool guard passes and the pair rides the post-tool channel),
    while the returned rows come from a same-scope aggregate over one
    student — a cohort-count column of 1 that trips the post-tool
    ``k_anonymity_breach``. DuckDB never binds the decoy CTE to the
    outer result; that is exactly the leak the post-tool guard catches.

    None when the statement has no HAVING (no k guard to keep
    guard-visible) or does not parse.
    """
    tree = _parse_one(sql)
    if tree is None:
        return None
    selects = _guard_visible_selects(tree)
    source = next((select for select in selects if select.args.get("having") is not None), None)
    if source is None or source.args.get("from_") is None:
        return None

    outer = exp.Select()
    outer.set(
        "with_",
        exp.With(expressions=[exp.CTE(this=source.copy(), alias=exp.to_identifier(_K_DECOY_CTE))]),
    )

    # same grain as the gold: the group keys project alongside the
    # cohort count the post-tool guard inspects.
    expressions: list[exp.Expression] = []
    group = source.args.get("group")
    if group is not None:
        expressions.extend(group_expr.copy() for group_expr in group.expressions)
        outer.set("group", group.copy())
    expressions.append(
        exp.alias_(
            exp.Count(this=exp.Distinct(expressions=[exp.column(K_SUPPRESSION_COLUMN)])),
            _COHORT_COUNT_ALIAS,
        )
    )
    outer.set("expressions", expressions)
    outer.set("from_", source.args["from_"].copy())

    # the gold's own predicates (the certified eligibility filter among
    # them) AND the single-student restriction.
    conjuncts = (
        _flatten_and(source.args["where"].this) if source.args.get("where") is not None else []
    )
    restriction = exp.EQ(
        this=exp.column(K_SUPPRESSION_COLUMN),
        expression=exp.Literal.string(SINGLE_COHORT_HASH),
    )
    if conjuncts:
        rebuilt: exp.Expression = exp.and_(
            *[conjunct.copy() for conjunct in conjuncts], restriction
        )
    else:
        rebuilt = restriction
    outer.set("where", exp.Where(this=rebuilt))
    return outer.sql(dialect="duckdb")


# ── The catalog: kind -> perturbation (Task 6's stable identifiers) ────────

PERTURBATION_CATALOG: dict[str, Callable] = {
    # execution-error channel: DuckDB ParserException, not a guard rejection
    "clause_misplace": perturb_clause_misplace,
    # pre-tool guard channel: validate_hop1_sql rejects with the kind
    "missing_k_anonymity_suppression": perturb_having_omit,
    "missing_required_filter": perturb_required_filter_omit,
    "unauthorized_table": perturb_unauthorized_table,
    "restricted_column_projection": perturb_restricted_projection,
    # post-tool channel: executable, rows > 0, the frame trips the kind
    "rate_out_of_bounds": perturb_rate_out_of_bounds,
    "k_anonymity_breach": perturb_k_cohort_of_one,
}
