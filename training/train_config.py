"""train_config.py — the branch parameterization for the Modal train/export
scripts (Task 13).

The model-upgrade spike retrains the two-hop recipe on a stronger base via
Modal A100-80GBs. Full fine-tuning does not fit one 80 GB card at 14B or 8B,
so both branches train via LoRA r64 — the regime the legacy 14B lineage
(`models/lora-warehouse-r64`, base `unsloth/qwen2.5-coder-14b-instruct-bnb-4bit`
per its own `adapter_config.json`) already proved. The branch choice
(Qwen2.5-Coder-14B vs LFM2.5-8B-A1B) is the partner's, made from Stage-1's
POSITIVE verdict plus the receipts: this module makes either branch a
config lookup, not a code path.

Pure stdlib by design — no modal/torch/peft imports — so the config contract
stays testable in the plain pytest environment. The Modal scripts convert
`build_lora_config`'s kwargs dict into their library calls (`peft.LoraConfig`),
and `train_lfm3_two_hop`/`export_two_hop_gguf` resolve every branch-specific
value (base checkpoint id, LoRA rank, export tier, Hub repos) from `BASES`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TrainBranchConfig:
    """One trainable base branch: the base checkpoint id, its LoRA rank,
    the GGUF export tier, and the NEW Hub repo ids the train/export
    scripts publish to — distinct from the frozen
    `KDDSTLC/lfed-lfm3-1.7b-*` set, mirroring the `KDDSTLC/lfed-*`
    naming scheme.

    `preflight_note` is set only on branches that carry a spec viability
    caveat every consumer must see before spending GPU: the 8B is a
    reasoning-only MoE (`lfm2moe`), conditional on its viability
    pre-flight. None means no caveat.
    """

    base_model_id: str
    lora_r: int
    export_tier: str
    bf16_repo: str
    gguf_repo: str
    preflight_note: str | None = None
    # Unquantized bf16 Hub model to merge the trained LoRA adapter into at
    # export time (ML-7), eliminating NF4 dequant->add->requant precision loss.
    merge_base_model_id: str | None = None


BASES: dict[str, TrainBranchConfig] = {
    # The 14B: the legacy lineage's own record —
    # models/lora-warehouse-r64/adapter_config.json's
    # `base_model_name_or_path` (read, never guessed). A 14B Q8_0 does not
    # fit the 16 GB desktop, so the export tier is Q4_K_M.
    "qwen2.5-coder-14b": TrainBranchConfig(
        base_model_id="unsloth/qwen2.5-coder-14b-instruct-bnb-4bit",
        lora_r=64,
        export_tier="Q4_K_M",
        bf16_repo="KDDSTLC/lfed-qwen2.5-coder-14b-two-hop-bf16",
        gguf_repo="KDDSTLC/lfed-qwen2.5-coder-14b-two-hop-gguf",
        merge_base_model_id="Qwen/Qwen2.5-Coder-14B-Instruct",
    ),
    # The 8B: Q8_0 fits at 8B, but the branch carries the spec's viability
    # caveat — a reasoning-only MoE whose `lfm2moe` architecture must pass
    # its pre-flight (converter + serving support) before GPU spend.
    "lfm2.5-8b-a1b": TrainBranchConfig(
        base_model_id="LiquidAI/LFM2.5-8B-A1B",
        lora_r=64,
        export_tier="Q8_0",
        bf16_repo="KDDSTLC/lfed-lfm2.5-8b-a1b-two-hop-bf16",
        gguf_repo="KDDSTLC/lfed-lfm2.5-8b-a1b-two-hop-gguf",
        preflight_note=(
            "MoE lfm2moe architecture, reasoning-only: conditional on the spec's "
            "viability pre-flight (llama.cpp converter + serving support) before "
            "any GPU spend."
        ),
    ),
}


def resolve_branch(name: str) -> TrainBranchConfig:
    """Look up a training branch by its pinned name, failing loudly on
    unknown names (a typo must never silently pick a default branch)."""
    try:
        return BASES[name]
    except KeyError:
        known = ", ".join(sorted(BASES))
        raise ValueError(f"Unknown training branch {name!r}; known branches: {known}") from None


def build_lora_config(lora_r: int, base_model_id: str) -> dict[str, Any]:
    """peft `LoraConfig` kwargs for one LoRA rank: alpha 2*r, dropout 0.05,
    the standard attention+MLP projection list (the legacy r64 lineage's own
    target set), and `base_model_name_or_path` pinned to the branch's Hub
    model id. A plain dict on purpose — no library objects here; the Modal
    scripts apply it as `peft.LoraConfig(**build_lora_config(r, base_id))`.

    `base_model_id` must be the branch config's own id string, never a
    resolved filesystem path: peft copies this field into
    `adapter_config.json` and the auto-generated model card's YAML
    (`base_model:` + the `base_model:adapter:` tag), and the Hub's
    validate-yaml endpoint rejects paths ("Use a model id from
    https://hf.co/models" — the failure that killed the 2026-12-02 run's
    adapter push when the config defaulted to the container's
    snapshot-cache path).
    """
    return {
        "r": lora_r,
        "lora_alpha": 2 * lora_r,
        "lora_dropout": 0.05,
        "target_modules": [
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
        "bias": "none",
        "task_type": "CAUSAL_LM",
        "base_model_name_or_path": base_model_id,
    }
