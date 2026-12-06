"""test_ontology_integration.py — Harness integration behind --ontology-bundle.

Wires Tasks 3-5 into the real two-hop loop (nl_query/model_inference.py
`generate_two_hop_turn`) and the eval harness (nl_query/eval.py), with
the seeded in-memory warehouse + scripted mock LLM pattern from
test_two_hop_foundation.py — no real model, no data/ writes:

  (a) a guard-violating first attempt is rejected pre-tool, recorded in
      `guard_rejections` with attempt/kind, fed through the real
      `append_tool_turn` retry channel, and the second attempt heals
      the turn (retries_used == 1, final result valid)
  (b) a valid first shot attaches the full provenance record with zero
      rejections, and the packed block replaced the BM25 DDL in the
      prompt; hop2_valid (baseline) stays True while hop2_ontology_valid
      is False for an archetype outside the metric's allowlist
  (c) a no-concept-match question falls back to today's BM25 DDL, the
      pre-tool guard runs against the pruned table set the model
      actually saw, and the turn is not starved (Review Focus 2)
  (d) ontology_pack=None (the default) keeps the turn dict exactly the
      legacy twelve keys — the flag-off path is byte-identical
  (e) eval.py arg parsing: --ontology-bundle <path>.json constructs the
      OntologyPack on the derived <path>.db and passes it into run_eval
  (f) a post-tool rate-bound violation rejects the executed rows,
      consumes a retry, and the healed turn records it in
      post_tool_violations; unparseable Hop 2 leaves the ontology
      verdict at None (fallback synthesis, not generation)
  (g) run_eval(two_hop=True, ontology_pack=...) copies the new turn keys
      into each trace entry
  (h) a guard rejection on the final attempt raises loudly instead of
      executing a rejected query; the raised exception stashes the
      accumulated rejection record (channel + list) and eval.py's
      exception path copies it into the turn-failed trace entry
      (fold-in 1); a fallback turn records the BM25 pruned DDL's token
      estimate as ontology_tokens instead of 0 (fold-in 3), and its
      provenance names the bundle-covered pruned tables (I3)

The fixture certification YAML is authored over the SEEDED warehouse's
main_core.fact_attendance (one rate_0_1 concept with a required filter
and a GenUI allowlist) and compiled through Task 1's compile_bundle
into tmp_path — the tests are hermetic.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(NL_QUERY_DIR) not in sys.path:
    sys.path.insert(0, str(NL_QUERY_DIR))

from model_inference import generate_two_hop_turn  # noqa: E402
from ontology_pack import OntologyPack  # noqa: E402

from training.seed_warehouses import seed_all_warehouses  # noqa: E402

COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Seeded warehouse fixture (test_two_hop_foundation.py pattern) ──────


@pytest.fixture()
def seeded_conn():
    conn = duckdb.connect(":memory:")
    seed_all_warehouses(conn)
    yield conn
    conn.close()


# ── Fixture certification YAML over the seeded warehouse tables ────────

BUNDLE_VERSION = "2026.12.01-integration-fixture"
METRIC_ID = "metric.attendance_absence_rate"
FACT_TABLE = "main_core.fact_attendance"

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
      - name: days_enrolled
        type: BIGINT
        role: measure
        select_ok: true
      - name: days_absent
        type: HUGEINT
        role: measure
        select_ok: true
      - name: attendance_rate
        type: DOUBLE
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
    requires_k_suppression: false
    genui_archetypes: ["KPIGrid", "TimeSeriesChart", "DataTable"]
"""

# Matches the fixture concept via the "absence rate" synonym.
CONCEPT_QUESTION = "What is the average absence rate by school in 2023-2024?"
# Shares no FTS token with the concept's label/synonyms -> fallback.
FALLBACK_QUESTION = "Show average GPA by course in 2023-2024."

