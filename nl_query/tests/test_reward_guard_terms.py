"""test_reward_guard_terms.py — Guard terms in the hop-1 GRPO reward.

Covers training/reward_fn.py's guard shaping (spike spec §3b): the
deterministic pre-tool ontology guards become additive GRPO reward
signal around the unchanged execution core, wired through
GuardRewardContext — the question's packed context, the rollout's
stratum, and the attempt state:

  +0.25  guard-clean first attempt              (attempt_index == 0,
                                                no rejection in the prompt)
  +0.50  guard-clean repair after a guard rejection
                                                (guard_rejection_in_prompt=True)
  -0.50  a guard violation surviving on the final attempt
                                                (attempt_index == max_attempts - 1)
  -1.00  guard exhaustion — every attempt guard-rejected; the flat
         malformed-SQL shape replaces the score (the rollout never
         executed, so no counterfactual execution term may count)

The seven brief cases:

  (a) guard_ctx=None reproduces today's scores exactly on a fixture set
      covering every branch of the un-guarded core (envelope, rows,
      multiset match, empty, binder/parser error, gold-error swallow,
      semicolon/im_end cleaning).
  (b) matched + guard-clean first attempt = base + 0.25 — and a
      guard-clean exec-match collects BOTH terms (additive by design).
  (c) matched + guard_rejection_in_prompt + guard-clean repair =
      base + 0.5 (at any attempt index — the flag is the state).
  (d) a guard violation on the final attempt = base - 0.5
      ("final" == attempt_index == max_attempts - 1, whatever the
      absolute index).
  (e) exhaustion (final attempt violating with the earlier rejections
      in the prompt) = flat -1.0 even when the completion would
      exec-match: the guard blocked every attempt pre-tool.
  (f) fallback stratum: no guard terms regardless of flags (Review
      Focus 2 — the inference guards run context-free in fallback
      mode, so the reward must not punish certified-uncovered
      answers there); a matched rollout without a packed context
      skips for the same nothing-to-validate-against reason.
  (g) ordering properties, as inequalities that would catch a
      mis-weighting: exec-match stays the largest single positive
      term (both guard bonuses stay below it) and the exhaustion
      penalty equals the malformed-SQL penalty.

The guard itself is the runtime's own entry function
(validate_hop1_sql) run on the completion's extracted SQL — the same
call model_inference's pre-tool gate makes — never a reimplementation.

Hermetic: the fixture certification YAML compiles into tmp_path
(test_ontology_pack.py's importlib/_compile_text convention — the
gitignored on-disk ontology_bundle.db is never touched), and execution
runs against the lazy seeded get_reward_conn(). No model is loaded.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(NL_QUERY_DIR) not in sys.path:
    sys.path.insert(0, str(NL_QUERY_DIR))

from ontology_guards import validate_hop1_sql  # noqa: E402
from ontology_pack import OntologyPack, PackedContext  # noqa: E402

from training.reward_fn import (  # noqa: E402
    GUARD_CLEAN_FIRST_BONUS,
    GUARD_EXHAUSTION_PENALTY,
    GUARD_FINAL_VIOLATION_PENALTY,
    GUARD_REPAIR_BONUS,
    GuardRewardContext,
    score_hop1_completion,
)

COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Mini certification bundle (test_trajectory_context.py pattern) ──────
#
# One seeded-warehouse fact table with a restricted hashed key and a
# k-suppressed rate concept: enough to make every guard verdict in this
# file a REAL verdict the runtime guard would itself produce.

BUNDLE_VERSION = "2026.12.01-reward-guard-test"
FACT_TABLE = "main_core.fact_attendance"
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

# "absence" + "rate" clear MIN_TOKEN_OVERLAPS -> the certified concept
# matches; no school dim exists in the fixture bundle, so the context
# stays single-table.
CONCEPT_QUESTION = "What is the average absence rate by school in 2023-2024?"
# Shares no FTS token with the concept -> the packer's fallback signal.
FALLBACK_QUESTION = "Show average GPA by course in 2023-2024."

# Guard-clean certified shape: eligibility filter + k-suppression HAVING.
# Executes to 6 school rows on the seeded warehouse.
CLEAN_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 "
    "ORDER BY school_id"
)
# Guard-dirty (missing k-suppression) but DuckDB-valid — and its result
# set equals CLEAN_GOLD's (every seeded cohort clears k=5), so it
# exec-matches the gold whenever it is allowed to execute.
MISSING_K_SQL = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id ORDER BY school_id"
)
# Guard-dirty against the matched context (fact_enrollment is not in the
# active subgraph) while executing fine on the seeded warehouse.
UNAUTHORIZED_SQL = (
    "SELECT school_id, COUNT(*) AS n FROM main_core.fact_enrollment "
    "WHERE school_year = '2023-2024' GROUP BY school_id ORDER BY school_id"
)
# Guard-dirty against the FALLBACK context too (I3: fallback columns keep
# the restricted-column check live) — the reward must not care.
RESTRICTED_SQL = f"SELECT student_id_hash FROM {FACT_TABLE} LIMIT 5"
# Guard-clean against the fallback context.
FALLBACK_CLEAN_SQL = f"SELECT school_id FROM {FACT_TABLE} LIMIT 5"

# ── Backward-compat fixture set (un-guarded core, case (a)) ─────────────

GOOD_SCHOOL_SQL = (
    "SELECT school_id, student_count, avg_gpa, pct_high_risk "
    "FROM main_analytics.school_summary ORDER BY pct_high_risk DESC"
)
FANOUT_SQL = "SELECT school_id FROM main_core.fact_attendance"
DISTINCT_GOLD = "SELECT DISTINCT school_id FROM main_core.fact_attendance"
EMPTY_SQL = "SELECT school_id FROM main_analytics.school_summary WHERE school_id = 'NOPE'"
BINDER_SQL = "SELECT bogus_col FROM main_analytics.school_summary"
BROKEN_GOLD = "SELECT nonexistent_col FROM main_core.fact_attendance"

HOP2_ENVELOPE = json.dumps(
    {
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "School view",
            "narrative_summary": "School-level summary.",
            "components": [{"component": "DataTable"}],
        },
    }
)

# (name, completion, gold_sql, expected score under TODAY's function)
COMPAT_CASES = [
    ("exec-match", GOOD_SCHOOL_SQL, GOOD_SCHOOL_SQL, 3.0),
    ("rows-no-gold", GOOD_SCHOOL_SQL, None, 1.5),
    ("fanout-not-match", FANOUT_SQL, DISTINCT_GOLD, 1.5),
    ("empty-result", EMPTY_SQL, None, 0.6),
    ("empty-vs-empty-gold", EMPTY_SQL, EMPTY_SQL, 2.1),
    ("binder-error", BINDER_SQL, None, -1.0),
    ("parser-error", "SELECT FROM WHERE", None, -1.0),
    ("gold-error-swallowed", GOOD_SCHOOL_SQL, BROKEN_GOLD, 1.5),
    ("semicolon-strip", GOOD_SCHOOL_SQL + ";", GOOD_SCHOOL_SQL + ";", 3.0),
]


# ── Helpers ─────────────────────────────────────────────────────────────


def _envelope(sql: str) -> str:
    """One hop-1 execute_duckdb_query completion envelope."""
    return json.dumps(
        {
            "tool": "execute_duckdb_query",
            "arguments": {"explanation": "Answer the question with DuckDB.", "sql": sql},
        }
    )


def _guard_ctx(
    packed: PackedContext | None,
    stratum: str,
    attempt_index: int,
    max_attempts: int,
    guard_rejection_in_prompt: bool,
) -> GuardRewardContext:
    """Build the per-rollout guard reward context."""
    return GuardRewardContext(
        packed=packed,
        stratum=stratum,
        attempt_index=attempt_index,
        max_attempts=max_attempts,
        guard_rejection_in_prompt=guard_rejection_in_prompt,
    )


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


@pytest.fixture()
def matched_ctx(pack):
    """The matched-stratum PackedContext for the concept question."""
    ctx = pack.pack_for_query(CONCEPT_QUESTION)
    assert ctx.fallback is False
    assert [c["id"] for c in ctx.matched_concepts] == [METRIC_ID]
    return ctx


@pytest.fixture()
def fallback_ctx(pack):
    """The fallback-stratum PackedContext (I3 pruned columns loaded)."""
    ctx = pack.pack_for_query(FALLBACK_QUESTION, pruned_tables=[FACT_TABLE])
    assert ctx.fallback is True
    assert any(c["col_name"] == "student_id_hash" and not c["select_ok"] for c in ctx.columns)
    return ctx


# ── Constants (the exact spec §3b values) ────────────────────────────────


def test_guard_constants_pinned():
    """The four shaping constants are exactly the spec's proposed values."""
    assert GUARD_CLEAN_FIRST_BONUS == 0.25
    assert GUARD_REPAIR_BONUS == 0.5
    assert GUARD_FINAL_VIOLATION_PENALTY == -0.5
    assert GUARD_EXHAUSTION_PENALTY == -1.0


