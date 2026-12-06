"""test_ontology_compile.py — Ontology bundle compiler (scripts/compile_ontology.py).

Covers the compile_bundle() contract pinned by the ontology-guardrails
task:
  - restricted-PII columns stripped at compile time
  - hashed keys kept but marked select_ok = False
  - blocked schemas excluded (and joins referencing them dropped)
  - metrics without genui_archetypes default via DEFAULT_ARCHETYPES by unit
  - ontology_bundle.db built with FTS5 (concepts_fts MATCH on a synonym)
  - atomic overwrite of both artifacts (compile twice succeeds)

The script lives in scripts/ (outside the nl_query package), so it is
loaded by path via importlib. Every artifact is written under tmp_path —
data/ is gitignored and never touched by this suite.
"""

import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

BUNDLE_VERSION = "2026.12.01-test"
YAML_VERSION = "2026.12.01-ossie-fixture"

FACT_TABLE = "main_analytics.fact_attendance_summary"
SCHOOL_TABLE = "main_core.dim_school"
BLOCKED_TABLE = "main_privacy_sensitive.raw_student_pii"
METRIC_ID = "metric.chronic_absenteeism_rate"

FIXTURE_YAML = f"""\
version: {YAML_VERSION}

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
      - name: student_name
        type: VARCHAR
        role: dim
        pii: restricted
        select_ok: true
      - name: school_code
        type: VARCHAR
        role: dim
        pii: none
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

  - name: {BLOCKED_TABLE}
    grain: student
    columns:
      - name: student_id_hash
        type: VARCHAR
        role: key
      - name: guardian_phone
        type: VARCHAR
        role: dim
        pii: restricted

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
    sql: "att.school_code = sch.school_code"
    cardinality: many_to_one
  - left: {FACT_TABLE}
    right: {BLOCKED_TABLE}
    sql: "att.student_id_hash = rsp.student_id_hash"
    cardinality: many_to_one
"""


