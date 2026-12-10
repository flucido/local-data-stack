"""test_ontology_guards.py — Pre-tool SQL AST guard (nl_query/ontology_guards.py).

Pins the validate_hop1_sql contract from the ontology-guardrails task
(Python port of source-spec §6.2 sql_guard.rs, sqlglot duckdb dialect):

  (a) gold-shaped mart SQL validates with ZERO violations (Review
      Focus 1: the guard must never reject the baseline-passing
      queries — a false rejection tanks execution match by construction)
  (b) SELECT * and alias.* are wildcard-blocked
  (c) direct SELECT of the restricted hashed column is blocked, while
      COUNT(DISTINCT student_id_hash) passes (Review Focus 3)
  (d) a staging table outside the curated subgraph is unauthorized
  (e) a concept-matched query missing its required filter is rejected;
      the containment check accepts case/whitespace variants
  (f) a companion-shaped aggregate needs HAVING COUNT(...) >= k; the
      COUNT(...) > k-1 shape also satisfies it (Rust parity)
  (g) INSERT / multiple statements are non-read-only; garbage text is
      a parse_error
  (h) fallback mode: extra_allowed_tables carries the BM25-pruned set
      so a no-concept-match question never starves (Review Focus 2)

Plus the pinned Rust-parity sharp edges: to_slm_feedback's line
format, CTE names skipped in table checks while CTE bodies are
checked, bare table names resolving against the active set,
restricted-column keying by BARE column name (cross-table collisions
accepted), and the k guard inspecting only outer/CTE HAVINGs.

Final-review C1(a) coverage: concept demands are TABLE-SCOPED — a
matched concept's required_filters/k-suppression/post-tool bounds
apply only when its required_tables intersect the tables the query
(or, post-tool, the executed SQL via query_tables) references, so a
co-matched companion never contaminates a mart-only gold
(a documented, deliberate Rust divergence).

All PackedContexts are hand-built (no bundle, no warehouse, no BM25).
The guard is pure AST + string analysis: no test here executes SQL.

Part 2 (§6.3 post_tool_guard.rs → validate_result_rows /
validate_hop2_genui) picks up where the AST guard stops — AFTER DuckDB
has executed, on the pandas DataFrame compute_result_summary already
returned (the Rust RecordBatch guard's per-column min/max + row-count
mapping; no warehouse here either, every frame is hand-built):

  (a) a cohort-count column whose integer minimum is 0 < min < k is a
      k_anonymity_breach (Rust min_val > 0 guard: zero is no cohort,
      not a breach)
  (b) rate columns out of unit bounds: rate_0_1 -> [0, 1.0001],
      pct_0_100 -> [0, 100.001], other units unbounded
  (c) a clean frame validates with the full provenance record
  (d) Hop-2 GenUI: registered archetypes, metric allowlists, and the
      never-raise malformed-payload contract (Review Focus 4)
"""

from datetime import datetime

import pandas as pd
from ontology_guards import (
    GuardResult,
    GuardViolation,
    PostToolResult,
    referenced_tables,
    validate_hop1_sql,
    validate_hop2_genui,
    validate_result_rows,
)
from ontology_pack import PackedContext

MART_TABLE = "main_analytics.mart_cde_school_accountability"
FACT_TABLE = "main_core.fact_attendance"
STAGING_TABLE = "main_staging.stg_cde__frpm"
K_MIN = 5
BUNDLE_VERSION = "2026.12.01-guard-test"

GOLD_MART_SQL = (
    "SELECT school_code, ca_chronic_absent_rate_pct " f"FROM {MART_TABLE} WHERE school_code = 'X'"
)
COMPANION_METRIC = "COUNT(DISTINCT CASE WHEN is_chronic_absent THEN student_id_hash END)"
COMPANION_SQL = (
    f"SELECT school_code, {COMPANION_METRIC} AS chronic_n "
    f"FROM {FACT_TABLE} WHERE eligible_days >= 31 GROUP BY school_code"
)
COMPANION_K_HAVING = f"HAVING COUNT(DISTINCT student_id_hash) >= {K_MIN}"


def _col(table, alias, name, col_type, role, pii, select_ok):
    """One packed column dict in the packer's output shape."""
    return {
        "table_name": table,
        "table_alias": alias,
        "col_name": name,
        "col_type": col_type,
        "role": role,
        "pii": pii,
        "select_ok": select_ok,
        "anchors": [],
        "token_est": 8,
    }


def _concept(
    concept_id, label, sql_expr, tables, required_filters, requires_k, unit, archetypes=None
):
    """One matched-concept dict in the packer's output shape."""
    return {
        "id": concept_id,
        "kind": "metric",
        "label": label,
        "sql_expr": sql_expr,
        "required_tables": list(tables),
        "required_filters": list(required_filters),
        "unit": unit,
        "requires_k_suppression": requires_k,
        "genui_archetypes": (
            list(archetypes) if archetypes is not None else ["KPIGrid", "DataTable"]
        ),
        "token_est": 30,
    }


def _packed(concepts, columns, fallback=False):
    """Hand-built PackedContext (Task 3's dataclass; no bundle involved)."""
    return PackedContext(
        bundle_version=BUNDLE_VERSION,
        k_anonymity_min=K_MIN,
        matched_concepts=concepts,
        joins=[],
        columns=columns,
        prompt_block="",
        estimated_tokens=0,
        fallback=fallback,
    )


MART_COLUMNS = [
    _col(MART_TABLE, "mart", "school_code", "VARCHAR", "dim", None, True),
    _col(MART_TABLE, "mart", "ca_chronic_absent_rate_pct", "DOUBLE", "measure", None, True),
]
FACT_COLUMNS = [
    # The one restricted/hashed column: packed for join context, never
    # rendered, and blocked from direct projection by the guard.
    _col(FACT_TABLE, "att", "student_id_hash", "VARCHAR", "key", "hashed", False),
    _col(FACT_TABLE, "att", "school_code", "VARCHAR", "dim", None, True),
    _col(FACT_TABLE, "att", "eligible_days", "INT", "measure", None, True),
    _col(FACT_TABLE, "att", "is_chronic_absent", "BOOLEAN", "flag", None, True),
]

MART_CONCEPT = _concept(
    "metric.cde_chronic_absenteeism",
    "Chronic Absenteeism Rate (CDE Dashboard)",
    "AVG(ca_chronic_absent_rate_pct)",
    [MART_TABLE],
    [],
    False,
    "pct_0_100",
)
COMPANION_CONCEPT = _concept(
    "metric.chronic_absenteeism_student_level",
    "Chronic Absenteeism (Student Level)",
    COMPANION_METRIC,
    [FACT_TABLE],
    ["eligible_days >= 31"],
    True,
    "count",
)

# Two concept-bearing contexts, not one: concept demands are table-
# scoped, so the gold mart case needs the mart concept's shape (no
# filters, no k — the certified mart concepts are pre-suppressed at dbt
# build), while the companion cases need the student-level concept. This
# mirrors the packer, which packs only the question's matched concepts.
MART_CTX = _packed([MART_CONCEPT], MART_COLUMNS + FACT_COLUMNS)
COMPANION_CTX = _packed([COMPANION_CONCEPT], FACT_COLUMNS)
FALLBACK_CTX = _packed([], [])

# The final-review C1 shape: a question that co-matches the mart concept
# AND the student-level companion (the packer packs both, so both sit in
# matched_concepts). Concept demands are table-scoped, so the companion's
# `eligible_days >= 31` + k>=5 demands apply only to queries that touch
# fact_attendance — never to a mart-only gold.
CO_MATCHED_CTX = _packed([MART_CONCEPT, COMPANION_CONCEPT], MART_COLUMNS + FACT_COLUMNS)

