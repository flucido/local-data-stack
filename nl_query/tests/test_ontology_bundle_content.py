"""test_ontology_bundle_content.py — Certify the CDE indicator ontology source.

Cross-checks schema/ossie_cde_indicators.yaml against the real warehouse
(the partner-certification floor for the ontology-guardrails experiment):

  (a) every curated dataset and column exists in the warehouse (DESCRIBE)
  (b) every concept's sql_expr combined with its required_filters executes
      read-only and returns >= 1 row; concepts with populated sources
      (CA, suspension, both companions) must yield a non-NULL metric
      value, while the two concepts over known-unpopulated mart columns
      (cde_ela, cde_elpi) have their NULL state pinned explicitly so
      certification cannot pass vacuously
  (c) mart/CDE concepts carry requires_k_suppression == false (suppression is
      enforced at dbt build time); student-level companions carry true
  (d) no main_staging reference anywhere in the YAML (curated tables are
      limited to main_core + main_analytics)
  (e) every genui_archetypes value is one of the six registered React
      archetypes

The YAML is compiled through Task 1's compile_bundle into tmp_path, so the
checks run against exactly what the runtime artifacts would contain.
"""

import importlib.util
import re
from pathlib import Path

import pytest
import yaml
from conftest import warehouse_available

REPO_ROOT = Path(__file__).resolve().parents[2]
YAML_PATH = REPO_ROOT / "schema" / "ossie_cde_indicators.yaml"
COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

MART = "main_analytics.mart_cde_school_accountability"
FACT_ATTENDANCE = "main_core.fact_attendance"
FACT_DISCIPLINE = "main_core.fact_discipline"
FACT_ACADEMIC_RECORDS = "main_core.fact_academic_records"
DIM_SCHOOLS = "main_core.dim_schools"
CURATED_TABLES = {MART, FACT_ATTENDANCE, FACT_DISCIPLINE, FACT_ACADEMIC_RECORDS, DIM_SCHOOLS}
CURATED_SCHEMAS = {"main_core", "main_analytics"}

MART_CONCEPT_IDS = {
    "metric.cde_chronic_absenteeism",
    "metric.cde_suspension",
    "metric.cde_ela",
    "metric.cde_elpi",
}
COMPANION_CONCEPT_IDS = {
    "metric.chronic_absenteeism_student_level",
    "metric.discipline_incidents_student_level",
}
ALL_CONCEPT_IDS = MART_CONCEPT_IDS | COMPANION_CONCEPT_IDS

EXPECTED_K_SUPPRESSION = dict.fromkeys(MART_CONCEPT_IDS, False) | dict.fromkeys(
    COMPANION_CONCEPT_IDS, True
)
EXPECTED_UNITS = {
    "metric.cde_chronic_absenteeism": "pct_0_100",
    "metric.cde_suspension": "pct_0_100",
    "metric.cde_ela": "score",
    "metric.cde_elpi": "pct_0_100",
    "metric.chronic_absenteeism_student_level": "count",
    "metric.discipline_incidents_student_level": "count",
}

# Mart concepts verified unpopulated in the current warehouse snapshot:
# upstream dbt leaves the mart's ELA/ELPAC columns NULL (see the task-2
# report). Their queries must still execute and return a row; the NULL
# state is pinned explicitly so certification cannot pass vacuously.
# Move a concept out of this set when the pipeline lands its data.
KNOWN_UNPOPULATED_CONCEPT_IDS = {"metric.cde_ela", "metric.cde_elpi"}
# Concepts whose sources are populated today: their SQL must produce an
# actual metric value, not merely a row.
POPULATED_CONCEPT_IDS = (MART_CONCEPT_IDS - KNOWN_UNPOPULATED_CONCEPT_IDS) | COMPANION_CONCEPT_IDS

# The six archetypes registered in the desktop GenUI component registry.
REGISTERED_ARCHETYPES = {
    "KPIGrid",
    "TimeSeriesChart",
    "CategoryBarChart",
    "BudgetVarianceChart",
    "DataTable",
    "FilterBar",
}

# Matches the leading column reference of a required_filter predicate.
# (\b only around the word operators: a boundary after a symbol operator
# like ">=" would never match, since "=" is not a word character.)
_FILTER_COLUMN_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s*(>=|<=|<>|!=|=|>|<|\b(?:LIKE|ILIKE|IN)\b)", re.IGNORECASE
)


