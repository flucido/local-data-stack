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

  - Task 7's routing integration: training/modal_generate.py builds
    every A–C system block through pack_training_context, so a
    generated trajectory's system block IS the packed context (the
    packer's certified card on a matched question, the BM25-pruned DDL
    on a fallback) with the stratum AND certified-gold disposition
    recorded in its metadata (the certified-shape gold rule: matched
    golds certify against their own packed context — clean golds emit
    as-is, repaired golds carry the repaired SQL with the summary
    recomputed from its real execution, and a gold that cannot certify
    re-stratifies to the fallback path on its faithful gold); the
    question pool composes to MATCHED_FRACTION = 2/3 counting
    post-re-stratification strata, and the Modal image mounts schema/
    so the shipped bundle reaches the container. The bundle under test
    is compiled from the committed schema/ossie_cde_indicators.yaml
    into tmp_path — the gitignored on-disk ontology_bundle.db is never
    touched, so a fresh clone passes.

Hermetic: the fixture certification YAML is compiled into tmp_path via
Task 1's compile_bundle (test_ontology_pack.py pattern) over the SEEDED
in-memory warehouse's main_core.fact_attendance
(test_ontology_integration.py pattern) — data/ is never touched and no
model is loaded. The Task 7 section likewise compiles its bundle from
the committed schema/ossie_cde_indicators.yaml and imports the Modal
entry script with the modal SDK stubbed: no deploy-shaped code runs
here.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from collections import Counter
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(NL_QUERY_DIR) not in sys.path:
    sys.path.insert(0, str(NL_QUERY_DIR))

from data_engine import compute_result_summary  # noqa: E402
from ontology_guards import validate_hop1_sql  # noqa: E402
from ontology_pack import OntologyPack  # noqa: E402
from prompts import TWO_HOP_SYSTEM_PROMPT  # noqa: E402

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

# ── modal_generate import (the A–C generator Task 7's section tests) ─────
#
# training/modal_generate.py is a Modal entry script — `import modal` sits
# at its module top — and this test environment deliberately installs no
# modal SDK (nothing deploy-shaped runs under pytest). The stub below
# keeps the app/volume/image plumbing inert and records add_local_dir
# mounts, so the image-mount contract — the compiled bundle shipping into
# the container — stays assertable without a deploy.


def _install_modal_stub() -> None:
    """Put an inert modal SDK stand-in into sys.modules (idempotent)."""
    if "modal" in sys.modules:
        return
    stub = types.ModuleType("modal")

    class _StubApp:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def function(self, *args, **kwargs):
            return lambda fn: fn  # the undecorated function stays importable

    class _StubImage:
        def __init__(self) -> None:
            self.added_dirs: list[tuple[str, str | None]] = []

        def pip_install(self, *args, **kwargs):
            return self

        def add_local_dir(self, local_path, remote_path=None, *args, **kwargs):
            self.added_dirs.append((str(local_path), remote_path))
            return self

    class _ImageFactory:
        @staticmethod
        def debian_slim(*args, **kwargs):
            return _StubImage()

    class _StubVolume:
        @staticmethod
        def from_name(*args, **kwargs):
            return None

    class _StubSecret:
        @staticmethod
        def from_name(*args, **kwargs):
            return None

    stub.App = _StubApp
    stub.Image = _ImageFactory
    stub.Volume = _StubVolume
    stub.Secret = _StubSecret
    sys.modules["modal"] = stub


_install_modal_stub()
from training import modal_generate  # noqa: E402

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


# ── Task 7: A–C trajectories on the packed context (modal_generate) ───────
#
# The generator's system-block construction goes through
# pack_training_context: matched questions train on the packer's
# certified card, fallback questions on the BM25-pruned DDL the two-hop
# loop builds at inference (never the gold-peeking distractor variant),
# each emitted trajectory's metadata carries its stratum AND the
# certified-gold disposition, and the question pool composes to
# MATCHED_FRACTION = 2/3 counting POST-re-stratification strata.
#
# Provenance: the bundle under test is compiled from the committed
# schema/ossie_cde_indicators.yaml into tmp_path (test_ontology_pack.py's
# compile_bundle pattern) — the gitignored on-disk ontology_bundle.db is
# never touched, so a fresh clone passes.

