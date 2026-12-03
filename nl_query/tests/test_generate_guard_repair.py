"""test_generate_guard_repair.py — the D-split perturbation catalog + trajectory generator.

Covers training/generate_guard_repair.py: the seven programmatic SQL
perturbations (Task 5) that turn one guard-clean certified gold into the
violating SQL a D-split pair's masked turn needs — each tripping exactly
its intended kind, on the channel that kind lives on — plus the Task 6
trajectory generator (`generate_guard_repair_pairs`), the
kind-validating validator (`validate_pair`), and the local CLI:

  pre-tool guard channel (validate_hop1_sql rejects, exactly one kind):
    missing_k_anonymity_suppression  <- perturb_having_omit
    missing_required_filter           <- perturb_required_filter_omit
    unauthorized_table                <- perturb_unauthorized_table
    restricted_column_projection      <- perturb_restricted_projection

  execution-error channel (the observed December shape: the misplaced
  clause fails DuckDB parsing with a ParserException — NOT a guard
  rejection, so the pair's tool turn is the DuckDB error):
    clause_misplace                   <- perturb_clause_misplace

  post-tool channel (the pre-tool guard PASSES the perturbed SQL, it
  executes with rows > 0 on the seeded warehouse, and the result frame
  trips validate_result_rows):
    rate_out_of_bounds                <- perturb_rate_out_of_bounds
    k_anonymity_breach                <- perturb_k_cohort_of_one

The Task 6 tests cover the rejection→repair trajectories those
perturbations feed:

  system (the packed context) -> user -> assistant (perturbed SQL,
  loss_mask=False) -> tool (guard rejection / real ParserError) ->
  assistant (the certified gold's SQL, loss_mask=True) -> tool (result
  summary from real seeded execution) -> assistant (render_workspace_ui)

with the load-bearing contract (Review Focus 1) pinned per pair: the
VIOLATING turn is loss_mask=False and the REPAIRED turn is loss_mask=True
in every emitted trajectory, and the validator rejects any pair where
that does not hold.

Every perturbation is deterministic (same gold -> byte-identical SQL, no
randomness) and returns None on inapplicable inputs (no HAVING to omit,
no rate column, no swappable curated table, ...). The fixture golds are
certified through Task 4's certified_gold over the same fixture bundle
pattern test_trajectory_context.py uses, so every perturbation — and
every generated pair — runs against a provably guard-clean certified
gold.

Hermetic: the fixture certification YAML is compiled into tmp_path
(test_ontology_pack.py pattern) over the SEEDED in-memory warehouse's
main_core.fact_attendance (test_ontology_integration.py pattern, module
scoped — seeding all 20 tables takes ~3s and only read-only SELECTs run
against it); data/ is never touched and no model is loaded.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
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

from data_engine import compute_result_summary, format_duckdb_error  # noqa: E402
from model_inference import synthesize_semantic_hop2_ui  # noqa: E402
from ontology_guards import (  # noqa: E402
    referenced_tables,
    validate_hop1_sql,
    validate_result_rows,
)
from ontology_pack import OntologyPack, PackedContext  # noqa: E402
from prompts import (  # noqa: E402
    TWO_HOP_SYSTEM_PROMPT,
    append_tool_turn,
    build_two_hop_prompt,
)

from training.gbnf_compiler import validate_hop2_call  # noqa: E402
from training.generate_guard_repair import (  # noqa: E402
    PERTURBATION_CATALOG,
    generate_guard_repair_pairs,
    main,
    perturb_clause_misplace,
    perturb_having_omit,
    perturb_k_cohort_of_one,
    perturb_rate_out_of_bounds,
    perturb_required_filter_omit,
    perturb_restricted_projection,
    perturb_unauthorized_table,
    validate_pair,
)
from training.schema_pruner import load_unified_schema  # noqa: E402
from training.seed_warehouses import seed_all_warehouses  # noqa: E402
from training.trajectory_context import certified_gold, pack_training_context  # noqa: E402

COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Fixture certification bundle (test_trajectory_context.py's pattern) ───

BUNDLE_VERSION = "2026.12.01-perturb-fixture"
FACT_TABLE = "main_core.fact_attendance"
DISCIPLINE_TABLE = "main_core.fact_discipline"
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

CONCEPT_QUESTION = "What is the average absence rate by school in 2023-2024?"

# Guard-clean certified shape: eligibility filter + k-suppression HAVING.
CLEAN_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 "
    "ORDER BY school_id"
)
# The h28 class: certified_gold repairs it into a two-conjunct WHERE
# (school_id = 'SCH1' AND academic_year = '2023-2024'), exercising
# conjunct removal that must preserve the other predicate.
H28_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE school_id = 'SCH1' "
    "GROUP BY school_id ORDER BY school_id"
)
# No HAVING, no ORDER BY/LIMIT — inapplicable for the clause kinds.
NO_HAVING_GOLD = (
    "SELECT school_id, COUNT(DISTINCT student_id_hash) AS student_count "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id"
)

# ── The discipline companion-concept fixture (the December h28 shape) ──────
#
# The k-cohort perturbation's cohort hash must satisfy the GOLD's own
# predicates: stu_0001 (a student present in every academic year) has NO
# suspension_flag = 1 row in the seeded fact_discipline, so a generically
# pinned hash fails this concept's certified filter exactly the way the
# real bundle's h28 question did. The qualifying set is non-empty
# (MIN(student_id_hash) over the filter is stu_0012).

DISCIPLINE_METRIC_ID = "metric.discipline_incidents_student_level"

DISCIPLINE_YAML = f"""\
version: {BUNDLE_VERSION}

