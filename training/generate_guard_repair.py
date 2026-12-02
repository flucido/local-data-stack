"""generate_guard_repair.py — the D-split: perturbation catalog + trajectory
generator + validator (Tasks 5 + 6).

The new training split (Split D) teaches the model to convert guard
feedback into correct repairs: each pair takes one guard-clean certified
gold (Task 4's ``certified_gold`` output — a gold that already passes the
pre-tool guard, possibly after certified-shape repair) and derives the
violating SQL for the masked assistant turn, so the trajectory shows a
real rejection followed by the certified repair.

Two layers live here:

  the catalog (Task 5) — seven deterministic SQL surgery functions, one
    per violation kind (plus the observed December failure shape), in
    ``PERTURBATION_CATALOG``; the generator consumes it verbatim.

  the generator + validator + CLI (Task 6):

    ``generate_guard_repair_pairs(question, gold, ctx, pack, conn)`` —
      ChatML ``messages`` in the existing dataset format
      (modal_generate.py's Split B emission): system (the packed
      context block, composed the way ``build_two_hop_prompt`` composes
      it at inference) -> user -> assistant (the perturbed SQL in the
      hop-1 tool-call envelope, ``loss_mask=False``) -> tool (the
      channel's real feedback) -> assistant (the certified gold's SQL,
      ``loss_mask=True``) -> tool (the gold's result summary from real
      seeded execution) -> assistant (``render_workspace_ui``). Metadata
      fields ride alongside: ``stratum``, ``disposition``, ``kind``,
      ``bundle_version``.

    ``validate_pair(pair, pack, conn)`` — the kind-validating gate the
      CLI runs per pair: the perturbed SQL must trip exactly its
      intended kind on its channel (or a real ParserError for
      ``clause_misplace``), the repaired SQL must pass ALL guards and
      execute with rows > 0, and the loss-mask contract must hold — the
      violating turn ``loss_mask=False``, the repaired turn
      ``loss_mask=True`` (a flipped mask trains the model to emit
      violations, so the validator rejects the pair).

    the CLI — ``--questions <jsonl> --bundle <path> --output <jsonl>
      --kinds all --seed 42``; runs fully local against the seeded
      warehouse, reports per-kind pair counts, discards, and the
      fallback/re-stratified skips.

The three channels a kind can live on (the December A/B's lesson — the
channel decides which tool turn the pair carries):

  pre-tool guard channel — ``validate_hop1_sql`` rejects the perturbed
    SQL with exactly the intended kind, so the tool turn is guard
    feedback (the runtime retry channel's ``OntologyGuardError`` payload
    — the guard's ``to_slm_feedback()`` text in the message field):
      ``missing_k_anonymity_suppression``  <- ``perturb_having_omit``
      ``missing_required_filter``          <- ``perturb_required_filter_omit``
      ``unauthorized_table``               <- ``perturb_unauthorized_table``
      ``restricted_column_projection``     <- ``perturb_restricted_projection``

  execution-error channel — the observed December shape: sqlglot parses
    ``HAVING`` after ``ORDER BY``/``LIMIT`` leniently, so the pre-tool
    guard does NOT trip; DuckDB's own parser rejects the statement, so
    the tool turn is the real ParserError through ``format_duckdb_error``
    (the same feedback channel the model's self-heal loop consumes):
      ``clause_misplace``                  <- ``perturb_clause_misplace``

  post-tool channel — the perturbed SQL stays pre-tool guard-clean,
    executes with rows > 0 on the seeded warehouse, and the RESULT FRAME
    trips ``validate_result_rows``, so the tool turn is post-tool guard
    feedback computed from real executed rows:
      ``rate_out_of_bounds``               <- ``perturb_rate_out_of_bounds``
      ``k_anonymity_breach``               <- ``perturb_k_cohort_of_one``

Catalog contract shared by every perturbation function:

  - Deterministic: no randomness anywhere; a given gold (+ packed
    context / concept) yields exactly one perturbation per kind.

  - Total: ``None`` on inapplicable input (no HAVING to omit, no
    rate-named projection, no swappable curated table, unparseable SQL)
    — never a broken or no-op perturbation.

  - Minimal: each perturbation changes the one thing its kind targets,
    leaving the certified shape's other demands intact so the intended
    kind trips alone (a perturbation that trips a different kind is a
    defect; the validator asserts the trip per pair).

SQL surgery is sqlglot (duckdb dialect), the same tool Task 4's repair
functions use; the one exception is ``perturb_clause_misplace``, which is
deliberate string surgery — sqlglot's AST arg order cannot express a
clause in the wrong position.

Usage:
    perturbed = PERTURBATION_CATALOG["missing_required_filter"](
        gold.sql, concept
    )
    pairs = generate_guard_repair_pairs(question, gold, ctx, pack, conn)
    assert all(validate_pair(pair, pack, conn) for pair in pairs)

    # the end-to-end mini-run:
    uv run python training/generate_guard_repair.py \\
        --questions nl_query/eval_two_hop_holdout.jsonl \\
        --bundle schema/ontology_bundle.json \\
        --output .superpowers/spike-model-upgrade/guard_repair_smoke.jsonl \\
        --seed 42
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_NL_QUERY_ROOT = PROJECT_ROOT / "nl_query"
# Cross-package imports: the nl_query packer/guards are flat modules and
# training/ is a namespace package — the same sys.path pattern
# training/trajectory_context.py already uses.
for _path in (str(PROJECT_ROOT), str(_NL_QUERY_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import sqlglot  # noqa: E402
from data_engine import compute_result_summary, format_duckdb_error  # noqa: E402
from ontology_guards import (  # noqa: E402
    referenced_tables,
    validate_hop1_sql,
    validate_result_rows,
)
from ontology_pack import OntologyPack  # noqa: E402
from prompts import (  # noqa: E402
    TWO_HOP_SYSTEM_PROMPT,
    append_tool_turn,
    build_two_hop_prompt,
)
from sqlglot import exp  # noqa: E402
from sqlglot.errors import ParseError, TokenError  # noqa: E402

from training.gbnf_compiler import validate_hop1_call, validate_hop2_call  # noqa: E402
from training.schema_pruner import load_unified_schema  # noqa: E402
from training.seed_warehouses import seed_all_warehouses  # noqa: E402
from training.trajectory_context import (  # noqa: E402
    DISPOSITION_RESTRATIFIED,
    STRATUM_MATCHED,
    CertifiedGold,
    TrainingContext,
    certified_gold,
    pack_training_context,
)

# ── Pinned constants ─────────────────────────────────────────────────────

# The cohort column every k-anonymity demand in this warehouse family
# keys on (trajectory_context.K_SUPPRESSION_COLUMN's pinned value).
K_SUPPRESSION_COLUMN = "student_id_hash"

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
            # the rescale is built from a COPY of the projection: replacing
            # a sqlglot node with a new node that contains that same node
            # (a bare column scaled in place) silently no-ops, which would
            # return the gold unchanged — a forbidden no-op perturbation
            # (the real-bundle CDE golds project percent columns raw).
            scaled = exp.Mul(this=inner.copy(), expression=exp.Literal.number(_RATE_RESCALE_FACTOR))
            if isinstance(item, exp.Alias):
                item.replace(exp.alias_(scaled, alias))
            else:
                item.replace(scaled)
            perturbed = tree.sql(dialect="duckdb")
            return None if perturbed == sql else perturbed
    return None


def perturb_k_cohort_of_one(sql: str, conn) -> str | None:
    """Restrict the query to a single ``student_id_hash`` cohort while a
    k-suppression HAVING stays guard-visible: the certified gold's
    HAVING-bearing select parks in an unused CTE (guard-visible, so the
    pre-tool guard passes and the pair rides the post-tool channel),
    while the returned rows come from a same-scope aggregate over one
    student — a cohort-count column of 1 that trips the post-tool
    ``k_anonymity_breach``. DuckDB never binds the decoy CTE to the outer
    result; that is exactly the leak the post-tool guard catches.

    The cohort hash is selected per gold, deterministically: a probe
    reading the source select's own FROM under its own WHERE takes
    MIN(student_id_hash) — the first qualifying student by sort, never a
    random sample — because a generically pinned hash can fail the
    gold's certified filter (the December h28 class: the discipline
    concept's ``suspension_flag = 1`` filter excludes students that only
    appear in other tables/years), which would execute the perturbed SQL
    to 0 rows and teach nothing. NULL (no student qualifies), a probe the
    warehouse cannot bind, no HAVING, or unparseable input -> None, the
    inapplicable shape.

    Never mutates ``conn`` (one read-only SELECT probe runs).
    """
    tree = _parse_one(sql)
    if tree is None:
        return None
    selects = _guard_visible_selects(tree)
    source = next((select for select in selects if select.args.get("having") is not None), None)
    if source is None or source.args.get("from_") is None:
        return None

    # The qualifying-hash probe mirrors the outer query's read exactly —
    # the same FROM factor and the same WHERE the perturbed query will
    # carry — so a hash the probe finds is a hash the perturbed SQL
    # executes rows for. MIN keeps it deterministic per (gold, conn).
    probe = exp.Select()
    probe.set("from_", source.args["from_"].copy())
    if source.args.get("where") is not None:
        probe.set("where", source.args["where"].copy())
    probe.set("expressions", [exp.Min(this=exp.column(K_SUPPRESSION_COLUMN))])
    try:
        rows = conn.execute(probe.sql(dialect="duckdb")).fetchall()
    except Exception:
        return None
    if not rows or rows[0][0] is None:
        return None
    cohort_hash = str(rows[0][0])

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
        expression=exp.Literal.string(cohort_hash),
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


# ── Task 6: the guard-repair trajectory generator (Split D) ──────────────

# The channel each kind's tool turn rides (the catalog section's table,
# as membership sets the generator and validator both branch on).
_PRETOOL_KINDS = frozenset(
    {
        "missing_k_anonymity_suppression",
        "missing_required_filter",
        "unauthorized_table",
        "restricted_column_projection",
    }
)
_EXECUTION_KINDS = frozenset({"clause_misplace"})
_POSTTOOL_KINDS = frozenset({"rate_out_of_bounds", "k_anonymity_breach"})

# The query_id stamped into the repaired turn's result summary — the
# runtime stamps per-attempt ids ("q_attempt_0"); the generator executes
# the certified gold once per question and shares the summary across that
# question's pairs, so the id is a fixed, deterministic label.
_REPAIRED_QUERY_ID = "q_guard_repair_repaired"

# The Split B envelope wording (modal_generate.py's erroneous / golden
# hop-1 explanations, byte-identical).
_VIOLATING_EXPLANATION = "Initial query attempt for: {question}"
_REPAIRED_EXPLANATION = "Query the K-12 education warehouse to answer: {question}"

# The D-split's dataset label (A_golden_two_hop / B_self_healing /
# C_multi_turn are the existing splits; this one is D).
_SPLIT_LABEL = "D_guard_repair"


def _guard_rejection_payload(guard_outcome) -> dict:
    """The retry channel's synthetic error payload for one guard rejection.

    Byte-parity with model_inference.py's ``_reject_via_retry_channel``
    (the December two-hop integration): the payload mirrors
    ``format_duckdb_error``'s keys (status / error_type / message) with
    the guard outcome's own ``to_slm_feedback()`` text in the message
    field — the exact tool-turn payload a live guard rejection feeds the
    model, reused here instead of being reimplemented.
    """
    return {
        "status": "error",
        "error_type": "OntologyGuardError",
        "message": guard_outcome.to_slm_feedback(),
    }


def _hop1_call(question: str, sql: str, explanation: str) -> str:
    """One hop-1 tool-call envelope, the training data's compact JSON
    shape (modal_generate.py's ``hop1_obj`` / ``bad_hop1_obj``)."""
    return json.dumps(
        {
            "tool": "execute_duckdb_query",
            "arguments": {
                "explanation": explanation.format(question=question),
                "sql": sql,
            },
        },
        separators=(",", ":"),
    )


def _perturbation_for(kind: str, sql: str, packed, conn) -> str | None:
    """The perturbed SQL for one kind, or None when inapplicable.

    The (sql, concept) signature kinds try each matched concept in
    packed order and take the first applicable perturbation —
    deterministic, and the first concept is the packer's best bm25 match.
    The cohort kind probes the seeded warehouse (``conn``) for its
    qualifying student hash; the rest are pure SQL surgery.
    """
    fn = PERTURBATION_CATALOG[kind]
    if kind in ("missing_required_filter", "rate_out_of_bounds"):
        for concept in packed.matched_concepts:
            perturbed = fn(sql, concept)
            if perturbed is not None:
                return perturbed
        return None
    if kind in ("unauthorized_table", "restricted_column_projection"):
        return fn(sql, packed)
    if kind == "k_anonymity_breach":
        return fn(sql, conn)
    return fn(sql)


def _channel_payload(kind: str, sql: str, packed, conn) -> dict | None:
    """The tool-turn payload the kind's channel actually produces for the
    perturbed SQL, or None when the channel stayed silent.

    Truthfulness rule: a pair is only emitted when its channel really
    produced feedback (the guard rejected, DuckDB's parser rejected, or
    the executed frame tripped the post-tool guard) — the payload is that
    real feedback, never a fabricated one. Whether the feedback carries
    exactly the intended kind is the validator's call, not the
    generator's to smooth over.
    """
    if kind in _PRETOOL_KINDS:
        guard = validate_hop1_sql(sql, packed)
        if guard.is_valid:
            return None
        return _guard_rejection_payload(guard)

    if kind in _EXECUTION_KINDS:
        # the misplaced shape must stay guard-clean (sqlglot's lenient
        # parse is what routes it to DuckDB's own parser) and then fail
        # there — format_duckdb_error shapes the real exception.
        if not validate_hop1_sql(sql, packed).is_valid:
            return None
        try:
            conn.execute(sql)
        except Exception as exc:
            return format_duckdb_error(exc)
        return None

    # post-tool channel: pre-tool clean, executable with rows, the frame
    # trips validate_result_rows over the real executed rows.
    if not validate_hop1_sql(sql, packed).is_valid:
        return None
    try:
        df = conn.execute(sql).fetchdf()
    except Exception:
        return None
    if len(df) == 0:
        return None
    post = validate_result_rows(df, packed, query_tables=referenced_tables(sql))
    if post.is_valid:
        return None
    return _guard_rejection_payload(post)


def generate_guard_repair_pairs(
    question: str,
    gold: CertifiedGold,
    ctx: TrainingContext,
    pack: OntologyPack,
    conn,
) -> list[dict]:
    """Emit the D-split rejection->repair trajectories for one question.

    Per applicable catalog kind: the violating assistant turn carries the
    perturbed SQL (``loss_mask=False`` — the model never trains on the
    violation), the tool turn carries the channel's real feedback (guard
    rejection payload / the real ParserError / the post-tool rejection),
    and the repaired assistant turn carries the certified gold's SQL
    (``loss_mask=True``) followed by its result summary from real seeded
    execution and the hop-2 ``render_workspace_ui`` call — the existing
    dataset format (modal_generate.py's Split B emission) with the
    brief's metadata riding alongside: ``stratum``, ``disposition``,
    ``kind``, ``bundle_version``.

    No pairs when there is nothing guard-certified to violate: a
    fallback-stratum question (no matched concepts -> no guard demands)
    or a ``fallback_restratified`` gold (guard-dirty, uncertified), or
    when the certified gold cannot execute to a non-empty, post-tool
    guard-clean result on ``conn`` (the repair turn's tool payload must
    come from real execution). A kind whose channel stayed silent (the
    perturbation was inapplicable, or its trip never happened) emits
    nothing for that kind — the CLI's per-kind counts make that visible.

    Never mutates ``conn`` (only read-only SELECT execution runs) and
    never raises on odd gold shapes.
    """
    if ctx.stratum != STRATUM_MATCHED:
        return []
    if gold.disposition == DISPOSITION_RESTRATIFIED:
        return []

    packed = pack.pack_for_query(question)
    if packed.fallback or not packed.matched_concepts:
        return []

    # The repaired turn's tool payload, shared by every pair: the
    # certified gold's own result summary from real seeded execution —
    # compute_result_summary, the same compact summary the two-hop
    # loop's tool turn carries after a successful query.
    try:
        cleaned_sql, gold_df, gold_summary = compute_result_summary(
            conn, gold.sql, query_id=_REPAIRED_QUERY_ID
        )
    except Exception:
        return []
    if gold_summary.get("row_count", 0) <= 0:
        return []
    # the repair must be end-to-end guard-clean: a certified gold whose
    # own executed rows trip the post-tool guard has no truthful repair
    # turn to train on
    if not validate_result_rows(
        gold_df, packed, query_tables=referenced_tables(cleaned_sql)
    ).is_valid:
        return []

    repaired_json = _hop1_call(question, gold.sql, _REPAIRED_EXPLANATION)
    if not validate_hop1_call(repaired_json)[0]:
        return []
    summary_json = json.dumps(gold_summary, separators=(",", ":"))
    output_cols = [str(col["name"]) for col in gold_summary.get("columns", [])]

    # the hop-2 turn: the reference render_workspace_ui policy over the
    # repaired result summary (modal_generate.py's emission logic,
    # lazily imported the same way that generator imports it)
    from model_inference import synthesize_semantic_hop2_ui

    hop2_json = json.dumps(
        synthesize_semantic_hop2_ui(question, gold_summary), separators=(",", ":")
    )
    if not validate_hop2_call(hop2_json, result_summary=gold_summary)[0]:
        return []

    system_content = f"{TWO_HOP_SYSTEM_PROMPT}\n\n{ctx.system_block}"

    pairs: list[dict] = []
    for kind in PERTURBATION_CATALOG:
        perturbed = _perturbation_for(kind, gold.sql, packed, conn)
        if perturbed is None:
            continue
        rejection_payload = _channel_payload(kind, perturbed, packed, conn)
        if rejection_payload is None:
            continue
        violating_json = _hop1_call(question, perturbed, _VIOLATING_EXPLANATION)
        if not validate_hop1_call(violating_json)[0]:
            continue

        messages = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": question},
            {"role": "assistant", "content": violating_json, "loss_mask": False},
            {
                "role": "tool",
                "content": json.dumps(rejection_payload, separators=(",", ":")),
            },
            {"role": "assistant", "content": repaired_json, "loss_mask": True},
            {"role": "tool", "content": summary_json},
            {"role": "assistant", "content": hop2_json, "loss_mask": True},
        ]
        text = (
            append_tool_turn(
                append_tool_turn(
                    build_two_hop_prompt(question, ctx.system_block),
                    violating_json,
                    rejection_payload,
                ),
                repaired_json,
                gold_summary,
            )
            + hop2_json
            + "<|im_end|>\n"
        )
        pairs.append(
            {
                "split": _SPLIT_LABEL,
                "domain": "k12",
                "question": question,
                "kind": kind,
                "stratum": ctx.stratum,
                "disposition": gold.disposition,
                "bundle_version": packed.bundle_version,
                "gold_sql": gold.sql,
                "output_columns": output_cols,
                "messages": messages,
                "text": text,
            }
        )
    return pairs


