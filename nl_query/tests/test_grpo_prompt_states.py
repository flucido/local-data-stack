"""test_grpo_prompt_states.py — the GRPO prompt-state sampler (Task 9).

Covers training/modal_train_slm.py's `build_grpo_prompt_states` + the
rewired `run_execution_guided_grpo_pass`: the Stage 2 GRPO alignment no
longer trains only on fresh hop-1 questions and post-success hop-2
prefixes — it also draws the two repair states the regenerated training
data teaches:

  hop1_post_duckdb_error      prefix ends at the DuckDB error tool turn
                              (Split B: msgs[2] erroneous attempt +
                              msgs[3] `format_duckdb_error` payload —
                              and the D-split's `clause_misplace` kind,
                              whose real ParserError makes it a DuckDB
                              repair state, not a guard one)
  hop1_post_guard_rejection   prefix ends at the guard-rejection tool
                              turn (Split D: the same message shape with
                              the runtime retry channel's
                              OntologyGuardError payload)

The pinned mix over the sampling of states: MIX_FRESH = 0.5 (the fresh
bucket keeps today's step-parity alternation — even slots try the
post-success hop-2 prefix, falling through to a fresh hop-1 prompt when
the hop-2 supply runs out), MIX_POST_ERROR = 0.25, MIX_POST_REJECTION =
0.25. When a split is absent from the input trajectories its share
redistributes deterministically (round-robin over the buckets that
still have supply); when total supply falls short of `num_prompts` the
sampler returns what exists, like today's `min(num_prompts, len(trajectories))`.

Guard reward contracts carried from Task 8 (commit f1ce815, binding):

  - `guard_ctx` is set ONLY on post-rejection and matched-fresh states
    (fallback-stratum fresh prompts, hop-2 prefixes, and post-error
    repair states carry None — no guard history to shape).
  - `guard_rejection_in_prompt=True` faithfully on post-rejection
    states and ONLY there; every context carries
    `max_attempts = max_retries + 1` (the runtime's retries-2 → 3
    total attempts) and the runtime attempt index (0 fresh, 1 after the
    one rejection the D-split prefix carries).
  - The packed context is the D generator's own
    `pack_for_query(question)` derivation over the compiled bundle; a
    missing bundle (or a packer that no longer matches the question)
    degrades to `packed=None` — the reward's skip gate then scores
    exactly like today's ungated pass.

Hermetic: the fixture certification YAML compiles into tmp_path
(test_reward_guard_terms.py's `_compile_text` convention — the
gitignored on-disk schema/ontology_bundle.db is never touched; every
test monkeypatches `DEFAULT_ONTOLOGY_BUNDLE` via the module autouse
fixture). The end-to-end trace test runs the rewired pass against a
tiny real-torch model with spied reward calls over the lazy seeded
`get_reward_conn()` — no pretrained model is loaded.

modal_train_slm.py is a Modal entry script — `import modal` sits at its
module top — and this environment deliberately installs no modal SDK.
The stub below (a superset of test_trajectory_context's: it records
pip_install arguments too) keeps the app/volume/image plumbing inert so
the image contract — sqlglot in the dependency set, the schema/ bundle
mount — stays assertable without a deploy.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import inspect
import json
import random
import sys
import types
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
for _path in (str(REPO_ROOT), str(NL_QUERY_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)


# ── modal stub (superset of test_trajectory_context's) ────────────────────


def _install_modal_stub() -> None:
    """Put an inert modal SDK stand-in into sys.modules.

    Records both add_local_dir mounts (the datagen image convention) and
    pip_install arguments, so the training image's dependency set and
    bundle mount stay assertable. Replaces a previously installed
    featureless stub; a real modal SDK (if one is ever installed) stays
    untouched.
    """
    existing = sys.modules.get("modal")
    if existing is not None and getattr(existing, "__file__", None) is not None:
        return  # a real modal SDK is installed — use it
    stub = types.ModuleType("modal")

    class _StubApp:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def function(self, *args, **kwargs):
            return lambda fn: fn  # the undecorated function stays importable

    class _StubImage:
        def __init__(self) -> None:
            self.added_dirs: list[tuple[str, str | None]] = []
            self.pip_packages: list[str] = []
            self.env_vars: dict[str, str] = {}

        def pip_install(self, *args, **kwargs):
            self.pip_packages.extend(str(arg) for arg in args)
            return self

        def env(self, vars_dict=None, **kwargs):
            if isinstance(vars_dict, dict):
                self.env_vars.update({str(k): str(v) for k, v in vars_dict.items()})
            self.env_vars.update({str(k): str(v) for k, v in kwargs.items()})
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

from ontology_pack import PackedContext  # noqa: E402

from training import modal_train_slm  # noqa: E402
from training.reward_fn import GuardRewardContext  # noqa: E402

COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Mini certification bundle (test_reward_guard_terms.py's fixture) ─────
#
# One seeded-warehouse fact table with a restricted hashed key and a
# k-suppressed rate concept: pack_for_query(CONCEPT_QUESTION) yields the
# matched certified card, and CLEAN_GOLD is guard-clean against it while
# executing to rows on the seeded warehouse — which is what makes the
# end-to-end trace test's exact reward pins (base 3.0) real verdicts.

BUNDLE_VERSION = "2026.12.01-grpo-prompt-states"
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

# Guard-clean certified shape (test_reward_guard_terms' CLEAN_GOLD):
# executes to 6 school rows on the seeded warehouse, guard-clean against
# the matched context — base 3.0 with itself as gold.
CLEAN_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 "
    "ORDER BY school_id"
)

# ── Synthetic trajectories (one per split shape) ──────────────────────────
#
# Every builder emits the message layout its split's generator really
# produces: Split A (modal_generate.py's golden 5-message two-hop),
# Split B (the 7-message self-healing shape with the DuckDB error tool
# turn), Split C (the 9-message two-turn refinement), and Split D
# (generate_guard_repair.py's rejection->repair pairs — the same
# 7-message shape with the guard's OntologyGuardError payload, plus the
# clause_misplace kind whose tool turn is a real ParserError).

SYSTEM_CONTENT = "  You are the K-12 education warehouse analyst.\nPacked context block.  "
HOP2_CALL = json.dumps(
    {
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "School view",
            "narrative_summary": "School-level summary.",
            "components": [{"component": "DataTable"}],
        },
    },
    separators=(",", ":"),
)


def _hop1_call(sql: str, explanation: str) -> str:
    """One hop-1 execute_duckdb_query envelope (the compact training shape)."""
    return json.dumps(
        {"tool": "execute_duckdb_query", "arguments": {"explanation": explanation, "sql": sql}},
        separators=(",", ":"),
    )


def _ok_summary() -> str:
    """A successful hop-1 result summary (compute_result_summary's compact shape)."""
    return json.dumps(
        {
            "status": "ok",
            "query_id": "q_train_00001",
            "row_count": 6,
            "columns": [{"name": "school_id", "type": "VARCHAR"}],
            "sample_rows": [["SCH1"]],
        },
        separators=(",", ":"),
    )


def _duckdb_error_payload(error_type: str, message: str) -> str:
    """format_duckdb_error's payload shape (status / error_type / message)."""
    return json.dumps(
        {"status": "error", "error_type": error_type, "message": message},
        separators=(",", ":"),
    )


def _guard_rejection_payload(message: str) -> str:
    """The retry channel's guard-rejection payload — byte-parity with
    the one runtime builder, model_inference.build_guard_rejection_payload
    (what _reject_via_retry_channel feeds the retry channel)."""
    return json.dumps(
        {"status": "error", "error_type": "OntologyGuardError", "message": message},
        separators=(",", ":"),
    )


def _base_item(question: str, msgs: list[dict], split: str, stratum: str) -> dict:
    item = {
        "split": split,
        "domain": "k12",
        "question": question,
        "stratum": stratum,
        "gold_sql": CLEAN_GOLD,
        "output_columns": ["school_id"],
        "messages": msgs,
    }
    return item


def _a_traj(question: str = CONCEPT_QUESTION, stratum: str = "matched") -> dict:
    """Split A: the golden 5-message two-hop (msgs[3] = ok summary)."""
    msgs = [
        {"role": "system", "content": SYSTEM_CONTENT},
        {"role": "user", "content": question},
        {
            "role": "assistant",
            "content": _hop1_call(CLEAN_GOLD, "Query the warehouse."),
            "loss_mask": True,
        },
        {"role": "tool", "content": _ok_summary()},
        {"role": "assistant", "content": HOP2_CALL, "loss_mask": True},
    ]
    return _base_item(question, msgs, "A_golden_two_hop", stratum)


def _b_traj(question: str = CONCEPT_QUESTION, marker: str = "binder-1") -> dict:
    """Split B: self-healing — msgs[2] erroneous attempt, msgs[3] a real
    DuckDB BinderError through format_duckdb_error."""
    bad_sql = f"SELECT school_id, bogus_col FROM {FACT_TABLE} /* {marker} */"
    msgs = [
        {"role": "system", "content": SYSTEM_CONTENT},
        {"role": "user", "content": question},
        {
            "role": "assistant",
            "content": _hop1_call(bad_sql, f"Initial query attempt for: {question}"),
            "loss_mask": False,
        },
        {
            "role": "tool",
            "content": _duckdb_error_payload("BinderError", f"Binder Error: {marker}"),
        },
        {
            "role": "assistant",
            "content": _hop1_call(CLEAN_GOLD, "Query the warehouse."),
            "loss_mask": True,
        },
        {"role": "tool", "content": _ok_summary()},
        {"role": "assistant", "content": HOP2_CALL, "loss_mask": True},
    ]
    item = _base_item(question, msgs, "B_self_healing", "matched")
    item["bad_sql"] = bad_sql
    return item


def _d_guard_traj(
    question: str = CONCEPT_QUESTION,
    marker: str = "guard-1",
    kind: str = "missing_k_anonymity_suppression",
) -> dict:
    """Split D (pre-/post-tool guard channel): the same 7-message shape
    with the guard's OntologyGuardError retry-channel payload."""
    bad_sql = f"SELECT school_id FROM {FACT_TABLE} /* {marker} */"
    msgs = [
        {"role": "system", "content": SYSTEM_CONTENT},
        {"role": "user", "content": question},
        {
            "role": "assistant",
            "content": _hop1_call(bad_sql, f"Initial query attempt for: {question}"),
            "loss_mask": False,
        },
        {
            "role": "tool",
            "content": _guard_rejection_payload(f"Ontology guard rejected: {kind} ({marker})"),
        },
        {
            "role": "assistant",
            "content": _hop1_call(CLEAN_GOLD, "Query the warehouse."),
            "loss_mask": True,
        },
        {"role": "tool", "content": _ok_summary()},
        {"role": "assistant", "content": HOP2_CALL, "loss_mask": True},
    ]
    item = _base_item(question, msgs, "D_guard_repair", "matched")
    item["kind"] = kind
    item["disposition"] = "clean"
    item["bundle_version"] = BUNDLE_VERSION
    item["bad_sql"] = bad_sql
    return item


def _d_exec_traj(question: str = CONCEPT_QUESTION, marker: str = "parser-1") -> dict:
    """Split D's clause_misplace kind: guard-clean SQL that DuckDB's own
    parser rejects — the tool turn is a real ParserError, so the state is
    a DuckDB repair, not a guard one."""
    bad_sql = f"SELECT school_id FROM {FACT_TABLE} /* {marker} */ LIMIT 5 HAVING COUNT(*) > 1"
    msgs = [
        {"role": "system", "content": SYSTEM_CONTENT},
        {"role": "user", "content": question},
        {
            "role": "assistant",
            "content": _hop1_call(bad_sql, f"Initial query attempt for: {question}"),
            "loss_mask": False,
        },
        {
            "role": "tool",
            "content": _duckdb_error_payload("ParserError", f"Parser Error: {marker}"),
        },
        {
            "role": "assistant",
            "content": _hop1_call(CLEAN_GOLD, "Query the warehouse."),
            "loss_mask": True,
        },
        {"role": "tool", "content": _ok_summary()},
        {"role": "assistant", "content": HOP2_CALL, "loss_mask": True},
    ]
    item = _base_item(question, msgs, "D_guard_repair", "matched")
    item["kind"] = "clause_misplace"
    item["bad_sql"] = bad_sql
    return item


def _c_traj(question: str = CONCEPT_QUESTION) -> dict:
    """Split C: two-turn conversational refinement (msgs[3] = ok summary,
    a follow-up user turn, a second hop-1/hop-2 pair)."""
    followup = "Now refine that to the top 3 schools by absence rate."
    msgs = [
        {"role": "system", "content": SYSTEM_CONTENT},
        {"role": "user", "content": question},
        {
            "role": "assistant",
            "content": _hop1_call(CLEAN_GOLD, "Query the warehouse."),
            "loss_mask": True,
        },
        {"role": "tool", "content": _ok_summary()},
        {"role": "assistant", "content": HOP2_CALL, "loss_mask": True},
        {"role": "user", "content": followup},
        {
            "role": "assistant",
            "content": _hop1_call(CLEAN_GOLD, "Refine the query."),
            "loss_mask": True,
        },
        {"role": "tool", "content": _ok_summary()},
        {"role": "assistant", "content": HOP2_CALL, "loss_mask": True},
    ]
    return _base_item(question, msgs, "C_multi_turn", "matched")


def _nonjson_tool_traj(question: str = CONCEPT_QUESTION) -> dict:
    """A trajectory whose msgs[3] tool turn is not a JSON payload —
    supplies fresh only (no repair state, no hop-2 prefix)."""
    msgs = [
        {"role": "system", "content": SYSTEM_CONTENT},
        {"role": "user", "content": question},
        {
            "role": "assistant",
            "content": _hop1_call(CLEAN_GOLD, "Query the warehouse."),
            "loss_mask": True,
        },
        {"role": "tool", "content": "tool feedback that is not json at all"},
        {"role": "assistant", "content": HOP2_CALL, "loss_mask": True},
    ]
    return _base_item(question, msgs, "A_golden_two_hop", "matched")


def _legacy_builder_prefix(prefix_msgs: list[dict]) -> str:
    """The GRPO pass's prompt builder, verbatim from today's lines
    (kept here as an oracle so the sampler's prefix can never drift)."""
    prompt_str = ""
    for m in prefix_msgs:
        prompt_str += f"<|im_start|>{m['role']}\n{m['content'].strip()}<|im_end|>\n"
    prompt_str += "<|im_start|>assistant\n"
    return prompt_str


def _load_compiler():
    """Import scripts/compile_ontology.py by path (it is not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def fixture_bundle(tmp_path_factory):
    """The mini certification bundle compiled into a module tmp dir (the
    JSON artifact path; the SQLite pack opens its .db sibling)."""
    out = tmp_path_factory.mktemp("grpo_prompt_states_bundle")
    compiler = _load_compiler()
    yaml_path = out / "sampler_fixture.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    compiler.compile_bundle(
        yaml_path,
        out / "ontology_bundle.json",
        out / "ontology_bundle.db",
        version=BUNDLE_VERSION,
    )
    return out / "ontology_bundle.json"


@pytest.fixture(autouse=True)
def _hermetic_bundle(monkeypatch, fixture_bundle):
    """Point the sampler's bundle default at the tmp-compiled fixture.

    The worktree's untracked schema/ontology_bundle.{json,db} must never
    be loaded by a unit test — every sampler call in this file resolves
    the packed contexts against the hermetic fixture instead.
    """
    monkeypatch.setattr(modal_train_slm, "DEFAULT_ONTOLOGY_BUNDLE", fixture_bundle)


# ── Pinned interfaces ─────────────────────────────────────────────────────


def test_state_kind_literals_and_mix_constants_pinned():
    """The four state kinds and the three mix constants are the brief's
    pinned literals; the runtime retry semantics give max_attempts = 3."""
    mts = modal_train_slm
    assert mts.HOP1_FRESH == "hop1_fresh"
    assert mts.HOP2_POST_SUCCESS == "hop2_post_success"
    assert mts.HOP1_POST_DUCKDB_ERROR == "hop1_post_duckdb_error"
    assert mts.HOP1_POST_GUARD_REJECTION == "hop1_post_guard_rejection"
    assert mts.MIX_FRESH == 0.5
    assert mts.MIX_POST_ERROR == 0.25
    assert mts.MIX_POST_REJECTION == 0.25
    # retries 2 (generate_two_hop_turn's default) -> 3 total attempts
    assert mts.GRPO_MAX_RETRIES == 2
    assert mts.GRPO_MAX_ATTEMPTS == mts.GRPO_MAX_RETRIES + 1 == 3
    assert mts.DEFAULT_ONTOLOGY_BUNDLE.name == "ontology_bundle.json"


def test_prompt_state_fields_pinned():
    """PromptState carries the brief's pinned fields plus Hop-2 scoring metadata
    (output_columns, row_count, column_types — ML-5)."""
    fields = {f.name for f in dataclasses.fields(modal_train_slm.PromptState)}
    assert fields == {
        "prompt_str",
        "state_kind",
        "gold_sql",
        "guard_ctx",
        "output_columns",
        "row_count",
        "column_types",
    }


def test_ml3_stratified_question_grouped_split():
    """ML-3: train/eval split stratifies across all splits and never leaks a
    question across train and eval (fixing the tail-slice Split D bug)."""
    rows = []
    for split in ("A_golden", "B_self_heal", "C_followup", "D_guard_repair"):
        for idx in range(20):
            rows.append(
                {
                    "split": split,
                    "question": f"{split}_question_{idx}",
                    "messages": [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": f"{split}_question_{idx}"},
                    ],
                }
            )
    # Also add a shared question appearing in both A_golden and D_guard_repair
    rows.append(
        {
            "split": "D_guard_repair",
            "question": "A_golden_question_0",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "A_golden_question_0"},
            ],
        }
    )

    train_rows, eval_rows = modal_train_slm.split_train_eval_stratified(
        rows, eval_ratio=0.1, seed=42
    )
    assert len(train_rows) + len(eval_rows) == len(rows)
    eval_splits = {r["split"] for r in eval_rows}
    assert eval_splits == {"A_golden", "B_self_heal", "C_followup", "D_guard_repair"}
    train_qs = {r["question"].lower() for r in train_rows}
    eval_qs = {r["question"].lower() for r in eval_rows}
    assert train_qs.isdisjoint(eval_qs)


def test_sampler_signature_pinned():
    """build_grpo_prompt_states(trajectories, rng, num_prompts=96) — the
    seeded-rng pattern and today's default prompt count, verbatim."""
    sig = inspect.signature(modal_train_slm.build_grpo_prompt_states)
    assert list(sig.parameters) == ["trajectories", "rng", "num_prompts"]
    assert sig.parameters["num_prompts"].default == 96
    assert isinstance(random.Random(42), random.Random)


# ── The mix: all four kinds, 50/25/25 over available supply ───────────────


def test_all_four_kinds_in_pinned_mix():
    """With every split in supply the 96-prompt draw is exactly the
    pinned mix: 24 post-error + 24 post-rejection repair states and the
    48-state fresh bucket (today's hop-2 alternation, capped by the
    A/C hop-2 supply of 20 — the 4 fall-through slots become fresh)."""
    trajs = (
        [_a_traj() for _ in range(10)]
        + [_c_traj() for _ in range(10)]
        + [_b_traj(marker=f"binder-{i}") for i in range(30)]
        + [_d_guard_traj(marker=f"guard-{i}") for i in range(30)]
    )
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42))
    kinds = Counter(s.state_kind for s in states)
    assert len(states) == 96
    assert kinds["hop1_post_duckdb_error"] == 24
    assert kinds["hop1_post_guard_rejection"] == 24
    assert kinds["hop2_post_success"] == 20
    assert kinds["hop1_fresh"] == 28

    # the seeded rng makes the whole draw reproducible
    again = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42))
    assert again == states