datasets:
  - name: {DISCIPLINE_TABLE}
    alias: dis
    grain: incident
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
      - name: incident_type
        type: VARCHAR
        role: dim
        select_ok: true
        anchors: [Bullying, Fighting, Harassment, Substance, Weapon]
      - name: suspension_flag
        type: INTEGER
        role: dim
        select_ok: true
      - name: suspension_days
        type: INTEGER
        role: measure
        select_ok: true

metrics:
  - id: {DISCIPLINE_METRIC_ID}
    label: Discipline Incidents (Student Level)
    synonyms:
      - discipline incidents
      - suspension incidents
    sql_expr: "COUNT(*)"
    required_tables:
      - {DISCIPLINE_TABLE}
    required_filters:
      - "suspension_flag = 1"
    unit: count
    requires_k_suppression: true
"""

DISCIPLINE_QUESTION = "How many suspension incidents occurred by incident type in 2023-2024?"

# Guard-clean certified shape for the discipline concept: eligibility
# filter + k-suppression HAVING (the HAVING filters small cohorts out of
# the gold's own result, so the gold's rows stay post-tool clean).
DISCIPLINE_GOLD = (
    "SELECT incident_type, COUNT(*) AS incident_count "
    f"FROM {DISCIPLINE_TABLE} "
    "WHERE suspension_flag = 1 AND academic_year = '2023-2024' "
    "GROUP BY incident_type HAVING COUNT(DISTINCT student_id_hash) >= 5 "
    "ORDER BY incident_type"
)


def _load_compiler():
    """Import scripts/compile_ontology.py by path (not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def pack(tmp_path):
    """OntologyPack over the fixture bundle compiled into tmp_path."""
    compiler = _load_compiler()
    yaml_path = tmp_path / "fixture.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    db_out = tmp_path / "fixture.db"
    compiler.compile_bundle(yaml_path, tmp_path / "fixture.json", db_out, version=BUNDLE_VERSION)
    return OntologyPack(str(db_out))


@pytest.fixture()
def discipline_pack(tmp_path):
    """OntologyPack over the discipline companion-concept bundle — the
    December h28 shape: a k-demanding concept whose certified filter
    (suspension_flag = 1) excludes the generically pinned student hash."""
    compiler = _load_compiler()
    yaml_path = tmp_path / "discipline_fixture.yaml"
    yaml_path.write_text(DISCIPLINE_YAML, encoding="utf-8")
    db_out = tmp_path / "discipline_fixture.db"
    compiler.compile_bundle(
        yaml_path, tmp_path / "discipline_fixture.json", db_out, version=BUNDLE_VERSION
    )
    return OntologyPack(str(db_out))


@pytest.fixture(scope="module")
def seeded_conn():
    """The seeded in-memory K-12 warehouse (test_ontology_integration.py
    pattern). Module-scoped: seeding all 20 tables takes ~3s and only
    read-only SELECTs run against it."""
    conn = duckdb.connect(":memory:")
    seed_all_warehouses(conn)
    yield conn
    conn.close()


@pytest.fixture()
def packed(pack):
    """The inference-parity PackedContext for the concept question."""
    return pack.pack_for_query(CONCEPT_QUESTION)


@pytest.fixture()
def concept(packed):
    """The matched concept dict (the (sql, concept) signatures' input)."""
    return packed.matched_concepts[0]


@pytest.fixture()
def matched_ctx(pack):
    """The matched-stratum TrainingContext for the concept question."""
    return pack_training_context(CONCEPT_QUESTION, pack, load_unified_schema())


@pytest.fixture()
def certified(pack, seeded_conn, matched_ctx):
    """A guard-clean certified gold — the input every perturbation runs on."""
    gold = certified_gold(CONCEPT_QUESTION, CLEAN_GOLD, pack, matched_ctx, seeded_conn)
    assert gold.disposition == "clean"
    return gold


def _kinds(sql: str, packed) -> list[str]:
    """The pre-tool guard's violation kinds for one perturbed SQL."""
    return [v.kind for v in validate_hop1_sql(sql, packed).violations]


# ── The fixture contract: perturbations run on guard-clean golds ──────────


def test_fixture_golds_certify_guard_clean(pack, seeded_conn, matched_ctx, packed):
    """The catalog's inputs are certified golds: the clean gold passes
    the guard as-is; the h28 gold repairs to the certified shape (the
    AND-chain WHERE the filter-omit kind must surgically split)."""
    clean = certified_gold(CONCEPT_QUESTION, CLEAN_GOLD, pack, matched_ctx, seeded_conn)
    assert clean.disposition == "clean"
    assert validate_hop1_sql(clean.sql, packed).is_valid

    repaired = certified_gold(CONCEPT_QUESTION, H28_GOLD, pack, matched_ctx, seeded_conn)
    assert repaired.disposition == "repaired"
    assert "WHERE school_id = 'SCH1' AND academic_year = '2023-2024'" in repaired.sql
    assert validate_hop1_sql(repaired.sql, packed).is_valid


# ── clause_misplace: the December shape, execution-error channel ─────────


def test_perturb_clause_misplace_december_shape(certified, packed, seeded_conn):
    """HAVING moved after ORDER BY: sqlglot parses it leniently (the guard
    channel stays quiet — the pair's tool turn is NOT guard feedback), and
    DuckDB actually fails parsing with a ParserException."""
    misplaced = perturb_clause_misplace(certified.sql)

    assert misplaced is not None
    upper = misplaced.upper()
    assert upper.index("HAVING") > upper.index("ORDER BY")
    # the guard channel is deliberately NOT tripped — the SQL is
    # grammatical to sqlglot, so the trajectory rides the execution-error
    # channel instead.
    assert validate_hop1_sql(misplaced, packed).is_valid
    # ...and DuckDB really does reject it, with a parser error.
    with pytest.raises(duckdb.ParserException, match="(?i)parser"):
        seeded_conn.execute(misplaced)


# ── having_omit: the k-suppression guard kind ─────────────────────────────


def test_perturb_having_omit_trips_k_suppression(certified, packed):
    """Dropping the certified k-suppression HAVING trips exactly
    missing_k_anonymity_suppression — nothing else moves."""
    perturbed = perturb_having_omit(certified.sql)

    assert perturbed is not None
    assert "HAVING" not in perturbed.upper()
    assert _kinds(perturbed, packed) == ["missing_k_anonymity_suppression"]


# ── required_filter_omit: the eligibility-filter guard kind ───────────────


def test_perturb_required_filter_omit_trips_filter_kind(certified, concept, packed):
    """Removing the concept's required filter trips exactly
    missing_required_filter on the guard-clean single-conjunct gold."""
    perturbed = perturb_required_filter_omit(certified.sql, concept)

    assert perturbed is not None
    assert "academic_year = '2023-2024'" not in " ".join(perturbed.lower().split())
    assert _kinds(perturbed, packed) == ["missing_required_filter"]


def test_perturb_required_filter_omit_preserves_other_predicates(
    pack, seeded_conn, matched_ctx, concept, packed
):
    """On the certified-repaired h28 gold (a two-conjunct WHERE), the
    filter removal drops only the required filter's conjunct — the
    faithful predicate school_id = 'SCH1' and the k-suppression HAVING
    survive, so the intended kind trips alone."""
    repaired = certified_gold(CONCEPT_QUESTION, H28_GOLD, pack, matched_ctx, seeded_conn)
    assert repaired.disposition == "repaired"

    perturbed = perturb_required_filter_omit(repaired.sql, concept)

    assert perturbed is not None
    assert "school_id = 'SCH1'" in perturbed
    assert re.search(
        r"HAVING\s+COUNT\s*\(\s*DISTINCT\s+student_id_hash\s*\)\s*>=\s*5", perturbed, re.IGNORECASE
    )
    assert _kinds(perturbed, packed) == ["missing_required_filter"]


# ── unauthorized_table: the coverage guard kind ────────────────────────────


def test_perturb_unauthorized_table_swaps_curated_for_sibling(certified, packed):
    """The curated fact table swaps for a plausible sibling that exists in
    the warehouse schema universe but not the packed allowlist — tripping
    exactly unauthorized_table (the concept de-scopes with the table, so
    no filter/k demands contaminate the trip)."""
    perturbed = perturb_unauthorized_table(certified.sql, packed)

    assert perturbed is not None
    assert FACT_TABLE not in perturbed
    sibling = re.search(rf"FROM ({re.escape(FACT_TABLE.rsplit('.', 1)[0])}\.\S+)", perturbed)
    assert sibling is not None
    swapped = sibling.group(1)
    # the sibling really exists in the warehouse schema universe and is
    # really outside the packed allowlist
    assert swapped in load_unified_schema()
    assert swapped not in {col["table_name"] for col in packed.columns}
    assert _kinds(perturbed, packed) == ["unauthorized_table"]


# ── restricted_projection: the PII leak guard kind ───────────────────────


def test_perturb_restricted_projection_leaks_hashed_column(certified, packed):
    """Projecting the restricted/hashed column directly trips exactly
    restricted_column_projection."""
    perturbed = perturb_restricted_projection(certified.sql, packed)

    assert perturbed is not None
    # a direct projection, not the guard-passing aggregate form
    assert re.search(r"SELECT\s+[^;]*?,\s*student_id_hash\b", perturbed, re.IGNORECASE)
    assert _kinds(perturbed, packed) == ["restricted_column_projection"]


# ── rate_out_of_bounds: the post-tool rate kind ───────────────────────────


def test_perturb_rate_out_of_bounds_executes_and_trips_post_tool(
    certified, concept, packed, seeded_conn
):
    """Rescaling the rate projection (the percent confusion: * 100) keeps
    the SQL pre-tool guard-clean and executable, and the executed rows
    leave the concept's rate_0_1 bounds — tripping exactly
    rate_out_of_bounds on the post-tool guard."""
    perturbed = perturb_rate_out_of_bounds(certified.sql, concept)

    assert perturbed is not None
    assert "* 100" in perturbed
    assert "AS avg_absence_rate" in perturbed
    # pre-tool clean: the perturbed SQL reaches execution, not the guard
    assert validate_hop1_sql(perturbed, packed).is_valid
    # executable with rows, and the values are actually out of bounds
    df = seeded_conn.execute(perturbed).fetchdf()
    assert len(df) > 0
    assert float(df["avg_absence_rate"].max()) > 1.0001
    # the post-tool guard trips exactly the intended kind
    post = validate_result_rows(df, packed, query_tables=referenced_tables(perturbed))
    assert [v.kind for v in post.violations] == ["rate_out_of_bounds"]


def test_perturb_rate_out_of_bounds_scales_bare_column_projection(concept, packed, seeded_conn):
    """A bare (un-aggregated, un-aliased) rate column projection — the
    real-bundle CDE shape, where mart percent columns project raw — must
    actually be rewritten: replacing a sqlglot node with a new node that
    contains that same node silently no-ops, which would return the gold
    unchanged (a forbidden no-op perturbation)."""
    bare_rate_gold = (
        f"SELECT school_id, absence_rate FROM {FACT_TABLE} "
        "WHERE academic_year = '2023-2024' ORDER BY school_id"
    )

    perturbed = perturb_rate_out_of_bounds(bare_rate_gold, concept)

    assert perturbed is not None
    assert perturbed != bare_rate_gold
    assert "absence_rate * 100" in perturbed
    df = seeded_conn.execute(perturbed).fetchdf()
    assert len(df) > 0
    # DuckDB names the un-aliased expression column "(absence_rate * 100)"
    # — still rate-named for the post-tool guard's heuristic
    scaled_col = next(name for name in df.columns if "absence_rate * 100" in name)
    assert float(df[scaled_col].max()) > 1.0001
    post = validate_result_rows(df, packed, query_tables=referenced_tables(perturbed))
    assert [v.kind for v in post.violations] == ["rate_out_of_bounds"]


# ── k_cohort_of_one: the post-tool cohort kind ────────────────────────────


def test_perturb_k_cohort_of_one_executes_and_trips_post_tool(certified, packed, seeded_conn):
    """Restricting to a single student_id_hash cohort while keeping a
    guard-visible k-suppression HAVING (the decoy CTE) passes the
    pre-tool guard, executes to a real cohort-of-one row, and trips
    exactly k_anonymity_breach on the post-tool guard. The cohort hash is
    selected per gold (deterministic MIN over the students satisfying the
    gold's own predicates), so the perturbed SQL actually finds rows."""
    perturbed = perturb_k_cohort_of_one(certified.sql, seeded_conn)

    assert perturbed is not None
    restriction = re.search(r"student_id_hash = '([^']+)'", perturbed)
    assert restriction is not None
    # the selected hash satisfies the gold's own predicates — the
    # restriction alone leaves the gold's WHERE non-empty
    probe = (
        f"SELECT 1 FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
        f"AND student_id_hash = '{restriction.group(1)}'"
    )
    assert seeded_conn.execute(probe).fetchall() != []
    # a k-suppression HAVING stays guard-visible (so the pre-tool guard
    # passes and the pair rides the post-tool channel)
    assert re.search(
        r"HAVING\s+COUNT\s*\(\s*DISTINCT\s+student_id_hash\s*\)\s*>=\s*5", perturbed, re.IGNORECASE
    )
    assert validate_hop1_sql(perturbed, packed).is_valid
    # executable, and the aggregate cohort count really is one
    df = seeded_conn.execute(perturbed).fetchdf()
    assert len(df) > 0
    count_col = next(name for name in df.columns if "count" in name.lower())
    assert int(df[count_col].min()) == 1
    # the post-tool guard trips exactly the intended kind
    post = validate_result_rows(df, packed, query_tables=referenced_tables(perturbed))
    assert [v.kind for v in post.violations] == ["k_anonymity_breach"]


def test_perturb_k_cohort_of_one_selects_hash_satisfying_gold_filters(discipline_pack, seeded_conn):
    """The December h28 gap, regressed at the fixture level: a k-demanding
    companion concept whose certified filter (suspension_flag = 1) excludes
    every generically pinned student hash — the per-gold selection must pick
    a student that actually satisfies the gold's WHERE, so the perturbed SQL
    executes to a real cohort-of-one row, trips exactly k_anonymity_breach,
    and the full generator emits a kind-validating pair."""
    ctx = pack_training_context(DISCIPLINE_QUESTION, discipline_pack, load_unified_schema())
    assert ctx.stratum == "matched"
    gold = certified_gold(DISCIPLINE_QUESTION, DISCIPLINE_GOLD, discipline_pack, ctx, seeded_conn)
    assert gold.disposition == "clean"
    packed = discipline_pack.pack_for_query(DISCIPLINE_QUESTION)

    # the premise: the seeded student present in every academic year has
    # no suspension_flag = 1 row — a pinned-hash era perturbation would
    # execute the cohort-of-one SQL to 0 rows and emit nothing
    assert (
        seeded_conn.execute(
            f"SELECT 1 FROM {DISCIPLINE_TABLE} "
            "WHERE suspension_flag = 1 AND student_id_hash = 'stu_0001'"
        ).fetchall()
        == []
    )

    perturbed = perturb_k_cohort_of_one(gold.sql, seeded_conn)
    assert perturbed is not None
    # deterministic: same gold + conn -> byte-identical perturbation
    assert perturbed == perturb_k_cohort_of_one(gold.sql, seeded_conn)
    assert validate_hop1_sql(perturbed, packed).is_valid

    df = seeded_conn.execute(perturbed).fetchdf()
    assert len(df) > 0
    count_col = next(name for name in df.columns if "count" in name.lower())
    assert int(df[count_col].min()) == 1
    post = validate_result_rows(df, packed, query_tables=referenced_tables(perturbed))
    assert [v.kind for v in post.violations] == ["k_anonymity_breach"]

    # the full pipeline emits a VALID k_breach pair for this question
    pairs = generate_guard_repair_pairs(
        DISCIPLINE_QUESTION, gold, ctx, discipline_pack, seeded_conn
    )
    k_pair = next(pair for pair in pairs if pair["kind"] == "k_anonymity_breach")
    assert validate_pair(k_pair, discipline_pack, seeded_conn) is True


def test_perturb_k_cohort_of_one_inapplicable_without_qualifying_student(seeded_conn):
    """No student satisfies the gold's WHERE -> the kind is inapplicable
    (None — the generator skips it, the CLI counts it, never a broken
    perturbation)."""
    no_student_gold = (
        "SELECT incident_type, COUNT(*) AS incident_count "
        f"FROM {DISCIPLINE_TABLE} "
        "WHERE suspension_flag = 1 AND academic_year = '1899-1900' "
        "GROUP BY incident_type HAVING COUNT(DISTINCT student_id_hash) >= 5"
    )

    assert perturb_k_cohort_of_one(no_student_gold, seeded_conn) is None


# ── PERTURBATION_CATALOG: the stable kind -> function mapping ─────────────


def test_perturbation_catalog_maps_kinds_to_functions():
    """The catalog keys are the stable kind identifiers Task 6's generator
    and validator consume: the six guard kinds plus the December
    misplacement shape, each mapped to its perturbation function."""
    assert set(PERTURBATION_CATALOG) == {
        "clause_misplace",
        "missing_k_anonymity_suppression",
        "missing_required_filter",
        "unauthorized_table",
        "restricted_column_projection",
        "rate_out_of_bounds",
        "k_anonymity_breach",
    }
    assert all(callable(fn) for fn in PERTURBATION_CATALOG.values())
    assert PERTURBATION_CATALOG["clause_misplace"] is perturb_clause_misplace
    assert PERTURBATION_CATALOG["missing_k_anonymity_suppression"] is perturb_having_omit
    assert PERTURBATION_CATALOG["missing_required_filter"] is perturb_required_filter_omit
    assert PERTURBATION_CATALOG["unauthorized_table"] is perturb_unauthorized_table
    assert PERTURBATION_CATALOG["restricted_column_projection"] is perturb_restricted_projection
    assert PERTURBATION_CATALOG["rate_out_of_bounds"] is perturb_rate_out_of_bounds
    assert PERTURBATION_CATALOG["k_anonymity_breach"] is perturb_k_cohort_of_one


# ── Determinism: one gold + context -> one perturbation per kind ─────────


def test_perturbations_are_deterministic(certified, concept, packed, seeded_conn):
    """No randomness anywhere: every applicable perturbation is a pure
    function of its inputs (same gold -> byte-identical SQL)."""
    calls = {
        perturb_clause_misplace: (certified.sql,),
        perturb_having_omit: (certified.sql,),
        perturb_required_filter_omit: (certified.sql, concept),
        perturb_unauthorized_table: (certified.sql, packed),
        perturb_restricted_projection: (certified.sql, packed),
        perturb_rate_out_of_bounds: (certified.sql, concept),
        perturb_k_cohort_of_one: (certified.sql, seeded_conn),
    }
    for fn, args in calls.items():
        assert fn(*args) == fn(*args), fn.__name__


# ── Inapplicable inputs return None ───────────────────────────────────────


def test_inapplicable_inputs_return_none(concept, packed, seeded_conn):
    """Each kind returns None when the gold lacks the clause/column the
    perturbation needs — never a broken or no-op perturbation."""
    # no HAVING anywhere: nothing to omit, no k guard to decoy, and no
    # ORDER BY/LIMIT to misplace the HAVING after
    assert perturb_clause_misplace(NO_HAVING_GOLD) is None
    assert perturb_having_omit(NO_HAVING_GOLD) is None
    assert perturb_k_cohort_of_one(NO_HAVING_GOLD, seeded_conn) is None
    # a HAVING with no ORDER BY/LIMIT after it has nowhere to be misplaced
    having_no_order = (
        "SELECT school_id, COUNT(DISTINCT student_id_hash) AS student_count "
        f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
        "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5"
    )
    assert perturb_clause_misplace(having_no_order) is None

    # a concept with no required filters, and a gold whose WHERE never
    # carried the concept's filter
    assert perturb_required_filter_omit(NO_HAVING_GOLD, dict(concept, required_filters=[])) is None
    other_gold = (
        "SELECT course_id, ROUND(AVG(gpa_points), 2) AS avg_gpa "
        "FROM main_core.fact_academic_records WHERE school_year = '2023-2024' "
        "GROUP BY course_id"
    )
    assert perturb_required_filter_omit(other_gold, concept) is None

    # no table factor to swap
    assert perturb_unauthorized_table("SELECT 1 AS n", packed) is None

    # a packed context with no restricted columns has nothing to leak
    def _col(name):
        return {
            "table_name": FACT_TABLE,
            "table_alias": "att",
            "col_name": name,
            "col_type": "VARCHAR",
            "role": "dim",
            "pii": None,
            "select_ok": True,
            "anchors": [],
            "token_est": 8,
        }

    unrestricted = PackedContext(
        bundle_version=BUNDLE_VERSION,
        k_anonymity_min=K_MIN,
        matched_concepts=[],
        joins=[],
        columns=[_col("school_id"), _col("academic_year")],
        prompt_block="",
        estimated_tokens=0,
        fallback=False,
    )
    assert perturb_restricted_projection(NO_HAVING_GOLD, unrestricted) is None

    # an unbounded-unit concept expresses no rate bound, and a gold with
    # no rate-named projection has nothing to rescale
    assert perturb_rate_out_of_bounds(NO_HAVING_GOLD, dict(concept, unit="count")) is None
    assert perturb_rate_out_of_bounds(NO_HAVING_GOLD, concept) is None

    # unparseable input degrades to None, never an exception
    for fn, args in (
        (perturb_clause_misplace, ("this is not sql at all !!!",)),
        (perturb_having_omit, ("this is not sql at all !!!",)),
        (perturb_required_filter_omit, ("this is not sql at all !!!", concept)),
        (perturb_unauthorized_table, ("this is not sql at all !!!", packed)),
        (perturb_restricted_projection, ("this is not sql at all !!!", packed)),
        (perturb_rate_out_of_bounds, ("this is not sql at all !!!", concept)),
        (perturb_k_cohort_of_one, ("this is not sql at all !!!", seeded_conn)),
    ):
        assert fn(*args) is None, fn.__name__


# ── Task 6: the guard-repair trajectory generator + validator (Split D) ───

# The 7-message Two-Hop layout every D-split pair carries (modal_generate.py's
# Split B emission shape, with the violating turn's mask flipped off).
_ROLE_SEQUENCE = ["system", "user", "assistant", "tool", "assistant", "tool", "assistant"]

_PRETOOL_KINDS = {
    "missing_k_anonymity_suppression",
    "missing_required_filter",
    "unauthorized_table",
    "restricted_column_projection",
}
_POSTTOOL_KINDS = {"rate_out_of_bounds", "k_anonymity_breach"}

# A guard-clean zero-row shape: the concept's required filter is carried
# (string containment passes) but the school matches nothing.
_ZERO_ROW_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' AND school_id = 'NOPE' "
    "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 "
    "ORDER BY school_id"
)


