"""test_ontology_pack.py — Concept-first prompt packer (nl_query/ontology_pack.py).

Covers the OntologyPack.pack_for_query() contract pinned by the
ontology-guardrails task (Python port of source-spec §6.1 ontology_pruner.rs):

  - FTS5 concept matching via a synonym question, packing the §4.4 block:
    [METRICS] (SQL: + REQUIRED FILTER: lines, k note) / [TABLES]
    (alias + inline anchors) / [JOINS] / [RULES] (k footer)
  - a school mention activates the bundle-resolved school dim and its join
    edge (the reference-pinned singular name for Rust parity, the
    dim_school prefix for the certified plural, nothing for a bundle
    without one); without a school mention the pack stays single-table
  - budget stops: every pass stays inside its token budget, so
    estimated_tokens <= 750, and concept-mentioned columns survive
    column pruning when the budget cuts the tail
  - MAX_CONCEPTS caps pass 1 when a question matches too many concepts
  - no concept match -> fallback=True with an empty prompt_block
    (the BM25-DDL signal for the caller)
  - constructor contract: FileNotFoundError on a missing db path,
    sqlite3.DatabaseError on a corrupt bundle file
  - the committed certification YAML (schema/ossie_cde_indicators.yaml)
    compiles through Task 1's compile_bundle and answers a
    chronic-absenteeism question with the certified concept (the YAML is
    committed, so no warehouse and no skipif are needed)

Final-review C1(b) coverage — tightened FTS matching: stopword glue
("from", "by", ... plus generic warehouse nouns like "student(s)",
"count(s)", "level") drops out of the OR query, and a concept
qualifies only with >= MIN_TOKEN_OVERLAPS distinct token hits against
its FTS text, so unrelated questions fall back to the BM25 DDL while
the CA/suspension/ELA/ELPI questions keep their concepts.

Fixture bundles are compiled into tmp_path; data/ is never touched.
"""

import importlib.util
import sqlite3
from pathlib import Path