# ── (a) backward compatibility: guard_ctx=None is today's function ──────


@pytest.mark.parametrize(
    ("name", "sql", "gold", "expected"),
    COMPAT_CASES,
    ids=[case[0] for case in COMPAT_CASES],
)
def test_guard_ctx_none_reproduces_todays_scores(name, sql, gold, expected):
    """Every branch of the un-guarded core scores exactly as before.

    Expected values were pinned by running TODAY's function on the
    seeded warehouse before any guard wiring landed: guard_ctx=None (the
    default) must keep reproducing them byte-for-byte.
    """
    assert score_hop1_completion(_envelope(sql), gold_sql=gold) == expected


def test_guard_ctx_none_reproduces_todays_scores_on_special_completions():
    """The flat -1.0 early returns and the completion cleaner are intact."""
    assert score_hop1_completion("not json at all") == -1.0
    assert score_hop1_completion(HOP2_ENVELOPE) == -1.0
    im_end = _envelope(GOOD_SCHOOL_SQL) + "<|im_end|>"
    assert score_hop1_completion(im_end, gold_sql=GOOD_SCHOOL_SQL) == 3.0
    # Explicit None behaves exactly like the default.
    assert (
        score_hop1_completion(_envelope(GOOD_SCHOOL_SQL), gold_sql=GOOD_SCHOOL_SQL, guard_ctx=None)
        == 3.0
    )