COMMITTED_ONTOLOGY_YAML = REPO_ROOT / "schema" / "ossie_cde_indicators.yaml"

# The deterministic 3-question clean-path pool. Crafted so the seed-42
# pool yields one trajectory per split regardless of shuffle order: the
# perturbable question (ca_chronic_absent_rate_pct -> a real DuckDB
# BinderError) fills Split B, the non-perturbable follow-up-able question
# fills Split C, and the neither-perturbable-nor-follow-up-able fallback
# lands in Split A. Both matched questions hit the bundle's
# chronic-absenteeism concepts (>= 2 distinct FTS token overlaps) with
# guard-clean golds over the curated mart; the GPA question shares no
# concept tokens.
MATCHED_QUESTION_B = (
    "Which schools report the highest chronic absenteeism rates for all students in 2023-24?"
)
MATCHED_SQL_B = (
    "SELECT school_name, ca_chronic_absent_rate_pct "
    "FROM main_analytics.mart_cde_school_accountability "
    "WHERE academic_year = '2023-24' AND reporting_category = 'TA' AND aggregate_level = 'S' "
    "ORDER BY ca_chronic_absent_rate_pct DESC"
)
MATCHED_QUESTION_C = "Compare chronic absence counts by county in 2023-24."
MATCHED_SQL_C = (
    "SELECT county_name, SUM(ca_chronic_absent_count) AS total_chronic_absent "
    "FROM main_analytics.mart_cde_school_accountability "
    "WHERE academic_year = '2023-24' AND aggregate_level = 'S' "
    "GROUP BY county_name ORDER BY total_chronic_absent DESC"
)
FALLBACK_QUESTION_A = "What is the average GPA for each school?"
FALLBACK_SQL_A = "SELECT school_id, avg_gpa FROM main_analytics.school_summary"

# The certified-gold variant fixtures:
# - REPAIRED is the h28 class over main_core.fact_attendance: the faithful
#   scalar count answers the question as asked but misses the
#   student-level concept's eligibility filter (days_enrolled >= 31) and
#   k-suppression HAVING, so certified_gold repairs both kinds. A scalar
#   count (no GROUP BY) keeps the repaired shape executable on the
#   seeded warehouse: the all-schools chronic cohort is 18 >= k_min 5,
#   while per-school cohorts are only 3 and would suppress to zero rows.
REPAIRED_QUESTION = "How many students were chronically absent in 2023-2024?"
REPAIRED_FAITHFUL_SQL = (
    "SELECT COUNT(DISTINCT student_id_hash) AS chronically_absent_count "
    "FROM main_core.fact_attendance WHERE academic_year = '2023-2024' "
    "AND days_absent * 1.0 / NULLIF(days_enrolled, 0) >= 0.10"
)
# - RESTRATIFIED matches the chronic-absenteeism concepts, but its
#   faithful gold reads main_analytics.v_chronic_absenteeism_risk — a
#   table the committed bundle does not curate — so the gold is pure
#   coverage (unauthorized_table) and the question trains in the
#   fallback stratum on its faithful gold. The ORDER BY keeps the
#   group order deterministic (a bare GROUP BY's row order is not
#   stable across connections, and the tool summary is byte-compared
#   in-test); it also makes the question follow-up-able, so the
#   coverage trajectory fills Split C.
RESTRATIFIED_QUESTION = "Show chronic absenteeism warning buckets by cohort across schools."
RESTRATIFIED_FAITHFUL_SQL = (
    "SELECT risk_level, COUNT(*) AS student_count, "
    "ROUND(AVG(chronic_absenteeism_risk_score), 2) AS avg_risk_score "
    "FROM main_analytics.v_chronic_absenteeism_risk GROUP BY risk_level ORDER BY risk_level"
)