VALID_SQL = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    "FROM main_core.fact_attendance WHERE academic_year = '2023-2024' "
    "GROUP BY school_id ORDER BY school_id ASC"
)
# Missing the concept's required filter: rejected pre-tool, never executed.
VIOLATING_SQL = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    "FROM main_core.fact_attendance GROUP BY school_id ORDER BY school_id ASC"
)
# Passes the pre-tool guard, executes, then breaches the rate_0_1 bound
# post-tool (avg days absent per student ~8-12, not a 0-1 rate).
BREACH_SQL = (
    "SELECT school_id, SUM(days_absent) * 1.0 / COUNT(*) AS avg_absence_rate "
    "FROM main_core.fact_attendance WHERE academic_year = '2023-2024' "
    "GROUP BY school_id ORDER BY school_id ASC"
)
FALLBACK_SQL = (
    "SELECT course_id, ROUND(AVG(gpa_points), 2) AS avg_gpa "
    "FROM main_core.fact_academic_records WHERE school_year = '2023-2024' "
    "GROUP BY course_id ORDER BY course_id ASC"
)

VIOLATION_FEEDBACK = (
    "- [missing_required_filter] Metric `Absence Rate` requires filter "
    "`academic_year = '2023-2024'`. Fix: Include `academic_year = '2023-2024'` "
    "in the WHERE clause."
)

HOP2_DATATABLE_JSON = json.dumps(
    {
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "Absence Rate by School",
            "narrative_summary": "Average absence rate per school for 2023-2024.",
            "components": [
                {
                    "component": "DataTable",
                    "columns": ["school_id", "avg_absence_rate"],
                    "default_sort": {"column": "avg_absence_rate", "direction": "desc"},
                }
            ],
        },
    }
)
# Structurally valid but outside the concept's GenUI allowlist: pins the
# separation between hop2_valid (baseline accounting) and the ontology verdict.
HOP2_CATEGORYBAR_JSON = json.dumps(
    {
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "Absence Rate by School",
            "narrative_summary": "Average absence rate per school for 2023-2024.",
            "components": [
                {
                    "component": "CategoryBarChart",
                    "chart_variant": "horizontal",
                    "category_column": "school_id",
                    "value_columns": ["avg_absence_rate"],
                    "value_format": "raw",
                }
            ],
        },
    }
)
HOP2_FALLBACK_DATATABLE_JSON = json.dumps(
    {
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "Average GPA by Course",
            "narrative_summary": "Average GPA per course for 2023-2024.",
            "components": [
                {
                    "component": "DataTable",
                    "columns": ["course_id", "avg_gpa"],
                    "default_sort": {"column": "avg_gpa", "direction": "desc"},
                }
            ],
        },
    }
)

# The flag-off turn dict is exactly today's twelve keys — none of the
# ontology keys may leak into the default path.
LEGACY_TURN_KEYS = {
    "question",
    "pruned_tables",
    "raw_hop1",
    "pred_sql",
    "retries_used",
    "self_healing_errors",
    "result_summary",
    "hop1_gbnf",
    "hop2_gbnf",
    "hop2_call",
    "hop2_valid",
    "hop2_model_valid",
    "hop2_source",
    "hop2_errors",
}
ONTOLOGY_TURN_KEYS = (
    "matched_concepts",
    "ontology_fallback",
    "ontology_tokens",
    "guard_rejections",
    "post_tool_violations",
    "provenance",
    "hop2_ontology_valid",
)