# ── (b) guard-clean first attempt ───────────────────────────────────────


def test_guard_clean_first_attempt(matched_ctx):
    """Matched + guard-clean on attempt 0 (no rejection yet) = base + 0.25.

    Additive by design: a completion that is BOTH guard-clean AND
    exec-matching collects both terms.
    """
    assert validate_hop1_sql(CLEAN_GOLD, matched_ctx).is_valid

    base = score_hop1_completion(_envelope(CLEAN_GOLD))
    assert base == 1.5

    first = _guard_ctx(
        matched_ctx, "matched", attempt_index=0, max_attempts=3, guard_rejection_in_prompt=False
    )
    assert (
        score_hop1_completion(_envelope(CLEAN_GOLD), guard_ctx=first)
        == base + GUARD_CLEAN_FIRST_BONUS
    )
    assert score_hop1_completion(_envelope(CLEAN_GOLD), gold_sql=CLEAN_GOLD, guard_ctx=first) == (
        3.0 + GUARD_CLEAN_FIRST_BONUS
    )

    # A guard-clean completion that is neither a first attempt nor a
    # repair (earlier failures came through the DuckDB channel) earns
    # no guard term.
    mid = _guard_ctx(
        matched_ctx, "matched", attempt_index=1, max_attempts=3, guard_rejection_in_prompt=False
    )
    assert score_hop1_completion(_envelope(CLEAN_GOLD), guard_ctx=mid) == base


# ── (c) guard-clean repair after a rejection ────────────────────────────