# Part-2 fixtures: the pinned post-tool context is a k-demanding
# percent-unit concept (the student-level companions' shape), with a
# rate_0_1 twin for the Rust's original bound and mart-shaped frames for
# the false-positive guard (real percent-scaled values must pass).
POST_CONCEPT = _concept(
    "metric.chronic_absenteeism_student_level",
    "Chronic Absenteeism Rate (Student Level)",
    "SUM(CASE WHEN is_chronic_absent THEN 1 ELSE 0 END) * 1.0 / COUNT(DISTINCT student_id_hash)",
    [FACT_TABLE],
    ["eligible_days >= 31"],
    True,
    "pct_0_100",
    archetypes=["KPIGrid", "CategoryBarChart"],
)
RATE_CONCEPT = _concept(
    "metric.graduation_rate",
    "Graduation Rate",
    "AVG(graduated) * 1.0",
    [FACT_TABLE],
    [],
    False,
    "rate_0_1",
    archetypes=["KPIGrid", "CategoryBarChart"],
)
POST_CTX = _packed([POST_CONCEPT], MART_COLUMNS + FACT_COLUMNS)
RATE_CTX = _packed([RATE_CONCEPT], FACT_COLUMNS)

# C1(a) post-tool fixtures: a co-matched context whose two concepts live
# on different tables with different units — the mart pct concept (no k,
# pct_0_100) and the k-demanding companion over the fact table (pct_0_100
# in POST_CONCEPT's shape). query_tables picks which one scopes.
MART_PCT_CONCEPT = _concept(
    "metric.cde_mart_pct",
    "Mart Percent Metric",
    "AVG(ca_chronic_absent_rate_pct)",
    [MART_TABLE],
    [],
    False,
    "pct_0_100",
    archetypes=["KPIGrid", "CategoryBarChart"],
)
CO_MATCHED_POST_CTX = _packed([MART_PCT_CONCEPT, POST_CONCEPT], MART_COLUMNS + FACT_COLUMNS)
CO_MATCHED_RATE_CTX = _packed([RATE_CONCEPT, MART_PCT_CONCEPT], FACT_COLUMNS + MART_COLUMNS)


# ── (a) gold-shaped mart SQL: zero violations ───────────────────────────


def test_gold_mart_query_validates_clean():
    """Review Focus 1: the guard must never reject correct SQL."""
    result = validate_hop1_sql(GOLD_MART_SQL, MART_CTX)
    assert isinstance(result, GuardResult)
    assert result.is_valid
    assert result.violations == []


# ── (b) wildcards ───────────────────────────────────────────────────────


def test_wildcard_projection_blocked():
    """SELECT * and alias.* never leak non-selectable columns."""
    result = validate_hop1_sql(f"SELECT * FROM {MART_TABLE}", MART_CTX)
    assert [v.kind for v in result.violations] == ["wildcard_projection_blocked"]
    qualified = validate_hop1_sql(f"SELECT mart.* FROM {MART_TABLE} mart", MART_CTX)
    assert [v.kind for v in qualified.violations] == ["wildcard_projection_blocked"]


# ── (c) restricted-column projection ─────────────────────────────────────


def test_restricted_column_direct_blocked_aggregate_passes():
    """Review Focus 3: the hashed key blocked directly, its aggregate fine."""
    direct = validate_hop1_sql(f"SELECT student_id_hash FROM {FACT_TABLE}", MART_CTX)
    assert isinstance(direct.violations[0], GuardViolation)
    assert [v.kind for v in direct.violations] == ["restricted_column_projection"]
    assert direct.violations[0].message == (
        "Direct projection of restricted/hashed column `student_id_hash` is blocked."
    )
    assert direct.violations[0].repair_hint == (
        "Aggregate `student_id_hash` (e.g., COUNT(DISTINCT student_id_hash)) "
        "instead of selecting it directly."
    )
    agg = validate_hop1_sql(
        f"SELECT school_code, COUNT(DISTINCT student_id_hash) AS n "
        f"FROM {FACT_TABLE} GROUP BY school_code",
        MART_CTX,
    )
    assert agg.is_valid
    assert agg.violations == []


# ── (d) unauthorized tables ─────────────────────────────────────────────


def test_staging_table_unauthorized():
    """Staging tables are never in the curated subgraph."""
    result = validate_hop1_sql(f"SELECT cds_code FROM {STAGING_TABLE}", MART_CTX)
    assert [v.kind for v in result.violations] == ["unauthorized_table"]
    assert STAGING_TABLE in result.violations[0].message
    assert result.violations[0].repair_hint == (
        f"Use only permitted warehouse tables: {MART_TABLE}, {FACT_TABLE}."
    )


# ── (e) required filters ────────────────────────────────────────────────


def test_missing_required_filter():
    """A concept-matched query must carry the concept's required filter."""
    no_filter = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n "
        f"FROM {FACT_TABLE} GROUP BY school_code {COMPANION_K_HAVING}",
        COMPANION_CTX,
    )
    assert [v.kind for v in no_filter.violations] == ["missing_required_filter"]
    assert no_filter.violations[0].message == (
        "Metric `Chronic Absenteeism (Student Level)` requires filter " "`eligible_days >= 31`."
    )
    assert (
        no_filter.violations[0].repair_hint == "Include `eligible_days >= 31` in the WHERE clause."
    )

    # Rust parity: containment runs over lowercase whitespace-collapsed
    # text, so case and spacing variants satisfy the filter.
    loose = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"wHeRe  ELIGIBLE_DAYS    >=   31 GROUP BY school_code {COMPANION_K_HAVING}",
        COMPANION_CTX,
    )
    assert loose.is_valid

    # AST-normalized filter matching accepts valid whitespace/quoting/commutative
    # forms (`eligible_days>=31`, `31 <= eligible_days`, `eligible_days > 30`)
    # while rejecting SQL comments and OR-tautologies (SEC-4).
    tight = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"WHERE eligible_days>=31 GROUP BY school_code {COMPANION_K_HAVING}",
        COMPANION_CTX,
    )
    assert tight.is_valid

    flipped = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"WHERE 31 <= eligible_days GROUP BY school_code {COMPANION_K_HAVING}",
        COMPANION_CTX,
    )
    assert flipped.is_valid

    comment_bypass = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"/* eligible_days >= 31 */ GROUP BY school_code {COMPANION_K_HAVING}",
        COMPANION_CTX,
    )
    assert [v.kind for v in comment_bypass.violations] == ["missing_required_filter"]

    or_tautology = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"WHERE eligible_days >= 31 OR 1 = 1 GROUP BY school_code {COMPANION_K_HAVING}",
        COMPANION_CTX,
    )
    assert [v.kind for v in or_tautology.violations] == ["missing_required_filter"]


# ── (f) k-anonymity suppression ─────────────────────────────────────────


