"""
modal_train_slm.py — LoRA r64 Two-Hop Training + Execution-Guided GRPO on Modal
`A100-80GB`, branch-parameterized via `training/train_config.py` (Task 13).

The model-upgrade spike retrains the two-hop recipe on a stronger base. Full
fine-tuning does not fit one 80 GB card at 14B or 8B, so both branches train
via LoRA r64 — the regime the legacy 14B lineage already proved. The branch
(`qwen2.5-coder-14b` or `lfm2.5-8b-a1b`) is a `train_config.BASES` lookup:
base checkpoint id, LoRA rank, and Hub repos all come from the branch config,
never from a code path here.

Follows all operational rules from `hackathonDocs/TRAINING_PLAYBOOK.md` and the Product Spec:
  1. Deploy via `modal deploy training/modal_train_slm.py` and trigger via `.spawn()` (never `modal run`).
  2. LoRA r64 over the branch's base checkpoint (`build_lora_config`: alpha 2*r,
     attention+MLP projections, dropout 0.05) applied via peft `get_peft_model`;
     the base stays frozen, and the Stage 2 GRPO optimizer covers LoRA
     parameters only. The 14B base checkpoint id is the legacy lineage's own
     record (`unsloth/qwen2.5-coder-14b-instruct-bnb-4bit`,
     `models/lora-warehouse-r64/adapter_config.json`).
  3. Exact turn-level completion-only loss masking:
       - `system`, `user`, `tool`, and Split B erroneous SQL turns (`loss_mask=False`) -> `labels = -100`
       - Valid Hop 1/1b (`execute_duckdb_query`) and Hop 2 (`render_workspace_ui`) turns -> `labels = input_ids`
  4. Stage 2 Execution-Guided GRPO alignment pass using `training/reward_fn.py` against the
     seeded DuckDB warehouse (`G=4` rollouts per prompt, group-normalized policy gradient) over
     the four prompt states `build_grpo_prompt_states` samples: fresh Hop 1 questions,
     post-success Hop 2 prefixes, post-DuckDB-error repair states, and post-guard-rejection
     repair states (the pinned 50/25/25 mix, guard reward contexts on the guard-aware states).
  5. `save_strategy="no"` during Trainer loop; saves the final LoRA adapter checkpoint to
     `/tmp/<branch>-two-hop-adapter`, copies via `shutil` to
     `/vol/checkpoints/<branch>-two-hop-adapter`, commits volume, and uploads the adapter to
     Hugging Face Hub (the branch's `bf16_repo` — NEW ids, distinct from the frozen
     `KDDSTLC/lfed-lfm3-1.7b-*` set; the export script merges it before quantizing).
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import modal

if TYPE_CHECKING:
    # The guard reward context's type only — the runtime import stays
    # lazy inside the sampler (reward_fn pulls duckdb + the seed
    # warehouse at module import; nothing here needs it at import time).
    from training.reward_fn import GuardRewardContext


def _resolve_project_root(file_path: str, deployed_root: str = "/root/project") -> Path:
    """Deploy-safe PROJECT_ROOT for the trainer entry script.

    Locally (and at `modal deploy` import time) the `__file__`-derived
    parent.parent IS the repo root. At RUNTIME under `modal deploy`,
    Modal materializes the module at `/training/modal_train_slm.py`,
    where that derivation yields `/` — the 2026-12-02 run's
    module-level `DEFAULT_ONTOLOGY_BUNDLE` then pointed at
    `/schema/ontology_bundle.json` (the image's real mount is
    `/root/project/schema/...`), the GRPO sampler's `_guard_pack()`
    found no bundle, and the pass trained with `packed=None` guard
    contexts: no guard reward terms fired (the miss Task 15 disclosed).
    The discriminator is the package SIGNATURE — training/
    train_config.py — not the directory's existence: under deploy the
    module's own directory sits at /training, so a naive
    (root / "training").is_dir() check passes on the WRONG root and the
    fallback would never fire. Resolution order: the `__file__`-derived
    root when its training/ is the real package (the local/deploy-import
    case), then the image's `/root/project` mount (the in-container
    case — the same fallback shape a443843 gave `modal_generate.py`).
    When NEITHER carries the package the resolution fails loud instead
    of guessing: a silent wrong root would quietly disable the guard
    terms again, and this module's own contract is that a missing
    bundle must never silently look like a guarded run.
    """
    root = Path(file_path).resolve().parent.parent
    if (root / "training" / "train_config.py").is_file():
        return root
    fallback = Path(deployed_root)
    if (fallback / "training" / "train_config.py").is_file():
        return fallback
    raise RuntimeError(
        f"PROJECT_ROOT resolution failed: neither {root} (from {file_path}) "
        f"nor {fallback} carries the training package (training/train_config.py) "
        "— refusing to guess. Under `modal deploy` the module is materialized "
        "at /training/<name>.py, so the train_image must mount the repo at "
        "/root/project (its add_local_dir layers do; a missing mount must "
        "fail the run, not silently disable the GRPO guard reward terms)."
    )


PROJECT_ROOT = _resolve_project_root(__file__)
HF_DATASET_REPO = "KDDSTLC/lfed-lfm3-two-hop-trajectories"
MODAL_VOLUME_NAME = "lfed-training-data"

# The compiled ontology bundle the GRPO guard contexts load from — the
# JSON artifact path; the SQLite pack opens its .db sibling (the same
# derivation modal_generate.py's --ontology-bundle default uses).
DEFAULT_ONTOLOGY_BUNDLE = PROJECT_ROOT / "schema" / "ontology_bundle.json"

# The runtime two-hop loop's retry semantics (generate_two_hop_turn's
# max_retries default 2): a fresh question plus two retries = three
# total attempts. Every guard reward context the sampler builds carries
# max_attempts = GRPO_MAX_ATTEMPTS.
GRPO_MAX_RETRIES = 2
GRPO_MAX_ATTEMPTS = GRPO_MAX_RETRIES + 1

app = modal.App("lfed-lfm3-trainer")
volume = modal.Volume.from_name(MODAL_VOLUME_NAME, create_if_missing=True)

train_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "torch>=2.5.0",
        "transformers>=5.12.0",
        # Task 13: LoRA r64 via peft; bitsandbytes loads the legacy 14B
        # base checkpoint (unsloth/qwen2.5-coder-14b-instruct-bnb-4bit)
        # in its recorded 4-bit form (the lineage's own regime).
        "peft>=0.14.0",
        "bitsandbytes>=0.45.0",
        "accelerate>=1.2.0",
        "datasets>=3.2.0",
        "huggingface_hub>=0.28.0",
        "safetensors>=0.4.5",
        "sentencepiece>=0.2.0",
        "protobuf>=4.25.0",
        "triton>=3.1.0",
        "duckdb>=1.1.0",
        "pandas>=2.2.0",
        "numpy>=1.26.0",
        # Task 8's guard reward lazily imports the runtime ontology
        # guard (sqlglot-based) once the GRPO sampler draws guard-aware
        # states — the dependency the reward's import footprint defers.
        "sqlglot>=29",
    )
    .env({"ACCELERATE_LOG_LEVEL": "error"})
    .add_local_dir(
        str(PROJECT_ROOT / "training"),
        remote_path="/root/project/training",
        ignore=["*.jsonl", "__pycache__", "*.pyc"],
    )
    .add_local_dir(
        str(PROJECT_ROOT / "nl_query"),
        remote_path="/root/project/nl_query",
        ignore=["*.jsonl", "__pycache__", "*.pyc", ".coverage"],
    )
    .add_local_dir(
        str(PROJECT_ROOT / "schema"),
        remote_path="/root/project/schema",
        # No *.json/*.db ignores: the compiled ontology bundle and its
        # .db sibling must both ship so DEFAULT_ONTOLOGY_BUNDLE resolves
        # in-container (PROJECT_ROOT = /root/project) — the datagen
        # image's mount convention.
        ignore=["__pycache__", "*.pyc"],
    )
)


def tokenize_trajectory_with_loss_mask(
    messages: list[dict[str, Any]],
    tokenizer: Any,
    max_length: int = 3072,
) -> dict[str, list[int]] | None:
    """Tokenize a multi-turn ChatML trajectory with exact completion-only loss masking.

    Only assistant turns with `loss_mask=True` contribute to cross-entropy loss (`labels = input_ids`).
    All `system`, `user`, `tool`, and erroneous Split B assistant turns (`loss_mask=False`) are
    masked with `-100`.
    """
    input_ids: list[int] = []
    labels: list[int] = []

    bos_id = getattr(tokenizer, "bos_token_id", None)
    if bos_id is not None:
        input_ids.append(int(bos_id))
        labels.append(-100)

    has_active_labels = False

    for msg in messages:
        role = msg["role"]
        content = msg["content"].strip()
        train_turn = bool(msg.get("loss_mask", role == "assistant"))

        header_str = f"<|im_start|>{role}\n"
        body_str = f"{content}<|im_end|>\n"

        header_ids = tokenizer.encode(header_str, add_special_tokens=False)
        body_ids = tokenizer.encode(body_str, add_special_tokens=False)

        input_ids.extend(header_ids)
        labels.extend([-100] * len(header_ids))

        input_ids.extend(body_ids)
        if role == "assistant" and train_turn:
            labels.extend(body_ids)
            has_active_labels = True
        else:
            labels.extend([-100] * len(body_ids))

    if not has_active_labels:
        return None

    if len(input_ids) > max_length:
        input_ids = input_ids[:max_length]
        labels = labels[:max_length]
        if all(x == -100 for x in labels):
            return None

    return {
        "input_ids": input_ids,
        "labels": labels,
        "attention_mask": [1] * len(input_ids),
    }


@dataclass
class CompletionOnlyPadCollator:
    """Right-pads `input_ids`, `attention_mask`, and `labels` (padded with `-100`) to batch max length."""

    pad_token_id: int

    def __call__(self, features: list[dict[str, list[int]]]) -> dict[str, Any]:
        import torch

        max_len = max(len(f["input_ids"]) for f in features)
        batch_input_ids = []
        batch_labels = []
        batch_mask = []

        for f in features:
            pad_len = max_len - len(f["input_ids"])
            batch_input_ids.append(f["input_ids"] + [self.pad_token_id] * pad_len)
            batch_labels.append(f["labels"] + [-100] * pad_len)
            batch_mask.append(f["attention_mask"] + [0] * pad_len)

        return {
            "input_ids": torch.tensor(batch_input_ids, dtype=torch.long),
            "labels": torch.tensor(batch_labels, dtype=torch.long),
            "attention_mask": torch.tensor(batch_mask, dtype=torch.long),
        }


# ── Stage 2 prompt-state sampling: fresh / post-error / post-rejection ────
#
# The GRPO pass trains on four prompt states, not just fresh questions:
# the two repair kinds the regenerated training data teaches (post-
# DuckDB-error and post-guard-rejection prefixes) join today's fresh
# hop-1 prompts and post-success hop-2 prefixes, in the pinned mix.

# The four state kinds (the spike's pinned literals).
HOP1_FRESH = "hop1_fresh"
HOP2_POST_SUCCESS = "hop2_post_success"
HOP1_POST_DUCKDB_ERROR = "hop1_post_duckdb_error"
HOP1_POST_GUARD_REJECTION = "hop1_post_guard_rejection"

# The retry-channel discriminator: every guard rejection — the D-split
# generator's payloads and the runtime's _reject_via_retry_channel —
# carries this error_type, while DuckDB's own failures carry
# format_duckdb_error's vocabulary (BinderError / CatalogError /
# ParserError / ...). The D-split's clause_misplace kind rides the
# DuckDB channel on purpose: its tool turn is a real ParserError.
GUARD_REJECTION_ERROR_TYPE = "OntologyGuardError"

# The mix over the sampling of prompt states (tunable): the fresh bucket
# keeps today's step-parity alternation (its even slots take the
# post-success hop-2 prefix), the two repair kinds take a quarter each.
MIX_FRESH = 0.5
MIX_POST_ERROR = 0.25
MIX_POST_REJECTION = 0.25

# trajectory_context.STRATUM_MATCHED, duplicated as a literal so this
# module's import footprint stays stdlib-only (trajectory_context pulls
# sqlglot at module import — the same rationale as reward_fn's
# _GUARD_STRATUM_MATCHED).
_MATCHED_STRATUM = "matched"

# Lazily-opened ontology packs, cached per bundle path (a 96-prompt pass
# asks for one packed context per guard-aware state over the same
# read-only SQLite bundle).
_GUARD_PACKS: dict[str, Any] = {}


@dataclass
class PromptState:
    """One sampled GRPO prompt: the ChatML prefix, its state kind, and
    the scoring inputs the pass hands the reward functions.

    state_kind is one of the four pinned kinds. gold_sql is the hop-1
    gold the rollout is scored against (None on hop-2 states).
    guard_ctx carries the guard reward terms (Task 8) and is set only on
    post-rejection and matched-fresh states — the two states with guard
    history to shape. output_columns is the hop-2 scoring input the pass
    has always read from the trajectory's metadata (None elsewhere).
    """

    prompt_str: str
    state_kind: str
    gold_sql: str | None
    guard_ctx: GuardRewardContext | None
    output_columns: list[str] | None = None
    row_count: int = 5
    column_types: dict[str, str] | None = None


def _chatml_prefix(prefix_msgs: list[dict[str, Any]]) -> str:
    """Render a ChatML prompt prefix — byte-identical to the loop the
    GRPO pass below has always built (role/content turns, content
    stripped, then the open assistant header)."""
    prompt_str = ""
    for m in prefix_msgs:
        prompt_str += f"<|im_start|>{m['role']}\n{m['content'].strip()}<|im_end|>\n"
    return prompt_str + "<|im_start|>assistant\n"


def _msgs3_payload(msgs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Parse the msgs[3] tool turn's JSON payload, or None when the turn
    is absent, not JSON, or not an object."""
    if len(msgs) < 4 or msgs[3].get("role") != "tool":
        return None
    content = msgs[3].get("content")
    if not isinstance(content, str):
        return None
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _repair_state_kind(msgs: list[dict[str, Any]]) -> str | None:
    """Classify a Split B/D-shaped trajectory's msgs[3] tool turn.

    The Split B/D message shape is msgs[2] an erroneous assistant
    attempt + msgs[3] the channel's real feedback; the payload's
    error_type is the one reliable discriminator between the channels —
    guard rejections carry OntologyGuardError, DuckDB's own failures
    carry format_duckdb_error's vocabulary. Returns the repair state
    kind, or None when the shape does not hold.
    """
    if len(msgs) < 4 or msgs[2].get("role") != "assistant" or msgs[3].get("role") != "tool":
        return None
    payload = _msgs3_payload(msgs)
    if payload is None or payload.get("status") != "error":
        return None
    if payload.get("error_type") == GUARD_REJECTION_ERROR_TYPE:
        return HOP1_POST_GUARD_REJECTION
    return HOP1_POST_DUCKDB_ERROR