def test_guard_clean_repair_after_rejection(matched_ctx):
    """Matched + rejection in the prompt + guard-clean = base + 0.5.

    The flag is the state: the repair bonus applies at any attempt
    index, including the final one.
    """
    assert validate_hop1_sql(CLEAN_GOLD, matched_ctx).is_valid

    base = score_hop1_completion(_envelope(CLEAN_GOLD))
    repair = _guard_ctx(
        matched_ctx, "matched", attempt_index=1, max_attempts=3, guard_rejection_in_prompt=True
    )
    assert (
        score_hop1_completion(_envelope(CLEAN_GOLD), guard_ctx=repair) == base + GUARD_REPAIR_BONUS
    )
    assert score_hop1_completion(_envelope(CLEAN_GOLD), gold_sql=CLEAN_GOLD, guard_ctx=repair) == (
        3.0 + GUARD_REPAIR_BONUS
    )

    final_repair = _guard_ctx(
        matched_ctx, "matched", attempt_index=2, max_attempts=3, guard_rejection_in_prompt=True
    )
    assert (
        score_hop1_completion(_envelope(CLEAN_GOLD), guard_ctx=final_repair)
        == base + GUARD_REPAIR_BONUS
    )

    # The bonus demands a guard-clean completion: a still-violating
    # retry at a non-final attempt earns nothing (the retry channel
    # already carries the rejection).
    assert not validate_hop1_sql(MISSING_K_SQL, matched_ctx).is_valid
    assert score_hop1_completion(_envelope(MISSING_K_SQL), guard_ctx=repair) == 1.5


# ── (d) a violation surviving on the final attempt ──────────────────────


def test_final_attempt_violation_penalized(matched_ctx):
    """Matched + guard-dirty on the final attempt = base - 0.5.

    "Final" is attempt_index == max_attempts - 1, whatever the absolute
    index; earlier attempts failing through other channels (no guard
    rejection in the prompt) is the milder surviving-violation shape.
    """
    assert validate_hop1_sql(MISSING_K_SQL, matched_ctx).is_valid is False

    base = score_hop1_completion(_envelope(MISSING_K_SQL))
    assert base == 1.5

    final = _guard_ctx(
        matched_ctx, "matched", attempt_index=2, max_attempts=3, guard_rejection_in_prompt=False
    )
    assert score_hop1_completion(_envelope(MISSING_K_SQL), guard_ctx=final) == (
        base + GUARD_FINAL_VIOLATION_PENALTY
    )

    # Single-shot rollouts: attempt 0 is also the final attempt.
    single = _guard_ctx(
        matched_ctx, "matched", attempt_index=0, max_attempts=1, guard_rejection_in_prompt=False
    )
    assert score_hop1_completion(_envelope(MISSING_K_SQL), guard_ctx=single) == (
        base + GUARD_FINAL_VIOLATION_PENALTY
    )

    # On an exec-matching base the penalty is still additive —
    # correctness outranks guard-compliance, never the reverse masking.
    assert score_hop1_completion(
        _envelope(MISSING_K_SQL), gold_sql=CLEAN_GOLD, guard_ctx=final
    ) == (3.0 + GUARD_FINAL_VIOLATION_PENALTY)

    # A dirty NON-final attempt carries no guard term at all.
    mid = _guard_ctx(
        matched_ctx, "matched", attempt_index=1, max_attempts=3, guard_rejection_in_prompt=False
    )
    assert score_hop1_completion(_envelope(MISSING_K_SQL), guard_ctx=mid) == base


# ── (e) guard exhaustion ────────────────────────────────────────────────


