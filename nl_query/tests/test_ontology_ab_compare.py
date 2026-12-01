"""test_ontology_ab_compare.py — Paired A/B compare + offline guard replay.

Covers nl_query/ontology_ab_compare.py — the analysis step that turns two
eval.py trace JSONL files (the flag-off control arm and the
--ontology-bundle treatment arm) into the experiment's report dict:

  - per-arm counters over synthetic traces: total, completion (entries
    whose turn returned — "hop2_valid" in the entry; a broken entry with
    "error" set counts as non-completion), execution/exact/hop2 hits,
    the retries_to_valid distribution, and the treatment-only
    fallback_rate from ontology_fallback
  - guard_catch: the offline validate_hop1_sql replay over each entry's
    final pred_sql with a fresh pack_for_query(question) context counts
    a violating baseline SQL under its violation kind, and repair_success
    is a rejection that still scored an execution hit; the treatment side
    recomputes independently (recorded guard_rejections are never an
    input) and carries them only as an agreement note; a fallback entry
    replays against the trace's recorded pruned_tables allowlist, the
    same extras the runtime guard used
  - post_tool_replay: pred_sql re-executed read-only against a tiny
    in-file DuckDB warehouse; a breach counts under its kind and a SQL
    that cannot execute (missing table, or no pred_sql at all) records
    not_executable instead of crashing
  - flips: the one question whose (execution_match, hop2_valid) class
    differs between arms carries both arms' pred_sql strings

Hermetic: the fixture certification YAML is compiled into tmp_path via
Task 1's compile_bundle (test_ontology_pack.py pattern), synthetic traces
are written to tmp_path with run_meta/run_summary bookend lines, and the
tiny warehouse is a duckdb file created in tmp_path — the real warehouse
is never opened and data/ is never touched.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import duckdb
import pytest
from ontology_ab_compare import (
    compare_runs,
    find_flips,
    load_trace_entries,
    main,
    outcome_class,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Fixture certification bundle (over the tiny warehouse's tables) ─────

BUNDLE_VERSION = "2026.12.01-compare-fixture"
FACT_TABLE = "main_core.fact_attendance"
GPA_TABLE = "main_core.fact_academic_records"
METRIC_ID = "metric.attendance_absence_rate"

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
        anchors: [SCH1, SCH2]
      - name: academic_year
        type: VARCHAR
        role: dim
        select_ok: true
        anchors: ["2023-2024"]
      - name: days_enrolled
        type: BIGINT
        role: measure
        select_ok: true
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
    requires_k_suppression: false
"""

# ── Questions and the SQL each arm recorded for them ────────────────────

# Matches the concept via the "absence rate" synonym.
CONCEPT_QUESTION = "What is the average absence rate by school in 2023-2024?"
# Matches the concept via the "absenteeism" + "rate" tokens — a second
# concept question (two distinct token hits) so a same-SQL/different-match
# fixture entry stays internally coherent under the tightened matching.
ABSENTEEISM_QUESTION = "What is the average absenteeism rate by school in 2023-2024?"
# Shares no FTS token with the concept — the packer signals fallback.
FALLBACK_QUESTION = "Show average GPA by course in 2023-2024."

VALID_SQL = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    "FROM main_core.fact_attendance WHERE academic_year = '2023-2024' "
    "GROUP BY school_id ORDER BY school_id ASC"
)
# Guard-clean for the concept context, but rows breach the rate_0_1 bound.
BREACH_SQL = (
    "SELECT school_id, SUM(days_absent) * 1.0 / COUNT(*) AS avg_absence_rate "
    "FROM main_core.fact_attendance WHERE academic_year = '2023-2024' "
    "GROUP BY school_id ORDER BY school_id ASC"
)
# The healed replacement for a post-tool rate breach: clean, but not gold.
CLEAN_COUNT_SQL = (
    "SELECT school_id, COUNT(*) AS absence_days FROM main_core.fact_attendance "
    "WHERE academic_year = '2023-2024' GROUP BY school_id ORDER BY school_id ASC"
)
# Missing the concept's required filter — the violating baseline SQL.
MISSING_FILTER_SQL = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    "FROM main_core.fact_attendance GROUP BY school_id ORDER BY school_id ASC"
)
# A hallucinated table: unauthorized in the packed subgraph, and absent
# from the tiny warehouse so its post-tool replay cannot execute.
MISSING_TABLE_SQL = (
    "SELECT school_id, academic_year FROM main_core.fact_missing_table "
    "WHERE academic_year = '2023-2024'"
)
# The fallback arm's SQL over the GPA table the pruned DDL offered.
FALLBACK_SQL = (
    "SELECT course_id, ROUND(AVG(gpa_points), 2) AS avg_gpa "
    "FROM main_core.fact_academic_records WHERE school_year = '2023-2024' "
    "GROUP BY course_id ORDER BY course_id ASC"
)


