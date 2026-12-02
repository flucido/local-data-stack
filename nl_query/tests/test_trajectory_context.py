"""test_trajectory_context.py — Packed training contexts + certified-shape golds.

Covers training/trajectory_context.py — the module the guard-aware
retraining spike builds its data pipeline on (one classifier, two
consumers: the Task 6 regeneration and the Task 11 A/B exclusion
accounting):

  - pack_training_context routes exactly the way the two-hop loop does at
    inference (generate_two_hop_turn): a concept-matching question gets
    the packer's certified prompt_block under stratum="matched"; a
    no-concept-match question gets the BM25-pruned DDL built from the
    SAME pruner pair the loop uses (select_top_k_tables ->
    format_pruned_ddl) under stratum="fallback" — never the training
    generator's distractor variant.
  - classify_gold_rejections pins the brief's kind sets verbatim: any of
    {missing_required_filter, missing_k_anonymity_suppression,
    restricted_column_projection} -> "semantic"; only
    unauthorized_table -> "coverage"; anything else -> "clean".
  - certified_gold enforces the certified-shape gold rule: a matched
    question's faithful gold either already passes the pre-tool guard
    ("clean"), gets deterministic sqlglot surgery to the certified
    shape ("repaired" — WHERE conjuncts for required filters, the
    k-suppression HAVING directly after GROUP BY, an aggregate for a
    restricted projection; the repair must re-pass the guard AND execute
    with rows > 0 on the seeded warehouse), or the question
    re-stratifies to fallback ("fallback_restratified" — pure coverage,
    an unrepairable kind, or a repair that still fails guard/execution;
    never a guard-dirty matched gold).

Hermetic: the fixture certification YAML is compiled into tmp_path via
Task 1's compile_bundle (test_ontology_pack.py pattern) over the SEEDED
in-memory warehouse's main_core.fact_attendance
(test_ontology_integration.py pattern) — data/ is never touched and no
model is loaded.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(NL_QUERY_DIR) not in sys.path:
    sys.path.insert(0, str(NL_QUERY_DIR))

from ontology_guards import validate_hop1_sql  # noqa: E402
from ontology_pack import OntologyPack  # noqa: E402

from training.schema_pruner import (  # noqa: E402
    format_pruned_ddl,
    load_unified_schema,
    select_top_k_tables,
)
from training.seed_warehouses import seed_all_warehouses  # noqa: E402
from training.trajectory_context import (  # noqa: E402
    CertifiedGold,
    TrainingContext,
    certified_gold,
    classify_gold_rejections,
    pack_training_context,
)

COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Fixture certification bundle (over the seeded warehouse's tables) ─────

BUNDLE_VERSION = "2026.12.01-trajectory-fixture"
FACT_TABLE = "main_core.fact_attendance"
# In the seeded warehouse but NOT in the fixture bundle: a gold over it
# is pure coverage (unauthorized_table) for a matched question.
OUTSIDE_TABLE = "main_core.fact_discipline"
METRIC_ID = "metric.attendance_absence_rate"
K_MIN = 5

FIXTURE_YAML = f"""\
version: {BUNDLE_VERSION}

datasets:
  - name: {FACT_TABLE}
    alias: att
    grain: student_year
    columns:
      - name: student_id_hash
        type: VARCHAR
        role: key
        pii: hashed
        select_ok: false
      - name: school_id
        type: VARCHAR
        role: key
        select_ok: true
        anchors: [SCH1, SCH2, SCH3, SCH4, SCH5, SCH6]
      - name: academic_year
        type: VARCHAR
        role: dim
        select_ok: true
        anchors: ["2021-2022", "2022-2023", "2023-2024", "2024-2025"]
      - name: days_absent
        type: HUGEINT
        role: measure
        select_ok: true
      - name: absence_rate
        type: DOUBLE
        role: measure
        select_ok: true

metrics:
  - id: {METRIC_ID}
    label: Absence Rate
    synonyms:
      - absence rate
      - absenteeism
    sql_expr: "AVG(absence_rate)"
    required_tables:
      - {FACT_TABLE}
    required_filters:
      - "academic_year = '2023-2024'"
    unit: rate_0_1
    requires_k_suppression: true