# Verified against the committed YAML's compiled bundle: every question
# in the first list classifies matched (guard-clean over the curated
# mart — its concepts carry no required filters and no k-suppression,
# so any matched question pairs with the clean gold below), every one in
# the second fallback, and the two restratified questions match concepts
# while reading an uncurated table. The compose tests never execute
# these golds (the clean and coverage paths run the guard alone).
MATCHED_POOL_QUESTIONS = [
    "Which schools report the highest chronic absenteeism rates for all students in 2023-24?",
    "Compare chronic absence counts by county in 2023-24.",
    "How does the chronic absenteeism rate vary across districts in 2022-23?",
    "Show suspension rates for each reporting category in 2023-24.",
    "Which schools had the most students suspended in 2023-24?",
    "What was the chronic absenteeism rate for homeless students in 2023-24?",
    "Compare chronic absence counts between elementary and high schools in 2021-22.",
    "How did suspension rates change across counties in 2024-25?",
    "Show the out-of-school suspension rate by school for 2023-24.",
    "Rank districts by chronic absenteeism rate in 2023-24.",
]
FALLBACK_POOL_QUESTIONS = [
    "What is the average GPA for each school?",
    "Show free meal eligibility percentages by school in 2023-24.",
    "Compare expulsion rates across districts in 2023-24.",
    "How many physical restraints were reported by county in 2023-24?",
    "Which courses have the lowest passing rates in 2023-2024?",
    "Show enrollment counts by grade level for 2023-2024.",
    "What is the average GPA by grade level in 2023-2024?",
    "Compare FRPM eligibility across schools in 2024-25.",
    "Which teachers have the most course sections in 2023-2024?",
]
RESTRATIFIED_POOL_QUESTIONS = [
    RESTRATIFIED_QUESTION,
    "Show chronic absence warning counts across all schools.",
]
MATCHED_CLEAN_POOL_SQL = (
    "SELECT school_name, ca_chronic_absent_rate_pct "
    "FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '2023-24'"
)


@pytest.fixture(scope="module")
def compiled_bundle(tmp_path_factory):
    """Compile the COMMITTED ontology YAML into a tmp bundle (the same
    compile_bundle test_ontology_pack.py uses)."""
    out = tmp_path_factory.mktemp("task7_bundle")
    compiler = _load_compiler()
    compiler.compile_bundle(
        COMMITTED_ONTOLOGY_YAML,
        out / "ontology_bundle.json",
        out / "ontology_bundle.db",
    )
    return out / "ontology_bundle.json"


@pytest.fixture(scope="module")
def bundle_pack(compiled_bundle):
    """OntologyPack over the tmp-compiled bundle, via the generator's own
    loader (the .db sibling convention eval.py's --ontology-bundle
    uses)."""
    return modal_generate.load_ontology_pack(compiled_bundle)


def test_bundle_fixture_compiles_from_committed_yaml(compiled_bundle):
    """Provenance receipt: the Task 7 bundle compiles from the committed
    YAML alone — no gitignored .db — carrying the certified concepts the
    routing fixtures rely on (the student-level companions' demands drive
    the repaired/restratified cases)."""
    bundle = json.loads(compiled_bundle.read_text(encoding="utf-8"))

    assert bundle["bundle_version"] == "2026.12.01-ossie-cde"
    assert len(bundle["concepts"]) == 6
    assert {
        "metric.chronic_absenteeism_student_level",
        "metric.discipline_incidents_student_level",
    } <= {c["id"] for c in bundle["concepts"]}
    assert "main_core.fact_attendance" in bundle["tables"]
    assert "main_analytics.v_chronic_absenteeism_risk" not in bundle["tables"]


@pytest.fixture()
def packed_pool_jsonl(tmp_path):
    """The deterministic 3-question clean-path pool as a pairs jsonl."""
    lines = [
        {"question": MATCHED_QUESTION_B, "sql": MATCHED_SQL_B},
        {"question": MATCHED_QUESTION_C, "sql": MATCHED_SQL_C},
        {"question": FALLBACK_QUESTION_A, "sql": FALLBACK_SQL_A},
    ]
    path = tmp_path / "packed_pool.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture()