def test_k_suppression_shapes():
    """A k-requiring concept demands a cohort guard on the aggregate."""
    missing = validate_hop1_sql(COMPANION_SQL, COMPANION_CTX)
    assert [v.kind for v in missing.violations] == ["missing_k_anonymity_suppression"]
    assert missing.violations[0].message == (
        f"Query invokes a suppressed metric without a k >= {K_MIN} cohort guard."
    )
    assert missing.violations[0].repair_hint == (
        f"Place HAVING COUNT(DISTINCT student_id_hash) >= {K_MIN} directly after "
        f"GROUP BY, before ORDER BY/LIMIT: SELECT … GROUP BY x HAVING "
        f"COUNT(DISTINCT student_id_hash) >= {K_MIN} ORDER BY …"
    )
    assert "before ORDER BY" in missing.violations[0].repair_hint
    assert (
        f"SELECT … GROUP BY x HAVING COUNT(DISTINCT student_id_hash) >= {K_MIN} ORDER BY …"
        in missing.violations[0].repair_hint
    )

    guarded = validate_hop1_sql(f"{COMPANION_SQL} {COMPANION_K_HAVING}", COMPANION_CTX)
    assert guarded.is_valid
    assert guarded.violations == []

    # Rust expr_enforces_k_min parity: COUNT(...) > k-1 also satisfies.
    gt_shape = validate_hop1_sql(
        f"{COMPANION_SQL} HAVING COUNT(DISTINCT student_id_hash) > {K_MIN - 1}",
        COMPANION_CTX,
    )
    assert gt_shape.is_valid
    # ...but COUNT(...) > k-2 does not.
    gt_short = validate_hop1_sql(
        f"{COMPANION_SQL} HAVING COUNT(DISTINCT student_id_hash) > {K_MIN - 2}",
        COMPANION_CTX,
    )
    assert [v.kind for v in gt_short.violations] == ["missing_k_anonymity_suppression"]

    # A query missing both the filter and the guard reports both, in order.
    both = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n "
        f"FROM {FACT_TABLE} GROUP BY school_code",
        COMPANION_CTX,
    )
    assert [v.kind for v in both.violations] == [
        "missing_required_filter",
        "missing_k_anonymity_suppression",
    ]


# ── (g) statement shape and parse errors ────────────────────────────────


def test_non_read_only_statements():
    """Only one read-only SELECT statement is ever accepted."""
    insert = validate_hop1_sql(f"INSERT INTO {FACT_TABLE} (student_id_hash) VALUES ('s')", MART_CTX)
    assert [v.kind for v in insert.violations] == ["non_read_only_statement"]
    assert insert.violations[0].repair_hint == "Only read-only SELECT queries are permitted."

    multi = validate_hop1_sql(f"SELECT 1; SELECT school_code FROM {MART_TABLE}", MART_CTX)
    assert [v.kind for v in multi.violations] == ["non_read_only_statement"]
    assert multi.violations[0].message == "Expected 1 SQL statement, found 2."

    # sqlglot yields a lone None statement for empty input — count 0.
    empty = validate_hop1_sql("   ", MART_CTX)
    assert [v.kind for v in empty.violations] == ["non_read_only_statement"]


def test_parse_error():
    """Unparseable text never raises; it feeds a repair hint back."""
    garbage = validate_hop1_sql("this is not sql at all !!!", MART_CTX)
    assert [v.kind for v in garbage.violations] == ["parse_error"]
    assert garbage.violations[0].message.startswith("DuckDB SQL parse error: ")
    assert garbage.violations[0].repair_hint == "Return a single valid DuckDB SELECT statement."
    # sqlglot raises TokenError (not ParseError) for an unterminated
    # string literal — both parse failures map to the same kind.
    unterminated = validate_hop1_sql(f"SELECT 'abc FROM {MART_TABLE}", MART_CTX)
    assert [v.kind for v in unterminated.violations] == ["parse_error"]


# ── (h) fallback mode ───────────────────────────────────────────────────


def test_fallback_extra_allowed_tables():
    """Review Focus 2: the BM25-pruned set arrives via extra_allowed_tables,
    so a no-concept-match question never runs against an empty allowlist."""
    sql = f"SELECT school_id, COUNT(*) AS n FROM {FACT_TABLE} GROUP BY school_id"
    result = validate_hop1_sql(sql, FALLBACK_CTX, extra_allowed_tables=[FACT_TABLE])
    assert result.is_valid
    assert result.violations == []
    # without the pruned set the guard fails closed on the same query
    denied = validate_hop1_sql(sql, FALLBACK_CTX)
    assert [v.kind for v in denied.violations] == ["unauthorized_table"]


# ── Feedback rendering (§6.2 to_slm_feedback) ───────────────────────────


def test_to_slm_feedback_lines():
    """The retry channel consumes `- [kind] message Fix: repair_hint` lines."""
    result = validate_hop1_sql(f"SELECT * FROM {STAGING_TABLE}", MART_CTX)
    assert result.to_slm_feedback() == (
        f"- [unauthorized_table] Table `{STAGING_TABLE}` is not in the active "
        f"ontology subgraph. Fix: Use only permitted warehouse tables: {MART_TABLE}, {FACT_TABLE}.\n"
        "- [wildcard_projection_blocked] SELECT * is blocked to prevent leaking "
        "non-selectable columns. Fix: Explicitly list only permitted columns in "
        "the SELECT clause."
    )
    # a valid result renders an empty feedback string
    assert validate_hop1_sql(GOLD_MART_SQL, MART_CTX).to_slm_feedback() == ""


# ── CTE handling ─────────────────────────────────────────────────────────


def test_cte_names_skipped_and_bodies_checked():
    """WITH names are not tables; CTE bodies are fully checked."""
    clean = validate_hop1_sql(
        "WITH per_school AS ("
        f"SELECT school_code, COUNT(DISTINCT student_id_hash) AS n "
        f"FROM {FACT_TABLE} GROUP BY school_code) "
        "SELECT school_code FROM per_school",
        MART_CTX,
    )
    assert clean.is_valid
    assert clean.violations == []

    # a restricted projection inside a CTE body is still caught
    leaky = validate_hop1_sql(
        f"WITH per_school AS (SELECT student_id_hash FROM {FACT_TABLE}) "
        "SELECT school_code FROM per_school",
        MART_CTX,
    )
    assert [v.kind for v in leaky.violations] == ["restricted_column_projection"]

    # the k guard may live in a CTE's HAVING (Rust collects CTE selects)
    suppressed = validate_hop1_sql(
        "WITH per_school AS ("
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"WHERE eligible_days >= 31 GROUP BY school_code {COMPANION_K_HAVING}) "
        "SELECT school_code, SUM(chronic_n) FROM per_school GROUP BY school_code",
        COMPANION_CTX,
    )
    assert suppressed.is_valid


# ── Table-name resolution ────────────────────────────────────────────────


def test_bare_table_name_resolves_against_active_set():
    """A schema-less reference resolves against the active tables; a
    schema-qualified reference must match the active set exactly."""
    bare = validate_hop1_sql(
        "SELECT school_code, ca_chronic_absent_rate_pct "
        "FROM mart_cde_school_accountability WHERE school_code = 'X'",
        MART_CTX,
    )
    assert bare.is_valid
    assert bare.violations == []
    wrong_schema = validate_hop1_sql(
        f"SELECT school_code FROM main_core.{MART_TABLE.split('.')[-1]}", MART_CTX
    )
    assert [v.kind for v in wrong_schema.violations] == ["unauthorized_table"]


# ── Bare-name restricted-column keying (Rust parity) ─────────────────────


def test_restricted_check_keys_on_bare_column_name():
    """Deliberate Rust parity: the restricted map keys on the BARE column
    name, so a restricted column on one active table blocks the same bare
    name selected from any other active table (cross-table collisions
    accepted — the Rust guard does the same)."""
    collision_cols = MART_COLUMNS + [
        _col(FACT_TABLE, "att", "school_code", "VARCHAR", "dim", None, False),
    ]
    ctx = _packed([MART_CONCEPT], collision_cols)
    result = validate_hop1_sql(f"SELECT m.school_code FROM {MART_TABLE} m", ctx)
    assert [v.kind for v in result.violations] == ["restricted_column_projection"]
    # the qualified form's hint names the column without the bare example
    assert result.violations[0].repair_hint == (
        "Aggregate `school_code` instead of selecting it directly."
    )