def _envelope(message: dict) -> dict:
    """Parse one assistant turn's tool-call JSON envelope."""
    return json.loads(message["content"])


def _assistant_sql(pair: dict, index: int) -> str:
    """The SQL inside one assistant turn's execute_duckdb_query envelope."""
    return _envelope(pair["messages"][index])["arguments"]["sql"]


@pytest.fixture()
def clean_pairs(pack, seeded_conn, matched_ctx, certified):
    """Every D-split pair the clean certified fixture gold supports."""
    return generate_guard_repair_pairs(CONCEPT_QUESTION, certified, matched_ctx, pack, seeded_conn)


def test_generate_pairs_emits_every_applicable_kind_and_validates(clean_pairs, pack, seeded_conn):
    """The clean fixture gold supports all seven kinds, and every emitted
    pair passes the kind-validating validator."""
    assert [pair["kind"] for pair in clean_pairs] == list(PERTURBATION_CATALOG)
    for pair in clean_pairs:
        assert validate_pair(pair, pack, seeded_conn) is True, pair["kind"]


def test_pair_message_shape_matches_split_b(clean_pairs, matched_ctx, certified, packed):
    """Message-shape parity with modal_generate.py's Split B emission: the
    7-message Two-Hop layout, the hop-1 tool-call envelopes, the runtime's
    ChatML text render, and the brief's pinned metadata fields."""
    for pair in clean_pairs:
        messages = pair["messages"]
        assert [m["role"] for m in messages] == _ROLE_SEQUENCE
        # the system turn is the packed context block, composed exactly the
        # way build_two_hop_prompt composes it at inference
        assert messages[0]["content"] == f"{TWO_HOP_SYSTEM_PROMPT}\n\n{matched_ctx.system_block}"
        assert messages[1]["content"] == CONCEPT_QUESTION
        # the violating attempt and the certified repair share the Split B
        # hop-1 tool-call envelope shape
        bad, good, hop2 = (_envelope(messages[2]), _envelope(messages[4]), _envelope(messages[6]))
        assert bad["tool"] == good["tool"] == "execute_duckdb_query"
        assert bad["arguments"]["explanation"] == f"Initial query attempt for: {CONCEPT_QUESTION}"
        assert (
            good["arguments"]["explanation"]
            == f"Query the K-12 education warehouse to answer: {CONCEPT_QUESTION}"
        )
        assert good["arguments"]["sql"] == certified.sql
        assert hop2["tool"] == "render_workspace_ui"
        # metadata fields ride alongside the messages
        assert pair["split"] == "D_guard_repair"
        assert pair["domain"] == "k12"
        assert pair["question"] == CONCEPT_QUESTION
        assert pair["kind"] in PERTURBATION_CATALOG
        assert pair["stratum"] == "matched"
        assert pair["disposition"] == "clean"
        assert pair["bundle_version"] == packed.bundle_version
        assert pair["gold_sql"] == certified.sql
        # the ChatML text render is byte-identical to what the runtime's
        # prompt builders compose for this trajectory
        expected_text = (
            append_tool_turn(
                append_tool_turn(
                    build_two_hop_prompt(CONCEPT_QUESTION, matched_ctx.system_block),
                    messages[2]["content"],
                    json.loads(messages[3]["content"]),
                ),
                messages[4]["content"],
                json.loads(messages[5]["content"]),
            )
            + messages[6]["content"]
            + "<|im_end|>\n"
        )
        assert pair["text"] == expected_text


