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

All PackedContexts are hand-built (no bundle, no warehouse, no BM25).
The guard is pure AST + string analysis: no test here executes SQL.
"""

from ontology_guards import GuardResult, GuardViolation, validate_hop1_sql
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


def _concept(concept_id, label, sql_expr, tables, required_filters, requires_k, unit):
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
        "genui_archetypes": ["KPIGrid", "DataTable"],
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

# Two concept-bearing contexts, not one: the guard applies EVERY matched
# concept's required_filters and k-suppression demands to every query, so
# the gold mart case needs the mart concept's shape (no filters, no k —
# the certified mart concepts are pre-suppressed at dbt build), while the
# companion cases need the student-level concept. This mirrors the packer,
# which packs only the question's matched concepts.
MART_CTX = _packed([MART_CONCEPT], MART_COLUMNS + FACT_COLUMNS)
COMPANION_CTX = _packed([COMPANION_CONCEPT], FACT_COLUMNS)
FALLBACK_CTX = _packed([], [])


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
    assert result.violations[0].repair_hint == "Use only the tables listed under [TABLES]."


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

    # ...and the collapse is literal: a no-space form does not contain
    # the collapsed filter, so it still violates (string containment,
    # not AST matching — deliberate Rust parity).
    tight = validate_hop1_sql(
        f"SELECT school_code, {COMPANION_METRIC} AS chronic_n FROM {FACT_TABLE} "
        f"WHERE eligible_days>=31 GROUP BY school_code {COMPANION_K_HAVING}",
        COMPANION_CTX,
    )
    assert [v.kind for v in tight.violations] == ["missing_required_filter"]


# ── (f) k-anonymity suppression ─────────────────────────────────────────


def test_k_suppression_shapes():
    """A k-requiring concept demands a cohort guard on the aggregate."""
    missing = validate_hop1_sql(COMPANION_SQL, COMPANION_CTX)
    assert [v.kind for v in missing.violations] == ["missing_k_anonymity_suppression"]
    assert missing.violations[0].message == (
        f"Query invokes a suppressed metric without a k >= {K_MIN} cohort guard."
    )
    assert missing.violations[0].repair_hint == (
        f"Add `HAVING COUNT(DISTINCT student_id_hash) >= {K_MIN}` to the aggregated query."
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
        "ontology subgraph. Fix: Use only the tables listed under [TABLES].\n"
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
