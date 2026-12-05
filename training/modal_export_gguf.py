"""
modal_export_gguf.py — Isolated Modal Container for the Two-Hop GGUF Export,
branch-parameterized via `training/train_config.py` (Task 13).

Merge-LoRA-then-quantize: the train script publishes a peft LoRA adapter; this
container merges it back into the branch's base checkpoint (peft
`merge_and_unload`) before quantizing, and the export tier is per-branch —
`qwen2.5-coder-14b` → `Q4_K_M` (a 14B Q8_0 does not fit the 16 GB desktop),
`lfm2.5-8b-a1b` → `Q8_0`.

Follows `hackathonDocs/TRAINING_PLAYBOOK.md` Rule #6 and Product Spec §6.5:
  1. Runs in an isolated Modal container (`lfed-lfm3-gguf-exporter`) separate from the training container.
  2. Resolves the branch config, downloads the trained LoRA adapter from
     `/vol/checkpoints/<branch>-two-hop-adapter` (or the branch's Hub
     `bf16_repo` as fallback) and the base checkpoint from its recorded id.
  3. Merges adapter into base (`merge_and_unload`) → bf16 on disk → `f16` GGUF
     via `llama.cpp/convert_hf_to_gguf.py`, computes an importance matrix
     (`imatrix.dat`) with `llama-imatrix` over the 200-sample Two-Hop domain
     calibration corpus when supported by the architecture, and quantizes to
     the branch's export tier.
  4. Copies the final GGUF to `/gguf/lfed-<branch>-two-hop-<tier>.gguf`
     (`lfed-gguf-export` volume) and publishes to Hugging Face Hub (the
     branch's `gguf_repo` — NEW ids, distinct from the frozen
     `KDDSTLC/lfed-lfm3-1.7b-*` set).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import modal

PROJECT_ROOT = Path(__file__).resolve().parent.parent

app = modal.App("lfed-lfm3-gguf-exporter")
train_vol = modal.Volume.from_name("lfed-training-data", create_if_missing=True)
gguf_vol = modal.Volume.from_name("lfed-gguf-export", create_if_missing=True)

export_image = (
    # CUDA devel image so llama-imatrix builds with -DGGML_CUDA=ON and runs on
    # the allocated A100 (~2 min instead of >3h CPU, ML-7).
    modal.Image.from_registry("nvidia/cuda:12.4.1-devel-ubuntu22.04", add_python="3.12")
    .apt_install("git", "build-essential", "libcurl4-openssl-dev")
    .pip_install(
        "cmake>=3.28.0",
        "ninja>=1.11.0",
        "torch>=2.5.0",
        "transformers>=5.12.0",
        "peft>=0.14.0",
        "bitsandbytes>=0.45.0",
        "accelerate>=1.2.0",
        "huggingface_hub>=0.28.0",
        "safetensors>=0.4.5",
        "sentencepiece>=0.2.0",
        "protobuf>=4.25.0",
        "gguf>=0.14.0",
        "numpy>=1.26.0",
    )
    .run_commands(
        "python3 -c \"import urllib.request, tarfile; urllib.request.urlretrieve('https://github.com/ggml-org/llama.cpp/archive/refs/heads/master.tar.gz', '/tmp/llama.tar.gz'); tf=tarfile.open('/tmp/llama.tar.gz'); tf.extractall('/opt'); import os; os.rename('/opt/llama.cpp-master', '/opt/llama.cpp')\"",
        'cmake -S /opt/llama.cpp -B /opt/llama.cpp/build -DGGML_CUDA=ON -DLLAMA_CURL=OFF -DCMAKE_CUDA_ARCHITECTURES=80 -DCMAKE_EXE_LINKER_FLAGS="-Wl,-rpath-link,/usr/local/cuda/lib64/stubs"',
        "cmake --build /opt/llama.cpp/build --config Release -j $(nproc) --target llama-quantize llama-imatrix",
    )
    .add_local_dir(
        str(PROJECT_ROOT / "training"),
        remote_path="/root/project/training",
        # train_config.py must be importable in-container (the branch
        # lookups); no data side-effects need to ship.
        ignore=["*.jsonl", "__pycache__", "*.pyc"],
    )
    .add_local_file(
        str(PROJECT_ROOT / "training" / "calibration_sql_genui.txt"),
        remote_path="/opt/calibration_sql_genui.txt",
    )
)


def _ensure_lfm3_converter_support(ckpt_dir: Path) -> None:
    """Ensure `/opt/llama.cpp/convert_hf_to_gguf.py` recognizes `Lfm3ForCausalLM`.

    `Lfm3ForCausalLM` shares identical weight tensor naming with `Lfm2ForCausalLM`
    (`model.layers.{i}.conv.*`, `model.layers.{i}.self_attn.*`, `model.layers.{i}.feed_forward.*`).
    If the cloned `llama.cpp` registers `Lfm2ForCausalLM` but not `Lfm3ForCausalLM`, we register
    `Lfm3ForCausalLM` onto the LFM2 converter class so conversion succeeds cleanly.
    """
    conv_script = Path("/opt/llama.cpp/convert_hf_to_gguf.py")
    if not conv_script.exists():
        return
    src = conv_script.read_text(encoding="utf-8")
    if "Lfm3ForCausalLM" not in src and "Lfm2ForCausalLM" in src:
        patched = src.replace(
            '@ModelBase.register("Lfm2ForCausalLM")',
            '@ModelBase.register("Lfm2ForCausalLM", "Lfm3ForCausalLM")',
        )
        conv_script.write_text(patched, encoding="utf-8")


def _dequantize_merged_model(merged_model: Any, dtype: Any) -> Any:
    """Dequantize a bnb-4bit merged model to plain tensors before saving.

    peft's `merge_and_unload` on a bitsandbytes base folds the LoRA deltas
    INTO the 4-bit weights (dequant→add→requant per module — its own
    rounding-error warning), so the merged model still carries
    `bitsandbytes.nn.Linear4bit` modules. transformers 5.x then cannot save
    it: `save_pretrained` tries to revert the load-time weight conversions
    (`revert_weight_conversion`) and the quantization op has no
    `reverse_op` (NotImplementedError — the 2026-12-02 export run
    ta-01M8VKAYA6WYEQ9AX2JXAB5QTR died there). The GGUF converter needs
    real tensors anyway, so use transformers' own QLoRA-merge helpers:
    `hf_quantizer.dequantize` (bitsandbytes `dequantize_and_replace`,
    documented for "specific usecases such as QLoRA adapters merging"),
    then `remove_quantization_config` (drops `hf_quantizer`, `config.
    quantization_config`, `quantization_method`, and the
    `_weight_conversions` records) — so `save_pretrained` writes a clean
    bf16 checkpoint. A model without a quantizer (the non-bnb branches)
    passes through untouched.
    """
    hf_quantizer = getattr(merged_model, "hf_quantizer", None)
    if hf_quantizer is None:
        return merged_model
    merged_model = hf_quantizer.dequantize(merged_model, dtype=dtype)
    hf_quantizer.remove_quantization_config(merged_model)
    return merged_model


# The base-snapshot files that must never ride along into a merged save:
# its own config.json (the merged save wrote the dequantized model's own
# config) and its own sharded-weights index — a weight map for the base's
# model-0000X-of-NNNNNN.safetensors layout that does not match the merged
# dir's layout, and which convert_hf_to_gguf.py trusts blindly when
# present (FileNotFoundError on the referenced shards).
_BASE_AUX_SKIP = frozenset(
    {
        "config.json",
        "model.safetensors.index.json",
        "pytorch_model.bin.index.json",
        "quantization_config.json",
    }
)
_ADAPTER_AUX_SKIP = _BASE_AUX_SKIP | frozenset(
    {
        "adapter_config.json",
        "adapter_model.safetensors",
        "adapter_model.bin",
        "README.md",
        "training_args.bin",
    }
)


def _copy_adapter_aux_files(adapter_dir: Path, merged_dir: Path) -> None:
    """Copy fine-tuned tokenizer / chat_template files from the adapter save first
    so any adapter-level tokenizer customizations take precedence over the base."""
    if not adapter_dir.is_dir():
        return
    for fname in os.listdir(adapter_dir):
        if fname in _ADAPTER_AUX_SKIP or fname.startswith("adapter_"):
            continue
        if fname.endswith((".json", ".model", ".txt", ".jinja")):
            src_f = Path(adapter_dir) / fname
            dst_f = merged_dir / fname
            if src_f.is_file() and not dst_f.exists():
                shutil.copy2(src_f, dst_f)


def _copy_base_aux_files(base_dir: Path, merged_dir: Path) -> None:
    """Ship the base's tokenizer/vocab/template files into the merged
    save (the GGUF converter needs the vocab alongside the weights),
    skipping the files that describe the BASE's own weight layout and
    never overwriting anything the merged save already wrote."""
    for fname in os.listdir(base_dir):
        if fname in _BASE_AUX_SKIP:
            continue
        if fname.endswith((".json", ".model", ".txt", ".jinja")):
            src_f = Path(base_dir) / fname
            dst_f = merged_dir / fname
            if src_f.is_file() and not dst_f.exists():
                shutil.copy2(src_f, dst_f)


@app.function(
    image=export_image,
    # GPU + RAM + ephemeral disk: the 14B branch's merge is a dequantize
    # (its base is recorded as a bnb-4bit checkpoint — CUDA-only), and its
    # merged bf16 (~28 GB) + f16 GGUF intermediate (~28 GB) far exceed the
    # 1.7B-era defaults.
    gpu="A100-80GB",
    cpu=8.0,
    memory=65536,
    # Modal's ephemeral-disk request bounds now start at 524,288 MiB
    # (512 GiB) — the 200 GiB Task-13 set is rejected at deploy/registration
    # ("Function disk request out of bounds"). 512 GiB comfortably holds
    # the merged bf16 (~28 GB) + f16 GGUF (~28 GB) + Q4 (~8.4 GB) +
    # llama.cpp build artifacts.
    ephemeral_disk=512 * 1024,
    volumes={"/vol": train_vol, "/gguf": gguf_vol},
    secrets=[modal.Secret.from_name("huggingface-secret")],
    # 7h: the 14B's llama-imatrix (28 GB f16 over CPU-only llama.cpp,
    # 8 vCPU) runs >3h by itself; Task-13's 4h was sized for the
    # conversion stages and attempt 3 died at the boundary mid-imatrix
    # with nothing written (ap-0QBlkWCd9VPuBvMMWAMuQo). Modal's ceiling
    # is 24h (the train function uses 86400); 25200 covers the measured
    # merge→convert (~1.1h) + imatrix + quantize + copy + upload.
    timeout=25200,
)
def export_two_hop_gguf(
    branch: str = "qwen2.5-coder-14b",
    use_imatrix: bool = True,
    push_to_hf: bool = True,
) -> dict[str, Any]:
    """Merge the branch's trained LoRA adapter into its base checkpoint,
    convert to f16 GGUF, calibrate with llama-imatrix, and quantize to the
    branch's pinned tier (14B → `Q4_K_M`, 8B → `Q8_0`).

    `branch` is a `train_config.BASES` key: the base checkpoint id, the
    adapter's home (volume or the branch's Hub `bf16_repo`), the quant
    tier, and the target `gguf_repo` all come from the branch config —
    a config lookup, not a code path.
    """
    import torch
    from huggingface_hub import HfApi, snapshot_download
    from peft import PeftModel
    from transformers import AutoModelForCausalLM

    if "/root/project" not in sys.path:
        sys.path.insert(0, "/root/project")

    from training.train_config import resolve_branch

    t0 = time.time()
    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")

    branch_cfg = resolve_branch(branch)
    if branch_cfg.preflight_note:
        print(f"⚠️  Branch '{branch}' viability caveat: {branch_cfg.preflight_note}")

    # The published GGUF filename mirrors the legacy scheme:
    # lfed-<branch>-two-hop-<tier>.gguf, derived from the gguf repo id.
    repo_slug = branch_cfg.gguf_repo.split("/")[-1].removesuffix("-gguf")
    gguf_filename = f"{repo_slug}-{branch_cfg.export_tier}.gguf"

    train_vol.reload()

    # 0. The trained LoRA adapter: training volume first, Hub fallback
    vol_adapter = Path(f"/vol/checkpoints/{branch}-two-hop-adapter")
    work_adapter = Path("/tmp/lora-adapter-src")
    if work_adapter.exists():
        shutil.rmtree(work_adapter)

    if vol_adapter.exists() and (vol_adapter / "adapter_config.json").exists():
        print(f"📂 Copying trained LoRA adapter from Modal volume: {vol_adapter}")
        shutil.copytree(str(vol_adapter), str(work_adapter))
    else:
        print(f"☁️ Downloading trained LoRA adapter from HF Hub: {branch_cfg.bf16_repo}")
        snapshot_download(repo_id=branch_cfg.bf16_repo, local_dir=str(work_adapter), token=hf_token)

    merge_base_id = branch_cfg.merge_base_model_id or branch_cfg.base_model_id
    print(f"☁️ Downloading unquantized merge base checkpoint: {merge_base_id}")
    base_dir = snapshot_download(repo_id=merge_base_id, token=hf_token)

    # 1. Merge-LoRA-then-quantize into unquantized bf16 base (ML-7: avoids
    # NF4 dequant->add->requant precision loss; _dequantize_merged_model
    # remains as a safe fallback for any quantized base).
    merged_dir = Path("/tmp/merged-bf16")
    if merged_dir.exists():
        shutil.rmtree(merged_dir)
    merged_dir.mkdir(parents=True, exist_ok=True)
    print(f"🔀 Merging LoRA adapter (r={branch_cfg.lora_r}) into {merge_base_id}...")
    base_model = AutoModelForCausalLM.from_pretrained(
        base_dir,
        dtype=torch.bfloat16,
        trust_remote_code=True,
        device_map="cuda:0",
    )
    merged_model = PeftModel.from_pretrained(base_model, str(work_adapter))
    merged_model = merged_model.merge_and_unload()
    merged_model.config.use_cache = True
    # The merged model still holds bitsandbytes Linear4bit modules with
    # the folded deltas; transformers 5.x cannot save that form (its
    # save path tries to revert the load-time quantization conversions
    # and fails with NotImplementedError) and the GGUF converter needs
    # real tensors anyway — dequantize via transformers' own QLoRA-merge
    # helpers before the save.
    merged_model = _dequantize_merged_model(merged_model, dtype=torch.bfloat16)
    merged_model.save_pretrained(str(merged_dir), safe_serialization=True)
    del merged_model, base_model
    torch.cuda.empty_cache()

    # The GGUF converter needs the tokenizer files (vocab) alongside the
    # merged weights; the base's own config.json and its sharded-weights
    # index stay behind (the merged save wrote the dequantized model's
    # own config, and the base's index describes weight files that do
    # not exist in the merged dir).
    _copy_adapter_aux_files(work_adapter, merged_dir)
    _copy_base_aux_files(base_dir, merged_dir)

    _ensure_lfm3_converter_support(merged_dir)

    f16_gguf = Path(f"/tmp/{repo_slug}-f16.gguf")
    quant_gguf = Path(f"/tmp/{gguf_filename}")
    imatrix_path = Path("/tmp/two_hop_imatrix.dat")

    # 2. Convert merged bf16 -> f16 GGUF
    cmd_convert = [
        "python3",
        "/opt/llama.cpp/convert_hf_to_gguf.py",
        str(merged_dir),
        "--outfile",
        str(f16_gguf),
        "--outtype",
        "f16",
    ]
    print(f"🔄 Running convert_hf_to_gguf.py: {' '.join(cmd_convert)}")
    subprocess.run(cmd_convert, check=True)
    f16_size_mb = round(f16_gguf.stat().st_size / (1024 * 1024), 1)
    print(f"✅ Created f16 GGUF ({f16_size_mb} MB): {f16_gguf}")

    # 3. Compute calibration importance matrix with llama-imatrix if requested
    imatrix_used = False
    cal_file = Path("/opt/calibration_sql_genui.txt")
    if use_imatrix and cal_file.exists():
        cmd_imatrix = [
            "/opt/llama.cpp/build/bin/llama-imatrix",
            "-m",
            str(f16_gguf),
            "-f",
            str(cal_file),
            "-o",
            str(imatrix_path),
            "-c",
            "512",
            "--chunks",
            "32",
            "-ngl",
            "99",
            "-t",
            "8",
        ]
        print("📐 Computing importance matrix via llama-imatrix...")
        res = subprocess.run(cmd_imatrix, capture_output=True, text=True)
        if res.returncode == 0 and imatrix_path.exists():
            imatrix_used = True
            print(f"✅ Computed imatrix: {imatrix_path}")
        else:
            print(f"⚠️ llama-imatrix skipped/fallback (code {res.returncode}): {res.stderr[-300:]}")

    # 4. Quantize f16 -> the branch's pinned tier (14B Q4_K_M, 8B Q8_0)
    cmd_quant = ["/opt/llama.cpp/build/bin/llama-quantize"]
    if imatrix_used:
        cmd_quant.extend(["--imatrix", str(imatrix_path)])
    cmd_quant.extend([str(f16_gguf), str(quant_gguf), branch_cfg.export_tier])

    print(f"⚙️ Quantizing to {branch_cfg.export_tier}: {' '.join(cmd_quant)}")
    subprocess.run(cmd_quant, check=True)
    quant_size_mb = round(quant_gguf.stat().st_size / (1024 * 1024), 1)
    print(f"✅ Quantized {branch_cfg.export_tier} GGUF ({quant_size_mb} MB): {quant_gguf}")

    # 5. Copy to Modal Volume `lfed-gguf-export` using shutil.copy2 (never os.rename across mounts)
    vol_dest = Path(f"/gguf/{gguf_filename}")
    shutil.copy2(str(quant_gguf), str(vol_dest))
    gguf_vol.commit()
    print(f"💾 Saved GGUF to Modal volume `lfed-gguf-export`: {vol_dest}")

    # 6. Upload to Hugging Face Hub (the branch's NEW gguf repo)
    if push_to_hf:
        print(f"☁️ Uploading {gguf_filename} to Hugging Face Hub ({branch_cfg.gguf_repo})...")
        api = HfApi(token=hf_token)
        api.create_repo(repo_id=branch_cfg.gguf_repo, repo_type="model", exist_ok=True)
        api.upload_file(
            path_or_fileobj=str(quant_gguf),
            path_in_repo=gguf_filename,
            repo_id=branch_cfg.gguf_repo,
            repo_type="model",
            commit_message=(
                f"Upload calibrated {branch_cfg.export_tier} GGUF for the {branch} "
                f"two-hop branch ({quant_size_mb} MB)"
            ),
        )
        card_base_model = (
            branch_cfg.bf16_repo
            if api.repo_exists(branch_cfg.bf16_repo, repo_type="model")
            else merge_base_id
        )
        readme_md = f"""---