"""

# Matches the fixture concept via the "absence" + "rate" FTS tokens.
CONCEPT_QUESTION = "What is the average absence rate by school in 2023-2024?"
# Shares no FTS token with the concept's label/synonyms -> fallback.
FALLBACK_QUESTION = "Show average GPA by course in 2023-2024."

# A concept whose required filter matches no seeded row (execution gate).
EMPTY_FILTER_YAML = FIXTURE_YAML.replace(
    "academic_year = '2023-2024'", "academic_year = '2099-2100'"
)

# Guard-clean certified shape: eligibility filter + k-suppression HAVING.
CLEAN_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 "
    "ORDER BY school_id"
)
# The h28 class: the faithful answer to the question as asked, missing
# the concept's eligibility filter and k-suppression HAVING — plus an
# existing predicate the repair must preserve.
H28_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE school_id = 'SCH1' "
    "GROUP BY school_id ORDER BY school_id"
)
# A restricted/hashed column projected directly (guard repair hint:
# aggregate it instead).
RESTRICTED_GOLD = (
    "SELECT school_id, student_id_hash AS sid "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5"
)
# A faithful gold over a table the bundle does not curate.
COVERAGE_GOLD = f"SELECT incident_type, COUNT(*) AS n FROM {OUTSIDE_TABLE} GROUP BY incident_type"


def _load_compiler():
    """Import scripts/compile_ontology.py by path (it is not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _compile_text(tmp_path: Path, yaml_text: str, stem: str = "fixture") -> str:
    """Write yaml_text and compile it into a bundle db under tmp_path."""
    compiler = _load_compiler()
    yaml_path = tmp_path / f"{stem}.yaml"
    yaml_path.write_text(yaml_text, encoding="utf-8")
    db_out = tmp_path / f"{stem}.db"
    compiler.compile_bundle(yaml_path, tmp_path / f"{stem}.json", db_out, version=BUNDLE_VERSION)
    return str(db_out)


@pytest.fixture()
def pack(tmp_path):
    """OntologyPack over the fixture bundle compiled into tmp_path."""
    return OntologyPack(_compile_text(tmp_path, FIXTURE_YAML))


@pytest.fixture(scope="module")
def seeded_conn():
    """The seeded in-memory K-12 warehouse (test_ontology_integration.py pattern).

    Module-scoped: seeding all 20 tables takes ~3s and certified_gold
    only ever executes read-only SELECTs against it.
    """
    conn = duckdb.connect(":memory:")
    seed_all_warehouses(conn)
    yield conn
    conn.close()


@pytest.fixture()
def matched_ctx(pack):
    """The matched-stratum TrainingContext for the concept question."""
    return pack_training_context(CONCEPT_QUESTION, pack, load_unified_schema())


# ── classify_gold_rejections (the pinned kind sets) ──────────────────────


def test_classify_semantic_kinds():
    """Any of the three semantic kinds classifies the gold as semantic."""
    for kind in (
        "missing_required_filter",
        "missing_k_anonymity_suppression",
        "restricted_column_projection",
    ):
        assert classify_gold_rejections([kind]) == "semantic", kind


def test_classify_pinned_pairs():
    """The brief's four pinned assertions, verbatim."""
    assert classify_gold_rejections(["missing_k_anonymity_suppression"]) == "semantic"
    assert classify_gold_rejections(["unauthorized_table"]) == "coverage"
    assert classify_gold_rejections([]) == "clean"
    assert classify_gold_rejections(["unauthorized_table", "missing_required_filter"]) == "semantic"


def test_classify_coverage_requires_only_unauthorized_table():
    """Coverage is the PURE coverage shape: coverage + a non-semantic kind
    falls through to the pinned rule's "clean" arm (the classification is
    verbatim from the brief — semantic if any of the three, coverage if
    ONLY unauthorized_table, clean otherwise)."""
    assert classify_gold_rejections(["wildcard_projection_blocked"]) == "clean"
    assert (
        classify_gold_rejections(["unauthorized_table", "wildcard_projection_blocked"]) == "clean"
    )


# ── pack_training_context (inference-parity routing) ─────────────────────


def test_pack_training_context_matched_stratum(pack):
    """A concept-matching question trains on the certified card: the
    packer's prompt_block under stratum="matched", concept ids carried
    along, no fallback reason."""
    schema = load_unified_schema()

    ctx = pack_training_context(CONCEPT_QUESTION, pack, schema)

    assert isinstance(ctx, TrainingContext)
    assert ctx.stratum == "matched"
    assert ctx.matched_concepts == [METRIC_ID]
    assert ctx.fallback_reason is None
    # The block is byte-identical to what the inference loop's treatment
    # arm would pack for the same question.
    packed = pack.pack_for_query(
        CONCEPT_QUESTION, pruned_tables=list(select_top_k_tables(CONCEPT_QUESTION, schema, k=5))
    )
    assert ctx.system_block == packed.prompt_block
    assert ctx.system_block.startswith("[METRICS]")
    assert "REQUIRED FILTER: academic_year = '2023-2024'" in ctx.system_block


def test_pack_training_context_fallback_stratum(pack):
    """A no-concept-match question trains on the BM25-pruned DDL exactly as
    generate_two_hop_turn builds it (the same pruner pair, the same
    k_tables) — never the packer's card, never the distractor variant."""
    schema = load_unified_schema()

    ctx = pack_training_context(FALLBACK_QUESTION, pack, schema)

    assert ctx.stratum == "fallback"
    assert ctx.matched_concepts == []
    assert ctx.fallback_reason == "no_concept_match"
    expected_block = format_pruned_ddl(select_top_k_tables(FALLBACK_QUESTION, schema, k=5))
    assert ctx.system_block == expected_block
    assert ctx.system_block.startswith("AVAILABLE WAREHOUSE TABLES (TOP-K PRUNED):")
    # The BM25 pruner actually surfaced the GPA table the question needs.
    assert "fact_academic_records" in ctx.system_block


def test_pack_training_context_k_tables_forwarded(pack):
    """k_tables reaches the pruner: k=2 keeps a strictly smaller DDL."""
    schema = load_unified_schema()

    ctx = pack_training_context(FALLBACK_QUESTION, pack, schema, k_tables=2)

    expected_block = format_pruned_ddl(select_top_k_tables(FALLBACK_QUESTION, schema, k=2))
    assert ctx.stratum == "fallback"
    assert ctx.system_block == expected_block
    wide = pack_training_context(FALLBACK_QUESTION, pack, schema, k_tables=5)
    assert len(wide.system_block.splitlines()) > len(ctx.system_block.splitlines())


# ── certified_gold (the certified-shape gold rule) ─────────────────────────


def test_certified_gold_clean_matched_gold(pack, seeded_conn, matched_ctx):
    """A matched gold already in the certified shape trains on as-is:
    disposition="clean", SQL byte-identical, nothing fixed."""
    gold = certified_gold(CONCEPT_QUESTION, CLEAN_GOLD, pack, matched_ctx, seeded_conn)

    assert isinstance(gold, CertifiedGold)
    assert gold.disposition == "clean"
    assert gold.sql == CLEAN_GOLD
    assert gold.fixed_kinds == []


def test_certified_gold_repairs_h28_class(pack, seeded_conn, matched_ctx):
    """The December h28 class: the faithful gold missing the eligibility
    filter and the k-suppression HAVING gets deterministic sqlglot surgery —
    the filter ANDed in after the existing predicate, the HAVING directly
    after GROUP BY before ORDER BY — and the repaired SQL is provably
    guard-clean and executable with rows > 0 on the seeded warehouse."""
    gold = certified_gold(CONCEPT_QUESTION, H28_GOLD, pack, matched_ctx, seeded_conn)

    assert gold.disposition == "repaired"
    assert gold.fixed_kinds == ["missing_required_filter", "missing_k_anonymity_suppression"]
    # required filter as a WHERE conjunct, existing predicate preserved
    assert "WHERE school_id = 'SCH1' AND academic_year = '2023-2024'" in gold.sql
    # the k-suppression HAVING directly after GROUP BY (the v2 hint's
    # worked shape), before ORDER BY
    assert "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5" in gold.sql
    upper = gold.sql.upper()
    assert upper.index("GROUP BY") < upper.index("HAVING") < upper.index("ORDER BY")
    # provably the certified shape: the pre-tool guard passes the repair
    packed = pack.pack_for_query(CONCEPT_QUESTION)
    assert validate_hop1_sql(gold.sql, packed).is_valid
    # and it executes with rows > 0 on the seeded warehouse
    assert len(seeded_conn.execute(gold.sql).fetchall()) > 0


def test_certified_gold_repairs_restricted_projection(pack, seeded_conn, matched_ctx):
    """A restricted/hashed column projected directly becomes its aggregate
    (the guard's own repair-hint semantics), alias preserved."""
    gold = certified_gold(CONCEPT_QUESTION, RESTRICTED_GOLD, pack, matched_ctx, seeded_conn)

    assert gold.disposition == "repaired"
    assert gold.fixed_kinds == ["restricted_column_projection"]
    assert "COUNT(DISTINCT student_id_hash) AS sid" in gold.sql
    assert validate_hop1_sql(gold.sql, pack.pack_for_query(CONCEPT_QUESTION)).is_valid
    assert len(seeded_conn.execute(gold.sql).fetchall()) > 0


def test_certified_gold_repairs_cte_wrapped_gold(pack, seeded_conn, matched_ctx):
    """A CTE-wrapped gold repairs where the cohort guard actually binds:
    the HAVING lands in the CTE body that reads the fact table (carrying
    the hashed key), not the outer select over the CTE name — and the
    filter joins the CTE body's existing predicate."""
    cte_gold = (
        "WITH per_school AS (SELECT school_id, COUNT(DISTINCT student_id_hash) AS n "
        f"FROM {FACT_TABLE} WHERE school_id = 'SCH1' GROUP BY school_id) "
        "SELECT school_id, SUM(n) AS total FROM per_school GROUP BY school_id"
    )

    gold = certified_gold(CONCEPT_QUESTION, cte_gold, pack, matched_ctx, seeded_conn)

    assert gold.disposition == "repaired"
    assert gold.fixed_kinds == ["missing_required_filter", "missing_k_anonymity_suppression"]
    # both repairs land in the CTE body, existing predicate preserved
    assert "WHERE school_id = 'SCH1' AND academic_year = '2023-2024'" in gold.sql
    assert "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5" in gold.sql
    assert validate_hop1_sql(gold.sql, pack.pack_for_query(CONCEPT_QUESTION)).is_valid
    assert len(seeded_conn.execute(gold.sql).fetchall()) > 0


def test_certified_gold_pure_coverage_restratifies(pack, seeded_conn, matched_ctx):
    """A matched question whose gold lives on tables outside the bundle
    (pure unauthorized_table) re-stratifies to fallback; the faithful gold
    rides along untouched."""
    gold = certified_gold(CONCEPT_QUESTION, COVERAGE_GOLD, pack, matched_ctx, seeded_conn)

    assert gold.disposition == "fallback_restratified"
    assert gold.sql == COVERAGE_GOLD
    assert gold.fixed_kinds == []


def test_certified_gold_unrepairable_mix_never_emits_guard_dirty_gold(
    pack, seeded_conn, matched_ctx
):
    """A gold over a bundle table AND an outside table: the repair can add
    the filter and the HAVING but never authorize the outside table, so the
    repaired SQL would still fail the guard — the question re-stratifies
    instead (never a guard-dirty matched gold)."""
    mixed_gold = (
        f"SELECT d.incident_type, COUNT(*) AS n FROM {OUTSIDE_TABLE} d "
        f"JOIN {FACT_TABLE} a ON d.student_id_hash = a.student_id_hash "
        "GROUP BY d.incident_type"
    )

    gold = certified_gold(CONCEPT_QUESTION, mixed_gold, pack, matched_ctx, seeded_conn)

    assert gold.disposition == "fallback_restratified"
    assert gold.sql == mixed_gold
    assert gold.fixed_kinds == []


def test_certified_gold_zero_row_repair_restratifies(tmp_path, seeded_conn):
    """A repair that executes to 0 rows is not a trainable gold: the rows > 0
    gate re-stratifies the question (a concept whose required filter matches
    no seeded row)."""
    empty_pack = OntologyPack(_compile_text(tmp_path, EMPTY_FILTER_YAML, "empty"))
    ctx = pack_training_context(CONCEPT_QUESTION, empty_pack, load_unified_schema())
    assert ctx.stratum == "matched"  # the filter swap does not touch FTS text

    gold = certified_gold(CONCEPT_QUESTION, H28_GOLD, empty_pack, ctx, seeded_conn)

    assert gold.disposition == "fallback_restratified"
    assert gold.sql == H28_GOLD
    assert gold.fixed_kinds == []


def test_certified_gold_fallback_stratum_certifies_as_is(pack, seeded_conn):
    """A fallback question has no matched concepts, so no certified demands
    apply: its faithful gold certifies clean and untouched (the inference
    guard runs against the BM25 allowlist, not the bundle)."""
    ctx = pack_training_context(FALLBACK_QUESTION, pack, load_unified_schema())
    gpa_gold = (
        "SELECT course_id, ROUND(AVG(gpa_points), 2) AS avg_gpa "
        "FROM main_core.fact_academic_records WHERE school_year = '2023-2024' "
        "GROUP BY course_id"
    )

    gold = certified_gold(FALLBACK_QUESTION, gpa_gold, pack, ctx, seeded_conn)

    assert gold.disposition == "clean"
    assert gold.sql == gpa_gold
    assert gold.fixed_kinds == []