def _hop2_prefix_available(msgs: list[dict[str, Any]]) -> bool:
    """Today's exact hop-2 condition: a fifth message exists and msgs[3]
    is the successful query's tool summary (the compact '"status":"ok"'
    marker the pass has always matched on)."""
    return (
        len(msgs) >= 5
        and msgs[3].get("role") == "tool"
        and '"status":"ok"' in str(msgs[3].get("content") or "")
    )


def _question_of(item: dict[str, Any]) -> str:
    """The trajectory's question — the metadata field, or the user turn
    it was copied from (every split asserts messages[1] == question)."""
    question = item.get("question")
    if not isinstance(question, str) or not question.strip():
        msgs = item.get("messages") or []
        question = msgs[1]["content"] if len(msgs) >= 2 else ""
    return str(question).strip()


def _guard_pack() -> Any | None:
    """The compiled ontology pack over DEFAULT_ONTOLOGY_BUNDLE, opened
    lazily and cached per bundle path.

    None — one printed warning per path — when the bundle is not on
    disk: prompt states still sample (their prefixes come from the
    trajectories), and every guard context then carries packed=None,
    which reward_fn's skip gate scores exactly like today's ungated
    pass. A missing bundle must never silently look like a guarded run.
    """
    bundle_key = str(DEFAULT_ONTOLOGY_BUNDLE)
    if bundle_key in _GUARD_PACKS:
        return _GUARD_PACKS[bundle_key]
    json_path = Path(bundle_key)
    db_path = json_path.with_suffix(".db")
    pack = None
    if json_path.exists() or db_path.exists():
        if str(PROJECT_ROOT / "nl_query") not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT / "nl_query"))
        from ontology_pack import OntologyPack

        # OntologyPack auto-materializes the SQLite FTS5 index from the
        # committed ontology_bundle.json when the gitignored .db is missing
        # (ML-1), and fails loudly if the committed bundle is corrupt.
        pack = OntologyPack(str(db_path if db_path.exists() else json_path))
    else:
        print(
            f"  [GRPO sampler] ontology bundle not found at {json_path} — guard "
            "contexts carry packed=None (no guard reward terms will fire)"
        )
    _GUARD_PACKS[bundle_key] = pack
    return pack