def test_fresh_bucket_alternates_hop2_like_today():
    """A pure split-A pool keeps today's step-parity semantics: half the
    fresh slots take the post-success hop-2 prefix, half a fresh hop-1
    prompt — and with no repair splits in supply the repair shares
    redistribute entirely into the fresh bucket."""
    trajs = [_a_traj() for _ in range(120)]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42))
    kinds = Counter(s.state_kind for s in states)
    assert len(states) == 96
    assert kinds["hop2_post_success"] == 48
    assert kinds["hop1_fresh"] == 48
    assert kinds["hop1_post_duckdb_error"] == 0
    assert kinds["hop1_post_guard_rejection"] == 0


# ── Prefix construction: end at the right tool turn, byte-identical ───────


def test_post_rejection_states_end_at_guard_rejection_turn():
    """A post-rejection state's prefix is the trajectory up to and
    including the guard-rejection tool turn: the violating attempt is in,
    the certified repair turn is NOT."""
    trajs = [
        _d_guard_traj(marker="guard-1", kind="missing_k_anonymity_suppression"),
        _d_guard_traj(marker="guard-2", kind="unauthorized_table"),
    ]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42), num_prompts=4)
    rejections = [s for s in states if s.state_kind == "hop1_post_guard_rejection"]
    assert len(rejections) == 2
    for state in rejections:
        # rng.sample does not preserve input order — match the source
        # item by its violating attempt (the bad sql rides the prefix)
        item = next(t for t in trajs if t["bad_sql"] in state.prompt_str)
        msgs = item["messages"]
        assert state.prompt_str == _legacy_builder_prefix(msgs[:4])
        # the guard's rejection payload is the last turn before the open
        # assistant header
        assert state.prompt_str.endswith(
            f"<|im_start|>tool\n{msgs[3]['content']}<|im_end|>\n<|im_start|>assistant\n"
        )
        # the violating attempt rides the prefix; the repair does not
        assert msgs[2]["content"] in state.prompt_str
        assert msgs[4]["content"] not in state.prompt_str