def certified_pool_jsonl(tmp_path):
    """The deterministic 2-question certified-gold pool as a pairs jsonl:
    the repairable h28 question and the pure-coverage question."""
    lines = [
        {"question": REPAIRED_QUESTION, "sql": REPAIRED_FAITHFUL_SQL},
        {"question": RESTRATIFIED_QUESTION, "sql": RESTRATIFIED_FAITHFUL_SQL},
    ]
    path = tmp_path / "certified_pool.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    return path


def _pool_candidate(question: str, sql: str) -> dict[str, str]:
    """One composer candidate in the generator's pool-item shape."""
    return {"question": question, "sql": sql, "domain": "k12"}


def test_missing_bundle_fails_fast(tmp_path):
    """A missing bundle is a loud failure — the generator must never
    silently degrade matched questions to bare-DDL contexts."""
    with pytest.raises(FileNotFoundError):
        modal_generate.load_ontology_pack(tmp_path / "missing_bundle.json")


def test_build_verified_trajectories_fails_fast_on_missing_bundle(tmp_path):
    """The generator refuses to run without the bundle, before any
    warehouse seeding."""
    with pytest.raises(FileNotFoundError):
        modal_generate.build_verified_trajectories(
            target_total=1,
            k12_pairs_path=tmp_path / "absent_pairs.jsonl",
            ontology_bundle=tmp_path / "missing_bundle.json",
        )


def test_modal_image_mounts_the_schema_bundle():
    """The compiled bundle ships into the Modal container: schema/ joins
    training/ and nl_query/ in the image's local-dir mounts and lands at
    /root/project/schema, so the --ontology-bundle default
    (PROJECT_ROOT/schema/ontology_bundle.json) resolves in-container —
    the JSON and its .db sibling travel together."""
    mounts = modal_generate.datagen_image.added_dirs
    assert (str(REPO_ROOT / "schema"), "/root/project/schema") in mounts
    assert any(local == str(REPO_ROOT / "training") for local, _ in mounts)
    assert any(local == str(REPO_ROOT / "nl_query") for local, _ in mounts)


def test_compose_training_pool_routes_two_thirds_matched(bundle_pack, seeded_conn):
    """MATCHED_FRACTION = 2/3 counted POST-re-stratification: with both
    strata in supply the admitted pool is exactly round(2/3 * target)
    matched — and a matched question whose gold re-stratifies consumes a
    FALLBACK slot (stratum=fallback, faithful gold standing)."""
    assert modal_generate.MATCHED_FRACTION == 2 / 3
    candidates = [_pool_candidate(q, MATCHED_CLEAN_POOL_SQL) for q in MATCHED_POOL_QUESTIONS]
    candidates = (
        [_pool_candidate(RESTRATIFIED_POOL_QUESTIONS[0], RESTRATIFIED_FAITHFUL_SQL)]
        + candidates
        + [_pool_candidate(q, FALLBACK_SQL_A) for q in FALLBACK_POOL_QUESTIONS]
    )

    pool = modal_generate.compose_training_pool(
        candidates=candidates,
        pack=bundle_pack,
        schema=load_unified_schema(),
        conn=seeded_conn,
        target_total=12,
    )

    counts = Counter(item["stratum"] for item in pool)
    assert len(pool) == 12
    assert counts["matched"] == 8  # round(12 * MATCHED_FRACTION)
    assert counts["fallback"] == 4
    restratified = [item for item in pool if item["disposition"] == "fallback_restratified"]
    assert len(restratified) == 1  # the head candidate, in a fallback slot
    assert restratified[0]["stratum"] == "fallback"
    assert all("stratum" in item and "disposition" in item for item in pool)