def _certified_packed(pack: Any | None, question: str) -> Any | None:
    """The certified packed context for one question — the D generator's
    own pack_for_query(question) derivation (no pruned set: the matched
    card ignores it) — or None when no pack is open or the packer no
    longer matches the question. Guard terms must never shape against a
    fallback context the rejection did not come from.
    """
    if pack is None or not question:
        return None
    try:
        packed = pack.pack_for_query(question)
    except Exception:
        return None
    return None if packed.fallback else packed


def _fresh_state(item: dict[str, Any], pack: Any | None) -> PromptState:
    """A fresh hop-1 prompt (system + user turns). Matched-stratum
    trajectories carry the guard context: attempt 0 of
    GRPO_MAX_ATTEMPTS, no rejection in the prompt; fallback-stratum
    trajectories carry None (no certified context to validate
    against — the reward's own fallback exemption).
    """
    from training.reward_fn import GuardRewardContext

    guard_ctx = None
    if str(item.get("stratum") or "") == _MATCHED_STRATUM:
        guard_ctx = GuardRewardContext(
            packed=_certified_packed(pack, _question_of(item)),
            stratum=_MATCHED_STRATUM,
            attempt_index=0,
            max_attempts=GRPO_MAX_ATTEMPTS,
            guard_rejection_in_prompt=False,
        )
    return PromptState(
        prompt_str=_chatml_prefix(item["messages"][:2]),
        state_kind=HOP1_FRESH,
        gold_sql=item.get("gold_sql"),
        guard_ctx=guard_ctx,
    )