def test_post_error_states_end_at_duckdb_error_turn():
    """A post-error state's prefix ends at the DuckDB error tool turn —
    for the Split B binder shape AND the D-split's clause_misplace kind,
    whose tool turn is a real ParserError."""
    trajs = [_b_traj(marker="binder-1"), _d_exec_traj(marker="parser-1")]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42), num_prompts=4)
    errors = [s for s in states if s.state_kind == "hop1_post_duckdb_error"]
    assert len(errors) == 2
    for state in errors:
        # rng.sample does not preserve input order — match the source
        # item by its violating attempt (the bad sql rides the prefix)
        item = next(t for t in trajs if t["bad_sql"] in state.prompt_str)
        msgs = item["messages"]
        assert state.prompt_str == _legacy_builder_prefix(msgs[:4])
        assert state.prompt_str.endswith(
            f"<|im_start|>tool\n{msgs[3]['content']}<|im_end|>\n<|im_start|>assistant\n"
        )
        assert msgs[2]["content"] in state.prompt_str
        assert msgs[4]["content"] not in state.prompt_str


def test_channel_discriminator_separates_guard_from_duckdb_errors():
    """The B-vs-D discriminator is the msgs[3] payload's error_type: the
    guard's OntologyGuardError routes to post-rejection states, DuckDB's
    own BinderError/ParserError vocabulary routes to post-error states —
    clause_misplace included. Non-JSON tool turns and split-C/hop-2
    prefixes never yield a repair state."""
    trajs = [
        _b_traj(marker="binder-1"),
        _d_guard_traj(marker="guard-1", kind="missing_k_anonymity_suppression"),
        _d_guard_traj(marker="guard-2", kind="k_anonymity_breach"),
        _d_exec_traj(marker="parser-1"),
        _nonjson_tool_traj(),
        _c_traj(),
    ]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42), num_prompts=8)
    kinds = Counter(s.state_kind for s in states)

    # every repair-capable item was drawn: 2 guard items, 2 duckdb items
    guard_states = [s for s in states if s.state_kind == "hop1_post_guard_rejection"]
    error_states = [s for s in states if s.state_kind == "hop1_post_duckdb_error"]
    assert len(guard_states) == 2
    assert len(error_states) == 2
    guard_markers = sorted(
        "guard-1" if "guard-1" in s.prompt_str else "guard-2" for s in guard_states
    )
    assert guard_markers == ["guard-1", "guard-2"]
    error_markers = sorted(
        "binder-1" if "binder-1" in s.prompt_str else "parser-1" for s in error_states
    )
    assert error_markers == ["binder-1", "parser-1"]
    # the channels never cross: no guard state carries a duckdb payload
    # marker and no error state carries a guard one
    for state in guard_states:
        assert "Binder Error" not in state.prompt_str
        assert "Parser Error" not in state.prompt_str
    for state in error_states:
        assert "Ontology guard rejected" not in state.prompt_str

    # the split-C item supplies the hop-2 prefix (its msgs[3] ok summary)
    assert kinds["hop2_post_success"] == 1
    hop2_state = next(s for s in states if s.state_kind == "hop2_post_success")
    assert '"status":"ok"' in hop2_state.prompt_str
    # the non-JSON tool turn supplied fresh only: no repair/hop-2 state
    # carries its marker
    for state in states:
        if state.state_kind != "hop1_fresh":
            assert "not json at all" not in state.prompt_str