def test_compose_training_pool_tops_up_when_matched_supply_is_short(bundle_pack, seeded_conn):
    """A matched quota the supply cannot meet is topped up from the
    fallback side — re-stratified questions count on that side from the
    start, so the pool still lands at the target size."""
    candidates = (
        [_pool_candidate(q, RESTRATIFIED_FAITHFUL_SQL) for q in RESTRATIFIED_POOL_QUESTIONS]
        + [_pool_candidate(q, MATCHED_CLEAN_POOL_SQL) for q in MATCHED_POOL_QUESTIONS[:2]]
        + [_pool_candidate(q, FALLBACK_SQL_A) for q in FALLBACK_POOL_QUESTIONS]
    )

    pool = modal_generate.compose_training_pool(
        candidates=candidates,
        pack=bundle_pack,
        schema=load_unified_schema(),
        conn=seeded_conn,
        target_total=6,
    )

    counts = Counter(item["stratum"] for item in pool)
    assert len(pool) == 6
    assert counts["matched"] == 2
    assert counts["fallback"] == 4
    assert Counter(item["disposition"] for item in pool)["fallback_restratified"] == 2


def test_compose_training_pool_tops_up_when_fallback_supply_is_short(bundle_pack, seeded_conn):
    """The mirror case: a fallback quota the supply cannot meet is filled
    from the matched leftovers."""
    candidates = [_pool_candidate(q, MATCHED_CLEAN_POOL_SQL) for q in MATCHED_POOL_QUESTIONS] + [
        _pool_candidate(FALLBACK_POOL_QUESTIONS[0], FALLBACK_SQL_A)
    ]

    pool = modal_generate.compose_training_pool(
        candidates=candidates,
        pack=bundle_pack,
        schema=load_unified_schema(),
        conn=seeded_conn,
        target_total=6,
    )

    counts = Counter(item["stratum"] for item in pool)
    assert len(pool) == 6
    assert counts["matched"] == 5
    assert counts["fallback"] == 1


def test_splits_a_c_train_on_the_packed_context(
    packed_pool_jsonl, compiled_bundle, bundle_pack, monkeypatch
):
    """The clean-path routing integration: every emitted A–C trajectory's
    system block IS pack_training_context(question, ...).system_block —
    the packer's certified card on a matched question, the BM25-pruned
    DDL on a no-concept-match — with the stratum and disposition recorded
    in its metadata, and the deterministic pool yields one trajectory
    per split.

    The extra-pairs generator is monkeypatched away so the candidate
    pool is exactly the jsonl's three questions — the pool composer and
    the split machinery both run for real on that pool."""
    monkeypatch.setattr(modal_generate, "generate_extra_k12_pairs", lambda: [])

    trajectories = modal_generate.build_verified_trajectories(
        target_total=7,
        k12_pairs_path=str(packed_pool_jsonl),
        ontology_bundle=str(compiled_bundle),
        seed=42,
    )

    assert len(trajectories) == 3
    by_split = {traj["split"]: traj for traj in trajectories}
    assert set(by_split) == {"A_golden_two_hop", "B_self_healing", "C_multi_turn"}

    schema = load_unified_schema()
    for traj in trajectories:
        ctx = pack_training_context(traj["question"], bundle_pack, schema)
        # the stratum and the clean disposition ride in the metadata
        assert traj["stratum"] == ctx.stratum
        assert traj["disposition"] == "clean"
        # the system block is the packed context, byte-identical to the
        # inference composition (TWO_HOP_SYSTEM_PROMPT + the packed block)
        packed_system = f"{TWO_HOP_SYSTEM_PROMPT}\n\n{ctx.system_block}"
        assert traj["messages"][0]["content"] == packed_system
        assert traj["text"].startswith(f"<|im_start|>system\n{packed_system}<|im_end|>\n")

    # Both routing cases on real emissions: 2 matched card contexts, 1
    # fallback DDL context.
    matched = [traj for traj in trajectories if traj["stratum"] == "matched"]
    fallback = [traj for traj in trajectories if traj["stratum"] == "fallback"]
    assert len(matched) == 2
    assert len(fallback) == 1
    assert all("[METRICS]" in traj["messages"][0]["content"] for traj in matched)
    assert "[METRICS]" not in fallback[0]["messages"][0]["content"]
    assert "AVAILABLE WAREHOUSE TABLES (TOP-K PRUNED):" in fallback[0]["messages"][0]["content"]

    # The split machinery is untouched and each split carries its stratum:
    # B (self-healing) and C (multi-turn) train on the matched card, A
    # (golden) on the fallback DDL.
    assert by_split["B_self_healing"]["stratum"] == "matched"
    assert by_split["C_multi_turn"]["stratum"] == "matched"
    assert by_split["A_golden_two_hop"]["stratum"] == "fallback"