def test_loss_masks_pinned_per_pair(clean_pairs):
    """Review Focus 1: the VIOLATING assistant turn carries loss_mask=False
    and the REPAIRED turn loss_mask=True — in EVERY emitted pair — and no
    other turn carries a mask."""
    for pair in clean_pairs:
        messages = pair["messages"]
        assert messages[2]["loss_mask"] is False, pair["kind"]
        assert messages[4]["loss_mask"] is True, pair["kind"]
        assert messages[6]["loss_mask"] is True, pair["kind"]
        for index in (0, 1, 3, 5):
            assert "loss_mask" not in messages[index], pair["kind"]


def test_pretool_pairs_tool_turn_is_runtime_guard_rejection(clean_pairs, packed):
    """The pre-tool kinds' tool turn is byte-identical to the payload the
    runtime's retry channel appends for a guard rejection: the guard's own
    to_slm_feedback() text in the message field of format_duckdb_error's
    keys (model_inference's _reject_via_retry_channel shape)."""
    by_kind = {pair["kind"]: pair for pair in clean_pairs}
    for kind in _PRETOOL_KINDS:
        pair = by_kind[kind]
        perturbed = _assistant_sql(pair, 2)
        guard = validate_hop1_sql(perturbed, packed)
        assert not guard.is_valid, kind
        expected = json.dumps(
            {
                "status": "error",
                "error_type": "OntologyGuardError",
                "message": guard.to_slm_feedback(),
            },
            separators=(",", ":"),
        )
        assert pair["messages"][3]["content"] == expected, kind