# ── k guard scope ────────────────────────────────────────────────────────


def test_k_guard_checks_outer_having_only():
    """Rust parity: only outer-body and CTE HAVINGs satisfy the k guard —
    a cohort guard buried in a derived table does not."""
    derived = validate_hop1_sql(
        f"SELECT school_code, SUM(chronic_n) AS total FROM ("
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"WHERE eligible_days >= 31 GROUP BY school_code {COMPANION_K_HAVING}) sub "
        "GROUP BY school_code",
        COMPANION_CTX,
    )
    assert [v.kind for v in derived.violations] == ["missing_k_anonymity_suppression"]


# ── Table-scoped concept demands (final-review C1(a)) ───────────────────


def test_gold_mart_sql_validates_under_comatched_context():
    """Review Focus 1, composed: a question that co-matches the mart
    concept AND the student-level companion must never let the
    companion's `eligible_days >= 31` + k>=5 demands contaminate a
    mart-only gold — the demands scope to the tables the query
    references, and the mart concept carries none."""
    result = validate_hop1_sql(GOLD_MART_SQL, CO_MATCHED_CTX)
    assert result.is_valid
    assert result.violations == []


def test_companion_demands_still_apply_to_fact_table_queries():
    """Scoping cuts both ways: a query over the companion's own table
    still draws its demands — now because the table intersects the
    query, not because every concept applies to every query. (The
    fixture companion SQL already carries its eligibility filter, so
    only the k demand is outstanding.)"""
    result = validate_hop1_sql(COMPANION_SQL, CO_MATCHED_CTX)
    assert [v.kind for v in result.violations] == ["missing_k_anonymity_suppression"]
    guarded = validate_hop1_sql(f"{COMPANION_SQL} {COMPANION_K_HAVING}", CO_MATCHED_CTX)
    assert guarded.is_valid
    assert guarded.violations == []


def test_both_concepts_demands_apply_when_query_references_both_tables():
    """A query touching both concepts' tables draws the companion's
    demands; the mart concept contributes none (certified mart concepts
    carry no filters and no k demand)."""
    both = validate_hop1_sql(
        f"SELECT school_code FROM {MART_TABLE} m JOIN {FACT_TABLE} att "
        "ON m.school_code = att.school_code GROUP BY school_code",
        CO_MATCHED_CTX,
    )
    assert [v.kind for v in both.violations] == [
        "missing_required_filter",
        "missing_k_anonymity_suppression",
    ]


def test_referenced_tables_collects_full_names():
    """The exported helper the post-tool callers use: full lowercased
    table names across the whole tree (subqueries included), CTE names
    skipped, unparseable input tolerated."""
    sql = (
        f"SELECT m.school_code FROM {MART_TABLE} m JOIN {FACT_TABLE} att "
        "ON m.school_code = att.school_code WHERE att.school_code IN "
        "(SELECT school_code FROM main_core.fact_discipline)"
    )
    assert referenced_tables(sql) == sorted({MART_TABLE, FACT_TABLE, "main_core.fact_discipline"})
    cte = f"WITH per_school AS (SELECT school_code FROM {MART_TABLE}) SELECT * FROM per_school"
    assert referenced_tables(cte) == [MART_TABLE]
    assert referenced_tables("this is not sql at all !!!") == []
    assert referenced_tables(f"SELECT 'abc FROM {MART_TABLE}") == []


# ── Part 2: table-scoped post-tool checks (final-review C1(a)) ──────────


def test_post_tool_k_check_scopes_to_query_tables():
    """A DataFrame cannot reveal its source tables, so the caller passes
    the executed SQL's referenced tables: a small cohort produced by a
    mart-only query draws no companion k demand, while the same rows
    from a fact-table query keep it (bare names resolve like the
    allowlist check does)."""
    df = pd.DataFrame({"student_count": [3, 9]})
    mart_only = validate_result_rows(df, CO_MATCHED_POST_CTX, query_tables=[MART_TABLE])
    assert mart_only.is_valid
    assert mart_only.violations == []
    fact_only = validate_result_rows(df, CO_MATCHED_POST_CTX, query_tables=[FACT_TABLE])
    assert [v.kind for v in fact_only.violations] == ["k_anonymity_breach"]
    bare = validate_result_rows(df, CO_MATCHED_POST_CTX, query_tables=["fact_attendance"])
    assert [v.kind for v in bare.violations] == ["k_anonymity_breach"]


def test_post_tool_rate_bound_scopes_to_query_tables():
    """The unit that bounds a rate column comes from the concepts scoped
    by query_tables: 1.5 breaches under the fact table's rate_0_1
    concept and passes under the mart's pct_0_100 concept."""
    df = pd.DataFrame({"chronic_rate": [1.5]})
    fact = validate_result_rows(df, CO_MATCHED_RATE_CTX, query_tables=[FACT_TABLE])
    assert [v.kind for v in fact.violations] == ["rate_out_of_bounds"]
    assert fact.violations[0].message == (
        "Rate column `chronic_rate` has values outside [0.0, 1.0] (min=1.5000, max=1.5000)."
    )
    mart = validate_result_rows(df, CO_MATCHED_RATE_CTX, query_tables=[MART_TABLE])
    assert mart.is_valid
    assert mart.violations == []


def test_post_tool_without_query_tables_stays_fail_closed():
    """query_tables=None keeps the Rust shape: every matched concept's
    demands apply, because a bare DataFrame cannot prove which tables
    it came from."""
    df = pd.DataFrame({"student_count": [3, 9]})
    result = validate_result_rows(df, CO_MATCHED_POST_CTX)
    assert [v.kind for v in result.violations] == ["k_anonymity_breach"]


def test_post_tool_scoped_concepts_keep_provenance_concept_ids():
    """Scoping changes which checks run, never the provenance record —
    every matched concept id still rides along."""
    df = pd.DataFrame({"student_count": [12]})
    result = validate_result_rows(df, CO_MATCHED_POST_CTX, query_tables=[MART_TABLE])
    assert result.is_valid
    assert result.provenance["concept_ids"] == [
        "metric.cde_mart_pct",
        "metric.chronic_absenteeism_student_level",
    ]


def test_k_anonymity_breach_on_small_cohort():
    """A cohort-count column whose minimum is 0 < min < k is a breach."""
    df = pd.DataFrame({"school_code": ["A", "B"], "student_count": [3, 12]})
    result = validate_result_rows(df, POST_CTX)
    assert isinstance(result, PostToolResult)
    assert not result.is_valid
    assert [v.kind for v in result.violations] == ["k_anonymity_breach"]
    assert result.violations[0].message == (
        "Column `student_count` contains a cohort of size 3 (minimum is 5)."
    )
    assert result.violations[0].repair_hint == (
        "Filter out cohorts with fewer than 5 students before returning rows."
    )


def test_k_breach_zero_min_and_suppressed_frames_valid():
    """Rust min_val > 0 guard: zero means no cohort, not a breach; a
    frame already suppressed to >= k passes; without a k-demanding
    concept the check is inactive entirely."""
    zeroed = validate_result_rows(pd.DataFrame({"student_count": [0, 7]}), POST_CTX)
    assert zeroed.is_valid
    assert zeroed.violations == []
    suppressed = validate_result_rows(pd.DataFrame({"student_count": [5, 9]}), POST_CTX)
    assert suppressed.is_valid
    # the mart concept carries no k demand, so a 3-student cohort passes
    no_demand = validate_result_rows(pd.DataFrame({"student_count": [3, 9]}), MART_CTX)
    assert no_demand.is_valid