def test_splits_a_c_emit_certified_gold_variants(
    certified_pool_jsonl, compiled_bundle, bundle_pack, seeded_conn, monkeypatch
):
    """The certified-shape gold rule at emission. A matched question whose
    faithful gold repairs (the h28 class) trains on the REPAIRED SQL:
    its gold turns carry it, the result summary is recomputed from the
    repaired SQL's real execution, and Split B's violating turn is a
    perturbation OF THE REPAIRED gold. A matched question whose gold is
    pure coverage re-stratifies to the fallback path — the BM25-pruned
    DDL context (pack_training_context's fallback arm), the faithful gold
    standing, metadata recording stratum=fallback +
    disposition=fallback_restratified."""
    monkeypatch.setattr(modal_generate, "generate_extra_k12_pairs", lambda: [])

    trajectories = modal_generate.build_verified_trajectories(
        target_total=7,
        k12_pairs_path=str(certified_pool_jsonl),
        ontology_bundle=str(compiled_bundle),
        seed=42,
    )

    # The seed-42 pool routes deterministically: the repairable question
    # is perturbable (the repaired shape's k-suppression column) so it
    # fills Split B; the coverage question is follow-up-able (ORDER BY
    # without LIMIT) so it fills Split C.
    assert len(trajectories) == 2
    by_split = {traj["split"]: traj for traj in trajectories}
    assert set(by_split) == {"B_self_healing", "C_multi_turn"}

    # ── disposition="repaired": Split B on the repaired gold ──────────
    repaired_traj = by_split["B_self_healing"]
    assert repaired_traj["question"] == REPAIRED_QUESTION
    assert repaired_traj["stratum"] == "matched"
    assert repaired_traj["disposition"] == "repaired"

    schema = load_unified_schema()
    ctx = pack_training_context(REPAIRED_QUESTION, bundle_pack, schema)
    expected_gold = certified_gold(
        REPAIRED_QUESTION, REPAIRED_FAITHFUL_SQL, bundle_pack, ctx, seeded_conn
    )
    assert expected_gold.disposition == "repaired"  # the fixture's premise
    expected_clean = compute_result_summary(seeded_conn, expected_gold.sql, "probe_repaired")[0]
    # the gold turns carry the REPAIRED SQL, never the faithful one
    assert repaired_traj["gold_sql"] == expected_clean
    assert "days_enrolled >= 31" in repaired_traj["gold_sql"]
    assert "HAVING COUNT(DISTINCT student_id_hash) >= 5" in repaired_traj["gold_sql"]
    corrected_call = json.loads(repaired_traj["messages"][4]["content"])
    assert corrected_call["arguments"]["sql"] == expected_clean
    # Split B's violating turn derives from the REPAIRED gold (the
    # perturbation hits the repaired shape's cohort column, and the
    # repaired eligibility filter rides along)
    violating_sql = json.loads(repaired_traj["messages"][2]["content"])["arguments"]["sql"]
    assert "days_enrolled >= 31" in violating_sql
    assert "COUNT(DISTINCT student_id) AS" in violating_sql
    # the result-summary tool turn is the repaired execution's real result
    tool_summary = json.loads(repaired_traj["messages"][5]["content"])
    _, _, expected_summary = compute_result_summary(
        seeded_conn, expected_gold.sql, tool_summary["query_id"]
    )
    assert tool_summary == expected_summary
    # matched system block: the certified card carries the concept demands
    assert "[METRICS]" in repaired_traj["messages"][0]["content"]
    assert "REQUIRED FILTER: days_enrolled >= 31" in repaired_traj["messages"][0]["content"]

    # ── disposition="fallback_restratified": Split C, fallback path ────
    restrat_traj = by_split["C_multi_turn"]
    assert restrat_traj["question"] == RESTRATIFIED_QUESTION
    assert restrat_traj["stratum"] == "fallback"
    assert restrat_traj["disposition"] == "fallback_restratified"
    # the fallback context is the BM25-pruned DDL the inference loop
    # builds (pack_training_context's fallback arm, byte-identical)
    fallback_block = format_pruned_ddl(select_top_k_tables(RESTRATIFIED_QUESTION, schema, k=5))
    assert restrat_traj["messages"][0]["content"] == f"{TWO_HOP_SYSTEM_PROMPT}\n\n{fallback_block}"
    assert "[METRICS]" not in restrat_traj["messages"][0]["content"]
    # the faithful gold stands, unrepaired and unreplaced
    faithful_clean = compute_result_summary(
        seeded_conn, RESTRATIFIED_FAITHFUL_SQL, "probe_restratified"
    )[0]
    assert restrat_traj["gold_sql"] == faithful_clean
    gold_call = json.loads(restrat_traj["messages"][2]["content"])
    assert gold_call["arguments"]["sql"] == faithful_clean
    tool_summary = json.loads(restrat_traj["messages"][3]["content"])
    _, _, expected_summary = compute_result_summary(
        seeded_conn, RESTRATIFIED_FAITHFUL_SQL, tool_summary["query_id"]
    )
    assert tool_summary == expected_summary
    # Split C's follow-up turn derives from the faithful gold too
    followup_call = json.loads(restrat_traj["messages"][6]["content"])
    assert followup_call["arguments"]["sql"].startswith(faithful_clean)
    assert followup_call["arguments"]["sql"].endswith("LIMIT 5")