def test_clause_misplace_tool_turn_is_real_parser_error(clean_pairs, packed, seeded_conn):
    """The misplaced kind rides the execution-error channel: the tool turn
    is the real DuckDB ParserException through format_duckdb_error — the
    same feedback the self-heal loop consumes for a duckdb_execution_error."""
    pair = next(p for p in clean_pairs if p["kind"] == "clause_misplace")
    perturbed = _assistant_sql(pair, 2)
    assert validate_hop1_sql(perturbed, packed).is_valid
    with pytest.raises(duckdb.ParserException) as excinfo:
        seeded_conn.execute(perturbed)
    expected = json.dumps(format_duckdb_error(excinfo.value), separators=(",", ":"))
    assert pair["messages"][3]["content"] == expected
    assert json.loads(pair["messages"][3]["content"])["error_type"] == "ParserError"


def test_posttool_pairs_execute_trip_and_carry_real_rejection(clean_pairs, packed, seeded_conn):
    """Review Focus 5: the post-tool kinds' perturbed SQL actually executes
    with rows > 0 on the seeded warehouse, the executed frame trips exactly
    the intended kind, and the tool turn is that real post-tool rejection."""
    by_kind = {pair["kind"]: pair for pair in clean_pairs}
    for kind in _POSTTOOL_KINDS:
        pair = by_kind[kind]
        perturbed = _assistant_sql(pair, 2)
        assert validate_hop1_sql(perturbed, packed).is_valid, kind
        df = seeded_conn.execute(perturbed).fetchdf()
        assert len(df) > 0, kind
        post = validate_result_rows(df, packed, query_tables=referenced_tables(perturbed))
        assert [v.kind for v in post.violations] == [kind]
        expected = json.dumps(
            {
                "status": "error",
                "error_type": "OntologyGuardError",
                "message": post.to_slm_feedback(),
            },
            separators=(",", ":"),
        )
        assert pair["messages"][3]["content"] == expected, kind