def test_k_breach_count_column_heuristics():
    """is_cohort_count_col parity: count / student_n / cohort / bare n,
    matched case-insensitively; other names are never k-checked."""
    for name in ("student_count", "student_n", "cohort_size", "n", "Student_Count", "COUNT"):
        result = validate_result_rows(pd.DataFrame({name: [3]}), POST_CTX)
        assert [v.kind for v in result.violations] == ["k_anonymity_breach"], name
    clean = validate_result_rows(pd.DataFrame({"enrollment_days": [3]}), POST_CTX)
    assert clean.is_valid


def test_k_breach_skips_non_integer_columns():
    """Fractional float columns (e.g. average counts) are skipped, whereas
    nullable integer columns promoted to float64 by pandas NaN are caught (SEC-4)."""
    fractional = validate_result_rows(pd.DataFrame({"student_count": [3.5, 2.25]}), POST_CTX)
    assert fractional.is_valid
    assert fractional.violations == []

    nullable_int = validate_result_rows(
        pd.DataFrame({"total_students": [3.0, float("nan")]}), POST_CTX
    )
    assert [v.kind for v in nullable_int.violations] == ["k_anonymity_breach"]


def test_sec4_hardened_bypasses_blocked():
    """Regression suite for SEC-4: derived tables, expression-wrapped
    restricted columns, decoy CTEs, partial UNION k-suppression, and
    student_key projection must all be rejected."""
    # 1. Derived table targeting unauthorized PII lookup
    derived_unauth = validate_hop1_sql(
        "SELECT t.x FROM (SELECT 1 AS x FROM main_privacy_sensitive.priv_pii_lookup_table) t",
        MART_CTX,
    )
    assert "unauthorized_table" in [v.kind for v in derived_unauth.violations]

    # 2. Derived table aliasing restricted column
    derived_restricted = validate_hop1_sql(
        f"SELECT t.sid FROM (SELECT student_id_hash AS sid FROM {FACT_TABLE} "
        f"WHERE eligible_days >= 31) t GROUP BY t.sid HAVING COUNT(*) >= 5",
        COMPANION_CTX,
    )
    assert "restricted_column_projection" in [v.kind for v in derived_restricted.violations]

    # 3. Expression-wrapped restricted columns (COALESCE, UPPER, CAST)
    for expr in (
        "COALESCE(student_id_hash, '')",
        "UPPER(student_id_hash)",
        "CAST(student_id_hash AS VARCHAR)",
    ):
        wrapped = validate_hop1_sql(
            f"SELECT {expr} AS sid FROM {FACT_TABLE} WHERE eligible_days >= 31 "
            f"GROUP BY school_code {COMPANION_K_HAVING}",
            COMPANION_CTX,
        )
        assert "restricted_column_projection" in [v.kind for v in wrapped.violations], expr

    # 4. Always-restricted student_key alias
    skey = validate_hop1_sql(f"SELECT student_key FROM {MART_TABLE}", MART_CTX)
    assert "restricted_column_projection" in [v.kind for v in skey.violations]

    # 5. Unused decoy CTE with HAVING does NOT satisfy outer k>=5
    decoy_cte = validate_hop1_sql(
        f"WITH decoy AS (SELECT school_code FROM {FACT_TABLE} WHERE eligible_days >= 31 "
        f"GROUP BY school_code {COMPANION_K_HAVING}) "
        f"SELECT school_code, COUNT(DISTINCT student_id_hash) AS n FROM {FACT_TABLE} "
        f"WHERE eligible_days >= 31 GROUP BY school_code",
        COMPANION_CTX,
    )
    assert "missing_k_anonymity_suppression" in [v.kind for v in decoy_cte.violations]

    # 6. Partial UNION branch without k>=5 fails
    partial_union = validate_hop1_sql(
        f"SELECT school_code FROM {FACT_TABLE} WHERE eligible_days >= 31 "
        f"GROUP BY school_code {COMPANION_K_HAVING} "
        f"UNION ALL "
        f"SELECT school_code FROM {FACT_TABLE} WHERE eligible_days >= 31 "
        f"GROUP BY school_code",
        COMPANION_CTX,
    )
    assert "missing_k_anonymity_suppression" in [v.kind for v in partial_union.violations]

    # 7. Flipped threshold 5 <= COUNT(...) passes
    flipped_k = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"WHERE eligible_days >= 31 GROUP BY school_code "
        f"HAVING 5 <= COUNT(DISTINCT student_id_hash)",
        COMPANION_CTX,
    )
    assert flipped_k.is_valid

    # 8. Table functions (query_table, duckdb_tables) blocked
    tf = validate_hop1_sql("SELECT * FROM query_table('main_core.dim_students')", MART_CTX)
    assert "unauthorized_table" in [v.kind for v in tf.violations]


# ── Part 2: (b) rate bounds on the executed rows ──────────────────────────


def test_rate_out_of_bounds_rate_0_1_unit():
    """Rust parity: a rate_0_1 concept bounds rate columns to [0, 1.0001]."""
    df = pd.DataFrame({"chronic_rate": [0.2, 1.5]})
    result = validate_result_rows(df, RATE_CTX)
    assert [v.kind for v in result.violations] == ["rate_out_of_bounds"]
    assert result.violations[0].message == (
        "Rate column `chronic_rate` has values outside [0.0, 1.0] (min=0.2000, max=1.5000)."
    )
    assert result.violations[0].repair_hint == (
        "Compute rate as numerator * 1.0 / NULLIF(denominator, 0) "
        "without multiplying by 100 or summing pre-computed rates."
    )
    # a negative rate breaches via the min < 0.0 arm
    negative = validate_result_rows(pd.DataFrame({"chronic_rate": [-0.2, 0.8]}), RATE_CTX)
    assert [v.kind for v in negative.violations] == ["rate_out_of_bounds"]
    # the 1.0001 tolerance edge itself passes (max > 1.0001 strictly)
    edge = validate_result_rows(pd.DataFrame({"chronic_rate": [0.0, 1.0001]}), RATE_CTX)
    assert edge.is_valid


def test_rate_out_of_bounds_pct_0_100_unit():
    """The plan's generalization: a pct_0_100 concept bounds rate columns
    to [0, 100.001] — 150 breaches while percent-scaled mart values pass
    (a false positive here would tank the treatment arm's mart questions)."""
    breach = validate_result_rows(pd.DataFrame({"chronic_pct": [150.0]}), POST_CTX)
    assert [v.kind for v in breach.violations] == ["rate_out_of_bounds"]
    assert breach.violations[0].message == (
        "Rate column `chronic_pct` has values outside [0.0, 100.0] (min=150.0000, max=150.0000)."
    )
    # the unit picks the bound, not the column name: under a pct_0_100
    # concept a rate-named column holds percent-scaled values
    rate_named = validate_result_rows(pd.DataFrame({"chronic_rate": [1.5]}), POST_CTX)
    assert rate_named.is_valid
    # real mart-shaped percent values must never trip the guard
    mart = validate_result_rows(
        pd.DataFrame({"school_code": ["A", "B"], "ca_chronic_absent_rate_pct": [12.7, 9.5]}),
        MART_CTX,
    )
    assert mart.is_valid
    assert mart.violations == []
    # the 100.001 tolerance edge itself passes
    edge = validate_result_rows(pd.DataFrame({"chronic_pct": [100.001]}), POST_CTX)
    assert edge.is_valid
    # rate_0_1 is the tightest when both units match (fail closed)
    both_units = _packed([RATE_CONCEPT, POST_CONCEPT], FACT_COLUMNS)
    mixed = validate_result_rows(pd.DataFrame({"chronic_pct": [50.0]}), both_units)
    assert [v.kind for v in mixed.violations] == ["rate_out_of_bounds"]