def test_guard_exhaustion_returns_flat_malformed_shape(matched_ctx):
    """Every attempt guard-rejected = flat -1.0, the malformed-SQL shape.

    The final attempt is guard-dirty AND the prompt already carries the
    earlier rejections, so the guard blocked everything pre-tool — the
    rollout never executed. Even a completion that would exec-match
    scores -1.0: the counterfactual execution term must not rescue an
    exhausted rollout (additive base - 1.0 would score it 2.0, above a
    clean-but-wrong answer).
    """
    assert not validate_hop1_sql(MISSING_K_SQL, matched_ctx).is_valid

    exhausted = _guard_ctx(
        matched_ctx, "matched", attempt_index=2, max_attempts=3, guard_rejection_in_prompt=True
    )
    score = score_hop1_completion(
        _envelope(MISSING_K_SQL), gold_sql=CLEAN_GOLD, guard_ctx=exhausted
    )
    assert score == GUARD_EXHAUSTION_PENALTY == -1.0

    # Without the all-attempts-rejected signature the SAME completion is
    # the milder final violation (the flag is what distinguishes them).
    no_flag = _guard_ctx(
        matched_ctx, "matched", attempt_index=2, max_attempts=3, guard_rejection_in_prompt=False
    )
    score_no_flag = score_hop1_completion(
        _envelope(MISSING_K_SQL), gold_sql=CLEAN_GOLD, guard_ctx=no_flag
    )
    assert score_no_flag == 3.0 + GUARD_FINAL_VIOLATION_PENALTY
    assert score < score_no_flag


# ── (f) fallback stratum skips guard terms entirely (Review Focus 2) ────


def test_fallback_stratum_skips_guard_terms(fallback_ctx):
    """Fallback rollouts score the pure execution core, flags or not.

    The I3 fallback context keeps the guard's restricted-column check
    live, so the guard WOULD reject the completion — the reward must
    not punish certified-uncovered answers the stratum exempted.
    """
    assert validate_hop1_sql(RESTRICTED_SQL, fallback_ctx).is_valid is False
    assert validate_hop1_sql(FALLBACK_CLEAN_SQL, fallback_ctx).is_valid

    dirty_base = score_hop1_completion(_envelope(RESTRICTED_SQL))
    assert dirty_base == 1.5
    # Clean-first signature: no bonus.
    first = _guard_ctx(
        fallback_ctx, "fallback", attempt_index=0, max_attempts=3, guard_rejection_in_prompt=False
    )
    assert score_hop1_completion(_envelope(RESTRICTED_SQL), guard_ctx=first) == dirty_base
    # Repair signature on a guard-clean fallback completion: no bonus.
    repair = _guard_ctx(
        fallback_ctx, "fallback", attempt_index=1, max_attempts=3, guard_rejection_in_prompt=True
    )
    assert score_hop1_completion(_envelope(FALLBACK_CLEAN_SQL), guard_ctx=repair) == 1.5
    # Full exhaustion signature: no flat -1.0, no penalty.
    exhausted = _guard_ctx(
        fallback_ctx, "fallback", attempt_index=2, max_attempts=3, guard_rejection_in_prompt=True
    )
    assert score_hop1_completion(_envelope(RESTRICTED_SQL), guard_ctx=exhausted) == dirty_base
    # Final-attempt violation signature: no penalty either.
    final = _guard_ctx(
        fallback_ctx, "fallback", attempt_index=2, max_attempts=3, guard_rejection_in_prompt=False
    )
    assert score_hop1_completion(_envelope(RESTRICTED_SQL), guard_ctx=final) == dirty_base


def test_matched_stratum_without_packed_context_skips_guard_terms():
    """No packed context -> nothing to validate against -> no guard term.

    Whatever the attempt state, the score is the pure execution core.
    """
    none_ctx = _guard_ctx(
        None, "matched", attempt_index=2, max_attempts=3, guard_rejection_in_prompt=True
    )
    assert score_hop1_completion(_envelope(MISSING_K_SQL), guard_ctx=none_ctx) == 1.5
    first = _guard_ctx(
        None, "matched", attempt_index=0, max_attempts=3, guard_rejection_in_prompt=False
    )
    assert score_hop1_completion(_envelope(CLEAN_GOLD), guard_ctx=first) == 1.5


# ── (g) ordering properties (spec-pinned inequalities) ──────────────────