def _hop2_state(item: dict[str, Any]) -> PromptState:
    """A post-success hop-2 prompt: the prefix ends at the successful
    query's tool summary, and the rollout scores via score_hop2_completion
    with real row_count and column_types parsed from the Hop-1 summary (ML-5)."""
    payload = _msgs3_payload(item["messages"]) or {}
    raw_row_count = payload.get("row_count")
    row_count = int(raw_row_count) if isinstance(raw_row_count, int) else 5
    col_types: dict[str, str] = {}
    for col in payload.get("columns") or []:
        if isinstance(col, dict) and col.get("name") and col.get("type"):
            col_types[str(col["name"])] = str(col["type"])
    return PromptState(
        prompt_str=_chatml_prefix(item["messages"][:4]),
        state_kind=HOP2_POST_SUCCESS,
        gold_sql=None,
        guard_ctx=None,
        output_columns=list(item.get("output_columns") or []),
        row_count=row_count,
        column_types=col_types or None,
    )


def _error_state(item: dict[str, Any]) -> PromptState:
    """A post-DuckDB-error repair prompt: the prefix ends at the error
    tool turn; the rollout is an unguided retry (no guard context — the
    prompt carries a DuckDB failure, not a guard rejection)."""
    return PromptState(
        prompt_str=_chatml_prefix(item["messages"][:4]),
        state_kind=HOP1_POST_DUCKDB_ERROR,
        gold_sql=item.get("gold_sql"),
        guard_ctx=None,
    )


def _rejection_state(item: dict[str, Any], pack: Any | None) -> PromptState:
    """A post-guard-rejection repair prompt: the prefix ends at the
    guard's retry-channel tool turn, so the rollout is the runtime's
    second attempt (index 1 of max_retries + 1) with the rejection
    already in the prompt — the state the repair bonus keys on. A
    D-shaped item without a stratum field can only be matched (the
    OntologyGuardError payload is the matched-mode retry channel's).
    """
    from training.reward_fn import GuardRewardContext

    stratum = str(item.get("stratum") or _MATCHED_STRATUM)
    return PromptState(
        prompt_str=_chatml_prefix(item["messages"][:4]),
        state_kind=HOP1_POST_GUARD_REJECTION,
        gold_sql=item.get("gold_sql"),
        guard_ctx=GuardRewardContext(
            packed=_certified_packed(pack, _question_of(item)),
            stratum=stratum,
            attempt_index=1,
            max_attempts=GRPO_MAX_ATTEMPTS,
            guard_rejection_in_prompt=True,
        ),
    )