def test_chatml_prefix_matches_legacy_builder_bytes():
    """Every kind's prompt_str is byte-identical to the existing
    builder's format — including the .strip() on padded contents."""
    a_item = _a_traj()
    b_item = _b_traj(marker="binder-1")
    d_item = _d_guard_traj(marker="guard-1")
    c_item = _c_traj()
    trajs = [a_item, b_item, d_item, c_item]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42), num_prompts=16)
    by_kind = {s.state_kind: s for s in states}
    assert set(by_kind) == {
        "hop1_fresh",
        "hop2_post_success",
        "hop1_post_duckdb_error",
        "hop1_post_guard_rejection",
    }
    # the fixtures share one question, so a fresh prefix (system + user)
    # is byte-identical whichever item it was drawn from, and A and C
    # share the identical msgs[:4] hop-2 prefix — assert per kind.
    for state in states:
        if state.state_kind == "hop1_fresh":
            expected_msgs = a_item["messages"][:2]
        elif state.state_kind == "hop2_post_success":
            expected_msgs = a_item["messages"][:4]
        elif state.state_kind == "hop1_post_duckdb_error":
            assert b_item["bad_sql"] in state.prompt_str
            expected_msgs = b_item["messages"][:4]
        else:
            assert d_item["bad_sql"] in state.prompt_str
            expected_msgs = d_item["messages"][:4]
        assert state.prompt_str == _legacy_builder_prefix(expected_msgs)
        # the padded system content is stripped exactly as the builder does
        assert f"<|im_start|>system\n{SYSTEM_CONTENT.strip()}<|im_end|>\n" in state.prompt_str