def _load_compiler():
    """Import scripts/compile_ontology.py by path (it is not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _require_yaml():
    if not YAML_PATH.exists():
        pytest.fail(f"Ontology source YAML not found: {YAML_PATH}")


def _compile(tmp_path: Path) -> dict:
    """Compile the certified YAML into artifacts under tmp_path; return the bundle."""
    _require_yaml()
    compiler = _load_compiler()
    return compiler.compile_bundle(
        input=YAML_PATH,
        json_out=tmp_path / "ontology_bundle.json",
        db_out=tmp_path / "ontology_bundle.db",
        version="2026.12.01-test",
    )


def _concepts_by_id(bundle: dict) -> dict:
    return {c["id"]: c for c in bundle["concepts"]}


def _warehouse_columns(db, table: str) -> set[str]:
    return {row[0] for row in db.execute(f"DESCRIBE {table}").fetchall()}


def test_yaml_source_exists():
    """The certification deliverable itself is present in the repo."""
    assert YAML_PATH.exists(), f"missing ontology source: {YAML_PATH}"


@pytest.mark.skipif(not warehouse_available(), reason="No warehouse available")
class TestOntologyBundleContent:
    """The certified CDE YAML must compile and hold up against the warehouse."""

    # ── (a) curated tables and columns exist ────────────────────────────

    def test_curated_tables_and_columns_exist_in_warehouse(self, tmp_path, db):
        bundle = _compile(tmp_path)

        # The curated set is exactly the five pinned tables — nothing more.
        assert set(bundle["tables"]) == CURATED_TABLES

        # Nothing was silently dropped between YAML and bundle (no blocked
        # schemas, so every authored dataset must survive compilation).
        raw = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
        assert {ds["name"] for ds in raw["datasets"]} == set(bundle["tables"])

        for table, tdata in bundle["tables"].items():
            schema = table.split(".", 1)[0]
            assert schema in CURATED_SCHEMAS, f"non-curated schema: {table}"
            warehouse_cols = _warehouse_columns(db, table)
            assert warehouse_cols, f"no DESCRIBE columns for {table}"
            for col in tdata["columns"]:
                assert (
                    col["name"] in warehouse_cols
                ), f"{table}.{col['name']} does not exist in the warehouse"

    # ── (b) every concept executes read-only with its filters ───────────

    def test_concept_sql_executes_read_only_with_filters(self, tmp_path, db):
        bundle = _compile(tmp_path)

        assert {c["id"] for c in bundle["concepts"]} == ALL_CONCEPT_IDS
        for concept in bundle["concepts"]:
            # required_tables that don't match a curated dataset are silently
            # dropped by the compiler — an empty list means a broken concept.
            assert concept["required_tables"], f"{concept['id']}: no valid required_tables"
            table = concept["required_tables"][0]
            where = ""
            if concept["required_filters"]:
                where = "WHERE " + " AND ".join(concept["required_filters"])
            sql = f"SELECT {concept['sql_expr']} AS metric_value FROM {table} {where}".strip()

            db.execute(f"EXPLAIN {sql}")  # schema-aware parse
            rows = db.execute(sql).fetchall()
            assert len(rows) >= 1, f"{concept['id']}: query returned no rows"
            metric_value = rows[0][0]
            if concept["id"] in KNOWN_UNPOPULATED_CONCEPT_IDS:
                # Pinned: the mart's ELA/ELPAC columns are unpopulated in
                # the current snapshot (upstream dbt issue — see report).
                assert metric_value is None, (
                    f"{concept['id']}: expected the known-unpopulated NULL state; "
                    "move it to the populated set if the mart now carries data"
                )
            else:
                assert (
                    metric_value is not None
                ), f"{concept['id']}: expected a non-NULL metric value from {table}"

    # ── (c) k-suppression flags ──────────────────────────────────────────

    def test_k_suppression_flags(self, tmp_path):
        bundle = _compile(tmp_path)
        concepts = _concepts_by_id(bundle)

        for cid, expected in EXPECTED_K_SUPPRESSION.items():
            assert cid in concepts, f"missing concept: {cid}"
            assert concepts[cid]["requires_k_suppression"] is expected, cid

    # ── (c, cont.) companion eligibility filters reference real columns ──

    def test_companions_carry_cde_eligibility_filters(self, tmp_path, db):
        bundle = _compile(tmp_path)
        concepts = _concepts_by_id(bundle)

        for cid in COMPANION_CONCEPT_IDS:
            concept = concepts[cid]
            assert concept["required_filters"], f"{cid}: expected CDE eligibility filters"

            table = concept["required_tables"][0]
            warehouse_cols = _warehouse_columns(db, table)
            for req_filter in concept["required_filters"]:
                match = _FILTER_COLUMN_RE.match(req_filter)
                assert match, f"{cid}: unparsable required_filter: {req_filter}"
                col = match.group(1)
                assert (
                    col in warehouse_cols
                ), f"{cid}: filter column {col} does not exist in {table}"

    # ── units and archetypes ─────────────────────────────────────────────

    def test_units_pinned(self, tmp_path):
        bundle = _compile(tmp_path)
        concepts = _concepts_by_id(bundle)
        for cid, unit in EXPECTED_UNITS.items():
            assert concepts[cid]["unit"] == unit, cid

    def test_genui_archetypes_are_registered(self, tmp_path):
        """(e) every archetype is one of the six registered React archetypes."""
        bundle = _compile(tmp_path)

        for concept in bundle["concepts"]:
            archetypes = concept["genui_archetypes"]
            assert archetypes, f"{concept['id']}: empty genui_archetypes"
            for archetype in archetypes:
                assert (
                    archetype in REGISTERED_ARCHETYPES
                ), f"{concept['id']}: unregistered archetype {archetype}"

    # ── (d) no staging references anywhere ───────────────────────────────

    def test_no_staging_schema_references(self, tmp_path):
        _require_yaml()
        text = YAML_PATH.read_text(encoding="utf-8")
        assert "main_staging" not in text, "YAML must not reference main_staging"

        bundle = _compile(tmp_path)
        for table in bundle["tables"]:
            assert table.split(".", 1)[0] in CURATED_SCHEMAS, table

    # ── hashed student keys are present but never selectable ─────────────

    def test_hashed_student_keys_not_selectable(self, tmp_path):
        bundle = _compile(tmp_path)

        for table in (FACT_ATTENDANCE, FACT_DISCIPLINE, FACT_ACADEMIC_RECORDS):
            cols = {c["name"]: c for c in bundle["tables"][table]["columns"]}
            for hashed in ("student_id_hash", "teacher_id_hash"):
                if hashed in cols:
                    assert cols[hashed]["pii"] == "hashed", f"{table}.{hashed}"
                    assert cols[hashed]["select_ok"] is False, f"{table}.{hashed}"