def build_grpo_prompt_states(
    trajectories: list[dict[str, Any]],
    rng: random.Random,
    num_prompts: int = 96,
) -> list[PromptState]:
    """Sample the GRPO pass's prompt states over the four kinds.

    Classification is by message shape, never by metadata: every valid
    two-hop trajectory (system + user up front) supplies the fresh
    bucket; a msgs[3] tool turn carrying a DuckDB error payload supplies
    the post-error bucket; one carrying the guard's OntologyGuardError
    payload supplies the post-rejection bucket; a msgs[3] ok summary
    supplies the hop-2 prefixes. One trajectory may feed several buckets
    (its fresh prompt and its repair state are different states).

    The mix is over the SAMPLING of states: floor shares for the two
    repair kinds, the fresh bucket absorbing the rounding remainder,
    each share capped by its supply. A missing split's share redistributes
    deterministically — round-robin over the buckets that still have
    supply, in the pinned bucket order — and when total supply falls
    short of num_prompts the sampler returns what exists (today's
    min(num_prompts, len(trajectories)) shape). Within the fresh bucket
    the even slots take the hop-2 prefix, exactly today's step-parity
    alternation, falling through to a fresh hop-1 prompt when the hop-2
    supply runs out.

    The rng draws (in fixed order: hop-2 supply, fresh supply, error
    supply, rejection supply) make the whole sampler deterministic for a
    seeded rng.
    """
    fresh_pool: list[dict[str, Any]] = []
    hop2_pool: list[dict[str, Any]] = []
    error_pool: list[dict[str, Any]] = []
    rejection_pool: list[dict[str, Any]] = []
    for item in trajectories:
        msgs = item.get("messages") or []
        if not isinstance(msgs, list) or len(msgs) < 2:
            continue
        if msgs[0].get("role") != "system" or msgs[1].get("role") != "user":
            continue
        fresh_pool.append(item)
        repair_kind = _repair_state_kind(msgs)
        if repair_kind == HOP1_POST_GUARD_REJECTION:
            rejection_pool.append(item)
        elif repair_kind == HOP1_POST_DUCKDB_ERROR:
            error_pool.append(item)
        # a repair-shaped msgs[3] can never also be a hop-2 summary, and
        # vice versa (error vs ok payload) — keep the pools disjoint
        elif _hop2_prefix_available(msgs):
            hop2_pool.append(item)

    supplies = {
        "fresh": len(fresh_pool),
        "post_error": len(error_pool),
        "post_rejection": len(rejection_pool),
    }
    targets = {
        "post_error": int(num_prompts * MIX_POST_ERROR),
        "post_rejection": int(num_prompts * MIX_POST_REJECTION),
    }
    # the fresh share absorbs the rounding remainder (the mix's largest
    # bucket); every share is then capped by its supply
    targets["fresh"] = max(0, num_prompts - targets["post_error"] - targets["post_rejection"])
    for name in targets:
        targets[name] = min(targets[name], supplies[name])

    # Shortfall redistribution: a missing split's share spreads
    # deterministically (round-robin, pinned bucket order) across the
    # buckets that still have supply.
    leftover = num_prompts - sum(targets.values())
    while leftover > 0:
        progressed = False
        for name in ("fresh", "post_error", "post_rejection"):
            if leftover == 0:
                break
            if targets[name] < supplies[name]:
                targets[name] += 1
                leftover -= 1
                progressed = True
        if not progressed:
            break

    pack = _guard_pack()
    states: list[PromptState] = []

    # Fresh bucket: hop-2 prefixes on the even slots (today's parity),
    # falling through to fresh hop-1 prompts when the supply runs out.
    hop2_used = min(targets["fresh"] // 2, len(hop2_pool))
    hop2_iter = iter(rng.sample(hop2_pool, hop2_used) if hop2_used else [])
    fresh_iter = iter(
        rng.sample(fresh_pool, targets["fresh"] - hop2_used) if targets["fresh"] else []
    )
    for slot in range(1, targets["fresh"] + 1):
        if slot % 2 == 0:
            hop2_item = next(hop2_iter, None)
            if hop2_item is not None:
                states.append(_hop2_state(hop2_item))
                continue
        states.append(_fresh_state(next(fresh_iter), pack))

    for item in rng.sample(error_pool, targets["post_error"]):
        states.append(_error_state(item))
    for item in rng.sample(rejection_pool, targets["post_rejection"]):
        states.append(_rejection_state(item, pack))

    return states


def split_train_eval_stratified(
    raw_rows: list[dict[str, Any]],
    eval_ratio: float = 0.05,
    seed: int = 42,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically shuffle and split trajectories into train / eval by
    question group, stratified across split buckets (A/B/C/D) (ML-3).

    Guarantees:
      - No question spans train and eval (preventing A–C <-> D leakage).
      - Eval spans every split present in ``raw_rows`` rather than slicing
        only the tail Split D block.
      - Both returned lists are deterministically shuffled.
    """
    rng = random.Random(seed)
    by_question: dict[str, list[dict[str, Any]]] = {}
    for row in raw_rows:
        qkey = " ".join(_question_of(row).lower().split()) or f"__row_{len(by_question)}"
        by_question.setdefault(qkey, []).append(row)

    # Stratify question groups by their primary split label
    by_stratum: dict[str, list[str]] = {}
    for qkey, group in by_question.items():
        splits = sorted({str(r.get("split") or "unknown") for r in group})
        stratum_key = splits[0]
        by_stratum.setdefault(stratum_key, []).append(qkey)

    train_rows: list[dict[str, Any]] = []
    eval_rows: list[dict[str, Any]] = []
    for stratum_key in sorted(by_stratum.keys()):
        qkeys = list(by_stratum[stratum_key])
        rng.shuffle(qkeys)
        n_eval = max(1, int(round(len(qkeys) * eval_ratio))) if len(qkeys) > 1 else 0
        eval_qkeys = set(qkeys[:n_eval])
        for qkey in qkeys:
            if qkey in eval_qkeys:
                eval_rows.extend(by_question[qkey])
            else:
                train_rows.extend(by_question[qkey])

    rng.shuffle(train_rows)
    rng.shuffle(eval_rows)
    return train_rows, eval_rows


def _completion_token_mask(
    target_ids: Any,
    eos_ids: list[int],
    pad_id: int,
) -> Any:
    """Build a float mask over generated completion tokens that keeps the FIRST
    EOS/<|im_end|> stop token in the policy gradient and masks out every token
    after it (even when pad_token_id == eos_token_id) (ML-5)."""
    import torch

    batch, seq_len = target_ids.shape
    mask = torch.zeros((batch, seq_len), dtype=torch.float32, device=target_ids.device)
    stop_set = set(eos_ids)
    for b in range(batch):
        row = target_ids[b].tolist()
        for t, tok in enumerate(row):
            if tok in stop_set:
                mask[b, t] = 1.0  # include the stop token itself
                break
            if tok == pad_id and pad_id not in stop_set:
                break
            mask[b, t] = 1.0
    return mask


def run_execution_guided_grpo_pass(
    model: Any,
    tokenizer: Any,
    trajectories: list[dict[str, Any]],
    num_prompts: int = 96,
    group_size: int = 4,
    lr: float = 5e-6,
    max_new_tokens: int = 384,
    kl_beta: float = 0.04,
) -> dict[str, float]:
    """Run Stage 2 execution-guided GRPO alignment over the four prompt
    states `build_grpo_prompt_states` samples — fresh Hop 1 questions,
    post-success Hop 2 prefixes, post-DuckDB-error repair states, and
    post-guard-rejection repair states — using `reward_fn.py`.

    For each PromptState:
      1. Sample `G=4` completions from the policy model (`temperature=0.7, top_p=0.95`).
      2. Score each completion with `score_hop1_completion` (real DuckDB
         execution + gold EX match, shaped by the state's guard reward
         context on fresh and post-rejection prompts) or
         `score_hop2_completion` (column binding + semantic chart
         appropriateness on post-success prompts).
      3. Compute group-relative advantages `A_i = (R_i - mean(R)) / (std(R) + 1e-4)`.
      4. Update policy weights when reward variance > 0.
    """
    import torch

    from training.reward_fn import get_reward_conn, score_hop1_completion, score_hop2_completion

    conn = get_reward_conn()
    device = next(model.parameters()).device

    active_adapter = getattr(model, "active_adapter", "default")
    if isinstance(active_adapter, list | tuple):
        active_adapter = active_adapter[0] if active_adapter else "default"
    ref_adapter_name = "_sft_ref"
    ref_adapter_loaded = False
    if (
        kl_beta > 0.0
        and hasattr(model, "save_pretrained")
        and hasattr(model, "load_adapter")
        and hasattr(model, "set_adapter")
    ):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="grpo_sft_ref_") as tmp_ref_dir:
            ref_sub = Path(tmp_ref_dir)
            model.save_pretrained(str(ref_sub), safe_serialization=True)
            sub_dir = ref_sub / str(active_adapter)
            load_dir = str(sub_dir if (sub_dir / "adapter_config.json").exists() else ref_sub)
            model.load_adapter(load_dir, adapter_name=ref_adapter_name, is_trainable=False)
            model.set_adapter(active_adapter)
            ref_adapter_loaded = True

    # LoRA-only scope (Task 13): a peft-wrapped model freezes the base, so
    # the requires_grad-filtered set is exactly the LoRA parameters. A plain
    # (non-peft) model keeps today's full-parameter behavior — every param
    # is trainable — which keeps the pass's own trace tests honest.
    trainable_params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(trainable_params, lr=lr, weight_decay=0.01)

    rng = random.Random(42)
    prompt_states = build_grpo_prompt_states(trajectories, rng, num_prompts=num_prompts)

    im_end_id = tokenizer.convert_tokens_to_ids("<|im_end|>")
    eos_ids = [
        tid for tid in [im_end_id, tokenizer.eos_token_id] if isinstance(tid, int) and tid >= 0
    ]

    total_reward = 0.0
    total_rollouts = 0
    updated_groups = 0

    try:
        for step_idx, state in enumerate(prompt_states, 1):
            prompt_str = state.prompt_str

            prompt_ids = tokenizer.encode(prompt_str, return_tensors="pt").to(device)
            prompt_len = prompt_ids.shape[1]

            # 1. Sample G rollouts (temporarily enable KV cache for O(T) generation)
            model.eval()
            model_cfg = getattr(model, "config", None)
            prev_use_cache = (
                getattr(model_cfg, "use_cache", None) if model_cfg is not None else None
            )
            if model_cfg is not None:
                model_cfg.use_cache = True
            try:
                with torch.no_grad():
                    gen_out = model.generate(
                        input_ids=prompt_ids.repeat(group_size, 1),
                        attention_mask=torch.ones(
                            (group_size, prompt_len), dtype=torch.long, device=device
                        ),
                        max_new_tokens=max_new_tokens,
                        do_sample=True,
                        temperature=0.7,
                        top_p=0.95,
                        pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id,
                        eos_token_id=eos_ids if eos_ids else tokenizer.eos_token_id,
                    )
            finally:
                if model_cfg is not None and prev_use_cache is not None:
                    model_cfg.use_cache = prev_use_cache

            rewards: list[float] = []
            for g_idx in range(group_size):
                comp_ids = gen_out[g_idx, prompt_len:]
                comp_text = tokenizer.decode(comp_ids, skip_special_tokens=False)
                if "<|im_end|>" in comp_text:
                    comp_text = comp_text.split("<|im_end|>")[0]
                if state.state_kind == HOP2_POST_SUCCESS:
                    r = score_hop2_completion(
                        comp_text,
                        output_columns=state.output_columns or [],
                        row_count=state.row_count,
                        column_types=state.column_types,
                    )
                else:
                    r = score_hop1_completion(
                        comp_text, gold_sql=state.gold_sql, conn=conn, guard_ctx=state.guard_ctx
                    )
                rewards.append(r)
                total_reward += r
                total_rollouts += 1

            r_tensor = torch.tensor(rewards, dtype=torch.float32, device=device)
            r_std = float(r_tensor.std().item())
            if r_std < 1e-4:
                continue

            advantages = (r_tensor - r_tensor.mean()) / (r_std + 1e-4)

            # 2. Policy gradient step on rollout completions weighted by group-relative advantage
            model.train()
            optimizer.zero_grad()
            pad_id = (
                tokenizer.pad_token_id
                if tokenizer.pad_token_id is not None
                else (tokenizer.eos_token_id or 0)
            )
            target_ids = gen_out[:, prompt_len:]
            target_mask = _completion_token_mask(target_ids, eos_ids, pad_id)
            prompt_mask = torch.ones((group_size, prompt_len), dtype=torch.long, device=device)
            attn_mask = torch.cat([prompt_mask, target_mask.long()], dim=1)

            outputs = model(input_ids=gen_out, attention_mask=attn_mask)
            logits = outputs.logits[:, prompt_len - 1 : -1, :]

            log_probs = torch.log_softmax(logits.float(), dim=-1)
            token_log_probs = log_probs.gather(dim=-1, index=target_ids.unsqueeze(-1)).squeeze(-1)
            denom = target_mask.sum(dim=-1).clamp(min=1.0)
            seq_log_probs = (token_log_probs * target_mask).sum(dim=-1) / denom

            pg_loss = -(advantages.detach() * seq_log_probs).mean()
            if kl_beta > 0.0 and (ref_adapter_loaded or hasattr(model, "disable_adapter")):
                if ref_adapter_loaded:
                    with torch.no_grad():
                        model.set_adapter(ref_adapter_name)
                        try:
                            ref_outputs = model(input_ids=gen_out, attention_mask=attn_mask)
                        finally:
                            model.set_adapter(active_adapter)
                else:
                    with torch.no_grad(), model.disable_adapter():
                        ref_outputs = model(input_ids=gen_out, attention_mask=attn_mask)
                ref_logits = ref_outputs.logits[:, prompt_len - 1 : -1, :]
                ref_log_probs = torch.log_softmax(ref_logits.float(), dim=-1)
                ref_token_lp = ref_log_probs.gather(dim=-1, index=target_ids.unsqueeze(-1)).squeeze(
                    -1
                )
                # Schulman k3 KL estimator: non-negative and pathwise-differentiable
                log_ratio = (ref_token_lp - token_log_probs).clamp(min=-20.0, max=20.0)
                per_token_kl = torch.exp(log_ratio) - log_ratio - 1.0
                approx_kl = (per_token_kl * target_mask).sum(dim=-1) / denom
                pg_loss = pg_loss + kl_beta * approx_kl.mean()
            pg_loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            updated_groups += 1

            if step_idx % 16 == 0:
                avg_r = total_reward / max(1, total_rollouts)
                print(
                    f"  [GRPO {step_idx}/{len(prompt_states)}] avg_reward={avg_r:.3f} "
                    f"updated_groups={updated_groups} last_rewards={[round(x, 2) for x in rewards]}"
                )
    finally:
        if ref_adapter_loaded:
            model.set_adapter(active_adapter)
            if hasattr(model, "delete_adapter"):
                model.delete_adapter(ref_adapter_name)

    return {
        "grpo_avg_reward": round(total_reward / max(1, total_rollouts), 4),
        "grpo_updated_groups": updated_groups,
        "grpo_total_rollouts": total_rollouts,
    }


def _sanitize_saved_adapter_metadata(adapter_dir: Path, base_model_id: str) -> None:
    """Ensure saved `adapter_config.json` and `README.md` record the Hub
    `base_model_id` rather than a local Hugging Face cache snapshot path.

    Loading a base model from `snapshot_download(...)` sets `model.name_or_path`
    to `/root/.cache/huggingface/hub/...`, which `peft.save_pretrained()` copies
    into `adapter_config.json` and the generated `README.md` YAML frontmatter;
    HF Hub's `/api/validate-yaml` endpoint rejects local paths with HTTP 400.
    """
    cfg_path = adapter_dir / "adapter_config.json"
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if cfg.get("base_model_name_or_path") != base_model_id:
            cfg["base_model_name_or_path"] = base_model_id
            cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    readme_path = adapter_dir / "README.md"
    if readme_path.exists():
        text = readme_path.read_text(encoding="utf-8")
        # Rewrite YAML frontmatter `base_model:` and `base_model:adapter:` entries
        # that contain a local filesystem path (e.g. `/root/.cache/...`).
        updated = re.sub(
            r"(base_model:\s*)/[^\s\n]+",
            rf"\g<1>{base_model_id}",
            text,
        )
        updated = re.sub(
            r"(base_model:adapter:)/[^\s\n]+",
            rf"\g<1>{base_model_id}",
            updated,
        )
        updated = re.sub(
            r"(^\s*-\s*)/[^\s\n]*(?:huggingface|snapshots)[^\s\n]*",
            rf"\g<1>{base_model_id}",
            updated,
            flags=re.MULTILINE,
        )
        if updated != text:
            readme_path.write_text(updated, encoding="utf-8")


@app.function(
    image=train_image,
    gpu="A100-80GB",
    volumes={"/vol": volume},
    secrets=[modal.Secret.from_name("huggingface-secret")],
    # Modal's ceiling: the 14B LoRA branch's projection (~13 A100-h per
    # Stage-1's receipts) far exceeds the legacy 1.7B FFT's ~1 h run, so
    # the old 4 h cap would kill the run mid-SFT.
    timeout=86400,
)
def train_two_hop(
    branch: str = "qwen2.5-coder-14b",
    num_epochs: float = 3.0,
    learning_rate: float = 1e-4,
    max_seq_length: int = 3072,
    grpo_prompts: int = 96,
    dataset_path: str = "/vol/guard_aware_train.jsonl",
    push_to_hf: bool = True,
) -> dict[str, Any]:
    """Run LoRA r64 SFT + Execution-Guided GRPO on one spike branch.

    `branch` is a `train_config.BASES` key — `qwen2.5-coder-14b` or
    `lfm2.5-8b-a1b`: the base checkpoint id, LoRA rank, and the Hub repos
    to publish all come from the branch config (a config lookup, not a
    code path). The published artifact is the peft LoRA adapter; the
    export script merges it into the base before quantizing.
    """
    # Modal's gVisor runtime reports `uname -r = 4.19.0`, which triggers a
    # harmless false-positive warning in `accelerate.utils.other` on single-GPU
    # runs. Silence it before importing transformers/accelerate.
    os.environ.setdefault("ACCELERATE_LOG_LEVEL", "error")
    logging.getLogger("accelerate.utils.other").setLevel(logging.ERROR)

    import torch
    from datasets import Dataset
    from huggingface_hub import HfApi, snapshot_download
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, Trainer, TrainingArguments

    if "/root/project" not in sys.path:
        sys.path.insert(0, "/root/project")
    if "/root/project/nl_query" not in sys.path:
        sys.path.insert(0, "/root/project/nl_query")

    from training.train_config import build_lora_config, resolve_branch

    t0 = time.time()
    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")

    branch_cfg = resolve_branch(branch)
    if branch_cfg.preflight_note:
        print(f"⚠️  Branch '{branch}' viability caveat: {branch_cfg.preflight_note}")
    print(
        f"🚀 Loading {branch_cfg.base_model_id} (branch '{branch}', "
        f"LoRA r={branch_cfg.lora_r})..."
    )
    base_snapshot_dir = snapshot_download(repo_id=branch_cfg.base_model_id, token=hf_token)

    tokenizer = AutoTokenizer.from_pretrained(
        base_snapshot_dir,
        trust_remote_code=True,
    )
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        base_snapshot_dir,
        dtype=torch.bfloat16,
        trust_remote_code=True,
        device_map="cuda:0",
    )
    model.config.use_cache = False
    if getattr(model, "is_loaded_in_4bit", False) or getattr(model, "is_loaded_in_8bit", False):
        model = prepare_model_for_kbit_training(
            model,
            use_gradient_checkpointing=True,
            gradient_checkpointing_kwargs={"use_reentrant": False},
        )
    else:
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})

    # LoRA r64 wrap (the legacy 14B lineage's regime): the branch config's
    # kwargs dict applied to peft.LoraConfig. `base_model_name_or_path` is
    # the branch's Hub model id — the base stays frozen, only the adapter
    # trains, and peft's adapter_config/model card record the id, never the
    # container's resolved snapshot path (which the Hub's card validator
    # rejects).
    model = get_peft_model(
        model, LoraConfig(**build_lora_config(branch_cfg.lora_r, branch_cfg.base_model_id))
    )

    total_params = sum(p.numel() for p in model.parameters())
    trainable_params = sum(p.numel() for p in model.parameters() if p.requires_grad)
    print(
        f"✅ Model loaded on {torch.cuda.get_device_name(0)} (branch '{branch}'): "
        f"{trainable_params:,}/{total_params:,} trainable params (LoRA r={branch_cfg.lora_r})"
    )

    # 1. Load verified multi-turn Two-Hop trajectories
    volume.reload()
    resolved_dataset_path = Path(dataset_path)
    if not resolved_dataset_path.exists():
        raise FileNotFoundError(
            f"Expected training dataset at {resolved_dataset_path}. "
            "Assemble the guard-aware dataset with training/assemble_dataset.py and "
            "upload it to the Modal volume (e.g. `modal volume put lfed-training-data "
            "guard_aware_train.jsonl /guard_aware_train.jsonl`)."
        )

    raw_rows: list[dict[str, Any]] = []
    with resolved_dataset_path.open("r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                raw_rows.append(json.loads(line))

    from collections import Counter as _Counter

    split_counts = dict(_Counter(r.get("split", "unknown") for r in raw_rows))
    stratum_counts = dict(_Counter(r.get("stratum", "missing") for r in raw_rows))
    metrics_card_count = sum(
        1
        for r in raw_rows
        if r.get("messages") and "[METRICS]" in str(r["messages"][0].get("content", ""))
    )
    print(
        f"📦 Loaded {len(raw_rows)} rows from {resolved_dataset_path} | "
        f"splits={split_counts} | strata={stratum_counts} | "
        f"metrics_cards={metrics_card_count}"
    )

    # Question-grouped stratified 95/5 split across A/B/C/D (ML-3) so eval_ds
    # spans every split, no question leaks across train/eval, and GRPO trains
    # strictly on train_rows.
    train_rows, eval_rows = split_train_eval_stratified(raw_rows, eval_ratio=0.05, seed=42)

    print(
        f"📚 Tokenizing {len(train_rows)} train / {len(eval_rows)} eval trajectories "
        "with completion-only loss masking..."
    )
    train_samples = [
        tok
        for row in train_rows
        if (tok := tokenize_trajectory_with_loss_mask(row["messages"], tokenizer, max_seq_length))
        is not None
    ]
    eval_samples = [
        tok
        for row in eval_rows
        if (tok := tokenize_trajectory_with_loss_mask(row["messages"], tokenizer, max_seq_length))
        is not None
    ]

    train_ds = Dataset.from_list(train_samples)
    eval_ds = Dataset.from_list(eval_samples)
    print(f"📊 Tokenized dataset: {len(train_ds)} train / {len(eval_ds)} eval sequences")

    # 2. Stage 1: Native bfloat16 SFT (3 epochs, NEFTune=5.0, save_strategy="no")
    tmp_out_dir = "/tmp/lfm3_sft_work"
    total_steps = max(1, int((len(train_ds) / 32.0) * num_epochs))
    warmup_steps = max(5, int(total_steps * 0.05))
    training_args = TrainingArguments(
        output_dir=tmp_out_dir,
        num_train_epochs=num_epochs,
        per_device_train_batch_size=4,
        per_device_eval_batch_size=4,
        gradient_accumulation_steps=8,  # Effective batch size = 32
        learning_rate=learning_rate,
        lr_scheduler_type="cosine",
        warmup_steps=warmup_steps,
        weight_decay=0.05,
        bf16=True,
        optim="adamw_torch_fused",
        neftune_noise_alpha=5.0,
        logging_steps=15,
        eval_strategy="steps",
        eval_steps=75,
        save_strategy="no",  # Rule #3 from TRAINING_PLAYBOOK.md
        report_to="none",
        remove_unused_columns=False,
        dataloader_num_workers=2,
        seed=42,
    )

    collator = CompletionOnlyPadCollator(pad_token_id=int(tokenizer.pad_token_id))
    trainer = Trainer(
        model=model,
        args=training_args,
        train_dataset=train_ds,
        eval_dataset=eval_ds,
        data_collator=collator,
    )

    print("🔥 Starting Stage 1: Native bfloat16 Multi-Turn SFT...")
    train_result = trainer.train()
    eval_metrics = trainer.evaluate()
    sft_loss = float(train_result.training_loss)
    eval_loss = float(eval_metrics.get("eval_loss", 0.0))
    print(f"✅ Stage 1 SFT complete! train_loss={sft_loss:.4f}, eval_loss={eval_loss:.4f}")

    # 3. Stage 2: Execution-Guided GRPO Alignment Pass
    grpo_metrics: dict[str, float] = {}
    if grpo_prompts > 0:
        print(
            f"🎯 Starting Stage 2: Execution-Guided GRPO Alignment ({grpo_prompts} prompts, G=4)..."
        )
        grpo_metrics = run_execution_guided_grpo_pass(
            model=model,
            tokenizer=tokenizer,
            trajectories=train_rows,
            num_prompts=grpo_prompts,
            group_size=4,
            lr=5e-6,
        )
        print(f"✅ Stage 2 GRPO complete: {grpo_metrics}")

    # 4. Save the final LoRA adapter checkpoint to /tmp then copy to /vol (Rule #3)
    local_save_dir = Path(f"/tmp/{branch}-two-hop-adapter")
    if local_save_dir.exists():
        shutil.rmtree(local_save_dir)
    local_save_dir.mkdir(parents=True, exist_ok=True)

    model.config.use_cache = True
    model.config._name_or_path = branch_cfg.base_model_id
    for peft_cfg in getattr(model, "peft_config", {}).values():
        peft_cfg.base_model_name_or_path = branch_cfg.base_model_id
    # A peft model's save_pretrained writes the adapter (adapter_model.safetensors
    # + adapter_config.json carrying the base checkpoint id) — exactly the
    # artifact the export script merges before quantizing.
    model.save_pretrained(str(local_save_dir), safe_serialization=True)
    tokenizer.save_pretrained(str(local_save_dir))
    _sanitize_saved_adapter_metadata(local_save_dir, branch_cfg.base_model_id)

    vol_ckpt_dir = Path(f"/vol/checkpoints/{branch}-two-hop-adapter")
    if vol_ckpt_dir.exists():
        shutil.rmtree(vol_ckpt_dir)
    vol_ckpt_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(local_save_dir), str(vol_ckpt_dir))
    volume.commit()
    print(f"💾 Committed LoRA adapter checkpoint to Modal volume: {vol_ckpt_dir}")

    # 5. Push the LoRA adapter to Hugging Face Hub (the branch's bf16 repo — a NEW id)
    if push_to_hf:
        print(f"☁️ Uploading LoRA adapter to Hugging Face Hub ({branch_cfg.bf16_repo})...")
        api = HfApi(token=hf_token)
        api.create_repo(repo_id=branch_cfg.bf16_repo, repo_type="model", exist_ok=True)
        api.upload_folder(
            folder_path=str(local_save_dir),
            repo_id=branch_cfg.bf16_repo,
            repo_type="model",
            commit_message=(
                f"Upload {branch} two-hop LoRA r{branch_cfg.lora_r} adapter "
                f"(train_loss={sft_loss:.4f}, eval_loss={eval_loss:.4f})"
            ),
        )
        print(f"✅ Published LoRA adapter: https://huggingface.co/{branch_cfg.bf16_repo}")

    elapsed = round(time.time() - t0, 1)
    summary = {
        "branch": branch,
        "base_model": branch_cfg.base_model_id,
        "lora_r": branch_cfg.lora_r,
        "hf_bf16_repo": branch_cfg.bf16_repo,
        "volume_checkpoint": str(vol_ckpt_dir),
        "train_samples": len(train_ds),
        "eval_samples": len(eval_ds),
        "sft_train_loss": round(sft_loss, 4),
        "sft_eval_loss": round(eval_loss, 4),
        **grpo_metrics,
        "elapsed_sec": elapsed,
    }
    Path(f"/vol/checkpoints/{branch}_training_metrics.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    volume.commit()
    return summary