# ── The kind-validating validator ────────────────────────────────────────


def _pair_envelopes(messages: list) -> list[dict] | None:
    """The three assistant tool-call envelopes, or None when any turn is
    not a parseable tool-call JSON object."""
    envelopes: list[dict] = []
    for message in (messages[2], messages[4], messages[6]):
        content = message.get("content")
        if not isinstance(content, str):
            return None
        try:
            envelope = json.loads(content)
        except json.JSONDecodeError:
            return None
        if not isinstance(envelope, dict) or "tool" not in envelope:
            return None
        envelopes.append(envelope)
    return envelopes


def validate_pair(pair: dict, pack: OntologyPack, conn) -> bool:
    """Kind-validate one D-split pair; False on any contract failure.

    The checks, in order: the Split B message shape with parseable
    envelopes; **the loss-mask contract (Review Focus 1) — the violating
    assistant turn is ``loss_mask=False`` and the repaired turn
    ``loss_mask=True``**; the tool turns structurally carry their
    channel payloads; the perturbed SQL trips exactly the intended kind
    on its channel (a real ParserError for ``clause_misplace``); and the
    repaired SQL passes ALL guards (pre-tool AND post-tool) and executes
    with rows > 0 on ``conn``. The CLI discards any pair this rejects and
    reports the discard.
    """
    messages = pair.get("messages")
    if not isinstance(messages, list) or len(messages) != 7:
        return False
    if [message.get("role") for message in messages] != [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]:
        return False

    question = pair.get("question")
    kind = pair.get("kind")
    if not isinstance(question, str) or not question.strip():
        return False
    if kind not in PERTURBATION_CATALOG:
        return False
    if messages[1].get("content") != question:
        return False
    if not isinstance(messages[0].get("content"), str) or not messages[0]["content"].strip():
        return False

    envelopes = _pair_envelopes(messages)
    if envelopes is None:
        return False
    violating, repaired_call, hop2_call = envelopes
    if violating.get("tool") != "execute_duckdb_query":
        return False
    if repaired_call.get("tool") != "execute_duckdb_query":
        return False
    if hop2_call.get("tool") != "render_workspace_ui":
        return False
    if not validate_hop1_call(violating)[0] or not validate_hop1_call(repaired_call)[0]:
        return False
    perturbed = (violating.get("arguments") or {}).get("sql")
    repaired = (repaired_call.get("arguments") or {}).get("sql")
    if not isinstance(perturbed, str) or not perturbed.strip():
        return False
    if not isinstance(repaired, str) or not repaired.strip():
        return False

    # The load-bearing contract: the violating turn is masked OFF, the
    # repaired turn is masked ON (and the hop-2 turn trains).
    if messages[2].get("loss_mask") is not False:
        return False
    if messages[4].get("loss_mask") is not True:
        return False
    if messages[6].get("loss_mask") is not True:
        return False

    # The tool turns structurally carry their channel payloads.
    try:
        rejection = json.loads(messages[3].get("content"))
        summary = json.loads(messages[5].get("content"))
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(rejection, dict) or rejection.get("status") != "error":
        return False
    expected_error_type = "ParserError" if kind in _EXECUTION_KINDS else "OntologyGuardError"
    if rejection.get("error_type") != expected_error_type:
        return False
    if not str(rejection.get("message") or "").strip():
        return False
    if not isinstance(summary, dict) or summary.get("status") != "ok":
        return False
    try:
        if int(summary.get("row_count") or 0) <= 0:
            return False
    except (TypeError, ValueError):
        return False

    packed = pack.pack_for_query(question)

    # The perturbed SQL trips exactly the intended kind on its channel.
    if kind in _PRETOOL_KINDS:
        if [v.kind for v in validate_hop1_sql(perturbed, packed).violations] != [kind]:
            return False
    elif kind in _EXECUTION_KINDS:
        if not validate_hop1_sql(perturbed, packed).is_valid:
            return False
        try:
            conn.execute(perturbed)
        except Exception as exc:
            if format_duckdb_error(exc).get("error_type") != "ParserError":
                return False
        else:
            return False
    else:  # post-tool channel
        if not validate_hop1_sql(perturbed, packed).is_valid:
            return False
        try:
            df = conn.execute(perturbed).fetchdf()
        except Exception:
            return False
        if len(df) == 0:
            return False
        post = validate_result_rows(df, packed, query_tables=referenced_tables(perturbed))
        if [v.kind for v in post.violations] != [kind]:
            return False

    # The repaired SQL passes ALL guards and executes with rows > 0.
    if not validate_hop1_sql(repaired, packed).is_valid:
        return False
    try:
        repaired_df = conn.execute(repaired.strip().rstrip(";")).fetchdf()
    except Exception:
        return False
    if len(repaired_df) == 0:
        return False
    if not validate_result_rows(
        repaired_df, packed, query_tables=referenced_tables(repaired)
    ).is_valid:
        return False
    return True