def _load_compiler():
    """Import scripts/compile_ontology.py by path (it is not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_fixture(tmp_path: Path) -> Path:
    yaml_path = tmp_path / "ossie_export.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    return yaml_path


def _compile(tmp_path: Path, **kwargs):
    """Write the fixture YAML and compile it into artifacts under tmp_path."""
    compiler = _load_compiler()
    yaml_path = _write_fixture(tmp_path)
    json_out = tmp_path / "ontology_bundle.json"
    db_out = tmp_path / "ontology_bundle.db"
    bundle = compiler.compile_bundle(yaml_path, json_out, db_out, **kwargs)
    return compiler, bundle, json_out, db_out


def test_bundle_dict_fields_and_json_artifact(tmp_path):
    """Bundle dict carries the pinned metadata and round-trips through the JSON artifact."""
    _, bundle, json_out, db_out = _compile(tmp_path, version=BUNDLE_VERSION)

    assert bundle["bundle_version"] == BUNDLE_VERSION
    assert (
        bundle["source_sha256"]
        == hashlib.sha256((tmp_path / "ossie_export.yaml").read_bytes()).hexdigest()
    )
    assert bundle["global_rules"] == {
        "k_anonymity_min": 5,
        "blocked_schemas": ["main_privacy_sensitive"],
    }
    assert json_out.exists()
    assert db_out.exists()
    assert json.loads(json_out.read_text(encoding="utf-8")) == bundle


def test_restricted_column_stripped(tmp_path):
    """pii: restricted columns never reach either artifact."""
    _, bundle, _, db_out = _compile(tmp_path, version=BUNDLE_VERSION)

    fact_cols = {c["name"] for c in bundle["tables"][FACT_TABLE]["columns"]}
    assert "student_name" not in fact_cols
    assert fact_cols == {
        "student_id_hash",
        "school_code",
        "subgroup_code",
        "eligible_days",
        "is_chronic_absent",
    }

    conn = sqlite3.connect(db_out)
    restricted = conn.execute("SELECT col_name FROM columns WHERE pii = 'restricted'").fetchall()
    conn.close()
    assert restricted == []


def test_hashed_column_is_not_selectable(tmp_path):
    """student_id_hash survives compilation as pii=hashed with select_ok=0."""
    _, bundle, _, db_out = _compile(tmp_path, version=BUNDLE_VERSION)

    hashed = next(
        c for c in bundle["tables"][FACT_TABLE]["columns"] if c["name"] == "student_id_hash"
    )
    assert hashed["pii"] == "hashed"
    assert hashed["select_ok"] is False

    conn = sqlite3.connect(db_out)
    row = conn.execute(
        "SELECT pii, select_ok FROM columns WHERE col_name = 'student_id_hash'"
    ).fetchone()
    conn.close()
    assert row == ("hashed", 0)


def test_blocked_schema_dataset_and_join_dropped(tmp_path):
    """main_privacy_sensitive datasets (and joins touching them) are excluded."""
    _, bundle, _, db_out = _compile(tmp_path, version=BUNDLE_VERSION)

    assert set(bundle["tables"]) == {FACT_TABLE, SCHOOL_TABLE}
    assert len(bundle["joins"]) == 1
    assert (bundle["joins"][0]["left"], bundle["joins"][0]["right"]) == (FACT_TABLE, SCHOOL_TABLE)

    conn = sqlite3.connect(db_out)
    n_joins = conn.execute("SELECT COUNT(*) FROM joins").fetchone()[0]
    n_blocked_cols = conn.execute(
        "SELECT COUNT(*) FROM columns WHERE table_name = ?", (BLOCKED_TABLE,)
    ).fetchone()[0]
    conn.close()
    assert n_joins == 1
    assert n_blocked_cols == 0


def test_metric_archetypes_default_from_unit(tmp_path):
    """A metric with no genui_archetypes defaults via DEFAULT_ARCHETYPES[unit]."""
    _, bundle, _, db_out = _compile(tmp_path, version=BUNDLE_VERSION)

    concept = bundle["concepts"][0]
    assert concept["id"] == METRIC_ID
    assert concept["unit"] == "rate_0_1"
    assert concept["genui_archetypes"] == ["KPIGrid", "CategoryBarChart", "TimeSeriesChart"]

    conn = sqlite3.connect(db_out)
    row = conn.execute(
        "SELECT genui_archetypes_json FROM concepts WHERE id = ?", (METRIC_ID,)
    ).fetchone()
    conn.close()
    assert json.loads(row[0]) == concept["genui_archetypes"]


def test_concepts_fts_matches_synonym(tmp_path):
    """concepts_fts (porter unicode61) finds the metric via a synonym term."""
    _, _, _, db_out = _compile(tmp_path, version=BUNDLE_VERSION)

    conn = sqlite3.connect(db_out)
    hits = conn.execute(
        "SELECT concept_id FROM concepts_fts WHERE concepts_fts MATCH ? ORDER BY rank",
        ("attendance",),
    ).fetchall()
    meta_version = conn.execute("SELECT value FROM meta WHERE key = 'bundle_version'").fetchone()[0]
    conn.close()
    assert hits == [(METRIC_ID,)]
    assert meta_version == BUNDLE_VERSION


def test_atomic_overwrite_compile_twice(tmp_path):
    """Compiling over existing artifacts succeeds and leaves no .tmp files behind."""
    compiler = _load_compiler()
    yaml_path = _write_fixture(tmp_path)
    json_out = tmp_path / "ontology_bundle.json"
    db_out = tmp_path / "ontology_bundle.db"

    compiler.compile_bundle(yaml_path, json_out, db_out, version=BUNDLE_VERSION)
    second = compiler.compile_bundle(yaml_path, json_out, db_out, version=BUNDLE_VERSION)

    assert second["bundle_version"] == BUNDLE_VERSION
    assert not list(tmp_path.glob("*.tmp"))

    conn = sqlite3.connect(db_out)
    n_concepts = conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0]
    conn.close()
    assert n_concepts == 1
    assert json.loads(json_out.read_text(encoding="utf-8"))["concepts"][0]["id"] == METRIC_ID


def test_version_falls_back_to_yaml(tmp_path):
    """No explicit version -> the YAML top-level version key is used."""
    _, bundle, _, _ = _compile(tmp_path)
    assert bundle["bundle_version"] == YAML_VERSION


def test_estimate_tokens_is_ceil_over_3_8():
    """Token estimate is max(1, ceil(len/3.8)) with empty text mapping to 0."""
    compiler = _load_compiler()
    assert compiler.estimate_tokens("") == 0
    assert compiler.estimate_tokens("a") == 1
    assert compiler.estimate_tokens("a" * 5) == 2  # ceil(5 / 3.8) = 2
    assert compiler.estimate_tokens("a" * 39) == 11  # ceil(39 / 3.8) = 11


def test_main_cli_writes_artifacts(tmp_path, monkeypatch, capsys):
    """The thin CLI writes both artifacts and reports the compile summary."""
    compiler = _load_compiler()
    yaml_path = _write_fixture(tmp_path)
    json_out = tmp_path / "cli_bundle.json"
    db_out = tmp_path / "cli_bundle.db"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "compile_ontology.py",
            "-i",
            str(yaml_path),
            "--json-out",
            str(json_out),
            "--db-out",
            str(db_out),
            "--version",
            BUNDLE_VERSION,
        ],
    )

    rc = compiler.main()

    assert rc == 0
    assert json_out.exists()
    assert db_out.exists()
    assert "Compiled 1 concepts, 2 tables, 1 joins" in capsys.readouterr().out


def test_main_missing_input_returns_1(tmp_path, monkeypatch, capsys):
    """A missing --input exits 1 with a clear stderr message, writing nothing."""
    compiler = _load_compiler()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "compile_ontology.py",
            "-i",
            str(tmp_path / "missing.yaml"),
            "--json-out",
            str(tmp_path / "never.json"),
            "--db-out",
            str(tmp_path / "never.db"),
        ],
    )

    rc = compiler.main()

    assert rc == 1
    assert "input file not found" in capsys.readouterr().err
    assert not (tmp_path / "never.json").exists()
    assert not (tmp_path / "never.db").exists()