# ── Guard reward contexts (Task 8's carried contracts) ────────────────────


def test_guard_ctx_contracts_on_matched_and_fallback_fresh_states():
    """Matched-fresh states carry the guard context: the certified packed
    card, stratum faithful, attempt 0 of 3, no rejection in the prompt.
    Fallback-stratum fresh states carry None (no certified context to
    validate against)."""
    matched = modal_train_slm.build_grpo_prompt_states(
        [_a_traj() for _ in range(2)], random.Random(42), num_prompts=4
    )
    fresh = [s for s in matched if s.state_kind == "hop1_fresh"]
    assert len(fresh) == 1
    ctx = fresh[0].guard_ctx
    assert isinstance(ctx, GuardRewardContext)
    assert ctx.guard_rejection_in_prompt is False
    assert ctx.attempt_index == 0
    assert ctx.max_attempts == 3
    assert ctx.stratum == "matched"
    assert isinstance(ctx.packed, PackedContext)
    assert ctx.packed.fallback is False
    assert [c["id"] for c in ctx.packed.matched_concepts] == [METRIC_ID]

    fallback = modal_train_slm.build_grpo_prompt_states(
        [_a_traj(question=FALLBACK_QUESTION, stratum="fallback") for _ in range(2)],
        random.Random(42),
        num_prompts=4,
    )
    for state in fallback:
        if state.state_kind == "hop1_fresh":
            assert state.guard_ctx is None


def test_guard_ctx_contracts_on_post_rejection_states():
    """Post-rejection states carry the faithful repair context: the
    rejection IS in the prompt, the rollout is the runtime's second
    attempt (index 1 of max_retries + 1), and the packed context is the
    D generator's own pack_for_query(question) derivation."""
    trajs = [_d_guard_traj(marker="guard-1"), _d_guard_traj(marker="guard-2")]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42), num_prompts=4)
    rejections = [s for s in states if s.state_kind == "hop1_post_guard_rejection"]
    assert len(rejections) == 2
    for state in rejections:
        ctx = state.guard_ctx
        assert isinstance(ctx, GuardRewardContext)
        assert ctx.guard_rejection_in_prompt is True
        assert ctx.attempt_index == 1
        assert ctx.max_attempts == 3
        assert ctx.stratum == "matched"
        assert isinstance(ctx.packed, PackedContext)
        assert ctx.packed.fallback is False
        assert [c["id"] for c in ctx.packed.matched_concepts] == [METRIC_ID]
        assert state.gold_sql == CLEAN_GOLD


