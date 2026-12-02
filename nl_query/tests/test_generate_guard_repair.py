"""test_generate_guard_repair.py — the D-split perturbation catalog (Task 5).

Covers training/generate_guard_repair.py's catalog section: the seven
programmatic SQL perturbations that turn one guard-clean certified gold
into the violating SQL a D-split pair's masked turn needs — each tripping
exactly its intended kind, on the channel that kind lives on:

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

Every perturbation is deterministic (same gold -> byte-identical SQL, no
randomness) and returns None on inapplicable inputs (no HAVING to omit,
no rate column, no swappable curated table, ...). The fixture golds are
certified through Task 4's certified_gold over the same fixture bundle
pattern test_trajectory_context.py uses, so every perturbation runs
against a provably guard-clean certified gold.

Hermetic: the fixture certification YAML is compiled into tmp_path
(test_ontology_pack.py pattern) over the SEEDED in-memory warehouse's
main_core.fact_attendance (test_ontology_integration.py pattern, module
scoped — seeding all 20 tables takes ~3s and only read-only SELECTs run
against it); data/ is never touched and no model is loaded.
"""

from __future__ import annotations

import importlib.util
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

from ontology_guards import (  # noqa: E402
    referenced_tables,
    validate_hop1_sql,
    validate_result_rows,
)
from ontology_pack import OntologyPack, PackedContext  # noqa: E402

from training.generate_guard_repair import (  # noqa: E402
    PERTURBATION_CATALOG,
    perturb_clause_misplace,
    perturb_having_omit,
    perturb_k_cohort_of_one,
    perturb_rate_out_of_bounds,
    perturb_required_filter_omit,
    perturb_restricted_projection,
    perturb_unauthorized_table,
)
from training.schema_pruner import load_unified_schema  # noqa: E402
from training.seed_warehouses import seed_all_warehouses  # noqa: E402
from training.trajectory_context import certified_gold, pack_training_context  # noqa: E402

COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Fixture certification bundle (test_trajectory_context.py's pattern) ───

BUNDLE_VERSION = "2026.12.01-perturb-fixture"
FACT_TABLE = "main_core.fact_attendance"
METRIC_ID = "metric.attendance_absence_rate"
K_MIN = 5
# A seeded student hash (seed_warehouses.py's st_hash format) present in
# every academic year — the single-cohort restriction must find real rows.
SINGLE_COHORT_HASH = "stu_0001"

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


# ── k_cohort_of_one: the post-tool cohort kind ────────────────────────────


def test_perturb_k_cohort_of_one_executes_and_trips_post_tool(certified, packed, seeded_conn):
    """Restricting to a single student_id_hash cohort while keeping a
    guard-visible k-suppression HAVING (the decoy CTE) passes the
    pre-tool guard, executes to a real cohort-of-one row, and trips
    exactly k_anonymity_breach on the post-tool guard."""
    perturbed = perturb_k_cohort_of_one(certified.sql)

    assert perturbed is not None
    assert f"student_id_hash = '{SINGLE_COHORT_HASH}'" in perturbed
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


def test_perturbations_are_deterministic(certified, concept, packed):
    """No randomness anywhere: every applicable perturbation is a pure
    function of its inputs (same gold -> byte-identical SQL)."""
    calls = {
        perturb_clause_misplace: (certified.sql,),
        perturb_having_omit: (certified.sql,),
        perturb_required_filter_omit: (certified.sql, concept),
        perturb_unauthorized_table: (certified.sql, packed),
        perturb_restricted_projection: (certified.sql, packed),
        perturb_rate_out_of_bounds: (certified.sql, concept),
        perturb_k_cohort_of_one: (certified.sql,),
    }
    for fn, args in calls.items():
        assert fn(*args) == fn(*args), fn.__name__


# ── Inapplicable inputs return None ───────────────────────────────────────


def test_inapplicable_inputs_return_none(concept, packed):
    """Each kind returns None when the gold lacks the clause/column the
    perturbation needs — never a broken or no-op perturbation."""
    # no HAVING anywhere: nothing to omit, no k guard to decoy, and no
    # ORDER BY/LIMIT to misplace the HAVING after
    assert perturb_clause_misplace(NO_HAVING_GOLD) is None
    assert perturb_having_omit(NO_HAVING_GOLD) is None
    assert perturb_k_cohort_of_one(NO_HAVING_GOLD) is None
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
        (perturb_k_cohort_of_one, ("this is not sql at all !!!",)),
    ):
        assert fn(*args) is None, fn.__name__