# ── The publish-target contract (final review: the frozen-repo landmine) ──
#
# The frozen KDDSTLC LFM3-1.7B Hub artifacts are read-only (the spec's
# non-goal: no overwriting of existing Hub artifacts) — and the default
# push target already fired involuntarily twice during the campaign.
# Every push path must require an explicit publish target and fail
# loudly without one; no default repo id may ever come back.


def test_no_push_path_defaults_to_a_repo():
    """No push path defaults to ANY repo: the frozen LFM3 dataset id
    appears nowhere in the generator's source (no module constant, no
    docstring), and the Modal push entry's publish_repo parameter has
    no meaningful default — empty means refuse, never fall back."""
    import inspect

    source = inspect.getsource(modal_generate)
    assert "lfed-lfm3" not in source
    assert not hasattr(modal_generate, "HF_DATASET_REPO")


def test_modal_publish_entry_fails_loudly_without_publish_repo():
    """synthesize_and_publish_remote refuses to run — BEFORE any
    synthesis — when no explicit publish repo is given: an unset target
    is a hard error, never a silent default onto the frozen repos."""
    with pytest.raises(ValueError, match="publish_repo"):
        modal_generate.synthesize_and_publish_remote()
    with pytest.raises(ValueError, match="publish_repo"):
        modal_generate.synthesize_and_publish_remote(publish_repo="   ")


def test_cli_push_hf_requires_explicit_publish_repo(tmp_path, monkeypatch, capsys):
    """The CLI's --push-hf without --publish-repo exits at argument
    parsing (usage error, exit 2) before a single trajectory is built."""

    def _no_synthesis(*args, **kwargs):
        raise AssertionError("synthesis must not run when the CLI refuses the push")

    monkeypatch.setattr(modal_generate, "build_verified_trajectories", _no_synthesis)
    with pytest.raises(SystemExit) as excinfo:
        modal_generate.main(["--output", str(tmp_path / "out.jsonl"), "--push-hf"])
    assert excinfo.value.code == 2
    assert "--publish-repo" in capsys.readouterr().err