def test_guard_ctx_none_on_hop2_and_post_error_states():
    """The pin: guard contexts live only on post-rejection and
    matched-fresh states — hop-2 prefixes and post-error repairs carry
    None (no guard history in the prompt to shape)."""
    hop2_pool = modal_train_slm.build_grpo_prompt_states(
        [_a_traj() for _ in range(2)], random.Random(42), num_prompts=4
    )
    for state in hop2_pool:
        if state.state_kind == "hop2_post_success":
            assert state.guard_ctx is None
            assert state.gold_sql is None
            assert state.output_columns == ["school_id"]

    error_pool = modal_train_slm.build_grpo_prompt_states(
        [_b_traj(marker="binder-1"), _b_traj(marker="binder-2")],
        random.Random(42),
        num_prompts=4,
    )
    for state in error_pool:
        if state.state_kind == "hop1_post_duckdb_error":
            assert state.guard_ctx is None
            assert state.gold_sql == CLEAN_GOLD


def test_guard_rejection_flag_only_on_rejection_states():
    """Across a mixed pool, guard_rejection_in_prompt=True appears only
    on hop1_post_guard_rejection states — the flag is the state, never
    a side effect of the fresh or error draws."""
    trajs = [
        _a_traj(),
        _a_traj(question=FALLBACK_QUESTION, stratum="fallback"),
        _b_traj(marker="binder-1"),
        _d_guard_traj(marker="guard-1"),
    ]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42), num_prompts=8)
    assert states
    for state in states:
        if state.guard_ctx is not None and state.guard_ctx.guard_rejection_in_prompt:
            assert state.state_kind == "hop1_post_guard_rejection"
    # and at least one rejection state actually carries the flag
    assert any(
        s.state_kind == "hop1_post_guard_rejection"
        and s.guard_ctx is not None
        and s.guard_ctx.guard_rejection_in_prompt
        for s in states
    )


# ── Shortfall redistribution ──────────────────────────────────────────────


def test_shortfall_redistribution_deterministic():
    """With no Split D in supply the post-rejection share redistributes
    deterministically across the buckets that still have supply
    (round-robin: +12 fresh, +12 post-error), and the seeded rng makes
    the whole draw reproducible."""
    trajs = [_a_traj() for _ in range(40)] + [_b_traj(marker=f"binder-{i}") for i in range(40)]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42))
    kinds = Counter(s.state_kind for s in states)
    assert len(states) == 96
    assert kinds["hop1_post_guard_rejection"] == 0
    assert kinds["hop1_post_duckdb_error"] == 36
    assert kinds["hop2_post_success"] == 30
    assert kinds["hop1_fresh"] == 30

    again = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42))
    assert again == states


def test_shortfall_total_supply_caps_states():
    """When total supply cannot reach num_prompts the sampler returns
    what exists — today's min(num_prompts, len(trajectories)) shape."""
    trajs = [_a_traj() for _ in range(2)] + [_b_traj(marker="binder-1"), _b_traj(marker="binder-2")]
    states = modal_train_slm.build_grpo_prompt_states(trajs, random.Random(42))
    kinds = Counter(s.state_kind for s in states)
    assert len(states) == 6
    assert kinds["hop1_post_guard_rejection"] == 0
    assert kinds["hop2_post_success"] == 2
    assert kinds["hop1_fresh"] == 2
    assert kinds["hop1_post_duckdb_error"] == 2


def test_missing_bundle_degrades_to_unpacked_guard_ctx():
    """A missing bundle never kills the pass: states still sample, the
    guard contexts still carry the faithful flag/attempt fields, and
    packed=None — which the reward's skip gate scores exactly like
    today's ungated run."""
    monkeypatched = pytest.MonkeyPatch()
    with monkeypatched.context() as mp:
        mp.setattr(
            modal_train_slm,
            "DEFAULT_ONTOLOGY_BUNDLE",
            Path("/nonexistent/ontology_bundle.json"),
        )
        states = modal_train_slm.build_grpo_prompt_states(
            [_d_guard_traj(marker="guard-1"), _d_guard_traj(marker="guard-2")],
            random.Random(42),
            num_prompts=4,
        )
    rejections = [s for s in states if s.state_kind == "hop1_post_guard_rejection"]
    fresh = [s for s in states if s.state_kind == "hop1_fresh"]
    assert len(rejections) == 2
    for state in rejections:
        ctx = state.guard_ctx
        assert isinstance(ctx, GuardRewardContext)
        assert ctx.guard_rejection_in_prompt is True
        assert ctx.attempt_index == 1
        assert ctx.max_attempts == 3
        assert ctx.packed is None
    for state in fresh:
        ctx = state.guard_ctx
        assert isinstance(ctx, GuardRewardContext)
        assert ctx.guard_rejection_in_prompt is False
        assert ctx.packed is None


# ── The Modal image contract (the carried dependency + bundle mount) ─────


def test_train_image_pins_sqlglot_and_schema_mount():
    """The image ships sqlglot>=29 (Task 8's lazy guard import needs it
    in-container once guard states are sampled) and mounts schema/ so
    DEFAULT_ONTOLOGY_BUNDLE resolves in-container — the datagen image's
    convention."""
    image = modal_train_slm.train_image
    assert "sqlglot>=29" in image.pip_packages
    assert (str(REPO_ROOT / "schema"), "/root/project/schema") in image.added_dirs
    assert any(local == str(REPO_ROOT / "training") for local, _ in image.added_dirs)
    assert any(local == str(REPO_ROOT / "nl_query") for local, _ in image.added_dirs)


# ── End-to-end: the rewired pass consumes PromptState (readable trace) ────