def test_rate_check_skips_non_finite_and_unbounded_units():
    """NaN-only rate columns are skipped (Rust is_finite filter) and
    non-rate units are unbounded — no rate check runs at all."""
    nan_only = validate_result_rows(pd.DataFrame({"ratio": [float("nan")] * 2}), POST_CTX)
    assert nan_only.is_valid
    # the companion concept's unit is count: other units are unbounded
    unbounded = validate_result_rows(pd.DataFrame({"ratio": [150.0]}), COMPANION_CTX)
    assert unbounded.is_valid


# ── Part 2: (c) clean frame → valid + provenance ─────────────────────────


def test_clean_frame_valid_with_provenance():
    """A clean result validates and carries the full provenance record."""
    df = pd.DataFrame(
        {"school_code": ["A", "B"], "student_count": [12, 40], "chronic_pct": [8.3, 91.2]}
    )
    result = validate_result_rows(df, POST_CTX)
    assert result.is_valid
    assert result.violations == []
    provenance = result.provenance
    assert set(provenance) == {
        "bundle_version",
        "concept_ids",
        "source_tables",
        "k_anonymity_min",
        "row_count",
        "generated_at_utc",
        "validated_by",
    }
    assert provenance["bundle_version"] == BUNDLE_VERSION
    assert provenance["concept_ids"] == ["metric.chronic_absenteeism_student_level"]
    assert provenance["source_tables"] == sorted({MART_TABLE, FACT_TABLE})
    assert provenance["k_anonymity_min"] == K_MIN
    assert provenance["row_count"] == 2
    assert provenance["validated_by"] == "lfed-ontology-guard-py"
    generated_at = datetime.fromisoformat(provenance["generated_at_utc"])
    assert generated_at.utcoffset() is not None  # ISO 8601 with a UTC offset


def test_empty_frame_valid_zero_rows():
    """A zero-row frame is valid; per-column min checks skip empty columns."""
    df = pd.DataFrame(
        {
            "school_code": pd.Series([], dtype="object"),
            "student_count": pd.Series([], dtype="int64"),
        }
    )
    result = validate_result_rows(df, POST_CTX)
    assert result.is_valid
    assert result.violations == []
    assert result.provenance["row_count"] == 0


def test_post_tool_feedback_lines():
    """PostToolResult.to_slm_feedback renders the same `- [kind] ...` lines
    the retry channel consumes, violations in column order."""
    df = pd.DataFrame({"student_count": [3], "chronic_pct": [150.0]})
    result = validate_result_rows(df, POST_CTX)
    assert result.to_slm_feedback() == (
        "- [k_anonymity_breach] Column `student_count` contains a cohort of size 3 "
        "(minimum is 5). Fix: Filter out cohorts with fewer than 5 students before "
        "returning rows.\n"
        "- [rate_out_of_bounds] Rate column `chronic_pct` has values outside [0.0, 100.0] "
        "(min=150.0000, max=150.0000). Fix: Compute rate as numerator * 1.0 / "
        "NULLIF(denominator, 0) without multiplying by 100 or summing pre-computed rates."
    )
    # a valid result renders an empty feedback string
    clean = validate_result_rows(pd.DataFrame({"student_count": [7]}), POST_CTX)
    assert clean.to_slm_feedback() == ""


# ── Part 2: (d) Hop-2 GenUI archetype validation ─────────────────────────


def test_hop2_valid_archetypes_pass():
    """A registered archetype allowed by the matched concept is ok; the
    `component` key alias works; DataTable/FilterBar always pass."""
    ok, errors = validate_hop2_genui({"archetype": "KPIGrid", "metrics": []}, POST_CTX)
    assert ok is True
    assert errors == []
    rate_ok, rate_errors = validate_hop2_genui({"archetype": "KPIGrid"}, RATE_CTX)
    assert rate_ok is True
    assert rate_errors == []
    alias_ok, alias_errors = validate_hop2_genui({"component": "KPIGrid"}, POST_CTX)
    assert alias_ok is True
    assert alias_errors == []
    # DataTable/FilterBar are exempt from the metric allowlist
    for archetype in ("DataTable", "FilterBar"):
        always_ok, always_errors = validate_hop2_genui({"archetype": archetype}, POST_CTX)
        assert always_ok is True, archetype
        assert always_errors == []
    # fallback ctx (no matched concepts) accepts any registered archetype
    fallback_ok, fallback_errors = validate_hop2_genui(
        {"archetype": "BudgetVarianceChart"}, FALLBACK_CTX
    )
    assert fallback_ok is True
    assert fallback_errors == []


def test_hop2_unknown_archetype():
    """An archetype outside the six registered React components is unknown
    (Rust parity: the metric allowlist is still consulted after it)."""
    ok, errors = validate_hop2_genui({"archetype": "GaugeChart"}, POST_CTX)
    assert ok is False
    assert errors == [
        "- [unknown_archetype] Archetype `GaugeChart` is not registered in desktop/ui/. "
        "Fix: Use one of: KPIGrid, TimeSeriesChart, CategoryBarChart, "
        "BudgetVarianceChart, DataTable, FilterBar.",
        "- [disallowed_archetype_for_metric] Archetype `GaugeChart` is not permitted for "
        "the matched ontology metric(s). Fix: Switch `archetype` to one of: "
        "KPIGrid, CategoryBarChart.",
    ]


def test_hop2_disallowed_archetype_for_metric():
    """A registered archetype outside every matched concept's allowlist is
    disallowed (DataTable/FilterBar are the always-allowed exceptions)."""
    ok, errors = validate_hop2_genui({"archetype": "TimeSeriesChart"}, POST_CTX)
    assert ok is False
    assert errors == [
        "- [disallowed_archetype_for_metric] Archetype `TimeSeriesChart` is not permitted "
        "for the matched ontology metric(s). Fix: Switch `archetype` to one of: "
        "KPIGrid, CategoryBarChart."
    ]


def test_hop2_malformed_payloads_never_raise():
    """Review Focus 4: every malformed input returns (False, [message]) —
    non-dict payloads, a dict without archetype/component, and non-string
    archetype values all degrade instead of raising."""
    for bad in (None, [], "KPIGrid", 42, [{"archetype": "KPIGrid"}]):
        ok, errors = validate_hop2_genui(bad, POST_CTX)
        assert ok is False, bad
        assert len(errors) == 1, bad
        assert errors[0].startswith(
            "- [invalid_genui_json] Hop 2 payload is not a JSON object. Fix: "
        ), bad
    missing_ok, missing_errors = validate_hop2_genui({"title": "Absenteeism"}, POST_CTX)
    assert missing_ok is False
    assert missing_errors == [
        "- [invalid_genui_json] Missing `archetype` string in Hop 2 GenUI payload. "
        'Fix: Include `"archetype"` set to one of the registered React components.'
    ]
    for payload in ({"archetype": 42}, {"component": ["KPIGrid"]}, {}):
        ok, errors = validate_hop2_genui(payload, POST_CTX)
        assert ok is False, payload
        assert errors[0].startswith("- [invalid_genui_json]"), payload


