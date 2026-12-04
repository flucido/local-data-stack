"""test_train_config.py — the LoRA branch parameterization (Task 13).

Covers `training/train_config.py`, the config layer the Modal train and
export scripts consume: the two spike branches (Qwen2.5-Coder-14B vs
LFM2.5-8B-A1B) are `BASES` lookups, not code paths.

Pinned contracts:

  - `resolve_branch("qwen2.5-coder-14b").export_tier == "Q4_K_M"` (a 14B
    Q8_0 does not fit the 16 GB desktop) and the 8B branch's `"Q8_0"`.
  - The 14B base checkpoint id is the legacy lineage's own record —
    `models/lora-warehouse-r64/adapter_config.json`'s
    `base_model_name_or_path` (read, never guessed).
  - `build_lora_config` returns a plain dict of peft `LoraConfig` kwargs:
    `r`, `lora_alpha = 2*r`, the standard attention+MLP projection list,
    dropout 0.05 — no library objects (the Modal scripts apply the dict).
  - Both branches' Hub repos are NEW ids that mirror the existing
    `KDDSTLC/lfed-*` naming scheme and stay distinct from the frozen
    LFM3-1.7B set this spike must never overwrite.
  - The 8B branch carries the spec's viability caveat (MoE `lfm2moe`,
    reasoning-only) so any consumer sees the pre-flight requirement
    before spending GPU; the 14B branch carries none.
  - Unknown branch names fail loudly.

Pure Python: `train_config.py` must import clean without modal/torch/peft
(the test environment installs none of them); the last test pins that
boundary at the source level.
"""

from __future__ import annotations

import dataclasses
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
for _path in (str(REPO_ROOT), str(NL_QUERY_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from training.train_config import (  # noqa: E402
    BASES,
    TrainBranchConfig,
    build_lora_config,
    resolve_branch,
)

QWEN_BRANCH = "qwen2.5-coder-14b"
LFM8B_BRANCH = "lfm2.5-8b-a1b"

# The frozen LFM3-1.7B Hub ids (model repos + dataset) published by the
# legacy lineage — the spike's NEW branch repos must never collide.
FROZEN_LFM3_REPOS = {
    "KDDSTLC/lfed-lfm3-1.7b-two-hop-bf16",
    "KDDSTLC/lfed-lfm3-1.7b-two-hop-gguf",
    "KDDSTLC/lfed-lfm3-two-hop-trajectories",
}

# The legacy 14B lineage's own record (models/lora-warehouse-r64/
# adapter_config.json `base_model_name_or_path`) — pinned, never guessed.
LEGACY_14B_BASE_ID = "unsloth/qwen2.5-coder-14b-instruct-bnb-4bit"


def test_bases_registry_is_exactly_the_two_spike_branches():
    """BASES holds exactly the two branch names the spec pins, and the
    dataclass carries the pinned fields (plus the 8B's caveat field)."""
    assert set(BASES) == {QWEN_BRANCH, LFM8B_BRANCH}
    for cfg in BASES.values():
        assert isinstance(cfg, TrainBranchConfig)
    assert {f.name for f in dataclasses.fields(TrainBranchConfig)} == {
        "base_model_id",
        "lora_r",
        "export_tier",
        "bf16_repo",
        "gguf_repo",
        "preflight_note",
        "merge_base_model_id",
    }


def test_14b_branch_pins_tier_base_and_rank():
    """The 14B exports Q4_K_M (Q8_0 does not fit the 16 GB desktop) from
    the legacy lineage's recorded base checkpoint at LoRA r64."""
    cfg = resolve_branch(QWEN_BRANCH)
    assert cfg.export_tier == "Q4_K_M"
    assert cfg.base_model_id == LEGACY_14B_BASE_ID
    assert cfg.lora_r == 64
    assert cfg.preflight_note is None


def test_8b_branch_pins_tier_and_carries_preflight_caveat():
    """The 8B exports Q8_0 and carries the spec's viability caveat (MoE
    lfm2moe, reasoning-only) so consumers see the pre-flight requirement."""
    cfg = resolve_branch(LFM8B_BRANCH)
    assert cfg.export_tier == "Q8_0"
    assert cfg.lora_r == 64
    note = cfg.preflight_note
    assert note is not None
    assert "lfm2moe" in note
    assert "reasoning" in note


def test_build_lora_config_r64_is_the_legacy_regime():
    kwargs = build_lora_config(64, LEGACY_14B_BASE_ID)
    assert kwargs["r"] == 64
    assert kwargs["lora_alpha"] == 128
    assert kwargs["lora_dropout"] == 0.05
    assert set(kwargs["target_modules"]) == {
        "q_proj",
        "k_proj",
        "v_proj",
        "o_proj",
        "gate_proj",
        "up_proj",
        "down_proj",
    }
    assert kwargs["task_type"] == "CAUSAL_LM"
    assert kwargs["bias"] == "none"


def test_build_lora_config_alpha_scales_with_rank():
    assert build_lora_config(32, LEGACY_14B_BASE_ID)["lora_alpha"] == 64
    assert build_lora_config(64, LEGACY_14B_BASE_ID)["lora_alpha"] == 128


def test_build_lora_config_pins_base_model_id_for_the_card():
    """`base_model_name_or_path` is the branch's Hub model id, verbatim —
    peft copies it into `adapter_config.json` and the auto-generated model
    card's YAML, and the Hub's validate-yaml endpoint rejects anything
    that is not a model id (the 2026-12-02 run died uploading a card whose
    base_model was the container's resolved snapshot-cache PATH)."""
    for cfg in BASES.values():
        kwargs = build_lora_config(cfg.lora_r, cfg.base_model_id)
        assert kwargs["base_model_name_or_path"] == cfg.base_model_id
        # Never a resolved filesystem path: no leading slash, no cache or
        # snapshot path fragments.
        assert not kwargs["base_model_name_or_path"].startswith("/")
        assert "snapshots" not in kwargs["base_model_name_or_path"]
        assert ".cache" not in kwargs["base_model_name_or_path"]


def test_branch_repos_are_new_ids_distinct_from_frozen_lfm3():
    """Every branch repo mirrors the KDDSTLC/lfed-* scheme, is new
    (never a frozen LFM3 id), and no two repos collide."""
    repos = [(name, repo) for name, cfg in BASES.items() for repo in (cfg.bf16_repo, cfg.gguf_repo)]
    for name, repo in repos:
        assert repo not in FROZEN_LFM3_REPOS, f"{name}: {repo} collides with the frozen LFM3 set"
        assert repo.startswith("KDDSTLC/lfed-")
        assert repo.endswith(("-two-hop-bf16", "-two-hop-gguf"))
    values = [repo for _, repo in repos]
    assert len(values) == len(set(values))


def test_unknown_branch_fails_loudly():
    for bad in ("gpt-4", "", "Qwen2.5-Coder-14B", "lfm2-8b"):
        with pytest.raises(ValueError, match="known branches"):
            resolve_branch(bad)


def test_train_config_is_pure_python():
    """The config module imports clean without modal/torch/peft — the
    boundary that keeps it testable in the plain pytest env."""
    src = (REPO_ROOT / "training" / "train_config.py").read_text(encoding="utf-8")
    bad = [
        line
        for line in src.splitlines()
        if re.match(r"\s*(import|from)\s+(modal|torch|peft)\b", line)
    ]
    assert not bad, f"train_config.py must stay pure stdlib: {bad}"