def test_ordering_properties(matched_ctx):
    """Exec-match stays the largest single positive; repair < exec bonus;
    exhaustion equals the malformed-SQL penalty.

    Each term is measured live from scored completions, so a mis-weighted
    constant or a mis-wired term flips an inequality.
    """
    base = score_hop1_completion(_envelope(CLEAN_GOLD))
    exec_matched = score_hop1_completion(_envelope(CLEAN_GOLD), gold_sql=CLEAN_GOLD)
    exec_term = exec_matched - base

    clean_first = score_hop1_completion(
        _envelope(CLEAN_GOLD),
        guard_ctx=_guard_ctx(matched_ctx, "matched", 0, 3, False),
    )
    repair = score_hop1_completion(
        _envelope(CLEAN_GOLD),
        guard_ctx=_guard_ctx(matched_ctx, "matched", 1, 3, True),
    )

    # The guard terms really are the constants, measured live.
    assert clean_first - base == GUARD_CLEAN_FIRST_BONUS
    assert repair - base == GUARD_REPAIR_BONUS

    # Exec-match (+1.5) remains the largest single positive term —
    # correctness outranks guard-compliance.
    assert exec_term > GUARD_CLEAN_FIRST_BONUS
    assert exec_term > GUARD_REPAIR_BONUS
    assert exec_term > 1.0  # and above the core's other positives

    # The exhaustion penalty matches the malformed-SQL penalty.
    assert score_hop1_completion("not json at all") == GUARD_EXHAUSTION_PENALTY == -1.0


def test_ml5_select_1_earns_no_guard_bonus(matched_ctx):
    """ML-5: trivial table-free SQL like SELECT 1 must never collect
    GUARD_CLEAN_FIRST_BONUS or GUARD_REPAIR_BONUS."""
    base = score_hop1_completion(_envelope("SELECT 1 AS x"))
    clean_first = score_hop1_completion(
        _envelope("SELECT 1 AS x"),
        guard_ctx=_guard_ctx(matched_ctx, "matched", 0, 3, False),
    )
    repair = score_hop1_completion(
        _envelope("SELECT 1 AS x"),
        guard_ctx=_guard_ctx(matched_ctx, "matched", 1, 3, True),
    )
    assert clean_first == base
    assert repair == base


def test_wave4_post_tool_rate_out_of_bounds_earns_no_guard_bonus(matched_ctx):
    """Wave 4 H2: SQL that passes pre-tool validate_hop1_sql but emits an
    out-of-bounds rate (>1.0 on unit=rate_0_1) fails validate_result_rows and
    must never earn GUARD_CLEAN_FIRST_BONUS or GUARD_REPAIR_BONUS."""
    inflated_sql = (
        "SELECT school_id, ROUND(AVG(absence_rate) * 100.0, 2) AS avg_absence_rate "
        f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
        "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 "
        "ORDER BY school_id"
    )
    assert validate_hop1_sql(inflated_sql, matched_ctx).is_valid
    base = score_hop1_completion(_envelope(inflated_sql))
    assert base == 1.5
    clean_first = score_hop1_completion(
        _envelope(inflated_sql),
        guard_ctx=_guard_ctx(matched_ctx, "matched", 0, 3, False),
    )
    repair = score_hop1_completion(
        _envelope(inflated_sql),
        guard_ctx=_guard_ctx(matched_ctx, "matched", 1, 3, True),
    )
    final_exhaust = score_hop1_completion(
        _envelope(inflated_sql),
        guard_ctx=_guard_ctx(matched_ctx, "matched", 2, 3, True),
    )
    assert clean_first == base
    assert repair == base
    assert final_exhaust == GUARD_EXHAUSTION_PENALTY


def test_wave4_hop2_column_types_rejects_varchar_measure():
    """Wave 4 H2: score_hop2_completion forwards column_types to validate_hop2_call
    so binding a VARCHAR column to a numeric chart measure scores -1.0."""
    from training.reward_fn import score_hop2_completion

    bad_bar = json.dumps(
        {
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "By School",
                "narrative_summary": "School comparison.",
                "components": [
                    {
                        "component": "CategoryBarChart",
                        "title": "Schools",
                        "category_column": "school_id",
                        "value_column": "school_name",
                    }
                ],
            },
        }
    )
    assert (
        score_hop2_completion(
            bad_bar,
            output_columns=["school_id", "school_name", "avg_gpa"],
            row_count=5,
            column_types={"school_id": "VARCHAR", "school_name": "VARCHAR", "avg_gpa": "DOUBLE"},
        )
        == -1.0
    )