def test_hop2_empty_concept_allowlist_skips_metric_check():
    """Rust parity: concepts with no genui_archetypes express no metric
    preference, so any registered archetype passes the allowlist check."""
    no_preference = _concept(
        "metric.bare",
        "Bare Metric",
        "COUNT(*)",
        [FACT_TABLE],
        [],
        False,
        "count",
        archetypes=[],
    )
    ctx = _packed([no_preference], FACT_COLUMNS)
    ok, errors = validate_hop2_genui({"archetype": "TimeSeriesChart"}, ctx)
    assert ok is True
    assert errors == []


def test_wave1_blocks_pivot_columns_agg_window_tautology_and_empty_tables():
    """Regression suite for Wave 1 (C2/L2): PIVOT/SUMMARIZE/UNPIVOT, COLUMNS(),
    whole-row alias struct refs, STRING_AGG/MIN/window over restricted cols,
    GREATEST(5, COUNT(*)) tautologies, and empty query_tables post-tool scope."""
    for non_ro in (
        "SELECT column_name FROM (SUMMARIZE main_staging.stg_finance)",
        f"SELECT val FROM (UNPIVOT {FACT_TABLE} ON student_id_hash INTO NAME col VALUE val)",
        f"SELECT * FROM (PIVOT {FACT_TABLE} ON school_code USING COUNT(*))",
    ):
        res = validate_hop1_sql(non_ro, COMPANION_CTX)
        assert not res.is_valid, non_ro
        assert "non_read_only_statement" in [v.kind for v in res.violations]

    for col_star in (
        f"SELECT COLUMNS('.*') FROM {FACT_TABLE} WHERE eligible_days >= 31 GROUP BY school_code {COMPANION_K_HAVING}",
        f"SELECT to_json(COLUMNS('.*')) FROM {FACT_TABLE} WHERE eligible_days >= 31 GROUP BY school_code {COMPANION_K_HAVING}",
    ):
        res = validate_hop1_sql(col_star, COMPANION_CTX)
        assert not res.is_valid, col_star
        assert "wildcard_projection_blocked" in [v.kind for v in res.violations]

    for leak_expr in (
        "att",
        "to_json(att)",
        "STRING_AGG(student_id_hash, ',')",
        "ARRAY_AGG(student_id_hash)",
        "MIN(student_id_hash)",
        "FIRST_VALUE(student_id_hash) OVER ()",
    ):
        res = validate_hop1_sql(
            f"SELECT {leak_expr} AS leaked FROM {FACT_TABLE} AS att "
            f"WHERE eligible_days >= 31 GROUP BY school_code {COMPANION_K_HAVING}",
            COMPANION_CTX,
        )
        assert not res.is_valid, leak_expr
        assert "restricted_column_projection" in [v.kind for v in res.violations], leak_expr

    for tautology in (
        "HAVING GREATEST(5, COUNT(DISTINCT student_id_hash)) >= 5",
        "HAVING COALESCE(5, COUNT(*)) >= 5",
    ):
        res = validate_hop1_sql(
            f"SELECT school_code, COUNT(DISTINCT student_id_hash) AS n FROM {FACT_TABLE} "
            f"WHERE eligible_days >= 31 GROUP BY school_code {tautology}",
            COMPANION_CTX,
        )
        assert not res.is_valid, tautology
        assert "missing_k_anonymity_suppression" in [v.kind for v in res.violations]

    # Empty query_tables=[] must degrade fail-closed (same as None), never disabling post-tool checks
    post_res = validate_result_rows(
        pd.DataFrame({"student_count": [2], "absence_rate": [145.0]}),
        POST_CTX,
        query_tables=[],
    )
    assert not post_res.is_valid
    assert {v.kind for v in post_res.violations} == {"k_anonymity_breach", "rate_out_of_bounds"}

    # Complex required_filters must not be satisfied by string literals or OR tautologies
    complex_concept = _concept(
        "metric.complex_filter",
        "Complex Filter Metric",
        "COUNT(*)",
        [FACT_TABLE],
        ["school_code IN ('S1', 'S2')"],
        False,
        "count",
    )
    complex_ctx = _packed([complex_concept], FACT_COLUMNS)
    literal_bypass = validate_hop1_sql(
        f"SELECT 'school_code IN (''S1'', ''S2'')' AS msg, COUNT(*) AS n FROM {FACT_TABLE}",
        complex_ctx,
    )
    assert not literal_bypass.is_valid
    or_bypass = validate_hop1_sql(
        f"SELECT COUNT(*) AS n FROM {FACT_TABLE} WHERE school_code IN ('S1', 'S2') OR 1 = 1",
        complex_ctx,
    )
    assert not or_bypass.is_valid
    valid_complex = validate_hop1_sql(
        f"SELECT COUNT(*) AS n FROM {FACT_TABLE} WHERE school_code IN ('S1', 'S2')",
        complex_ctx,
    )
    assert valid_complex.is_valid


def test_inner_restricted_key_allowed_for_outer_count_and_semijoin_while_blocking_laundering():
    """Derived tables and CTEs handing off `student_id_hash` solely for outer
    COUNT/COUNT(DISTINCT) or semi-join filtering pass; alias laundering and
    unaggregated inner projections remain blocked."""
    fallback_fact_ctx = _packed([], FACT_COLUMNS)
    extras = [FACT_TABLE]

    # c08 pattern: derived table passes student_id_hash to outer COUNT(student_id_hash)
    c08 = validate_hop1_sql(
        f"SELECT risk_band, COUNT(student_id_hash) AS student_count "
        f"FROM (SELECT student_id_hash, CASE WHEN attendance_rate < 0.8 THEN 'Severe' "
        f"ELSE 'OK' END AS risk_band FROM {FACT_TABLE}) t GROUP BY risk_band",
        fallback_fact_ctx,
        extra_allowed_tables=extras,
    )
    assert c08.is_valid, c08.to_slm_feedback()

    # c09 pattern: CTE passes student_id_hash to outer COUNT(DISTINCT student_id_hash)
    c09 = validate_hop1_sql(
        f"WITH per_student AS (SELECT student_id_hash, AVG(attendance_rate) AS r "
        f"FROM {FACT_TABLE} GROUP BY student_id_hash) "
        f"SELECT CASE WHEN r >= 0.9 THEN 'High' ELSE 'Low' END AS band, "
        f"COUNT(DISTINCT student_id_hash) AS n FROM per_student GROUP BY band",
        fallback_fact_ctx,
        extra_allowed_tables=extras,
    )
    assert c09.is_valid, c09.to_slm_feedback()

    # c09 COUNT(*) pattern: per-student CTE grouped by student_id_hash under outer COUNT(*)
    c09_star = validate_hop1_sql(
        f"WITH per_student AS (SELECT student_id_hash, AVG(attendance_rate) AS r "
        f"FROM {FACT_TABLE} GROUP BY student_id_hash) "
        f"SELECT CASE WHEN r >= 0.9 THEN 'High' ELSE 'Low' END AS band, "
        f"COUNT(*) AS n FROM per_student GROUP BY band",
        fallback_fact_ctx,
        extra_allowed_tables=extras,
    )
    assert c09_star.is_valid, c09_star.to_slm_feedback()

    # a01/a04 pattern: WHERE student_id_hash IN (SELECT student_id_hash ...)
    semijoin = validate_hop1_sql(
        f"SELECT ROUND(AVG(attendance_rate), 4) AS avg_att FROM {FACT_TABLE} "
        f"WHERE student_id_hash IN (SELECT student_id_hash FROM {FACT_TABLE} "
        f"WHERE eligible_days >= 31)",
        fallback_fact_ctx,
        extra_allowed_tables=extras,
    )
    assert semijoin.is_valid, semijoin.to_slm_feedback()

    # Alias laundering: SELECT t.sid FROM (SELECT student_id_hash AS sid ...) t MUST fail
    launder = validate_hop1_sql(
        f"SELECT t.sid FROM (SELECT student_id_hash AS sid FROM {FACT_TABLE}) t",
        fallback_fact_ctx,
        extra_allowed_tables=extras,
    )
    assert not launder.is_valid
    assert "restricted_column_projection" in [v.kind for v in launder.violations]

    # Unused restricted projection in a CTE NOT aggregated by outer COUNT MUST fail
    unused = validate_hop1_sql(
        f"WITH leaked AS (SELECT student_id_hash, school_code FROM {FACT_TABLE}) "
        f"SELECT school_code FROM leaked",
        fallback_fact_ctx,
        extra_allowed_tables=extras,
    )
    assert not unused.is_valid
    assert "restricted_column_projection" in [v.kind for v in unused.violations]


