"""trajectory_context.py — Packed training contexts + the certified-shape gold rule.

The data foundation for the guard-aware retraining spike: train each
question on the context the model sees at inference, and never train a
matched-stratum gold the pre-tool guard would reject.

Two facts drive the module (December's paired A/B):

1. **Inference-parity contexts.** At inference, a concept-matching
   question gets the packer's certified card, and a no-concept-match
   question falls back to the BM25-pruned DDL. ``pack_training_context``
   routes exactly the way ``generate_two_hop_turn``
   (nl_query/model_inference.py) does: the same pruner pair
   (``select_top_k_tables`` -> ``format_pruned_ddl``), the same
   ``pruned_tables`` handoff to ``pack_for_query``, the same
   prompt_block / DDL swap. The training generator's distractor variant
   (``select_training_tables_with_distractors``) is deliberately NOT
   used — train/test mismatch was the bug.

2. **The certified-shape gold rule.** December's h28 class: a matched
   question's faithful gold SQL violates its concept's certified demands
   (missing eligibility filter, missing k-suppression HAVING), so the
   guard rejects the very answer the question asks for — training on
   such golds teaches the model to emit guard-rejected SQL.
   ``certified_gold`` therefore classifies a matched gold's guard
   violations and repairs instead of rejecting:

     - clean                      the gold already passes the pre-tool
                                  guard; trained on as-is
     - repaired                   deterministic sqlglot surgery (duckdb
                                  dialect) to the certified shape: the
                                  scoped concepts' required_filters
                                  become WHERE conjuncts (AND, existing
                                  predicates preserved), the
                                  k-suppression HAVING inserts directly
                                  after GROUP BY (the v2 repair hint's
                                  worked shape), and a restricted
                                  column projection becomes its
                                  aggregate (the guard's own hint
                                  semantics). The repaired SQL must
                                  re-pass the pre-tool guard AND execute
                                  with rows > 0 on the seeded warehouse
                                  — else the question re-stratifies.
     - fallback_restratified      pure coverage (gold tables outside the
                                  bundle, only ``unauthorized_table``),
                                  an unrepairable kind, or a repair that
                                  still fails guard/execution: the
                                  question trains in the fallback
                                  stratum on its original faithful gold
                                  — never a guard-dirty matched gold.

``classify_gold_rejections`` is the one classifier both the data
regeneration (Task 6) and the A/B exclusion accounting (Task 11)
consume: ``"semantic"`` if any of
{missing_required_filter, missing_k_anonymity_suppression,
restricted_column_projection}, ``"coverage"`` if only
``unauthorized_table``, ``"clean"`` otherwise (pinned verbatim).

Usage:
    pack = OntologyPack("data/ontology_bundle.db")
    schema = load_unified_schema()
    ctx = pack_training_context(question, pack, schema)
    gold = certified_gold(question, gold_sql, pack, ctx, conn)
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_NL_QUERY_ROOT = PROJECT_ROOT / "nl_query"
# Cross-package imports: the nl_query packer/guards are flat modules and
# training/ is a namespace package — the same sys.path pattern
# training/reward_fn.py and training/seed_warehouses.py already use.
for _path in (str(PROJECT_ROOT), str(_NL_QUERY_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import sqlglot  # noqa: E402
from ontology_guards import referenced_tables, validate_hop1_sql  # noqa: E402
from ontology_pack import OntologyPack  # noqa: E402
from sqlglot import exp  # noqa: E402
from sqlglot.errors import ParseError, TokenError  # noqa: E402

from training.schema_pruner import format_pruned_ddl, select_top_k_tables  # noqa: E402

# ── Strata / dispositions / classifications (the pinned vocabulary) ─────

STRATUM_MATCHED = "matched"
STRATUM_FALLBACK = "fallback"

# The only fallback reason pack_training_context can produce: the packer
# found no concept match (certified_gold re-stratification is recorded
# through CertifiedGold.disposition, not here).
FALLBACK_REASON_NO_CONCEPT_MATCH = "no_concept_match"

DISPOSITION_CLEAN = "clean"
DISPOSITION_REPAIRED = "repaired"
DISPOSITION_RESTRATIFIED = "fallback_restratified"

CLASSIFICATION_SEMANTIC = "semantic"
CLASSIFICATION_COVERAGE = "coverage"
CLASSIFICATION_CLEAN = "clean"

# The three guard kinds whose violations are repairable to the certified
# shape (December's h28 analysis: everything else is either pure coverage
# or unrepairable).
SEMANTIC_KINDS: frozenset[str] = frozenset(
    {
        "missing_required_filter",
        "missing_k_anonymity_suppression",
        "restricted_column_projection",
    }
)
COVERAGE_KIND = "unauthorized_table"

# The cohort column the guard's own k-suppression repair hint names; the
# HAVING repair must land where this column is actually in scope.
K_SUPPRESSION_COLUMN = "student_id_hash"


# ── Public contract ─────────────────────────────────────────────────────


@dataclass
class TrainingContext:
    """The hop-1 context one training question actually sees at inference.

    stratum: "matched" (the packer's certified card) or "fallback" (the
    BM25-pruned DDL the two-hop loop builds). matched_concepts carries
    the certified concept ids for matched questions, [] for fallback.
    fallback_reason is set only on the fallback stratum.
    """

    system_block: str
    stratum: str
    matched_concepts: list[str]
    fallback_reason: str | None


def pack_training_context(
    question: str,
    pack: OntologyPack,
    schema: dict,
    k_tables: int = 5,
) -> TrainingContext:
    """Route one training question to the context inference would pack.

    Byte-parity with generate_two_hop_turn: prune the schema with the
    loop's own BM25 pruner, hand the pruned table names to the packer
    (the fallback restricted-column context, final-review I3), then swap
    in the certified prompt_block on a concept match or the BM25 DDL on
    a no-concept-match.
    """
    pruned_schema = select_top_k_tables(question, schema, k=k_tables)
    packed = pack.pack_for_query(question, pruned_tables=list(pruned_schema))
    if not packed.fallback:
        return TrainingContext(
            system_block=packed.prompt_block,
            stratum=STRATUM_MATCHED,
            matched_concepts=[str(concept["id"]) for concept in packed.matched_concepts],
            fallback_reason=None,
        )
    return TrainingContext(
        system_block=format_pruned_ddl(pruned_schema),
        stratum=STRATUM_FALLBACK,
        matched_concepts=[],
        fallback_reason=FALLBACK_REASON_NO_CONCEPT_MATCH,
    )


def classify_gold_rejections(violation_kinds: list[str]) -> str:
    """Bucket one gold's guard violation kinds (pinned rule, verbatim).

    "semantic" if any of {missing_required_filter,
    missing_k_anonymity_suppression, restricted_column_projection};
    "coverage" if only unauthorized_table; "clean" otherwise (the empty
    list included). A non-semantic kind beside unauthorized_table falls
    through to "clean" by the pinned rule's letter.
    """
    kinds = {str(kind) for kind in violation_kinds}
    if kinds & SEMANTIC_KINDS:
        return CLASSIFICATION_SEMANTIC
    if kinds == {COVERAGE_KIND}:
        return CLASSIFICATION_COVERAGE
    return CLASSIFICATION_CLEAN


# ── The certified-shape gold rule ────────────────────────────────────────


@dataclass
class CertifiedGold:
    """The certified verdict on one matched question's faithful gold SQL.

    disposition: "clean" (guard-clean as-is), "repaired" (deterministic
    sqlglot surgery to the certified shape; the repair re-passed the
    pre-tool guard AND executed with rows > 0 on the seeded warehouse),
    or "fallback_restratified" (pure coverage, an unrepairable kind, or
    a repair that still failed guard/execution — the question trains in
    the fallback stratum on the original faithful gold). fixed_kinds
    lists the guard violation kinds the repair actually fixed, in guard
    report order; [] for clean and re-stratified.
    """

    sql: str
    disposition: str
    fixed_kinds: list[str]


def certified_gold(
    question: str,
    gold_sql: str,
    pack: OntologyPack,
    ctx: TrainingContext,
    conn,
) -> CertifiedGold:
    """Certify one question's gold SQL against its matched concept demands.

    A fallback-stratum question certifies trivially clean: no concepts
    matched, so no certified demands apply (the inference guard runs
    against the BM25 allowlist, not the bundle). A matched-stratum
    question's gold runs through the pre-tool guard with the same packed
    context the inference loop would build, then:

      - no violations                -> clean, gold untouched
      - pure coverage                -> fallback_restratified, gold
                                        untouched (the gold's tables
                                        live outside the bundle)
      - unrepairable kinds mixed in  -> fallback_restratified (never
                                        force broken SQL through)
      - repairable kinds only        -> sqlglot surgery, then the gate:
                                        the repair must re-pass the
                                        guard AND execute with rows > 0
                                        on `conn`, else
                                        fallback_restratified.

    Never raises on odd gold shapes and never mutates `conn` (only
    read-only SELECT execution ever runs, and only on a repair).
    """
    if ctx.stratum != STRATUM_MATCHED:
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_CLEAN, fixed_kinds=[])

    packed = pack.pack_for_query(question)
    violations = validate_hop1_sql(gold_sql, packed).violations
    kinds = [violation.kind for violation in violations]

    if not kinds:
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_CLEAN, fixed_kinds=[])
    if classify_gold_rejections(kinds) == CLASSIFICATION_COVERAGE:
        # Pure coverage: the question re-stratifies to fallback and the
        # faithful gold rides along untouched.
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_RESTRATIFIED, fixed_kinds=[])
    if not set(kinds) <= SEMANTIC_KINDS:
        # A kind the certified-shape repairs cannot express (an
        # unauthorized table, a wildcard, a parse/statement error):
        # repairing the semantic part would still leave a guard-dirty
        # matched gold, so the question re-stratifies instead.
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_RESTRATIFIED, fixed_kinds=[])

    repaired = _repair_to_certified_shape(gold_sql, packed, kinds)
    if repaired is None:
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_RESTRATIFIED, fixed_kinds=[])

    # The gate: a repair only counts if the pre-tool guard passes it and
    # it executes to at least one row on the seeded warehouse — an
    # unfaithful or empty repair is never a trainable matched gold.
    if not validate_hop1_sql(repaired, packed).is_valid:
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_RESTRATIFIED, fixed_kinds=[])
    try:
        rows = conn.execute(repaired.strip().rstrip(";")).fetchall()
    except Exception:  # a repair that cannot execute re-stratifies, never raises
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_RESTRATIFIED, fixed_kinds=[])
    if not rows:
        return CertifiedGold(sql=gold_sql, disposition=DISPOSITION_RESTRATIFIED, fixed_kinds=[])

    fixed: list[str] = []
    for kind in kinds:
        if kind not in fixed:
            fixed.append(kind)
    return CertifiedGold(sql=repaired, disposition=DISPOSITION_REPAIRED, fixed_kinds=fixed)


# ── Repair helpers (sqlglot surgery, duckdb dialect) ─────────────────────


def _repair_to_certified_shape(
    gold_sql: str,
    packed,
    kinds: list[str],
) -> str | None:
    """Deterministic surgery to the certified shape; None when sqlglot
    cannot faithfully express the repair (the caller re-stratifies)."""
    try:
        tree = sqlglot.parse_one(gold_sql, dialect="duckdb")
    except (ParseError, TokenError):
        return None

    if "missing_required_filter" in kinds and not _insert_required_filters(tree, packed, gold_sql):
        return None
    if "missing_k_anonymity_suppression" in kinds and not _insert_k_suppression(
        tree, packed.k_anonymity_min, packed
    ):
        return None
    if "restricted_column_projection" in kinds:
        _aggregate_restricted_projections(tree, packed)
    return tree.sql(dialect="duckdb")


def _normalize(text: str) -> str:
    """Lowercase + collapse whitespace runs (the guard's containment
    normalization — kept identical so repair targets match its checks)."""
    return " ".join(text.lower().split())


def _scoped_concepts(concepts: list[dict], sql: str) -> list[dict]:
    """The concepts whose required_tables intersect the SQL's referenced
    tables — the guard's C1 table scoping, computed the same way its
    post-tool arm does (bare references resolve by suffix)."""
    refs = set(referenced_tables(sql))
    scoped: list[dict] = []
    for concept in concepts:
        tables = {str(table).lower() for table in concept["required_tables"]}
        if any(table in refs or table.rsplit(".", 1)[-1] in refs for table in tables):
            scoped.append(concept)
    return scoped


def _insert_required_filters(tree: exp.Expression, packed, gold_sql: str) -> bool:
    """AND each scoped concept's missing required_filters into the WHERE
    clause of the first select that directly reads that concept's tables
    (outermost first — the faithful place; the guard's own check is
    string containment, so placement there satisfies it by construction).
    Existing predicates are preserved. False when a filter cannot be
    faithfully placed or parsed."""
    missing: list[tuple[dict, str]] = []
    normalized_sql = _normalize(gold_sql)
    for concept in _scoped_concepts(packed.matched_concepts, gold_sql):
        for required_filter in concept["required_filters"]:
            if _normalize(required_filter) not in normalized_sql:
                missing.append((concept, required_filter))

    for concept, required_filter in missing:
        target = _first_select_over(tree, concept["required_tables"])
        if target is None:
            return False
        try:
            condition = (
                sqlglot.parse_one(f"SELECT 1 WHERE {required_filter}", dialect="duckdb")
                .args["where"]
                .this
            )
        except (ParseError, TokenError, KeyError):
            return False
        existing = target.args.get("where")
        target.set(
            "where",
            exp.Where(this=exp.and_(existing.this, condition) if existing else condition),
        )
    return True


def _first_select_over(tree: exp.Expression, required_tables: list[str]) -> exp.Select | None:
    """The first select in traversal order whose direct FROM/JOIN factors
    include one of required_tables (bare references resolve by suffix,
    the way the guard's allowlist resolves them)."""
    wanted = {str(table).lower() for table in required_tables}
    suffixes = {table.rsplit(".", 1)[-1] for table in wanted}
    for select in tree.find_all(exp.Select):
        names = _direct_table_names(select)
        if any(name in wanted or name in suffixes for name in names):
            return select
    return None


def _direct_table_names(select: exp.Select) -> set[str]:
    """The lowercased table names in the select's own FROM/JOIN factors —
    derived tables and subqueries do not count (only their own inner
    selects do, when the traversal reaches them)."""
    factors: list[exp.Expression | None] = []
    from_clause = select.args.get("from_")
    if isinstance(from_clause, exp.From):
        factors.append(from_clause.this)
    factors.extend(join.this for join in select.args.get("joins") or [])

    names: set[str] = set()
    for factor in factors:
        if not (isinstance(factor, exp.Table) and isinstance(factor.this, exp.Identifier)):
            continue
        parts = [part for part in (factor.catalog, factor.db, factor.name) if part]
        names.add(".".join(part.lower() for part in parts))
    return names


def _insert_k_suppression(tree: exp.Expression, k_min: int, packed) -> bool:
    """Insert HAVING COUNT(DISTINCT student_id_hash) >= k_min on the
    guard-visible select the cohort guard belongs to (see
    _k_suppression_target). sqlglot renders a select's HAVING directly
    after GROUP BY and before ORDER BY/LIMIT — the v2 repair hint's
    worked shape; an existing HAVING is preserved as the AND's left side."""
    selects = _guard_visible_selects(tree)
    if not selects:
        return False
    target = _k_suppression_target(selects, packed)

    k_condition = exp.GTE(
        this=exp.Count(this=exp.Distinct(expressions=[exp.column(K_SUPPRESSION_COLUMN)])),
        expression=exp.Literal.number(k_min),
    )
    existing = target.args.get("having")
    target.set(
        "having",
        exp.Having(this=exp.and_(existing.this, k_condition) if existing else k_condition),
    )
    return True


def _k_suppression_target(selects: list[exp.Select], packed) -> exp.Select:
    """Where the k-suppression HAVING belongs, deterministically.

    Prefer the first guard-visible GROUP BY select that directly reads a
    table carrying the hashed student key — the COUNT binds there, so a
    CTE-wrapped gold gets its cohort guard in the CTE body that actually
    reads the fact table, not the outer select over the CTE name. Fall
    back to the first GROUP BY select (a no-GROUP-BY gold takes the first
    select and the guard/execution gates decide); bare table references
    resolve by suffix, the way the guard's allowlist resolves them."""
    with_group = [select for select in selects if select.args.get("group")]
    if not with_group:
        return selects[0]

    hashed_tables = {
        str(col["table_name"]).lower()
        for col in packed.columns
        if str(col["col_name"]).lower() == K_SUPPRESSION_COLUMN
    }
    hashed_suffixes = {table.rsplit(".", 1)[-1] for table in hashed_tables}
    for select in with_group:
        names = _direct_table_names(select)
        if any(
            name in hashed_tables or name.rsplit(".", 1)[-1] in hashed_suffixes for name in names
        ):
            return select
    return with_group[0]


def _aggregate_restricted_projections(tree: exp.Expression, packed) -> None:
    """Replace every guard-visible direct projection of a restricted
    column with COUNT(DISTINCT <col>) — the guard's own repair-hint
    semantics — preserving any alias. The restricted map keys by BARE
    column name and ANDs across same-named columns, exactly like the
    guard's check."""
    col_select_ok: dict[str, bool] = {}
    for col in packed.columns:
        key = str(col["col_name"]).lower()
        col_select_ok[key] = col_select_ok.get(key, True) and col["select_ok"]

    for select in _guard_visible_selects(tree):
        for item in list(select.expressions):
            inner = item.this if isinstance(item, exp.Alias) else item
            while isinstance(inner, exp.Paren):
                inner = inner.this
            if not isinstance(inner, exp.Column) or isinstance(inner.this, exp.Star):
                continue
            name = inner.name.lower()
            if col_select_ok.get(name) is not False:
                continue
            aggregate = exp.Count(this=exp.Distinct(expressions=[exp.column(name)]))
            if isinstance(item, exp.Alias):
                item.replace(exp.alias_(aggregate, item.alias))
            else:
                item.replace(aggregate)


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
    repair lands where the guard looks for it)."""
    out: list[exp.Select] = []
    _collect_query_selects(tree, out)
    for cte in tree.find_all(exp.CTE):
        _collect_query_selects(cte.this, out)
    return out