# ── The CLI (fully local: seeded warehouse, real bundle, no model) ────────


def _load_questions(path: Path) -> list[dict]:
    """Read one questions JSONL file (question + gold_sql per line).

    Blank and malformed lines drop out — the same tolerance the eval
    harness's loader applies to its input.
    """
    entries: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("question") and record.get("gold_sql"):
            entries.append(record)
    return entries


def main(argv: list[str] | None = None) -> dict:
    """Generate + validate the D-split pairs for a questions file.

    Per question: pack the training context (Task 4's inference-parity
    router), certify the gold (guard-clean, possibly repaired), emit the
    applicable kinds' pairs, and validate every pair — discards are
    counted per kind, never written. Fallback-stratum questions produce
    no pairs (no matched concepts -> no guard demands to violate) and are
    counted as skips, as are questions whose gold re-stratified.

    ``--bundle`` takes the compiled bundle JSON path; the SQLite pack is
    its ``.db`` sibling (the same derivation eval.py's --ontology-bundle
    flag uses). ``--seed`` is recorded in the run summary — the pipeline
    itself is fully deterministic (perturbations and warehouse seeding
    are pure functions), so the flag exists for run-book parity.
    """
    parser = argparse.ArgumentParser(
        description="Generate + validate Split D guard-repair training trajectories"
    )
    parser.add_argument("--questions", required=True, help="Questions JSONL (question + gold_sql)")
    parser.add_argument(
        "--bundle",
        required=True,
        help="Compiled ontology bundle JSON (the SQLite pack path is the .db sibling)",
    )
    parser.add_argument("--output", required=True, help="Output pairs JSONL")
    parser.add_argument(
        "--kinds",
        default="all",
        help="'all' or a comma-separated subset of the catalog kinds",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Recorded in the run summary; emission is fully deterministic",
    )
    args = parser.parse_args(argv)

    if args.kinds == "all":
        selected = list(PERTURBATION_CATALOG)
    else:
        selected = [kind.strip() for kind in args.kinds.split(",") if kind.strip()]
        unknown = [kind for kind in selected if kind not in PERTURBATION_CATALOG]
        if unknown:
            parser.error(f"unknown kinds: {', '.join(unknown)}")

    questions = _load_questions(Path(args.questions))
    pack = OntologyPack(str(Path(args.bundle).with_suffix(".db")))
    schema = load_unified_schema()

    emitted: Counter = Counter()
    kept: Counter = Counter()
    discarded: Counter = Counter()
    fallback_skipped = 0
    restratified_skipped = 0
    matched_certified = 0
    kept_pairs: list[dict] = []

    conn = duckdb.connect(":memory:")
    try:
        seed_all_warehouses(conn)
        for entry in questions:
            question = str(entry["question"]).strip()
            gold_sql = str(entry["gold_sql"]).strip()

            ctx = pack_training_context(question, pack, schema)
            if ctx.stratum != STRATUM_MATCHED:
                fallback_skipped += 1
                continue
            gold = certified_gold(question, gold_sql, pack, ctx, conn)
            if gold.disposition == DISPOSITION_RESTRATIFIED:
                restratified_skipped += 1
                continue
            matched_certified += 1

            for pair in generate_guard_repair_pairs(question, gold, ctx, pack, conn):
                kind = pair["kind"]
                if kind not in selected:
                    continue
                emitted[kind] += 1
                if validate_pair(pair, pack, conn):
                    pair["id"] = f"split_d_{len(kept_pairs):04d}"
                    kept_pairs.append(pair)
                    kept[kind] += 1
                else:
                    discarded[kind] += 1
    finally:
        conn.close()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as out_file:
        for pair in kept_pairs:
            out_file.write(json.dumps(pair) + "\n")

    kinds_report = {
        kind: {
            "emitted": emitted[kind],
            "kept": kept[kind],
            "discarded": discarded[kind],
            # a slot that emitted nothing: the perturbation was
            # inapplicable for that question's gold, or its channel
            # never produced feedback
            "not_emitted": matched_certified - emitted[kind],
        }
        for kind in selected
    }
    summary = {
        "questions": len(questions),
        "matched_certified": matched_certified,
        "fallback_skipped": fallback_skipped,
        "restratified_skipped": restratified_skipped,
        "kinds": kinds_report,
        "pairs_written": len(kept_pairs),
        "discarded_total": sum(discarded.values()),
        "bundle": str(args.bundle),
        "output": str(out_path),
        "seed": args.seed,
    }

    print(f"Guard-repair pairs: {summary['pairs_written']} written -> {out_path}")
    print(
        f"questions={summary['questions']} matched_certified={matched_certified} "
        f"fallback_skipped={fallback_skipped} restratified_skipped={restratified_skipped} "
        f"discarded={summary['discarded_total']} seed={args.seed}"
    )
    for kind in selected:
        counts = kinds_report[kind]
        print(
            f"  {kind}: kept={counts['kept']} discarded={counts['discarded']} "
            f"not_emitted={counts['not_emitted']}"
        )
    return summary


if __name__ == "__main__":
    main()