def test_cli_push_uploads_to_the_explicit_publish_repo(tmp_path, monkeypatch):
    """The success path: --push-hf + --publish-repo uploads the written
    file to exactly that repo id (HfApi faked — no network), never to
    any frozen LFM3 target."""
    trajectories = [{"id": "t0001", "question": "q", "messages": [], "text": ""}]
    monkeypatch.setattr(
        modal_generate, "build_verified_trajectories", lambda **kwargs: trajectories
    )

    recorded = {}

    class _FakeHfApi:
        def __init__(self, *args, **kwargs):
            pass

        def create_repo(self, **kwargs):
            recorded["create_repo"] = kwargs

        def upload_file(self, **kwargs):
            recorded["upload_file"] = kwargs

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.HfApi = _FakeHfApi  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)
    out_path = tmp_path / "out.jsonl"
    modal_generate.main(
        ["--output", str(out_path), "--push-hf", "--publish-repo", "KDDSTLC/new-mix-repo"]
    )

    assert recorded["create_repo"]["repo_id"] == "KDDSTLC/new-mix-repo"
    assert recorded["upload_file"]["repo_id"] == "KDDSTLC/new-mix-repo"
    assert recorded["upload_file"]["path_or_fileobj"] == str(out_path)
    assert json.dumps(recorded).count("lfed-lfm3") == 0
    assert out_path.read_text(encoding="utf-8") == json.dumps(trajectories[0]) + "\n"


def test_sanitize_k12_candidate_filters_poisoned_pairs_and_spurious_limit10():
    """sanitize_k12_candidate drops main_staging, standalone mart school_id,
    Style-B reporting_category codes, and inverted SE=SED pairs, and strips
    unprompted trailing LIMIT 10 while keeping explicit top-N LIMIT 10."""
    sanitize = modal_generate.sanitize_k12_candidate

    # 1. Blocked staging tables rejected
    assert (
        sanitize(
            "Show suspension counts by school",
            "SELECT school_name, total_suspensions FROM main_staging.stg_cde__suspension",
        )
        is None
    )

    # 2. NULL school_id on standalone mart_cde_school_accountability rejected
    assert (
        sanitize(
            "Show chronic absenteeism by school",
            "SELECT school_id, ca_chronic_absent_rate_pct "
            "FROM main_analytics.mart_cde_school_accountability",
        )
        is None
    )

    # 3. Style-B codes rejected; valid Style-A codes kept
    assert (
        sanitize(
            "Show chronic absenteeism for English Learners",
            "SELECT school_name, ca_chronic_absent_rate_pct "
            "FROM main_analytics.mart_cde_school_accountability WHERE reporting_category = 'EL'",
        )
        is None
    )
    assert (
        sanitize(
            "Show chronic absenteeism for English Learners",
            "SELECT school_name, ca_chronic_absent_rate_pct "
            "FROM main_analytics.mart_cde_school_accountability WHERE reporting_category = 'SE'",
        )
        is not None
    )

    # 4. Inverted legacy SE = Socioeconomically Disadvantaged rejected; SS kept
    assert (
        sanitize(
            "Show suspension rate for socioeconomically disadvantaged students",
            "SELECT school_name, su_suspension_rate_pct "
            "FROM main_analytics.mart_cde_school_accountability WHERE reporting_category = 'SE'",
        )
        is None
    )
    assert (
        sanitize(
            "Show suspension rate for socioeconomically disadvantaged students",
            "SELECT school_name, su_suspension_rate_pct "
            "FROM main_analytics.mart_cde_school_accountability WHERE reporting_category = 'SS'",
        )
        is not None
    )

    # 5. Unprompted trailing LIMIT 10 stripped; top-N cue preserves LIMIT 10
    stripped = sanitize(
        "What is the average chronic absenteeism rate by county in 2023-24?",
        "SELECT county_name, ROUND(AVG(ca_chronic_absent_rate_pct), 2) "
        "FROM main_analytics.mart_cde_school_accountability GROUP BY county_name LIMIT 10",
    )
    assert stripped is not None and "LIMIT 10" not in stripped

    kept = sanitize(
        "Which districts had the highest free meal eligibility percentage in 2023-24?",
        "SELECT district_name, ROUND(AVG(frpm_free_pct_k12), 2) "
        "FROM main_analytics.mart_cde_school_accountability GROUP BY district_name LIMIT 10",
    )
    assert kept is not None and kept.endswith("LIMIT 10")