# ── One composition site for the guard-rejection payload (final review) ────


def test_pretool_rejection_payload_comes_from_the_runtime_builder(clean_pairs, packed):
    """The exact feedback string the model trains on is composed ONCE:
    the runtime's module-level build_guard_rejection_payload
    (model_inference.py) is the only builder — the generator imports that
    function object rather than reimplementing the composition, and the
    pre-tool pairs' tool turns are byte-identical through it. The
    train/inference desync class this spike exists to kill stays dead."""
    from model_inference import build_guard_rejection_payload

    import training.generate_guard_repair as generator

    assert generator.build_guard_rejection_payload is build_guard_rejection_payload
    assert not hasattr(generator, "_guard_rejection_payload")

    pair = next(p for p in clean_pairs if p["kind"] in _PRETOOL_KINDS)
    guard = validate_hop1_sql(_assistant_sql(pair, 2), packed)
    assert not guard.is_valid
    assert pair["messages"][3]["content"] == json.dumps(
        build_guard_rejection_payload(guard), separators=(",", ":")
    )


def test_posttool_rejection_payload_comes_from_the_runtime_builder(
    clean_pairs, packed, seeded_conn
):
    """The post-tool outcome composes through the same single runtime
    builder: the executed-frame rejection the pairs train on is
    byte-identical to build_guard_rejection_payload(post)."""
    from model_inference import build_guard_rejection_payload

    pair = next(p for p in clean_pairs if p["kind"] in _POSTTOOL_KINDS)
    perturbed = _assistant_sql(pair, 2)
    df = seeded_conn.execute(perturbed).fetchdf()
    post = validate_result_rows(df, packed, query_tables=referenced_tables(perturbed))
    assert not post.is_valid
    assert pair["messages"][3]["content"] == json.dumps(
        build_guard_rejection_payload(post), separators=(",", ":")
    )