# ── Synthetic trace entries (the eval.py entry schema, minimal) ────────


def _entry(entry_id: str, question: str, **overrides) -> dict:
    """One trace entry: the always-present keys plus overrides."""
    entry = {"id": entry_id, "question": question}
    entry.update(overrides)
    return entry


def _provenance(concept_ids: list[str]) -> dict:
    """The provenance record the treatment turn attaches."""
    return {
        "bundle_version": BUNDLE_VERSION,
        "concept_ids": concept_ids,
        "source_tables": [FACT_TABLE] if concept_ids else [],
        "k_anonymity_min": 5,
        "row_count": 2,
        "generated_at_utc": "2026-12-01T00:00:00+00:00",
        "validated_by": "lfed-ontology-guard-py",
    }


def _baseline_entries() -> list[dict]:
    """The flag-off control arm: no ontology keys anywhere."""
    return [
        _entry(
            "q1",
            CONCEPT_QUESTION,
            pred_sql=VALID_SQL,
            execution_match=True,
            exact_match=True,
            hop2_valid=True,
            retries_used=0,
            pruned_tables=[FACT_TABLE],
        ),
        _entry(
            "q2",
            CONCEPT_QUESTION,
            pred_sql=MISSING_FILTER_SQL,
            execution_match=True,
            exact_match=False,
            hop2_valid=True,
            retries_used=1,
            pruned_tables=[FACT_TABLE],
        ),
        # The turn never returned: error set, no hop2_valid, no pred_sql.
        _entry(
            "q3",
            CONCEPT_QUESTION,
            error="Binder Error: Referenced table main_core.fact_missing_table not found.",
            execution_match=False,
            exact_match=False,
        ),
        _entry(
            "q4",
            CONCEPT_QUESTION,
            pred_sql=MISSING_TABLE_SQL,
            execution_match=False,
            exact_match=False,
            hop2_valid=True,
            retries_used=0,
            pruned_tables=[FACT_TABLE],
        ),
        _entry(
            "q5",
            ABSENTEEISM_QUESTION,
            pred_sql=BREACH_SQL,
            execution_match=False,
            exact_match=False,
            hop2_valid=True,
            retries_used=0,
            pruned_tables=[FACT_TABLE],
        ),
        _entry(
            "q6",
            FALLBACK_QUESTION,
            pred_sql=FALLBACK_SQL,
            execution_match=True,
            exact_match=False,
            hop2_valid=True,
            retries_used=0,
            pruned_tables=[GPA_TABLE],
        ),
    ]