def test_mart_grain_guard_blocks_unaggregated_coarse_dimensions_and_allows_school_or_grouped():
    """Selecting coarse dimensions + CDE metrics from mart_cde_school_accountability
    without school_name/cds_code and without GROUP BY/aggregation trips
    `unaggregated_mart_grain`, while aggregated or school-level queries pass."""
    unagg = validate_hop1_sql(
        f"SELECT academic_year, reporting_category_label, ca_chronic_absent_rate_pct "
        f"FROM {MART_TABLE} WHERE reporting_category IN ('SE', 'SS') AND aggregate_level = 'S'",
        MART_CTX,
    )
    assert not unagg.is_valid
    assert "unaggregated_mart_grain" in [v.kind for v in unagg.violations]
    assert any(
        "ROUND(AVG(ca_chronic_absent_rate_pct), 2)" in v.repair_hint
        and "GROUP BY academic_year, reporting_category_label" in v.repair_hint
        for v in unagg.violations
    )

    # Putting the metric column inside GROUP BY must still trip unaggregated_mart_grain with exact-column hint
    grouped_metric = validate_hop1_sql(
        f"SELECT academic_year, reporting_category_label, su_suspension_rate_pct "
        f"FROM {MART_TABLE} WHERE academic_year IN ('2022-23', '2023-24') AND aggregate_level = 'S' "
        f"GROUP BY academic_year, reporting_category_label, su_suspension_rate_pct",
        MART_CTX,
    )
    assert not grouped_metric.is_valid
    assert any(
        v.kind == "unaggregated_mart_grain"
        and "ROUND(AVG(su_suspension_rate_pct), 2)" in v.repair_hint
        and "GROUP BY academic_year, reporting_category_label" in v.repair_hint
        for v in grouped_metric.violations
    )

    agg = validate_hop1_sql(
        f"SELECT academic_year, reporting_category_label, "
        f"ROUND(AVG(ca_chronic_absent_rate_pct), 2) AS avg_ca "
        f"FROM {MART_TABLE} WHERE reporting_category IN ('SE', 'SS') AND aggregate_level = 'S' "
        f"GROUP BY academic_year, reporting_category_label",
        MART_CTX,
    )
    assert agg.is_valid, agg.to_slm_feedback()

    school_grain = validate_hop1_sql(
        f"SELECT school_name, ca_chronic_absent_rate_pct FROM {MART_TABLE} "
        f"WHERE academic_year = '2023-24' AND reporting_category = 'TA' AND aggregate_level = 'S'",
        MART_CTX,
    )
    assert school_grain.is_valid, school_grain.to_slm_feedback()

    # dim_student_demographics unaggregated by grade_level (including metric cols in GROUP BY) fails; grouped passes
    demo_extras = ["main_core.dim_student_demographics"]
    demo_unagg = validate_hop1_sql(
        "SELECT grade_level, active_count, avg_age FROM main_core.dim_student_demographics "
        "GROUP BY grade_level, active_count, avg_age",
        _packed([], []),
        extra_allowed_tables=demo_extras,
    )
    assert not demo_unagg.is_valid
    assert any(
        v.kind == "unaggregated_mart_grain"
        and "SUM(active_count)" in v.repair_hint
        and "ROUND(AVG(avg_age), 2)" in v.repair_hint
        for v in demo_unagg.violations
    )

    demo_agg = validate_hop1_sql(
        "SELECT grade_level, SUM(student_count) AS n, ROUND(AVG(avg_age), 2) AS mean_age "
        "FROM main_core.dim_student_demographics GROUP BY grade_level",
        _packed([], []),
        extra_allowed_tables=demo_extras,
    )
    assert demo_agg.is_valid, demo_agg.to_slm_feedback()


def test_discipline_join_fanout_blocks_direct_join_and_allows_semijoin():
    """Directly JOINing fact_discipline while averaging attendance/GPA double-counts
    multi-incident students (`discipline_join_fanout`); a semi-join passes."""
    extras = ["main_core.fact_attendance", "main_core.fact_discipline"]
    direct_join = validate_hop1_sql(
        "SELECT ROUND(AVG(a.attendance_rate), 4) AS avg_att "
        "FROM main_core.fact_attendance a "
        "JOIN main_core.fact_discipline d "
        "ON a.student_id_hash = d.student_id_hash AND a.academic_year = d.academic_year "
        "WHERE a.academic_year = '2023-2024' AND d.suspension_days > 0",
        _packed([], []),
        extra_allowed_tables=extras,
    )
    assert not direct_join.is_valid
    assert "discipline_join_fanout" in [v.kind for v in direct_join.violations]

    semijoin = validate_hop1_sql(
        "SELECT ROUND(AVG(a.attendance_rate), 4) AS avg_att "
        "FROM main_core.fact_attendance a "
        "WHERE a.academic_year = '2023-2024' "
        "AND a.student_id_hash IN ("
        "SELECT DISTINCT student_id_hash FROM main_core.fact_discipline "
        "WHERE academic_year = '2023-2024' AND suspension_days > 0)",
        _packed([], []),
        extra_allowed_tables=extras,
    )
    assert semijoin.is_valid, semijoin.to_slm_feedback()


def test_temporal_join_guard_requires_school_year_when_joining_academic_records_to_student_tables():
    """Joining fact_academic_records (`school_year`) to dim_students (`academic_year`)
    without matching `school_year` trips `missing_temporal_join_key`."""
    extras = ["main_core.fact_academic_records", "main_core.dim_students"]
    bad = validate_hop1_sql(
        "SELECT s.primary_race, AVG(ar.gpa_points) AS avg_gpa "
        "FROM main_core.fact_academic_records ar "
        "JOIN main_core.dim_students s ON ar.student_id_hash = s.student_id_hash "
        "WHERE s.academic_year = '2023-2024' GROUP BY s.primary_race",
        _packed([], []),
        extra_allowed_tables=extras,
    )
    assert not bad.is_valid
    assert "missing_temporal_join_key" in [v.kind for v in bad.violations]

    good = validate_hop1_sql(
        "SELECT s.primary_race, ROUND(AVG(ar.gpa_points), 2) AS avg_gpa "
        "FROM main_core.fact_academic_records ar "
        "JOIN main_core.dim_students s ON ar.student_id_hash = s.student_id_hash "
        "AND ar.school_year = s.academic_year "
        "WHERE ar.school_year = '2023-2024' GROUP BY s.primary_race",
        _packed([], []),
        extra_allowed_tables=extras,
    )
    assert good.is_valid, good.to_slm_feedback()