import pytest
from ontology_guards import validate_hop1_sql
from ontology_pack import (
    BUDGET_COLUMNS,
    BUDGET_CONCEPTS,
    BUDGET_FOOTER,
    BUDGET_JOINS,
    MAX_CONCEPTS,
    OntologyPack,
    build_fts5_or_query,
    mentions_school,
    resolve_school_dim,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"
CERTIFIED_YAML_PATH = REPO_ROOT / "schema" / "ossie_cde_indicators.yaml"

BUNDLE_VERSION = "2026.12.01-pack-test"
FACT_TABLE = "main_analytics.fact_attendance_summary"
SCHOOL_TABLE = "main_core.dim_school"
METRIC_ID = "metric.chronic_absenteeism_rate"
JOIN_SQL = "att.school_code = sch.school_code"
CHRONIC_IDS = {
    "metric.cde_chronic_absenteeism",
    "metric.chronic_absenteeism_student_level",
}
CERTIFIED_DIM_SCHOOLS = "main_core.dim_schools"
CERTIFIED_SCHOOL_JOIN = "mart.cds_code = sch.cds_code"

TOKEN_BUDGET_TOTAL = BUDGET_CONCEPTS + BUDGET_JOINS + BUDGET_COLUMNS + BUDGET_FOOTER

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
      - name: school_code
        type: VARCHAR
        role: dim
        select_ok: true
      - name: subgroup_code
        type: VARCHAR
        role: dim
        select_ok: true
        anchors: [SED, EL, SWD, ALL]
      - name: eligible_days
        type: INT
        role: measure
        select_ok: true
      - name: is_chronic_absent
        type: BOOLEAN
        role: flag
        select_ok: true

  - name: {SCHOOL_TABLE}
    alias: sch
    grain: school
    columns:
      - name: school_code
        type: VARCHAR
        role: key
        select_ok: true
      - name: school_name
        type: VARCHAR
        role: dim
        select_ok: true
      - name: grade_span
        type: VARCHAR
        role: dim
        select_ok: true

metrics:
  - id: {METRIC_ID}
    label: Chronic Absenteeism Rate
    sql_expr: "SUM(CASE WHEN is_chronic_absent THEN 1 ELSE 0 END) * 1.0 / NULLIF(COUNT(DISTINCT student_id_hash), 0)"
    synonyms:
      - chronic
      - chronically absent
      - attendance rate
    required_tables:
      - {FACT_TABLE}
    required_filters:
      - "eligible_days >= 31"
    unit: rate_0_1
    requires_k_suppression: true

relationships:
  - left: {FACT_TABLE}
    right: {SCHOOL_TABLE}
    sql: "{JOIN_SQL}"
    cardinality: many_to_one
"""

WIDE_FILLER_COUNT = 40


def _wide_fixture_yaml() -> str:
    """One concept + a 40-column filler table: enough to blow BUDGET_COLUMNS."""
    fillers = "\n".join(
        f"      - name: filler_dim_col_{i:02d}\n"
        f"        type: VARCHAR\n"
        f"        role: dim\n"
        f"        select_ok: true\n"
        f"        anchors: [A, B, C]"
        for i in range(WIDE_FILLER_COUNT)
    )
    return f"""\
version: wide-{BUNDLE_VERSION}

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
      - name: eligible_days
        type: INT
        role: measure
        select_ok: true
      - name: is_chronic_absent
        type: BOOLEAN
        role: flag
        select_ok: true
{fillers}

metrics:
  - id: {METRIC_ID}
    label: Chronic Absenteeism Rate
    sql_expr: "COUNT(CASE WHEN is_chronic_absent THEN 1 ELSE 0 END)"
    synonyms:
      - chronic attendance rate
    required_tables:
      - {FACT_TABLE}
    required_filters:
      - "eligible_days >= 31"
    unit: count
"""


def _multi_concept_yaml() -> str:
    """Four concepts sharing one synonym: a question matching all of them."""
    metrics = "\n\n".join(
        f"  - id: metric.indicator_{i}\n"
        f"    label: Packed Indicator {i}\n"
        f'    sql_expr: "COUNT(*) + {i}"\n'
        f"    synonyms:\n"
        f"      - indicator\n"
        f"    required_tables:\n"
        f"      - {FACT_TABLE}\n"
        f"    unit: count\n"
        for i in range(4)
    )
    return f"""\
version: multi-{BUNDLE_VERSION}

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
      - name: eligible_days
        type: INT
        role: measure
        select_ok: true

metrics:
{metrics}
"""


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


def _compile_certified(tmp_path: Path) -> str:
    """Compile the committed certification YAML into a bundle db under tmp_path."""
    compiler = _load_compiler()
    db_out = tmp_path / "certified.db"
    compiler.compile_bundle(CERTIFIED_YAML_PATH, tmp_path / "certified.json", db_out)
    return str(db_out)


# ── Helpers ────────────────────────────────────────────────────────────


def test_budget_constants_pinned():
    """The four pass budgets sum to the 750-token hop-1 contract."""
    assert (BUDGET_CONCEPTS, BUDGET_JOINS, BUDGET_COLUMNS, BUDGET_FOOTER) == (220, 100, 370, 60)
    assert MAX_CONCEPTS == 3
    assert TOKEN_BUDGET_TOTAL == 750


def test_build_fts5_or_query():
    """The FTS query is quoted alnum/_ tokens (len >= 2, stopwords
    dropped) joined with " OR "."""
    assert build_fts5_or_query("Chronic-Attendance RATE, by school!") == (
        '"chronic" OR "attendance" OR "rate" OR "school"'
    )
    assert build_fts5_or_query("student_id_hash") == '"student_id_hash"'
    # Stopword glue never reaches the query — an all-glue question has
    # no usable token left (final-review C1(b): "from" used to match
    # "Distance from Standard" and matched 28/30 holdout questions).
    assert build_fts5_or_query("Has average GPA improved from 2022 to 2023?") == (
        '"average" OR "gpa" OR "improved" OR "2022" OR "2023"'
    )
    assert build_fts5_or_query("from the show of at") is None
    assert build_fts5_or_query("a I?") is None
    assert build_fts5_or_query("") is None


def test_mentions_school():
    """School-ish keywords flip the school dim on; plain words do not."""
    assert mentions_school("chronic rate by school") is True
    assert mentions_school("CAMPUS enrollment") is True
    assert mentions_school("elementary site breakdown") is True
    assert mentions_school("middle and high comparisons") is True
    assert mentions_school("district attendance by grade") is False
    assert mentions_school("") is False


def test_resolve_school_dim_prefers_pinned_then_prefix():
    """The school dim resolves from the bundle's tables, never a phantom.

    (a) Rust parity: the reference-pinned main_core.dim_school wins when
        the bundle curates it (even alongside a plural sibling).
    (b) prefix tolerance: the certified main_core.dim_schools resolves.
    (c) a bundle with no dim_school* table activates nothing.
    """
    assert resolve_school_dim({"main_core.dim_school", FACT_TABLE}) == ["main_core.dim_school"]
    assert resolve_school_dim({"main_core.dim_schools", FACT_TABLE}) == ["main_core.dim_schools"]
    assert resolve_school_dim({"main_core.dim_school", "main_core.dim_schools"}) == [
        "main_core.dim_school"
    ]
    assert resolve_school_dim({"dim_schools", FACT_TABLE}) == ["dim_schools"]
    assert resolve_school_dim({FACT_TABLE, "main_core.districts"}) == []
    assert resolve_school_dim(set()) == []


# ── Constructor contract ───────────────────────────────────────────────


def test_missing_db_path_raises_filenotfound(tmp_path):
    """Constructor fails fast with a clear message when the bundle is absent."""
    with pytest.raises(FileNotFoundError, match="ontology bundle not found"):
        OntologyPack(str(tmp_path / "missing.db"))


def test_corrupt_db_raises_databaseerror(tmp_path):
    """A non-SQLite bundle file surfaces sqlite3.DatabaseError at construction."""
    bad = tmp_path / "corrupt.db"
    bad.write_bytes(b"not a sqlite database, just bytes" * 8)
    with pytest.raises(sqlite3.DatabaseError):
        OntologyPack(str(bad))


# ── pack_for_query ─────────────────────────────────────────────────────


def test_synonym_question_packs_full_block(tmp_path):
    """A synonym question matches the concept and packs the full §4.4 block.

    The fixture curates the reference-pinned main_core.dim_school, so this
    also pins Rust parity: a bundle with the singular name still activates
    it and its join edge on a school mention.
    """
    pack = OntologyPack(_compile_text(tmp_path, FIXTURE_YAML))

    ctx = pack.pack_for_query("chronic attendance rate by school")

    assert ctx.fallback is False
    assert ctx.bundle_version == BUNDLE_VERSION
    assert ctx.k_anonymity_min == 5
    assert [c["id"] for c in ctx.matched_concepts] == [METRIC_ID]

    # Pass 2: the school mention activates the dim table and its join edge.
    assert [j["join_sql"] for j in ctx.joins] == [JOIN_SQL]
    assert {c["table_name"] for c in ctx.columns} == {FACT_TABLE, SCHOOL_TABLE}

    block = ctx.prompt_block
    assert block.startswith("[METRICS]\n- Chronic Absenteeism Rate (unit: rate_0_1, k>=5):")
    assert "[METRICS]" in block
    assert "  SQL: SUM(CASE WHEN is_chronic_absent THEN 1 ELSE 0 END)" in block
    assert "  REQUIRED FILTER: eligible_days >= 31" in block
    assert "[TABLES]" in block
    assert f"- {FACT_TABLE} (att):" in block
    assert f"- {SCHOOL_TABLE} (sch):" in block
    assert "subgroup_code (VARCHAR; values: 'SED','EL','SWD','ALL')" in block
    assert "[JOINS]" in block
    assert f"- {JOIN_SQL}" in block
    assert "[RULES]" in block
    assert "Suppress groups with COUNT(DISTINCT student_id_hash) < 5." in block
    assert "before ORDER BY" in block
    assert (
        "Place HAVING before ORDER BY/LIMIT: SELECT … GROUP BY x "
        "HAVING COUNT(DISTINCT student_id_hash) >= 5 ORDER BY …" in block
    )

    # select_ok is enforced in the rendered tables: the hashed key is packed
    # (it is a join-relevant key column) but never printed.
    assert any(c["col_name"] == "student_id_hash" for c in ctx.columns)
    tables_section = block.split("[TABLES]", 1)[1].split("[JOINS]", 1)[0]
    assert "student_id_hash (" not in tables_section

    assert 0 < ctx.estimated_tokens <= TOKEN_BUDGET_TOTAL == 750


def test_unrelated_question_signals_fallback(tmp_path):
    """No concept match -> fallback=True, empty prompt_block, zero tokens."""
    pack = OntologyPack(_compile_text(tmp_path, FIXTURE_YAML))

    ctx = pack.pack_for_query("what is the capital of france")

    assert ctx.fallback is True
    assert ctx.prompt_block == ""
    assert ctx.matched_concepts == []
    assert ctx.joins == []
    assert ctx.columns == []
    assert ctx.estimated_tokens == 0
    assert ctx.bundle_version == BUNDLE_VERSION
    assert ctx.k_anonymity_min == 5


def test_no_school_mention_packs_single_table(tmp_path):
    """Without a school keyword the pack keeps the single required table."""
    pack = OntologyPack(_compile_text(tmp_path, FIXTURE_YAML))

    ctx = pack.pack_for_query("chronic attendance rate by district")

    assert ctx.fallback is False
    assert [c["id"] for c in ctx.matched_concepts] == [METRIC_ID]
    assert ctx.joins == []
    assert {c["table_name"] for c in ctx.columns} == {FACT_TABLE}
    assert "[JOINS]" not in ctx.prompt_block
    assert SCHOOL_TABLE not in ctx.prompt_block


def test_school_mention_without_dim_activates_nothing(tmp_path):
    """A school question on a bundle with no dim_school* table adds no phantom."""
    pack = OntologyPack(_compile_text(tmp_path, _wide_fixture_yaml(), "wide"))

    ctx = pack.pack_for_query("chronic attendance rate by school")

    assert ctx.fallback is False
    assert {c["table_name"] for c in ctx.columns} == {FACT_TABLE}
    assert ctx.joins == []
    assert "[JOINS]" not in ctx.prompt_block


def test_column_budget_stops_after_priority_columns(tmp_path):
    """Pass 3 stops at BUDGET_COLUMNS: concept columns survive, the tail is cut."""
    pack = OntologyPack(_compile_text(tmp_path, _wide_fixture_yaml(), "wide"))

    ctx = pack.pack_for_query("chronic attendance rate")

    names = [c["col_name"] for c in ctx.columns]
    # Concept-SQL mention (priority 0) beats role key (priority 1) and the
    # filler dims (priority 2): the concept columns come first.
    assert set(names[:3]) == {"eligible_days", "is_chronic_absent", "student_id_hash"}
    assert "filler_dim_col_23" in names
    assert "filler_dim_col_24" not in names
    assert "filler_dim_col_39" not in names
    assert sum(c["token_est"] for c in ctx.columns) <= BUDGET_COLUMNS
    assert ctx.estimated_tokens <= TOKEN_BUDGET_TOTAL


def test_max_concepts_cap(tmp_path):
    """Pass 1 never packs more than MAX_CONCEPTS concepts, whatever
    matches (the question carries two tokens so it clears the
    MIN_TOKEN_OVERLAPS qualification, not just the shared synonym)."""
    pack = OntologyPack(_compile_text(tmp_path, _multi_concept_yaml(), "multi"))

    ctx = pack.pack_for_query("packed indicator")

    assert ctx.fallback is False
    assert len(ctx.matched_concepts) == MAX_CONCEPTS
    assert len({c["id"] for c in ctx.matched_concepts}) == MAX_CONCEPTS


# ── Real certification bundle (Task 2 YAML) ─────────────────────────────


def test_certified_yaml_bundle_answers_chronic_absenteeism(tmp_path):
    """The committed certification YAML packs a chronic-absenteeism answer."""
    pack = OntologyPack(_compile_certified(tmp_path))

    ctx = pack.pack_for_query("chronic absenteeism rate by school")

    assert ctx.fallback is False
    assert ctx.bundle_version == "2026.12.01-ossie-cde"
    assert ctx.k_anonymity_min == 5
    matched_ids = {c["id"] for c in ctx.matched_concepts}
    assert matched_ids & CHRONIC_IDS
    assert len(ctx.matched_concepts) <= MAX_CONCEPTS
    assert "k>=5" in ctx.prompt_block
    assert "Suppress groups with COUNT(DISTINCT student_id_hash) < 5." in ctx.prompt_block
    assert "before ORDER BY" in ctx.prompt_block
    assert (
        "Place HAVING before ORDER BY/LIMIT: SELECT … GROUP BY x "
        "HAVING COUNT(DISTINCT student_id_hash) >= 5 ORDER BY …" in ctx.prompt_block
    )

    # The school dim resolves from the bundle: the certified bundle curates
    # main_core.dim_schools (not the reference's pinned singular name), so
    # a school question packs its columns and the mart <-> dim_schools join
    # edge instead of silently losing them to a phantom table.
    assert CERTIFIED_DIM_SCHOOLS in {c["table_name"] for c in ctx.columns}
    assert any(j["join_sql"] == CERTIFIED_SCHOOL_JOIN for j in ctx.joins)
    assert f"- {CERTIFIED_SCHOOL_JOIN}" in ctx.prompt_block
    assert f"- {CERTIFIED_DIM_SCHOOLS} (sch):" in ctx.prompt_block
    assert ctx.estimated_tokens <= TOKEN_BUDGET_TOTAL


# ── Tightened FTS matching (final-review C1(b)) ────────────────────────


def test_single_shared_token_question_falls_back(tmp_path):
    """One generic shared token is not a concept match: an enrollment-
    by-school question shares only "school" with the suspension concept
    (via "out-of-school suspension"), so it falls back to BM25 instead
    of drawing the suspension context."""
    pack = OntologyPack(_compile_certified(tmp_path))

    ctx = pack.pack_for_query("Show enrollment for each school across the last 3 years")

    assert ctx.fallback is True
    assert ctx.matched_concepts == []
    assert ctx.prompt_block == ""


def test_two_distinct_token_overlaps_match_their_concept(tmp_path):
    """>= MIN_TOKEN_OVERLAPS distinct token hits qualify a concept: a
    zero-suspensions-by-school question matches the suspension concept
    and nothing else ("suspensions" + "schools" clear the bar while the
    discipline companion's single "suspension" hit does not)."""
    pack = OntologyPack(_compile_certified(tmp_path))

    ctx = pack.pack_for_query("Which schools had zero suspensions in 2023-24?")

    assert ctx.fallback is False
    assert [c["id"] for c in ctx.matched_concepts] == ["metric.cde_suspension"]


def test_stopword_glue_never_matches_alone(tmp_path):
    """ "from"-class glue tokens drop out of the OR query, so a GPA-trend
    question no longer matches ELA through "Distance from Standard"."""
    pack = OntologyPack(_compile_certified(tmp_path))

    ctx = pack.pack_for_query("Has average GPA improved from 2022-2023 to 2023-2024?")

    assert ctx.fallback is True
    assert ctx.matched_concepts == []


def test_generic_warehouse_nouns_never_match_alone(tmp_path):
    """ "student(s)"/"count(s)"/"level" are question glue in this domain,
    not concept evidence: a homeless-enrollment question mentioning
    "student counts" must not draw the chronic-absenteeism companion
    through "chronic absence count"."""
    pack = OntologyPack(_compile_certified(tmp_path))

    ctx = pack.pack_for_query(
        "Show total homeless student enrollment and doubled-up housing counts by county in 2023-24"
    )

    assert ctx.fallback is True
    assert ctx.matched_concepts == []


# ── Fallback restricted-columns (final-review I3) ──────────────────────


FALLBACK_PRUNED_TABLES = [
    "main_core.fact_attendance",
    "main_staging.stg_cde__enrollment",
]


def test_fallback_context_carries_restricted_columns_for_pruned_tables(tmp_path):
    """I3: on a no-concept-match with the caller's BM25-pruned set, the
    packer loads the bundle's column rows for the bundle-covered tables
    among it — still fallback=True, no concepts, no prompt block — so
    the guard's restricted-column check keeps firing in fallback mode."""
    pack = OntologyPack(_compile_certified(tmp_path))

    ctx = pack.pack_for_query(
        "Show enrollment for each school across the last 3 years",
        pruned_tables=FALLBACK_PRUNED_TABLES,
    )

    assert ctx.fallback is True
    assert ctx.matched_concepts == []
    assert ctx.prompt_block == ""
    # Only the bundle-covered pruned table's columns ride along (the
    # staging table is not in the bundle, so it contributes nothing).
    assert {c["table_name"] for c in ctx.columns} == {"main_core.fact_attendance"}
    hashed = [c for c in ctx.columns if c["col_name"] == "student_id_hash"]
    assert len(hashed) == 1
    assert hashed[0]["select_ok"] is False


def test_fallback_context_without_pruned_tables_stays_bare(tmp_path):
    """Without the pruned set the packer cannot know what the model saw,
    so the fallback context stays bare (backwards-compatible shape)."""
    pack = OntologyPack(_compile_certified(tmp_path))

    ctx = pack.pack_for_query("Show enrollment for each school across the last 3 years")

    assert ctx.fallback is True
    assert ctx.columns == []
    assert ctx.estimated_tokens == 0


def test_fallback_restricted_column_check_fires_through_the_guard(tmp_path):
    """The composition the spec promised: a fallback question over a
    bundle-covered table cannot project the hashed student key
    unchecked — the guard's existing bare-name check works unchanged
    off the packed columns."""
    pack = OntologyPack(_compile_certified(tmp_path))

    question = "Show enrollment for each school across the last 3 years"
    ctx = pack.pack_for_query(question, pruned_tables=FALLBACK_PRUNED_TABLES)
    extras = FALLBACK_PRUNED_TABLES  # what the model actually saw

    direct = validate_hop1_sql(
        "SELECT student_id_hash FROM main_core.fact_attendance",
        ctx,
        extra_allowed_tables=extras,
    )
    assert [v.kind for v in direct.violations] == ["restricted_column_projection"]

    # Aggregates still pass: the block is on direct projection only.
    agg = validate_hop1_sql(
        "SELECT COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance",
        ctx,
        extra_allowed_tables=extras,
    )
    assert agg.is_valid
    assert agg.violations == []


def test_ml1_auto_materializes_missing_db_from_sibling_json(tmp_path):
    """ML-1: opening a missing .db path auto-materializes SQLite FTS5 when
    its sibling .json bundle exists, and closes cleanly as a context manager."""
    db_path = Path(_compile_certified(tmp_path))
    db_path.unlink()
    assert not db_path.exists()

    with OntologyPack(str(db_path)) as pack:
        assert db_path.exists()
        assert pack.source_sha256 != ""
        ctx = pack.pack_for_query("What is the chronic absenteeism rate by school?")
        assert ctx.fallback is False
        assert any(c["id"] == "metric.cde_chronic_absenteeism" for c in ctx.matched_concepts)


def test_m1_token_dedup_and_distinctive_acronym_hits(tmp_path):
    """M1: repeating a single token does not bypass MIN_TOKEN_OVERLAPS, while
    distinctive K-12 accountability acronyms (ELPI, ELA, DFS) qualify on 1 hit."""
    with OntologyPack(_compile_certified(tmp_path)) as pack:
        repeated = pack.pack_for_query("Show rate and rate for each district")
        assert repeated.fallback is True

        elpi = pack.pack_for_query("What is our ELPI?")
        assert elpi.fallback is False
        assert any(c["id"] == "metric.cde_elpi" for c in elpi.matched_concepts)

        dfs = pack.pack_for_query("Show DFS by county")
        assert dfs.fallback is False
        assert any(c["id"] == "metric.cde_ela" for c in dfs.matched_concepts)


def test_non_cde_attendance_el_and_school_summary_questions_do_not_false_match(tmp_path):
    """Regression: student attendance rate, English Learner demographic filters,
    and school+schools singular/plural pairs must not falsely lock onto CDE
    dashboard concepts; cross-domain GPA + discipline keeps fact_academic_records."""
    with OntologyPack(_compile_certified(tmp_path)) as pack:
        # Student attendance rate & EL demographics fall back cleanly to BM25
        for q in (
            "For English Learners, what's the relationship between attendance rate and GPA in 2023-2024?",
            "Categorize students by attendance rate: 'Severe' (<80%), 'At Risk' (80-90%), 'Satisfactory' (>90%) for 2023-2024",
            "Compare average GPA and percentage with good attendance by race/ethnicity for English Learners",
            "Compare school-level average GPA, attendance rate, and high-risk percentage across all schools in school_summary",
        ):
            ctx = pack.pack_for_query(q)
            assert (
                ctx.fallback is True
            ), f"Unexpected concept match for {q!r}: {ctx.matched_concepts}"

        # Real ELPI/ELPAC progress questions still match metric.cde_elpi
        elpi_q = pack.pack_for_query("Show English Learner progress by school")
        assert elpi_q.fallback is False
        assert any(c["id"] == "metric.cde_elpi" for c in elpi_q.matched_concepts)

        # Cross-domain GPA + discipline includes curated fact_academic_records
        cross = pack.pack_for_query(
            "What is the average GPA for students with 3 or more discipline incidents in 2023-2024?",
            pruned_tables=["main_core.fact_discipline", "main_core.fact_academic_records"],
        )
        assert cross.fallback is False
        assert "main_core.fact_academic_records" in {c["table_name"] for c in cross.columns}


def test_risk_view_questions_fall_back_instead_of_locking_onto_cde_chronic_mart(tmp_path):
    """Questions explicitly asking for EWS chronic absenteeism risk scores/levels
    must fall back to BM25 (`v_chronic_absenteeism_risk`) rather than locking onto
    `metric.cde_chronic_absenteeism`."""
    with OntologyPack(_compile_certified(tmp_path)) as pack:
        h21 = pack.pack_for_query(
            "Show student count and average chronic absenteeism risk score by risk level in 2023-2024"
        )
        assert h21.fallback is True
        assert h21.matched_concepts == []

        # Standard CDE chronic absenteeism questions still match the certified metric
        cde_ca = pack.pack_for_query("Show chronic absenteeism rate by school in 2023-24")
        assert cde_ca.fallback is False
        assert any(c["id"] == "metric.cde_chronic_absenteeism" for c in cde_ca.matched_concepts)

        # Student-level attendance rate filtered by suspension must not falsely
        # lock onto mart-only metric.cde_suspension via the word "rate" in "attendance rate"
        a01 = pack.pack_for_query(
            "What's the average attendance rate for students with at least one suspension in 2023-2024?"
        )
        assert a01.fallback is True
        assert a01.matched_concepts == []

        # Genuine CDE suspension rate questions still match metric.cde_suspension
        cde_su = pack.pack_for_query("Show suspension rate by school in 2023-24")
        assert cde_su.fallback is False
        assert any(c["id"] == "metric.cde_suspension" for c in cde_su.matched_concepts)