base_model: {card_base_model}
tags:
  - gguf
  - two-hop
  - duckdb
  - text-to-sql
  - generative-ui
---

# {branch_cfg.gguf_repo}

Calibrated `{branch_cfg.export_tier}` GGUF export (`{quant_size_mb} MB`) of **`{branch_cfg.bf16_repo}`** — the `{branch}` branch: LoRA r{branch_cfg.lora_r} trained over `{branch_cfg.base_model_id}`, merged into `{merge_base_id}` before quantization, trained on the verified Multi-Turn Two-Hop guard-aware K-12 Education Accountability trajectories.
"""
        Path("/tmp/README_GGUF.md").write_text(readme_md, encoding="utf-8")
        api.upload_file(
            path_or_fileobj="/tmp/README_GGUF.md",
            path_in_repo="README.md",
            repo_id=branch_cfg.gguf_repo,
            repo_type="model",
            commit_message="Add GGUF model card",
        )
        print(f"✅ Published GGUF: https://huggingface.co/{branch_cfg.gguf_repo}")

    elapsed = round(time.time() - t0, 1)
    return {
        "branch": branch,
        "hf_gguf_repo": branch_cfg.gguf_repo,
        "gguf_filename": gguf_filename,
        "quant_type": branch_cfg.export_tier,
        "imatrix_used": imatrix_used,
        "f16_size_mb": f16_size_mb,
        "gguf_size_mb": quant_size_mb,
        "volume_path": str(vol_dest),
        "elapsed_sec": elapsed,
    }