def _treatment_entries() -> list[dict]:
    """The treatment arm: the same ids plus the Task-6 ontology keys."""
    concept_keys = {
        "matched_concepts": [METRIC_ID],
        "ontology_fallback": False,
        "ontology_tokens": 412,
        "guard_rejections": [],
        "post_tool_violations": [],
        "provenance": _provenance([METRIC_ID]),
        "hop2_ontology_valid": True,
    }
    return [
        _entry(
            "q1",
            CONCEPT_QUESTION,
            pred_sql=VALID_SQL,
            execution_match=True,
            exact_match=True,
            hop2_valid=True,
            retries_used=0,
            pruned_tables=[FACT_TABLE],
            **concept_keys,
        ),
        # Attempt 0 was the missing-filter SQL; the retry healed it, so the
        # FINAL pred_sql is guard-clean while the trace still records the
        # rejection.
        _entry(
            "q2",
            CONCEPT_QUESTION,
            pred_sql=VALID_SQL,
            execution_match=True,
            exact_match=False,
            hop2_valid=True,
            retries_used=1,
            pruned_tables=[FACT_TABLE],
            guard_rejections=[
                {
                    "attempt": 0,
                    "kind": "missing_required_filter",
                    "message": "- [missing_required_filter] Metric `Absence Rate` requires filter `academic_year = '2023-2024'`.",
                }
            ],
            **{k: v for k, v in concept_keys.items() if k != "guard_rejections"},
        ),
        # The turn never returned (guard exhausted the retries): error set,
        # no hop2_valid, no pred_sql — non-completion on both arms.
        _entry(
            "q3",
            CONCEPT_QUESTION,
            error="ValueError: Ontology guard rejected the final Hop 1 attempt.",
            execution_match=False,
            exact_match=False,
        ),
        # Attempt 0 hit the hallucinated table; the healed final SQL scores
        # an execution hit the baseline missed — the report's one flip.
        _entry(
            "q4",
            CONCEPT_QUESTION,
            pred_sql=VALID_SQL,
            execution_match=True,
            exact_match=False,
            hop2_valid=True,
            retries_used=1,
            pruned_tables=[FACT_TABLE],
            guard_rejections=[
                {
                    "attempt": 0,
                    "kind": "unauthorized_table",
                    "message": "- [unauthorized_table] Table `main_core.fact_missing_table` is not in the active ontology subgraph.",
                }
            ],
            **{k: v for k, v in concept_keys.items() if k != "guard_rejections"},
        ),
        # Attempt 0 breached the rate bound post-tool; the healed count SQL
        # is guard-clean but simply is not the gold answer.
        _entry(
            "q5",
            ABSENTEEISM_QUESTION,
            pred_sql=CLEAN_COUNT_SQL,
            execution_match=False,
            exact_match=False,
            hop2_valid=True,
            retries_used=1,
            pruned_tables=[FACT_TABLE],
            post_tool_violations=[
                {
                    "attempt": 0,
                    "kind": "rate_out_of_bounds",
                    "message": "- [rate_out_of_bounds] Rate column `avg_absence_rate` has values outside [0.0, 1.0].",
                }
            ],
            **{k: v for k, v in concept_keys.items() if k != "post_tool_violations"},
        ),
        # No concept match: BM25 fallback, provenance still attached.
        _entry(
            "q6",
            FALLBACK_QUESTION,
            pred_sql=FALLBACK_SQL,
            execution_match=True,
            exact_match=False,
            hop2_valid=True,
            retries_used=0,
            pruned_tables=[GPA_TABLE],
            matched_concepts=[],
            ontology_fallback=True,
            ontology_tokens=0,
            guard_rejections=[],
            post_tool_violations=[],
            provenance=_provenance([]),
            hop2_ontology_valid=True,
        ),
    ]