def _load_compiler():
    """Import scripts/compile_ontology.py by path (it is not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def ontology_pack(tmp_path) -> OntologyPack:
    """Compile the fixture certification YAML into tmp_path and open the pack.

    The bundle (JSON + SQLite) is compiled into tmp_path; data/ and
    schema/ are never touched.
    """
    compiler = _load_compiler()
    yaml_path = tmp_path / "fixture.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    db_out = tmp_path / "fixture.db"
    compiler.compile_bundle(yaml_path, tmp_path / "fixture.json", db_out, version=BUNDLE_VERSION)
    return OntologyPack(str(db_out))


def _hop1_envelope(sql: str) -> str:
    """One Hop 1 `execute_duckdb_query` tool-call completion."""
    return json.dumps(
        {
            "tool": "execute_duckdb_query",
            "arguments": {"explanation": "Answer the question with DuckDB SQL.", "sql": sql},
        }
    )


# ── (a) pre-tool guard rejection feeds the retry channel ───────────────


def test_guard_rejection_feeds_retry_channel(seeded_conn, ontology_pack):
    calls = {"hop1": 0}

    def mock_llm(prompt, grammar=None, **_kwargs):
        if grammar and "render_workspace_ui" in grammar:
            return {"choices": [{"text": HOP2_DATATABLE_JSON}]}
        calls["hop1"] += 1
        if calls["hop1"] == 1:
            # Treatment arm: the packer's block replaced the pruned DDL.
            assert "[METRICS]" in prompt
            assert "AVAILABLE WAREHOUSE TABLES (TOP-K PRUNED):" not in prompt
            assert "- [" not in prompt
            return {"choices": [{"text": _hop1_envelope(VIOLATING_SQL)}]}
        # The rejection reached the model through the tool-turn retry
        # channel, exactly like a DuckDB binder error would.
        assert VIOLATION_FEEDBACK in prompt
        return {"choices": [{"text": _hop1_envelope(VALID_SQL)}]}

    turn = generate_two_hop_turn(
        CONCEPT_QUESTION,
        conn=seeded_conn,
        llm=mock_llm,
        k_tables=5,
        max_retries=2,
        ontology_pack=ontology_pack,
    )

    assert calls["hop1"] == 2
    assert turn["guard_rejections"] == [
        {"attempt": 0, "kind": "missing_required_filter", "message": VIOLATION_FEEDBACK}
    ]
    assert turn["retries_used"] == 1
    assert turn["self_healing_errors"] == [
        {"status": "error", "error_type": "OntologyGuardError", "message": VIOLATION_FEEDBACK}
    ]
    assert turn["matched_concepts"] == [METRIC_ID]
    assert turn["ontology_fallback"] is False
    assert turn["post_tool_violations"] == []
    assert turn["result_summary"]["row_count"] == 6
    assert turn["provenance"]["concept_ids"] == [METRIC_ID]
    assert turn["hop2_valid"] is True
    assert turn["hop2_ontology_valid"] is True


# ── (b) valid first shot: provenance attached, zero rejections ─────────


def test_valid_first_shot_attaches_provenance(seeded_conn, ontology_pack):
    prompts = []

    def mock_llm(prompt, grammar=None, **_kwargs):
        prompts.append(prompt)
        if grammar and "render_workspace_ui" in grammar:
            return {"choices": [{"text": HOP2_CATEGORYBAR_JSON}]}
        assert "[METRICS]" in prompt
        assert "AVAILABLE WAREHOUSE TABLES (TOP-K PRUNED):" not in prompt
        return {"choices": [{"text": _hop1_envelope(VALID_SQL)}]}

    turn = generate_two_hop_turn(
        CONCEPT_QUESTION,
        conn=seeded_conn,
        llm=mock_llm,
        k_tables=5,
        max_retries=2,
        ontology_pack=ontology_pack,
    )

    assert len(prompts) == 2  # one Hop 1, one Hop 2 — zero retries
    assert turn["retries_used"] == 0
    assert turn["guard_rejections"] == []
    assert turn["post_tool_violations"] == []
    assert turn["matched_concepts"] == [METRIC_ID]
    assert turn["ontology_fallback"] is False
    assert turn["ontology_tokens"] > 0

    provenance = turn["provenance"]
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
    assert provenance["concept_ids"] == [METRIC_ID]
    assert provenance["source_tables"] == [FACT_TABLE]
    assert provenance["k_anonymity_min"] == 5
    assert provenance["row_count"] == 6
    assert provenance["validated_by"] == "lfed-ontology-guard-py"
    generated_at = datetime.fromisoformat(provenance["generated_at_utc"])
    assert generated_at.utcoffset() is not None  # ISO 8601 with a UTC offset

    # Baseline accounting stays comparable: the call is structurally
    # valid (hop2_valid) while the ontology verdict is separate and False.
    assert turn["hop2_valid"] is True
    assert turn["hop2_ontology_valid"] is False


# ── (c) fallback: BM25 DDL, guards on the pruned set, no starvation ─────


def test_fallback_question_keeps_bm25_ddl_without_starvation(seeded_conn, ontology_pack):
    prompts = []

    def mock_llm(prompt, grammar=None, **_kwargs):
        prompts.append(prompt)
        if grammar and "render_workspace_ui" in grammar:
            return {"choices": [{"text": HOP2_FALLBACK_DATATABLE_JSON}]}
        # Fallback: today's BM25-pruned DDL is the context, not the pack block.
        assert "AVAILABLE WAREHOUSE TABLES (TOP-K PRUNED):" in prompt
        assert "[METRICS]" not in prompt
        return {"choices": [{"text": _hop1_envelope(FALLBACK_SQL)}]}

    turn = generate_two_hop_turn(
        FALLBACK_QUESTION,
        conn=seeded_conn,
        llm=mock_llm,
        k_tables=5,
        max_retries=2,
        ontology_pack=ontology_pack,
    )

    assert turn["ontology_fallback"] is True
    assert turn["matched_concepts"] == []
    # Fold-in 3: a fallback turn records the BM25 pruned DDL's token
    # estimate (ceil(len/3.8)), not 0, so the trace's context-size field
    # compares across arms.
    assert isinstance(turn["ontology_tokens"], int)
    assert turn["ontology_tokens"] > 0
    # No starvation: the guard allowlisted the BM25-pruned set the model
    # actually saw, so the first shot passed and no retry burned.
    assert "main_core.fact_academic_records" in turn["pruned_tables"]
    assert len(prompts) == 2
    assert turn["guard_rejections"] == []
    assert turn["post_tool_violations"] == []
    assert turn["retries_used"] == 0
    assert turn["result_summary"]["row_count"] == 2
    assert turn["provenance"]["concept_ids"] == []
    # I3: the fallback context carries the bundle-covered pruned tables'
    # columns (here main_core.fact_attendance, the fixture bundle's one
    # curated table, which BM25 also pruned into this question's top-5),
    # so the restricted-column check stays live in fallback mode and the
    # provenance names those source tables.
    assert turn["provenance"]["source_tables"] == [FACT_TABLE]
    assert turn["hop2_valid"] is True
    # No matched concepts -> no archetype allowlist constraint.
    assert turn["hop2_ontology_valid"] is True


# ── (d) ontology_pack=None: the flag-off turn is byte-identical ────────


def test_flag_off_turn_dict_has_no_ontology_keys(seeded_conn):
    calls = []

    def mock_llm(prompt, **_kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            # First attempt intentionally uses the wrong column `student_id`
            # (the pre-existing self-healing path, untouched by the pack).
            return {
                "choices": [
                    {
                        "text": json.dumps(
                            {
                                "tool": "execute_duckdb_query",
                                "arguments": {
                                    "explanation": "Initial attempt with wrong column.",
                                    "sql": (
                                        "SELECT school_id, COUNT(DISTINCT student_id) "
                                        "AS student_count FROM main_core.fact_attendance "
                                        "WHERE academic_year = '2023-2024' GROUP BY 1"
                                    ),
                                },
                            }
                        )
                    }
                ]
            }
        assert "Candidate bindings" in prompt
        return {
            "choices": [
                {
                    "text": json.dumps(
                        {
                            "tool": "execute_duckdb_query",
                            "arguments": {
                                "explanation": "Corrected query using student_id_hash.",
                                "sql": (
                                    "SELECT school_id, COUNT(DISTINCT student_id_hash) "
                                    "AS student_count, ROUND(AVG(attendance_rate), 4) "
                                    "AS avg_attendance_rate FROM main_core.fact_attendance "
                                    "WHERE academic_year = '2023-2024' GROUP BY 1 ORDER BY 1 ASC"
                                ),
                            },
                        }
                    )
                }
            ]
        }

    # Hop 2 comes from the next mock call (grammar-bearing).
    def two_hop_mock(prompt, grammar=None, **_kwargs):
        if grammar and "render_workspace_ui" in grammar:
            return {
                "choices": [
                    {
                        "text": json.dumps(
                            {
                                "tool": "render_workspace_ui",
                                "arguments": {
                                    "title": "School Attendance",
                                    "narrative_summary": "Count and rate by school.",
                                    "components": [
                                        {
                                            "component": "DataTable",
                                            "columns": [
                                                "school_id",
                                                "student_count",
                                                "avg_attendance_rate",
                                            ],
                                        }
                                    ],
                                },
                            }
                        )
                    }
                ]
            }
        return mock_llm(prompt, **_kwargs)

    turn = generate_two_hop_turn(
        "Show student count and average attendance rate by school in 2023-2024.",
        conn=seeded_conn,
        llm=two_hop_mock,
        k_tables=5,
        max_retries=2,
    )

    assert set(turn) == LEGACY_TURN_KEYS
    assert not any(key in turn for key in ONTOLOGY_TURN_KEYS)
    # The pre-existing self-healing loop is intact without the pack.
    assert turn["retries_used"] == 1
    assert turn["self_healing_errors"][0]["error_type"] == "BinderError"
    assert turn["result_summary"]["row_count"] == 6
    assert turn["hop2_valid"] is True


# ── (e) eval.py arg parsing derives the .db path ───────────────────────


def test_eval_arg_parses_ontology_bundle(tmp_path, monkeypatch):
    import eval as eval_mod

    compiler = _load_compiler()
    yaml_path = tmp_path / "certification.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    bundle_json = tmp_path / "bundle.json"
    compiler.compile_bundle(yaml_path, bundle_json, tmp_path / "bundle.db", version=BUNDLE_VERSION)

    captured = {}

    def fake_run_eval(*_args, **kwargs):
        captured.clear()
        captured.update(kwargs)
        return None

    monkeypatch.setattr(eval_mod, "run_eval", fake_run_eval)
    test_set = tmp_path / "test.jsonl"
    test_set.write_text(
        json.dumps({"id": "q1", "question": CONCEPT_QUESTION, "gold_sql": VALID_SQL}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "eval.py",
            "--test-set",
            str(test_set),
            "--two-hop",
            "--ontology-bundle",
            str(bundle_json),
        ],
    )
    eval_mod.main()

    pack = captured["ontology_pack"]
    assert isinstance(pack, OntologyPack)
    # The pack opened the derived SQLite path (bundle.json -> bundle.db).
    ctx = pack.pack_for_query(CONCEPT_QUESTION)
    assert ctx.fallback is False
    assert ctx.bundle_version == BUNDLE_VERSION
    assert [c["id"] for c in ctx.matched_concepts] == [METRIC_ID]

    # Flag off: the same entry point passes ontology_pack=None through.
    monkeypatch.setattr(
        sys,
        "argv",
        ["eval.py", "--test-set", str(test_set), "--two-hop"],
    )
    eval_mod.main()
    assert captured["ontology_pack"] is None


# ── (f) post-tool violation feeds the retry channel ────────────────────


def test_post_tool_violation_feeds_retry_channel(seeded_conn, ontology_pack):
    calls = {"hop1": 0}

    def mock_llm(prompt, grammar=None, **_kwargs):
        if grammar and "render_workspace_ui" in grammar:
            # Unparseable Hop 2: fallback synthesis must leave the
            # ontology verdict at None (the payload is not generated).
            return {"choices": [{"text": "no json braces here"}]}
        calls["hop1"] += 1
        if calls["hop1"] == 1:
            return {"choices": [{"text": _hop1_envelope(BREACH_SQL)}]}
        assert "- [rate_out_of_bounds]" in prompt
        return {"choices": [{"text": _hop1_envelope(VALID_SQL)}]}

    turn = generate_two_hop_turn(
        CONCEPT_QUESTION,
        conn=seeded_conn,
        llm=mock_llm,
        k_tables=5,
        max_retries=2,
        ontology_pack=ontology_pack,
    )

    assert calls["hop1"] == 2
    # The pre-tool guard let both queries through; only the rows breached.
    assert turn["guard_rejections"] == []
    assert [v["kind"] for v in turn["post_tool_violations"]] == ["rate_out_of_bounds"]
    assert turn["post_tool_violations"][0]["attempt"] == 0
    assert turn["post_tool_violations"][0]["message"].startswith(
        "- [rate_out_of_bounds] Rate column `avg_absence_rate` has values outside [0.0, 1.0]"
    )
    assert turn["retries_used"] == 1
    assert turn["self_healing_errors"][0]["error_type"] == "OntologyGuardError"
    assert turn["result_summary"]["row_count"] == 6
    assert turn["provenance"]["concept_ids"] == [METRIC_ID]
    assert turn["hop2_ontology_valid"] is None
    assert turn["hop2_valid"] is True


# ── (g) run_eval copies the new turn keys into the trace entry ─────────


def test_run_eval_copies_ontology_keys_into_trace(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, patch

    import eval as eval_mod

    compiler = _load_compiler()
    yaml_path = tmp_path / "certification.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    compiler.compile_bundle(
        yaml_path, tmp_path / "bundle.json", tmp_path / "bundle.db", version=BUNDLE_VERSION
    )
    ontology_pack = OntologyPack(str(tmp_path / "bundle.db"))

    warehouse = tmp_path / "warehouse.duckdb"
    conn = duckdb.connect(str(warehouse))
    seed_all_warehouses(conn)
    conn.close()

    test_set = tmp_path / "test.jsonl"
    test_set.write_text(
        json.dumps(
            {"id": "q1", "question": CONCEPT_QUESTION, "gold_sql": VALID_SQL, "path": "core"}
        )
        + "\n",
        encoding="utf-8",
    )
    traces_path = tmp_path / "traces.jsonl"

    mock_llm = MagicMock()

    def scripted(prompt, **_kwargs):
        if "render_workspace_ui" in _kwargs.get("grammar") or "":
            return {"choices": [{"text": HOP2_DATATABLE_JSON}]}
        return {"choices": [{"text": _hop1_envelope(VALID_SQL)}]}

    mock_llm.side_effect = scripted

    with patch("model_inference.get_model", return_value=mock_llm):
        result = eval_mod.run_eval(
            adapter_repo="mock-adapter",
            test_set_path=str(test_set),
            warehouse_path=str(warehouse),
            two_hop=True,
            traces_path=str(traces_path),
            ontology_pack=ontology_pack,
        )

    assert result.total == 1
    assert result.execution_hits == 1
    assert result.hop2_ui_valid_hits == 1

    lines = [json.loads(line) for line in traces_path.read_text().splitlines()]
    entry = next(line for line in lines if "id" in line)
    assert entry["id"] == "q1"
    assert entry["matched_concepts"] == [METRIC_ID]
    assert entry["ontology_fallback"] is False
    assert isinstance(entry["ontology_tokens"], int)
    assert entry["guard_rejections"] == []
    assert entry["post_tool_violations"] == []
    assert entry["provenance"]["concept_ids"] == [METRIC_ID]
    assert entry["hop2_ontology_valid"] is True
    assert entry["hop2_valid"] is True
    assert entry["execution_match"] is True


# ── (g, cont.) a turn-failed entry keeps its guard rejections ──────────


def test_run_eval_records_rejections_when_turn_fails(tmp_path, monkeypatch):
    """Fold-in 1: when the guard consumes the final attempt and the turn
    raises, eval.py's exception path still records the stashed rejection
    list into the trace entry — the most interesting rejection class
    (what the guard kept rejecting) stays observable."""
    from unittest.mock import MagicMock, patch

    import eval as eval_mod

    compiler = _load_compiler()
    yaml_path = tmp_path / "certification.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    compiler.compile_bundle(
        yaml_path, tmp_path / "bundle.json", tmp_path / "bundle.db", version=BUNDLE_VERSION
    )
    ontology_pack = OntologyPack(str(tmp_path / "bundle.db"))

    warehouse = tmp_path / "warehouse.duckdb"
    conn = duckdb.connect(str(warehouse))
    seed_all_warehouses(conn)
    conn.close()

    test_set = tmp_path / "test.jsonl"
    test_set.write_text(
        json.dumps(
            {"id": "q1", "question": CONCEPT_QUESTION, "gold_sql": VALID_SQL, "path": "core"}
        )
        + "\n",
        encoding="utf-8",
    )
    traces_path = tmp_path / "traces.jsonl"

    mock_llm = MagicMock()

    def scripted(prompt, **_kwargs):
        if "render_workspace_ui" in _kwargs.get("grammar") or "":
            return {"choices": [{"text": HOP2_DATATABLE_JSON}]}
        return {"choices": [{"text": _hop1_envelope(VIOLATING_SQL)}]}

    mock_llm.side_effect = scripted

    with patch("model_inference.get_model", return_value=mock_llm):
        result = eval_mod.run_eval(
            adapter_repo="mock-adapter",
            test_set_path=str(test_set),
            warehouse_path=str(warehouse),
            two_hop=True,
            traces_path=str(traces_path),
            ontology_pack=ontology_pack,
            max_retries=0,
        )

    assert result.errors == 1
    lines = [json.loads(line) for line in traces_path.read_text().splitlines()]
    entry = next(line for line in lines if "id" in line)
    assert entry["id"] == "q1"
    assert "Ontology guard rejected the final Hop 1 attempt" in entry["error"]
    assert entry["execution_match"] is False
    # The stashed record survives the raised turn.
    assert entry["guard_rejections"] == [
        {"attempt": 0, "kind": "missing_required_filter", "message": VIOLATION_FEEDBACK}
    ]


# ── (h) guard rejection on the final attempt raises loudly ─────────────


def test_guard_exhaustion_raises_loudly(seeded_conn, ontology_pack):
    def mock_llm(prompt, grammar=None, **_kwargs):
        if grammar and "render_workspace_ui" in grammar:
            return {"choices": [{"text": HOP2_DATATABLE_JSON}]}
        return {"choices": [{"text": _hop1_envelope(VIOLATING_SQL)}]}

    # Fold-in 1: the raised exception stashes the accumulated rejection
    # record (channel + list) so the eval harness's exception path can
    # keep the most interesting rejection class observable in the trace.
    with pytest.raises(
        ValueError, match="Ontology guard rejected the final Hop 1 attempt"
    ) as excinfo:
        generate_two_hop_turn(
            CONCEPT_QUESTION,
            conn=seeded_conn,
            llm=mock_llm,
            k_tables=5,
            max_retries=0,
            ontology_pack=ontology_pack,
        )
    exc = excinfo.value
    assert getattr(exc, "guard_channel", None) == "guard_rejections"
    assert exc.guard_rejections == [
        {"attempt": 0, "kind": "missing_required_filter", "message": VIOLATION_FEEDBACK}
    ]


def test_post_tool_exhaustion_stashes_post_tool_channel(seeded_conn, ontology_pack):
    """The post-tool rejection channel stashes the same way: the rate
    breach on the final attempt survives as post_tool_violations."""

    def mock_llm(prompt, grammar=None, **_kwargs):
        if grammar and "render_workspace_ui" in grammar:
            return {"choices": [{"text": HOP2_DATATABLE_JSON}]}
        return {"choices": [{"text": _hop1_envelope(BREACH_SQL)}]}

    with pytest.raises(
        ValueError, match="Ontology result guard rejected the final Hop 1 rows"
    ) as excinfo:
        generate_two_hop_turn(
            CONCEPT_QUESTION,
            conn=seeded_conn,
            llm=mock_llm,
            k_tables=5,
            max_retries=0,
            ontology_pack=ontology_pack,
        )
    exc = excinfo.value
    assert getattr(exc, "guard_channel", None) == "post_tool_violations"
    assert [r["kind"] for r in exc.guard_rejections] == ["rate_out_of_bounds"]
    assert exc.guard_rejections[0]["attempt"] == 0