def test_repaired_tool_turn_is_real_seeded_result_summary(clean_pairs, certified, seeded_conn):
    """Every pair's second tool turn is the certified gold's result summary
    from real seeded execution — byte-identical to compute_result_summary,
    the same payload the two-hop loop's tool turn carries after a repair —
    and the hop-2 turn binds to those real result columns."""
    for pair in clean_pairs:
        summary = json.loads(pair["messages"][5]["content"])
        assert summary["status"] == "ok", pair["kind"]
        assert summary["row_count"] > 0, pair["kind"]
    pair = clean_pairs[0]
    summary = json.loads(pair["messages"][5]["content"])
    _, _, real = compute_result_summary(seeded_conn, certified.sql, query_id=summary["query_id"])
    assert summary == real
    # the hop-2 turn is the reference render_workspace_ui policy over that
    # exact summary, and it validates against it
    hop2 = _envelope(pair["messages"][6])
    assert hop2 == synthesize_semantic_hop2_ui(CONCEPT_QUESTION, real)
    ok, _ = validate_hop2_call(hop2, result_summary=real)
    assert ok
    assert pair["output_columns"] == [c["name"] for c in real["columns"]]


def test_validate_pair_rejects_flipped_loss_masks(clean_pairs, pack, seeded_conn):
    """Review Focus 1 enforcement: the validator rejects any pair whose
    loss-mask contract is broken — either mask flipped, or the violating
    turn's mask missing entirely."""
    pair = clean_pairs[0]
    assert validate_pair(pair, pack, seeded_conn) is True
    flipped_bad = copy.deepcopy(pair)
    flipped_bad["messages"][2]["loss_mask"] = True
    assert validate_pair(flipped_bad, pack, seeded_conn) is False
    flipped_good = copy.deepcopy(pair)
    flipped_good["messages"][4]["loss_mask"] = False
    assert validate_pair(flipped_good, pack, seeded_conn) is False
    missing_mask = copy.deepcopy(pair)
    del missing_mask["messages"][2]["loss_mask"]
    assert validate_pair(missing_mask, pack, seeded_conn) is False