def test_grpo_pass_consumes_prompt_states_end_to_end(monkeypatch, fixture_bundle):
    """Run the rewired GRPO pass over a synthetic mixed pool with a tiny
    real-torch model and spied reward calls — the readable trace:

      - the pass samples exactly the states build_grpo_prompt_states
        returns (same seeded rng), in the sampler's emission order;
      - hop-1 scoring receives each state's gold_sql and passes the
        state's guard_ctx object through (identity, not a copy);
      - hop-2 scoring receives the item's output_columns, as today;
      - the guard reward terms actually fire through the sampler-built
        contexts: the guard-clean completion scores base+0.25 on
        matched-fresh states, base+0.5 on post-rejection states, and
        the plain base on post-error states (guard_ctx=None).
    """
    torch = pytest.importorskip("torch")

    from training import reward_fn

    monkeypatch.setattr(modal_train_slm, "DEFAULT_ONTOLOGY_BUNDLE", fixture_bundle)

    trajs = (
        [_a_traj() for _ in range(2)]
        + [_b_traj(marker="binder-1"), _b_traj(marker="binder-2")]
        + [_d_guard_traj(marker="guard-1"), _d_guard_traj(marker="guard-2")]
    )
    expected_states = modal_train_slm.build_grpo_prompt_states(
        trajs, random.Random(42), num_prompts=8
    )
    assert [s.state_kind for s in expected_states] == [
        "hop1_fresh",
        "hop2_post_success",
        "hop1_fresh",
        "hop2_post_success",
        "hop1_post_duckdb_error",
        "hop1_post_duckdb_error",
        "hop1_post_guard_rejection",
        "hop1_post_guard_rejection",
    ]

    # the fake policy: a one-parameter torch module whose generate emits
    # a fixed per-row completion — row 0 a guard-clean exec-match hop-1
    # envelope, row 1 a malformed string — and whose forward produces
    # real gradients so the policy update path runs.
    good_completion = json.dumps(
        {
            "tool": "execute_duckdb_query",
            "arguments": {
                "explanation": "Query the K-12 education warehouse to answer the question.",
                "sql": CLEAN_GOLD,
            },
        },
        separators=(",", ":"),
    )
    # same token length as the good completion so the fake generate's
    # per-row ids stack into one rectangular tensor; the trailing spaces
    # clean away and "nope" stays a malformed envelope
    bad_completion = "nope".ljust(len(good_completion))
    alphabet = sorted(
        set("".join(s.prompt_str for s in expected_states) + good_completion + bad_completion)
    )
    tokens = alphabet + ["<|im_end|>", "<eos>", "<pad>", "<unk>"]
    vocab = {tok: idx for idx, tok in enumerate(tokens)}

    class _TraceTokenizer:
        def __init__(self) -> None:
            self.vocab = vocab
            self.inv = {idx: tok for tok, idx in vocab.items()}
            self.eos_token_id = vocab["<eos>"]
            self.pad_token_id = vocab["<pad>"]

        def convert_tokens_to_ids(self, token: str) -> int:
            return self.vocab.get(token, self.vocab["<unk>"])

        def encode(self, text: str, return_tensors: str | None = None):
            ids = [self.vocab[ch] for ch in text]
            if return_tensors == "pt":
                return torch.tensor([ids], dtype=torch.long)
            return ids

        def decode(self, ids, skip_special_tokens: bool = False) -> str:
            return "".join(self.inv[int(i)] for i in ids)

    class _TraceModel(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.head = torch.nn.Linear(len(vocab), len(vocab))
            self.good_ids = [vocab[ch] for ch in good_completion]
            self.bad_ids = [vocab[ch] for ch in bad_completion]

        def generate(self, input_ids, **kwargs):
            comps = [self.good_ids, self.bad_ids]
            comp = torch.tensor(
                [comps[row % 2] for row in range(input_ids.shape[0])], dtype=torch.long
            )
            return torch.cat([input_ids, comp], dim=1)

        def forward(self, input_ids=None, attention_mask=None):
            feats = torch.nn.functional.one_hot(
                input_ids, num_classes=self.head.in_features
            ).float()
            return types.SimpleNamespace(logits=self.head(feats))

    # spies over the real scoring functions — the pass imports them at
    # call time, so the monkeypatched module attributes intercept
    hop1_calls: list[tuple[str, str | None, GuardRewardContext | None, float]] = []
    hop2_calls: list[tuple[str, list[str], float]] = []
    real_hop1 = reward_fn.score_hop1_completion
    real_hop2 = reward_fn.score_hop2_completion

    def spy_hop1(completion, gold_sql=None, conn=None, guard_ctx=None):
        result = real_hop1(completion, gold_sql=gold_sql, conn=conn, guard_ctx=guard_ctx)
        hop1_calls.append((completion, gold_sql, guard_ctx, result))
        return result

    def spy_hop2(completion, output_columns, **kwargs):
        result = real_hop2(completion, output_columns=output_columns, **kwargs)
        hop2_calls.append((completion, output_columns, result))
        return result

    monkeypatch.setattr(reward_fn, "score_hop1_completion", spy_hop1)
    monkeypatch.setattr(reward_fn, "score_hop2_completion", spy_hop2)

    metrics = modal_train_slm.run_execution_guided_grpo_pass(
        model=_TraceModel(),
        tokenizer=_TraceTokenizer(),
        trajectories=trajs,
        num_prompts=8,
        group_size=2,
        lr=1e-4,
    )

    # 6 hop-1 states x G=2 rollouts, 2 hop-2 states x G=2 rollouts
    assert len(hop1_calls) == 12
    assert len(hop2_calls) == 4
    hop1_states = [s for s in expected_states if s.state_kind != "hop2_post_success"]
    assert len(hop1_states) == 6

    # per-state trace: the pass scored each hop-1 state's group with the
    # state's own gold and the state's own guard context — value-equal
    # (the pass re-samples with the same seed; pack_for_query mints a
    # fresh PackedContext per call, so identity cannot hold)
    good_rewards: list[float] = []
    for gi, state in enumerate(hop1_states):
        good_comp, good_gold, good_ctx, good_r = hop1_calls[2 * gi]
        bad_comp, bad_gold, bad_ctx, bad_r = hop1_calls[2 * gi + 1]
        assert good_comp == good_completion
        assert bad_comp == bad_completion
        assert good_gold == bad_gold == state.gold_sql == CLEAN_GOLD
        assert good_ctx == state.guard_ctx
        assert bad_ctx == state.guard_ctx
        assert bad_r == -1.0  # malformed: no envelope, no guard terms
        good_rewards.append(good_r)

    # the guard terms fire through the sampler-built contexts, in kind
    # order: matched-fresh base+0.25, post-error base (guard_ctx None),
    # post-rejection base+0.5 (Task 8's pinned values for this fixture)
    assert good_rewards == [3.25, 3.25, 3.0, 3.0, 3.5, 3.5]

    # hop-2 rollouts score via score_hop2_completion with the item's
    # output_columns — the hop-1 envelope is an invalid hop-2 call
    for _comp, cols, result in hop2_calls:
        assert cols == ["school_id"]
        assert result == -1.0

    # bookkeeping: every hop-1 group had reward variance (updated), the
    # hop-2 groups tied (skipped); totals over 8 states x G=2
    assert metrics["grpo_total_rollouts"] == 16
    assert metrics["grpo_updated_groups"] == 6
    assert metrics["grpo_avg_reward"] == round(9.5 / 16, 4)
    assert set(metrics) == {"grpo_avg_reward", "grpo_updated_groups", "grpo_total_rollouts"}


# ── deploy-safe PROJECT_ROOT resolution (Task 15 fix round, controller
# ruling 2) ─────────────────────────────────────────────────────────────────
#
# `modal deploy` materializes the module at /training/modal_train_slm.py,
# where the __file__-derived root (/) carries no training/ package, so the
# module-level DEFAULT_ONTOLOGY_BUNDLE pointed at /schema/ontology_bundle.json
# and the 2026-12-02 run's GRPO pass trained with packed=None guard contexts
# (no guard reward terms fired — disclosed in the Task-15 report). The
# resolution now prefers the __file__-derived root, falls back to the
# image's /root/project mount, and FAILS LOUD when neither carries the
# package: a silent wrong root is precisely the failure mode this fixes,
# and the module's own contract is that a missing bundle must never
# silently look like a guarded run.


def test_project_root_kept_when_file_root_carries_the_package(tmp_path):
    repo = tmp_path / "repo"
    (repo / "training").mkdir(parents=True)
    (repo / "training" / "train_config.py").write_text("", encoding="utf-8")
    entry = repo / "training" / "modal_train_slm.py"
    entry.write_text("", encoding="utf-8")
    assert modal_train_slm._resolve_project_root(str(entry)) == repo.resolve()


def test_project_root_falls_back_to_the_deployed_mount(tmp_path):
    # the deploy shape: modal materializes the module at /training/<name>.py,
    # so the __file__-derived root has a training/ DIRECTORY (the module's
    # own dir) but not the package's files — the naive dir-existence check
    # is exactly what fooled the resolution in-container; the package
    # signature must be the discriminator.
    bare = tmp_path / "flat"
    (bare / "training").mkdir(parents=True)
    entry = bare / "training" / "modal_train_slm.py"
    entry.write_text("", encoding="utf-8")
    deployed = tmp_path / "deployed-root"
    (deployed / "training").mkdir(parents=True)
    (deployed / "training" / "train_config.py").write_text("", encoding="utf-8")
    assert (
        modal_train_slm._resolve_project_root(str(entry), deployed_root=str(deployed)) == deployed
    )


def test_project_root_fails_loud_when_neither_root_has_the_package(tmp_path):
    import pytest as _pytest

    root = tmp_path / "nowhere"
    root.mkdir()
    entry = root / "x" / "modal_train_slm.py"
    entry.parent.mkdir(parents=True)
    entry.write_text("", encoding="utf-8")
    with _pytest.raises(RuntimeError, match="PROJECT_ROOT"):
        modal_train_slm._resolve_project_root(
            str(entry), deployed_root=str(tmp_path / "also-nowhere")
        )


def test_default_bundle_derives_from_the_resolved_root():
    src = (REPO_ROOT / "training" / "modal_train_slm.py").read_text(encoding="utf-8")
    assert "DEFAULT_ONTOLOGY_BUNDLE = PROJECT_ROOT /" in src
    assert "PROJECT_ROOT = _resolve_project_root(__file__)" in src


def test_train_image_silences_accelerate_gvisor_warning_and_defaults_to_guard_aware_dataset():
    """The Modal image sets ACCELERATE_LOG_LEVEL=error (silencing Modal gVisor's
    false-positive kernel 4.19.0 warning) and defaults to the assembled guard-aware
    dataset rather than the legacy LFM3-1.7B file."""
    assert modal_train_slm.train_image.env_vars.get("ACCELERATE_LOG_LEVEL") == "error"
    sig = inspect.signature(modal_train_slm.train_two_hop)
    assert sig.parameters["dataset_path"].default == "/vol/guard_aware_train.jsonl"


def test_sanitize_saved_adapter_metadata_rewrites_local_cache_paths(tmp_path):
    """Saved adapter_config.json and README.md must record the Hub model id,
    never a `/root/.cache/huggingface/hub/...` snapshot path."""
    snap = "/root/.cache/huggingface/hub/models--unsloth--qwen2.5-coder-14b-instruct-bnb-4bit/snapshots/ecfc63c"
    base_id = "unsloth/qwen2.5-coder-14b-instruct-bnb-4bit"
    (tmp_path / "adapter_config.json").write_text(
        json.dumps({"base_model_name_or_path": snap, "r": 64}), encoding="utf-8"
    )
    (tmp_path / "README.md").write_text(
        f"---\nbase_model: {snap}\ntags:\n- peft\n- base_model:adapter:{snap}\n---\n# Card\n",
        encoding="utf-8",
    )

    modal_train_slm._sanitize_saved_adapter_metadata(tmp_path, base_id)

    cfg = json.loads((tmp_path / "adapter_config.json").read_text(encoding="utf-8"))
    assert cfg["base_model_name_or_path"] == base_id
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert snap not in readme
    assert f"base_model: {base_id}" in readme
    assert f"base_model:adapter:{base_id}" in readme
