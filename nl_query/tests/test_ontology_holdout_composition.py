"""test_ontology_holdout_composition.py — Real-bundle composition guarantees.

The final-review's Critical C1 regression net, composed from the two
committed artifacts alone (no warehouse, no BM25, no model):

  - the certified YAML (schema/ossie_cde_indicators.yaml) compiled
    through Task 1's compile_bundle into tmp_path
  - the committed 30-question holdout (nl_query/eval_two_hop_holdout.jsonl)
    supplying each question with its gold_sql

  (a) composition: a real holdout chronic-absenteeism question (d11)
      co-matches the mart concept AND the student-level companion, and
      its gold mart SQL still validates with ZERO violations — the
      companion's `days_enrolled >= 31` + k>=5 demands never contaminate
      a mart-only gold (table scoping)
  (b) the same guarantee generalized to every mart-only gold the plan
      promised to keep passing (d11/d12/d13/e15/g20/h30)
  (c) the anti-contamination sweep over all 30 questions: no
      missing_required_filter or missing_k_anonymity_suppression
      violation is ever attributable to a concept whose required_tables
      do NOT intersect the gold SQL's referenced tables
  (d) scoping must not over-relax: a gold over a k-demanding concept's
      OWN table that skips the certified eligibility filter and cohort
      guard is still rejected (c10's absence_rate >= 0.10 vs the
      certified days_enrolled >= 31 + k>=5 — the certified-vs-gold
      semantic-difference class, documented from runs)
  (e) the matched/fallback stratum the tightened FTS matching lands:
      the CA/suspension/ELA anchor questions stay matched, the
      unrelated anchors fall back, and the fallback count sits in the
      design's ~12/30 band (not 2/30, not 28/30 matched)

The holdout JSONL is read-only here: questions and gold SQLs only.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from ontology_guards import referenced_tables, validate_hop1_sql
from ontology_pack import OntologyPack

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"
CERTIFIED_YAML_PATH = REPO_ROOT / "schema" / "ossie_cde_indicators.yaml"
HOLDOUT_PATH = REPO_ROOT / "nl_query" / "eval_two_hop_holdout.jsonl"

# The mart-only golds the plan promised to keep passing under the
# treatment arm (final-review: all six were rejected pre-fix).
MART_GOLD_IDS = ("d11", "d12", "d13", "e15", "g20", "h30")

# Concept questions that must keep their certified context: the CA
# anchors (b05/d11/d13/e15/h30), the suspension anchors (g20/h23), and
# the ELA anchor (h26, via the CAASPP synonym).
ANCHOR_MATCHED_IDS = ("b05", "d11", "d13", "e15", "g20", "h23", "h26", "h30")

# Unrelated questions that must fall back to the BM25 DDL.
ANCHOR_FALLBACK_IDS = ("a02", "c09", "g19", "h24")


def _load_compiler():
    """Import scripts/compile_ontology.py by path (not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _compile_certified(tmp_path: Path) -> str:
    """Compile the committed certification YAML into a bundle db under tmp_path."""
    compiler = _load_compiler()
    db_out = tmp_path / "certified.db"
    compiler.compile_bundle(CERTIFIED_YAML_PATH, tmp_path / "certified.json", db_out)
    return str(db_out)


def _holdout() -> list[dict]:
    """The 30 committed holdout rows (id, question, gold_sql, ...)."""
    return [
        json.loads(line)
        for line in HOLDOUT_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _holdout_row(question_id: str) -> dict:
    return next(row for row in _holdout() if row["id"] == question_id)


def _referenced(sql: str) -> set[str]:
    return {table.lower() for table in referenced_tables(sql)}


def _scoped_concepts(ctx, sql: str) -> list[dict]:
    refs = _referenced(sql)
    return [
        concept
        for concept in ctx.matched_concepts
        if {table.lower() for table in concept["required_tables"]} & refs
    ]


# ── (a) the composition that would have caught C1 ───────────────────────


def test_real_ca_gold_validates_clean_under_comatched_context(tmp_path):
    """d11 co-matches the mart concept AND the student-level companion;
    its gold mart SQL validates with ZERO violations anyway."""
    pack = OntologyPack(_compile_certified(tmp_path))
    row = _holdout_row("d11")

    ctx = pack.pack_for_query(row["question"])
    assert ctx.fallback is False
    matched_ids = {concept["id"] for concept in ctx.matched_concepts}
    # The co-match is real: both the mart concept and its student-level
    # companion sit in the context, so the zero-violation verdict below
    # is table scoping at work, not an absent companion.
    assert "metric.cde_chronic_absenteeism" in matched_ids
    assert "metric.chronic_absenteeism_student_level" in matched_ids

    result = validate_hop1_sql(row["gold_sql"], ctx)
    assert result.violations == [], result.to_slm_feedback()


# ── (b) every mart-only gold the plan promised to keep passing ──────────


def test_every_mart_gold_validates_clean(tmp_path):
    """All six mart-stratum golds validate with zero violations under
    their own packed contexts — the A/B's primary metric is no longer
    corrupted by construction."""
    pack = OntologyPack(_compile_certified(tmp_path))
    holdout = {row["id"]: row for row in _holdout()}

    for question_id in MART_GOLD_IDS:
        row = holdout[question_id]
        ctx = pack.pack_for_query(row["question"])
        assert ctx.fallback is False, question_id
        result = validate_hop1_sql(row["gold_sql"], ctx)
        assert result.violations == [], (question_id, result.to_slm_feedback())


# ── (c) the anti-contamination sweep over all 30 questions ─────────────


def test_no_cross_concept_contamination_over_the_holdout(tmp_path):
    """For every holdout question: pack its context, guard its gold, and
    assert no missing_required_filter / missing_k_anonymity_suppression
    violation is attributable to a concept whose required_tables do NOT
    intersect the gold SQL's referenced tables — the companion's demands
    never contaminate a mart-only or fact-only gold."""
    pack = OntologyPack(_compile_certified(tmp_path))

    for row in _holdout():
        ctx = pack.pack_for_query(row["question"])
        result = validate_hop1_sql(row["gold_sql"], ctx)
        scoped = _scoped_concepts(ctx, row["gold_sql"])

        scoped_filter_messages = {
            f"Metric `{concept['label']}` requires filter `{required_filter}`."
            for concept in scoped
            for required_filter in concept["required_filters"]
        }
        for violation in result.violations:
            if violation.kind == "missing_required_filter":
                assert violation.message in scoped_filter_messages, (
                    row["id"],
                    f"unscoped concept demand fired: {violation.message}",
                )
            elif violation.kind == "missing_k_anonymity_suppression":
                assert any(concept["requires_k_suppression"] for concept in scoped), (
                    row["id"],
                    "k demand fired with no k-requiring concept scoped to the gold's tables",
                )


# ── (d) scoping must not over-relax ────────────────────────────────────


def test_scoped_companion_demands_still_reject_nonconforming_gold(tmp_path):
    """A gold over a k-demanding concept's OWN table that skips the
    certified eligibility filter and cohort guard is still rejected —
    c10's `absence_rate >= 0.10` does not satisfy the certified
    `days_enrolled >= 31`, and its bare COUNT(DISTINCT ...) has no
    HAVING k guard (the certified-vs-gold semantic-difference class:
    documented from runs, not silently waved through)."""
    pack = OntologyPack(_compile_certified(tmp_path))
    row = _holdout_row("c10")

    ctx = pack.pack_for_query(row["question"])
    assert ctx.fallback is False
    assert any(
        concept["id"] == "metric.chronic_absenteeism_student_level"
        for concept in _scoped_concepts(ctx, row["gold_sql"])
    )

    result = validate_hop1_sql(row["gold_sql"], ctx)
    kinds = {violation.kind for violation in result.violations}
    assert "missing_required_filter" in kinds
    assert "missing_k_anonymity_suppression" in kinds


# ── (e) the matched/fallback stratum on the real holdout ─────────────────


def test_holdout_matched_fallback_stratum(tmp_path):
    """Tightened FTS matching keeps the concept questions matched, sends
    the unrelated questions to the BM25 fallback, and lands the fallback
    stratum in the design's ~12/30 band."""
    pack = OntologyPack(_compile_certified(tmp_path))

    strata = {row["id"]: pack.pack_for_query(row["question"]).fallback for row in _holdout()}
    fallback_ids = sorted(qid for qid, fell_back in strata.items() if fell_back)

    # Tightened FTS matching sends non-CDE questions (GPA, student-level
    # attendance rate, enrollment, FRPM, homeless, restraints, school_summary)
    # to the BM25 fallback while keeping all CDE accountability & discipline
    # anchors matched. 10..19 tolerates synonym-list evolution without letting
    # the loose-match regression back in.
    assert 10 <= len(fallback_ids) <= 19, fallback_ids

    for question_id in ANCHOR_MATCHED_IDS:
        assert strata[question_id] is False, question_id
    for question_id in ANCHOR_FALLBACK_IDS:
        assert strata[question_id] is True, question_id