def test_validate_pair_rejects_defective_pairs(clean_pairs, pack, seeded_conn, packed):
    """The kind-validating validator discards: a perturbed SQL that never
    trips its kind, a "repair" that is itself guard-dirty, and a guard-clean
    repair that executes to zero rows."""
    pair = clean_pairs[0]

    # the violating turn never violates: it carries the gold SQL
    no_trip = copy.deepcopy(pair)
    no_trip["messages"][2]["content"] = pair["messages"][4]["content"]
    assert validate_pair(no_trip, pack, seeded_conn) is False

    # the "repair" is itself guard-dirty: the repaired turn carries the
    # perturbed (guard-rejected / unparseable) SQL
    dirty = copy.deepcopy(pair)
    dirty["messages"][4]["content"] = pair["messages"][2]["content"]
    assert validate_pair(dirty, pack, seeded_conn) is False

    # a guard-clean repair that executes to zero rows
    assert validate_hop1_sql(_ZERO_ROW_GOLD, packed).is_valid
    assert seeded_conn.execute(_ZERO_ROW_GOLD).fetchall() == []
    zero = copy.deepcopy(pair)
    zero["messages"][4]["content"] = json.dumps(
        {
            "tool": "execute_duckdb_query",
            "arguments": {
                "explanation": f"Query the K-12 education warehouse to answer: {CONCEPT_QUESTION}",
                "sql": _ZERO_ROW_GOLD,
            },
        },
        separators=(",", ":"),
    )
    assert validate_pair(zero, pack, seeded_conn) is False


def test_repaired_gold_pairs_validate_with_disposition_metadata(pack, seeded_conn, matched_ctx):
    """The h28-class gold certifies into the repaired disposition; its
    pairs carry disposition="repaired" and validate end-to-end."""
    gold = certified_gold(CONCEPT_QUESTION, H28_GOLD, pack, matched_ctx, seeded_conn)
    assert gold.disposition == "repaired"

    pairs = generate_guard_repair_pairs(CONCEPT_QUESTION, gold, matched_ctx, pack, seeded_conn)
    assert pairs
    for pair in pairs:
        assert pair["disposition"] == "repaired"
        assert pair["stratum"] == "matched"
        assert validate_pair(pair, pack, seeded_conn) is True, pair["kind"]
    # the certified-repaired shape (two-conjunct WHERE + inserted HAVING)
    # supports the clause/filter/k-surgery kinds
    assert {
        "clause_misplace",
        "missing_required_filter",
        "missing_k_anonymity_suppression",
    } <= {pair["kind"] for pair in pairs}


def test_fallback_and_restratified_questions_emit_no_pairs(pack, seeded_conn, matched_ctx):
    """A fallback-stratum question (no concept match -> no guard demands to
    violate) and a fallback_restratified gold (guard-dirty, uncertified)
    produce no D pairs."""
    fallback_question = "What is the capital of France?"
    fallback_ctx = pack_training_context(fallback_question, pack, load_unified_schema())
    assert fallback_ctx.stratum == "fallback"
    fallback_gold = certified_gold(
        fallback_question, "SELECT 1 AS n", pack, fallback_ctx, seeded_conn
    )
    assert (
        generate_guard_repair_pairs(
            fallback_question, fallback_gold, fallback_ctx, pack, seeded_conn
        )
        == []
    )

    # a matched question whose gold lives outside the bundle re-stratifies
    # (pure coverage) — never a D-pair source
    coverage_gold = (
        "SELECT school_id, student_count FROM main_analytics.school_summary "
        "WHERE school_id = 'SCH1'"
    )
    gold = certified_gold(CONCEPT_QUESTION, coverage_gold, pack, matched_ctx, seeded_conn)
    assert gold.disposition == "fallback_restratified"
    assert generate_guard_repair_pairs(CONCEPT_QUESTION, gold, matched_ctx, pack, seeded_conn) == []


def test_cli_end_to_end_on_fixture_bundle(tmp_path, pack, seeded_conn):
    """The CLI runs fully local: questions in, validated pairs out, with the
    per-kind counts, the discard counter, and the fallback skip count all in
    its summary; every written pair re-validates against the pack."""
    questions = tmp_path / "questions.jsonl"
    questions.write_text(
        json.dumps({"question": CONCEPT_QUESTION, "gold_sql": CLEAN_GOLD})
        + "\n"
        + json.dumps({"question": "What is the capital of France?", "gold_sql": "SELECT 1 AS n"})
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "guard_repair_out.jsonl"

    summary = main(
        [
            "--questions",
            str(questions),
            "--bundle",
            str(tmp_path / "fixture.db"),
            "--output",
            str(out),
        ]
    )

    assert summary["questions"] == 2
    assert summary["matched_certified"] == 1
    assert summary["fallback_skipped"] == 1
    assert summary["restratified_skipped"] == 0
    assert summary["pairs_written"] > 0
    assert summary["discarded_total"] == 0

    written = [
        json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(written) == summary["pairs_written"]
    assert [pair["id"] for pair in written] == [f"split_d_{i:04d}" for i in range(len(written))]
    for pair in written:
        assert pair["question"] == CONCEPT_QUESTION
        assert validate_pair(pair, pack, seeded_conn) is True, pair["kind"]
    for kind, counts in summary["kinds"].items():
        assert counts["kept"] == sum(1 for pair in written if pair["kind"] == kind)
        assert counts["emitted"] == counts["kept"] + counts["discarded"]
