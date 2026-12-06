"""test_export_merge_dequant.py — the bnb-4bit merged-model dequantize step
(Task 15 fix round).

Covers `training/modal_export_gguf.py`'s `_dequantize_merged_model`, the
step between peft `merge_and_unload()` and `save_pretrained()` that makes
a bnb-4bit QLoRA merge actually saveable:

  - peft's bnb merge folds the LoRA deltas INTO the 4-bit weights
    (dequant→add→requant — its own rounding-error warning), so the merged
    model still carries `bitsandbytes.nn.Linear4bit` modules.
  - transformers 5.x `save_pretrained` then tries to revert the load-time
    weight conversions (`revert_weight_conversion`) and the quantization
    op has no `reverse_op` → NotImplementedError (the 2026-12-02 export
    run ta-01M8VKAYA6WYEQ9AX2JXAB5QTR died there, ~8 min of A100).
  - The GGUF converter needs real tensors anyway.

The fix uses transformers' own QLoRA-merge helpers — `hf_quantizer.
dequantize` (bitsandbytes `dequantize_and_replace`, documented for
"specific usecases such as QLoRA adapters merging") then
`remove_quantization_config` (drops `hf_quantizer`, `config.
quantization_config`, `quantization_method`, and the `_weight_conversions`
records) — so `save_pretrained` writes a clean bf16 checkpoint.

Pinned contracts:

  - With an hf_quantizer: dequantize is called with the forwarded dtype,
    the quantizer's dequantized model is returned, and
    remove_quantization_config runs AFTER dequantize on that model
    (removing config before dequantize would strip the quantization
    metadata the dequantize itself needs).
  - Without an hf_quantizer (missing attr or None — the non-bnb branches):
    a no-op; the model passes through unchanged.
  - Source-level wiring: `_dequantize_merged_model` is called between
    `merge_and_unload()` and `save_pretrained(...)` with
    `dtype=torch.bfloat16` — the ordering IS the fix.

modal_export_gguf.py is a Modal entry script — `import modal` sits at its
module top — and this environment deliberately installs no modal SDK; the
stub below (test_grpo_prompt_states.py's, extended with the export image's
`run_commands`/`add_local_file` layers) keeps the app/volume/image
plumbing inert so the module stays importable without a deploy.
"""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
for _path in (str(REPO_ROOT), str(NL_QUERY_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# ── modal stub (test_grpo_prompt_states.py's, + run_commands/add_local_file) ─


def _install_modal_stub() -> None:
    """Put an inert modal SDK stand-in into sys.modules.

    The export image chains pip_install → run_commands → add_local_dir →
    add_local_file; the stub records them all so the module imports
    without a deploy. A real modal SDK (if one is ever installed) stays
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
        def apt_install(self, *args, **kwargs):
            return self

        def pip_install(self, *args, **kwargs):
            return self

        def run_commands(self, *args, **kwargs):
            return self

        def add_local_dir(self, *args, **kwargs):
            return self

        def add_local_file(self, *args, **kwargs):
            return self

    class _ImageFactory:
        @staticmethod
        def debian_slim(*args, **kwargs):
            return _StubImage()

        @staticmethod
        def from_registry(*args, **kwargs):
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

from training import modal_export_gguf  # noqa: E402

# ── the dequantize step over fake quantizer/model stand-ins ────────────────


class _FakeQuantizer:
    """Records the QLoRA-merge helper calls; dequantize returns a marked
    successor model so the return-value and ordering pins are real."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def dequantize(self, model, dtype=None):
        self.calls.append(("dequantize", (model, dtype)))
        successor = _FakeModel(dequantized=True)
        successor.parent = model
        return successor

    def remove_quantization_config(self, model):
        self.calls.append(("remove_quantization_config", model))


class _FakeModel:
    def __init__(self, hf_quantizer=None, dequantized: bool = False) -> None:
        if hf_quantizer is not None:
            self.hf_quantizer = hf_quantizer
        self.dequantized = dequantized
        self.parent = None


def test_dequantize_uses_the_hf_quantizer_qlora_merge_helpers():
    quantizer = _FakeQuantizer()
    model = _FakeModel(hf_quantizer=quantizer)
    out = modal_export_gguf._dequantize_merged_model(model, dtype="bf16-token")
    assert out.dequantized is True
    assert out.parent is model
    assert quantizer.calls[0] == ("dequantize", (model, "bf16-token"))
    # remove_quantization_config runs AFTER dequantize, on the
    # dequantized model (strip-then-dequantize would lose the very
    # quantization metadata the dequantize step needs).
    assert quantizer.calls[1] == ("remove_quantization_config", out)


def test_dequantize_is_a_noop_without_a_quantizer():
    bare = _FakeModel()  # no hf_quantizer attribute at all
    assert modal_export_gguf._dequantize_merged_model(bare, dtype="x") is bare
    explicit_none = _FakeModel(hf_quantizer=None)
    explicit_none.hf_quantizer = None
    assert modal_export_gguf._dequantize_merged_model(explicit_none, dtype="x") is explicit_none


def test_export_wiring_dequantizes_between_merge_and_save():
    """Source-level wiring pin: the dequantize step sits between
    merge_and_unload and save_pretrained with dtype=torch.bfloat16 —
    the ordering IS the fix (saving before dequantizing is the
    NotImplementedError; dequantizing after saving never runs)."""
    src = (REPO_ROOT / "training" / "modal_export_gguf.py").read_text(encoding="utf-8")
    body = src.split("def export_two_hop_gguf", 1)[1]
    merge = body.find("merge_and_unload()")
    dequant = body.find("_dequantize_merged_model(merged_model, dtype=torch.bfloat16)")
    save = body.find("merged_model.save_pretrained(str(merged_dir)")
    assert -1 not in (merge, dequant, save)
    assert merge < dequant < save, "dequantize must run between merge and save"


# ── the base-aux copy step (tokenizer files in; stale weight maps out) ─────


def _make_base_dir(root: Path) -> Path:
    """A fake bnb-4bit base snapshot: tokenizer files plus the two files
    that must never ride along into a merged save — its own config.json
    and its own sharded-weights index (weight map for the base's
    model-0000X-of-00002.safetensors, which do not exist in the merged
    dir and which convert_hf_to_gguf.py trusts blindly)."""
    base = root / "base_snapshot"
    base.mkdir()
    for fname in (
        "tokenizer.json",
        "tokenizer_config.json",
        "vocab.json",
        "merges.txt",
        "chat_template.jinja",
        "generation_config.json",
        "config.json",
        "model.safetensors.index.json",
    ):
        (base / fname).write_text("{}" if fname.endswith(".json") else "x", encoding="utf-8")
    return base


def test_copy_base_aux_files_ships_tokenizer_but_not_weight_maps(tmp_path):
    base = _make_base_dir(tmp_path)
    merged = tmp_path / "merged-bf16"
    merged.mkdir()
    (merged / "model.safetensors").write_bytes(b"\x00" * 16)  # the merged save
    (merged / "config.json").write_text('{"dtype": "bfloat16"}', encoding="utf-8")  # its own config

    modal_export_gguf._copy_base_aux_files(base, merged)

    shipped = {p.name for p in merged.iterdir()}
    # tokenizer/vocab/template/config files ride along …
    assert {
        "tokenizer.json",
        "tokenizer_config.json",
        "vocab.json",
        "merges.txt",
        "chat_template.jinja",
        "generation_config.json",
    } <= shipped
    # … but never the base's config.json (the merged save wrote its own)
    # and never the base's stale weight-map index — the merged dir holds
    # the merged save's own layout, and convert_hf_to_gguf.py trusts a
    # present index blindly (FileNotFoundError on the referenced shards,
    # the 2026-12-02 attempt-2 export failure).
    assert "model.safetensors.index.json" not in shipped
    assert (merged / "config.json").read_text(encoding="utf-8") == '{"dtype": "bfloat16"}'


def test_copy_base_aux_files_never_overwrites_merged_artifacts(tmp_path):
    base = _make_base_dir(tmp_path)
    merged = tmp_path / "merged-bf16"
    merged.mkdir()
    (merged / "tokenizer_config.json").write_text("MERGED-OWN", encoding="utf-8")

    modal_export_gguf._copy_base_aux_files(base, merged)

    assert (merged / "tokenizer_config.json").read_text(encoding="utf-8") == "MERGED-OWN"


def test_copy_adapter_aux_files_prefers_adapter_tokenizer_and_skips_weights(tmp_path):
    base = _make_base_dir(tmp_path)
    (base / "pytorch_model.bin.index.json").write_text("{}", encoding="utf-8")
    (base / "quantization_config.json").write_text("{}", encoding="utf-8")

    adapter = tmp_path / "adapter_src"
    adapter.mkdir()
    (adapter / "chat_template.jinja").write_text("ADAPTER-TEMPLATE", encoding="utf-8")
    (adapter / "adapter_config.json").write_text("{}", encoding="utf-8")
    (adapter / "adapter_model.safetensors").write_bytes(b"\x00" * 8)
    (adapter / "README.md").write_text("card", encoding="utf-8")

    merged = tmp_path / "merged-bf16"
    merged.mkdir()
    (merged / "config.json").write_text('{"dtype": "bfloat16"}', encoding="utf-8")

    modal_export_gguf._copy_adapter_aux_files(adapter, merged)
    modal_export_gguf._copy_base_aux_files(base, merged)

    shipped = {p.name for p in merged.iterdir()}
    assert (merged / "chat_template.jinja").read_text(encoding="utf-8") == "ADAPTER-TEMPLATE"
    assert "adapter_config.json" not in shipped
    assert "adapter_model.safetensors" not in shipped
    assert "README.md" not in shipped
    assert "pytorch_model.bin.index.json" not in shipped
    assert "quantization_config.json" not in shipped


def test_export_timeout_covers_the_14b_cpu_imatrix():
    """Source-level resourcing pin: the export function's timeout must be
    ≥ 7h. Task 13's 4h was sized for the conversion stages; the 14B's
    llama-imatrix (28 GB f16 over CPU-only llama.cpp, 8 vCPU) ran >3h by
    itself and attempt 3 (ap-0QBlkWCd9VPuBvMMWAMuQo) died at the 4h
    boundary mid-imatrix with nothing written. Modal's ceiling is 24h (the
    train function already uses 86400); 25200 leaves margin for
    merge→convert (~1.1h measured) + imatrix + quantize + copy + upload."""
    src = (REPO_ROOT / "training" / "modal_export_gguf.py").read_text(encoding="utf-8")
    m = re.search(r"timeout=(\d+),", src.split("@app.function", 1)[1])
    assert m, "export function must pin an explicit timeout"
    assert int(m.group(1)) >= 25200, "timeout must cover the 14B CPU imatrix (attempt-3 lesson)"