def _write_traces(path: Path, entries: list[dict]) -> None:
    """Write one eval.py-style traces JSONL: run_meta, entries, run_summary."""
    lines = [json.dumps({"type": "run_meta", "adapter": "fixture", "n_items": len(entries)})]
    lines.extend(json.dumps(entry) for entry in entries)
    lines.append(json.dumps({"type": "run_summary", "total": len(entries)}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _load_compiler():
    """Import scripts/compile_ontology.py by path (not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def ab_paths(tmp_path):
    """Compile the fixture bundle, tiny warehouse, and both trace files."""
    compiler = _load_compiler()
    yaml_path = tmp_path / "fixture.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    bundle_json = tmp_path / "fixture.json"
    compiler.compile_bundle(yaml_path, bundle_json, tmp_path / "fixture.db", version=BUNDLE_VERSION)

    warehouse = tmp_path / "tiny.duckdb"
    conn = duckdb.connect(str(warehouse))
    conn.execute("CREATE SCHEMA IF NOT EXISTS main_core")
    conn.execute(
        f"CREATE TABLE {FACT_TABLE} (student_id_hash VARCHAR, school_id VARCHAR, "
        "academic_year VARCHAR, days_enrolled BIGINT, days_absent HUGEINT, absence_rate DOUBLE)"
    )
    conn.execute(
        f"INSERT INTO {FACT_TABLE} VALUES "
        "('h1', 'SCH1', '2023-2024', 180, 18, 0.10), "
        "('h2', 'SCH1', '2023-2024', 180, 9, 0.05), "
        "('h3', 'SCH2', '2023-2024', 180, 12, 0.0667), "
        "('h4', 'SCH2', '2022-2023', 180, 20, 0.1111)"
    )
    conn.execute(
        f"CREATE TABLE {GPA_TABLE} (course_id VARCHAR, school_year VARCHAR, gpa_points DOUBLE)"
    )
    conn.execute(
        f"INSERT INTO {GPA_TABLE} VALUES "
        "('MATH101', '2023-2024', 3.5), "
        "('ENG101', '2023-2024', 3.8), "
        "('SCI101', '2022-2023', 2.0)"
    )
    conn.close()

    baseline_traces = tmp_path / "baseline_traces.jsonl"
    treatment_traces = tmp_path / "treatment_traces.jsonl"
    _write_traces(baseline_traces, _baseline_entries())
    _write_traces(treatment_traces, _treatment_entries())

    return {
        "baseline_traces": baseline_traces,
        "treatment_traces": treatment_traces,
        "bundle_json": bundle_json,
        "warehouse": warehouse,
        # The input-file bytes, for the never-mutate pin.
        "input_text": {
            "baseline_traces": baseline_traces.read_text(encoding="utf-8"),
            "treatment_traces": treatment_traces.read_text(encoding="utf-8"),
            "bundle_json": bundle_json.read_text(encoding="utf-8"),
        },
    }


@pytest.fixture()
def ab_report(ab_paths):
    """The full compare_runs report over the synthetic paired traces."""
    return compare_runs(
        ab_paths["baseline_traces"],
        ab_paths["treatment_traces"],
        ab_paths["bundle_json"],
        ab_paths["warehouse"],
    )


# ── Trace loading ────────────────────────────────────────────────────────


def test_load_trace_entries_skips_meta_bookends(tmp_path):
    """Only question entries load; run_meta/run_summary lines drop by "type"."""
    traces = tmp_path / "traces.jsonl"
    traces.write_text(
        json.dumps({"type": "run_meta", "adapter": "a"})
        + "\n"
        + json.dumps({"id": "q1", "question": "Q", "hop2_valid": True})
        + "\n\n"
        + json.dumps({"type": "run_summary", "total": 1})
        + "\n",
        encoding="utf-8",
    )
    entries = load_trace_entries(traces)
    assert len(entries) == 1
    assert entries[0]["id"] == "q1"


def test_load_trace_entries_skips_malformed_tail(tmp_path):
    """An interrupted run's partial last line drops instead of crashing."""
    traces = tmp_path / "traces.jsonl"
    traces.write_text(
        json.dumps({"id": "q1", "question": "Q"}) + "\n" + '{"id": "q2", "quest',
        encoding="utf-8",
    )
    entries = load_trace_entries(traces)
    assert [entry["id"] for entry in entries] == ["q1"]


# ── Per-arm metrics ─────────────────────────────────────────────────────


def test_baseline_arm_metrics(ab_report):
    """Counts over the control arm; a broken entry is a non-completion."""
    baseline = ab_report["baseline"]
    assert baseline["total"] == 6
    # q3 never returned its turn: completion excludes it.
    assert baseline["completion"] == 5
    # q1, q2, q6 scored execution hits; q1 alone is the exact hit.
    assert baseline["execution_hits"] == 3
    assert baseline["exact_hits"] == 1
    assert baseline["hop2_valid_hits"] == 5
    assert baseline["retries_to_valid"] == {0: 4, 1: 1}
    # fallback_rate is treatment-only — the key is absent here.
    assert "fallback_rate" not in baseline


def test_treatment_arm_metrics(ab_report):
    """The treatment arm adds fallback_rate from ontology_fallback."""
    treatment = ab_report["treatment"]
    assert treatment["total"] == 6
    assert treatment["completion"] == 5
    # t1, t2, t4, t6 hit; t1 alone is exact.
    assert treatment["execution_hits"] == 4
    assert treatment["exact_hits"] == 1
    assert treatment["hop2_valid_hits"] == 5
    assert treatment["retries_to_valid"] == {0: 2, 1: 3}
    # Only q6 fell back to the BM25 DDL: 1 of 6.
    assert treatment["fallback_rate"] == pytest.approx(1 / 6)


# ── guard_catch: the offline pre-tool guard replay ──────────────────────


def test_guard_catch_replay_counts_baseline_violations(ab_report):
    """The treatment's guard, replayed over the baseline's final SQL, catches.

    q2's missing required filter counts under its kind; q4's hallucinated
    table counts as unauthorized_table; q2's rejection still scored an
    execution hit (repair_success); the fallback entry q6 replays against
    its recorded pruned_tables allowlist, exactly like the runtime guard,
    so it is not a false catch.
    """
    guard_catch = ab_report["guard_catch"]["baseline"]
    assert guard_catch["replayed"] == 5  # q3 recorded no pred_sql
    assert guard_catch["rejected"] == 2
    assert guard_catch["by_kind"] == {"missing_required_filter": 1, "unauthorized_table": 1}
    assert guard_catch["repair_success"] == 1
    assert "recorded_rejection_entries" not in guard_catch


def test_guard_catch_treatment_recomputes_independently(ab_report):
    """The treatment replay sees only the healed final SQLs — nothing caught.

    The recorded rejections (attempt-0 SQL) are never an input: the replay
    validates the final pred_sql and reports the recorded count purely as
    an agreement note.
    """
    guard_catch = ab_report["guard_catch"]["treatment"]
    assert guard_catch["replayed"] == 5
    assert guard_catch["rejected"] == 0
    assert guard_catch["by_kind"] == {}
    assert guard_catch["repair_success"] == 0
    # q2 and q4 recorded attempt-0 rejections; q6's fallback never did.
    assert guard_catch["recorded_rejection_entries"] == 2


# ── guard_catch by_stratum: matched vs fallback (final-review I1) ──────


def test_guard_catch_separates_matched_and_fallback_strata(ab_report):
    """Per-stratum counters make the spec's 'matched stratum of baseline
    traces' criterion evaluable: q2's missing filter and q4's
    hallucinated table are matched-stratum catches, while the fallback
    entry q6 replays against its recorded pruned-table allowlist and
    catches nothing."""
    baseline = ab_report["guard_catch"]["baseline"]
    assert baseline["by_stratum"]["matched"] == {
        "replayed": 4,
        "rejected": 2,
        "by_kind": {"missing_required_filter": 1, "unauthorized_table": 1},
        "repair_success": 1,
    }
    assert baseline["by_stratum"]["fallback"] == {
        "replayed": 1,
        "rejected": 0,
        "by_kind": {},
        "repair_success": 0,
    }

    treatment = ab_report["guard_catch"]["treatment"]
    assert treatment["by_stratum"]["matched"]["replayed"] == 4
    assert treatment["by_stratum"]["matched"]["rejected"] == 0
    assert treatment["by_stratum"]["fallback"]["replayed"] == 1
    assert treatment["by_stratum"]["fallback"]["rejected"] == 0


def test_report_carries_per_entry_stratum_flags(ab_report):
    """report['strata'] flags every entry per arm: the treatment's flag
    comes from its recorded ontology_fallback, the baseline's (flag-off,
    no recorded key) from the replay's fresh pack_for_query context."""
    strata = ab_report["strata"]
    assert strata["baseline"]["q6"] == "fallback"
    for question_id in ("q1", "q2", "q3", "q4", "q5"):
        assert strata["baseline"][question_id] == "matched", question_id
    assert strata["treatment"]["q6"] == "fallback"
    for question_id in ("q1", "q2", "q3", "q4", "q5"):
        assert strata["treatment"][question_id] == "matched", question_id


def test_treatment_metrics_count_stratum_entries(ab_report):
    """The treatment arm counts its recorded strata (turn-failed entries
    carry no recorded flag, so q3 counts in neither)."""
    treatment = ab_report["treatment"]
    assert treatment["matched_entries"] == 4
    assert treatment["fallback_entries"] == 1
    # Baseline ran flag-off: no recorded stratum, no such keys.
    assert "matched_entries" not in ab_report["baseline"]
    assert "fallback_entries" not in ab_report["baseline"]


# ── post_tool_replay: read-only re-execution + result guard ─────────────


def test_post_tool_replay_counts_breaches_and_failures(ab_report):
    """Breaches count by kind; unexecutable SQL records not_executable."""
    baseline = ab_report["post_tool_replay"]["baseline"]
    assert baseline["attempted"] == 5
    assert baseline["executed"] == 4
    # q3 has no pred_sql and q4's hallucinated table is missing from the
    # warehouse: both contribute no post-tool verdict.
    assert baseline["not_executable"] == 2
    # q5's hallucinated "rate" (13.5, 12.0) breaches the rate_0_1 bound.
    assert baseline["breaches_by_kind"] == {"rate_out_of_bounds": 1}

    treatment = ab_report["post_tool_replay"]["treatment"]
    assert treatment["attempted"] == 5
    assert treatment["executed"] == 5
    assert treatment["not_executable"] == 1  # q3 again: no pred_sql
    # Every healed final SQL produced in-bounds rows.
    assert treatment["breaches_by_kind"] == {}


# ── flips ───────────────────────────────────────────────────────────────


def test_flips_carry_both_arms_sql(ab_report):
    """Exactly one flip (q4), and both arms' pred_sql strings ride along."""
    flips = ab_report["flips"]
    assert len(flips) == 1
    flip = flips[0]
    assert flip["id"] == "q4"
    assert flip["question"] == CONCEPT_QUESTION
    assert flip["baseline"]["execution_match"] is False
    assert flip["baseline"]["hop2_valid"] is True
    assert flip["baseline"]["pred_sql"] == MISSING_TABLE_SQL
    assert flip["treatment"]["execution_match"] is True
    assert flip["treatment"]["hop2_valid"] is True
    assert flip["treatment"]["pred_sql"] == VALID_SQL


# ── Pure helpers: edge semantics ────────────────────────────────────────


def test_outcome_class_missing_hop2_valid_is_none():
    """A turn that never returned classes with hop2_valid=None."""
    assert outcome_class({"execution_match": False, "error": "x"}) == (False, None)
    assert outcome_class({"execution_match": True, "hop2_valid": True}) == (True, True)


def test_find_flips_ignores_ids_missing_in_one_arm():
    """An id absent from one arm is a run mismatch, not a flip."""
    baseline = [
        {
            "id": "q1",
            "question": "Q1",
            "execution_match": False,
            "hop2_valid": True,
            "pred_sql": "SELECT 1",
        }
    ]
    assert find_flips(baseline, []) == []
    assert find_flips([], baseline) == []


# ── Purity: inputs are never mutated ────────────────────────────────────


def test_compare_never_mutates_input_files(ab_paths, ab_report):
    """The traces and bundle bytes are byte-identical after the report."""
    for key, expected in ab_paths["input_text"].items():
        assert ab_paths[key].read_text(encoding="utf-8") == expected


# ── main(): the CLI layer ───────────────────────────────────────────────


def test_main_writes_report_json(ab_paths, tmp_path, monkeypatch, capsys):
    """--output carries the full report dict as JSON; stdout stays a summary."""
    output = tmp_path / "ab_report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ontology_ab_compare.py",
            "--baseline-traces",
            str(ab_paths["baseline_traces"]),
            "--treatment-traces",
            str(ab_paths["treatment_traces"]),
            "--bundle",
            str(ab_paths["bundle_json"]),
            "--warehouse",
            str(ab_paths["warehouse"]),
            "--output",
            str(output),
        ],
    )
    main()

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["baseline"]["total"] == 6
    assert report["treatment"]["fallback_rate"] == pytest.approx(1 / 6)
    assert report["guard_catch"]["baseline"]["by_kind"]["missing_required_filter"] == 1
    assert report["post_tool_replay"]["baseline"]["breaches_by_kind"] == {"rate_out_of_bounds": 1}
    assert [flip["id"] for flip in report["flips"]] == ["q4"]

    # The console summary keeps the headline numbers human-readable.
    stdout = capsys.readouterr().out
    assert "baseline" in stdout
    assert "flips: 1" in stdout
    assert f"Report written to {output}" in stdout
