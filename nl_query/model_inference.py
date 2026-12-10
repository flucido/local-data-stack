"""
model_inference.py — Local SQL generation with pluggable backends.

Two product backends, same call/response schema (llama_cpp.Llama-compatible):

  1. TransformersLLM  — transformers + PEFT (LoRA)
     - CUDA GPU: bnb-4bit base (~10 GB) + LoRA adapter
     - MPS/CPU:  fp16 base (~28 GB) + LoRA adapter

  2. LlamaCppLLM      — llama.cpp + GGUF (Q4_K_M, ~9 GB)
     - Apple Silicon (Metal) or CPU — the right choice for local Mac use
     - The GGUF already has the LoRA merged in (no adapter needed)

Plus one probe-scoped backend (NOT the desktop path):

  3. OllamaLLM        — stock Ollama model over HTTP (LFED_BACKEND=ollama)
     - Stage-2 model-upgrade probe only: runs the two-hop loop against a
       stock `qwen3:14b` served by Ollama; never auto-selected.
     - Pure raw completion ({host}/api/generate, "raw": true) so the loop's
       raw ChatML prompts pass through unmodified — no template wrap.
     - GBNF grammars do NOT apply through Ollama (accepted probe property).

Backend selection (auto, override with LFED_BACKEND env var):
  - CUDA available  → transformers (bnb-4bit is fastest on GPU)
  - MPS / CPU       → llama.cpp GGUF (quantized, fits in 16 GB Macs)

The LoRA adapter (fp16 weights) applies to any transformers base precision.
The GGUF is a standalone merged model — the adapter is already baked in.

    out = llm(prompt, max_tokens=256, stop=[...], temperature=0.0)
    text = out["choices"][0]["text"]
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.request
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING

os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")

from prompts import build_prompt

if TYPE_CHECKING:
    from ontology_guards import GuardResult, PostToolResult
    from ontology_pack import OntologyPack


class OntologyGuardExhausted(ValueError):
    """The final retry attempt was consumed by an ontology guard rejection.

    Carries the accumulated rejection record (channel + list) so the eval
    harness's exception path can copy it into the turn-failed trace entry
    — the most interesting rejection class (what the guard kept
    rejecting, and on which channel) stays observable even though the
    turn never returned. channel is the turn-dict key the record belongs
    under ("guard_rejections" pre-tool, "post_tool_violations" post-tool).
    """

    def __init__(self, message: str, *, channel: str, rejections: list[dict]) -> None:
        super().__init__(message)
        self.guard_channel = channel
        self.guard_rejections = list(rejections)


# ── Model configuration ────────────────────────────────────────────────

# Base models for the transformers backend — selected by device at load time.
# The bnb-4bit checkpoint is CUDA-only (bitsandbytes dequant requires CUDA).
# The fp16 base works on MPS (Apple Silicon) and CPU, at the cost of ~3x
# the memory footprint.
BASE_MODEL_4BIT = "unsloth/qwen2.5-coder-14b-instruct-bnb-4bit"
BASE_MODEL_FP16 = "Qwen/Qwen2.5-Coder-14B-Instruct"

# GGUF model for the llama.cpp backend (LoRA already merged in).
# Resolution order:
#   1. LFED_GGUF_PATH env var (explicit local path)
#   2. Local file models/lfed-qwen2.5-coder-14b-sql-warehouse-r64-Q4_K_M.gguf
#      (the warehouse r=64 merged GGUF — download from Modal volume)
#   3. HF Hub: KDDSTLC/lfed-qwen2.5-coder-14b-sql-gguf (old v1, 5-table schema)
GGUF_REPO = "KDDSTLC/lfed-qwen2.5-coder-14b-sql-gguf"
GGUF_FILENAME = "lfed-qwen2.5-coder-14b-sql-Q4_K_M.gguf"
_LOCAL_GGUF = str(
    Path(__file__).resolve().parent.parent
    / "models"
    / "lfed-qwen2.5-coder-14b-sql-warehouse-r64-Q4_K_M.gguf"
)


def _resolve_gguf_path() -> tuple[str | None, str | None]:
    """Return (local_path, repo_id) for the GGUF.

    If a local warehouse-r64 GGUF exists, use it (no HF download needed).
    Otherwise fall back to the HF Hub v1 GGUF.
    """
    env = os.environ.get("LFED_GGUF_PATH")
    if env and Path(env).exists():
        return env, None
    if Path(_LOCAL_GGUF).exists():
        return _LOCAL_GGUF, None
    return None, GGUF_REPO


# New r=64 warehouse-trained adapter. Resolution order:
#   1. LFED_ADAPTER_REPO env var (HF repo id or local path)
#   2. Local path models/lora-warehouse-r64/ (if it exists)
#   3. HF Hub repo id (downloaded on first use)
_LOCAL_ADAPTER = str(Path(__file__).resolve().parent.parent / "models" / "lora-warehouse-r64")
_HF_ADAPTER = "KDDSTLC/lfed-qwen2.5-coder-14b-sql-lora-warehouse-r64"


def _resolve_adapter() -> str:
    env = os.environ.get("LFED_ADAPTER_REPO")
    if env:
        return env
    if Path(_LOCAL_ADAPTER).exists():
        return _LOCAL_ADAPTER
    return _HF_ADAPTER


def _resolve_base_model() -> str:
    """Pick the base model appropriate for the available accelerator.

    Priority:
      1. LFED_BASE_MODEL env var (explicit override — always wins)
      2. CUDA available → bnb-4bit (fast, ~10 GB)
      3. MPS available  → fp16 (~28 GB, Metal-accelerated)
      4. CPU only       → fp16 (slow, dev-only fallback)
    """
    env = os.environ.get("LFED_BASE_MODEL")
    if env:
        return env
    try:
        import torch

        if torch.cuda.is_available():
            return BASE_MODEL_4BIT
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return BASE_MODEL_FP16
    except Exception:
        pass
    return BASE_MODEL_FP16


def _resolve_backend() -> str:
    """Pick the inference backend.

    Priority:
      1. LFED_BACKEND env var ('transformers' | 'llamacpp' | 'ollama')
      2. CUDA available → 'transformers' (bnb-4bit is fastest on GPU)
      3. MPS / CPU      → 'llamacpp' (GGUF is quantized, fits in 16 GB)

    'ollama' is probe-scoped (Stage-2 model-upgrade probe): it is never
    auto-selected, only requested explicitly via LFED_BACKEND.
    """
    env = os.environ.get("LFED_BACKEND")
    if env in ("transformers", "llamacpp", "ollama"):
        return env
    try:
        import torch

        if torch.cuda.is_available():
            return "transformers"
    except Exception:
        pass
    return "llamacpp"


# Keep the old name for backward compat (tests, env overrides)
BASE_MODEL_4BIT = os.environ.get("LFED_BASE_MODEL", BASE_MODEL_4BIT)

DEFAULT_MAX_TOKENS = 256
DEFAULT_TEMPERATURE = 0.0
STOP_SEQUENCES = ["\n\n", "Question:", "User:", "<|im_end|>", "<|im_start|>"]
# Two-hop tool calls emit structured JSON that may contain pretty-printed
# blank lines or narrative strings mentioning "User:" / "Question:"; stop
# strictly on ChatML turn boundaries so valid JSON is never truncated mid-object.
TWO_HOP_STOP_SEQUENCES = ["<|im_end|>", "<|im_start|>"]

# Thread-safe model cache and inference mutex
_lock = threading.Lock()
_infer_lock = threading.Lock()
_llm: TransformersLLM | LlamaCppLLM | OllamaLLM | None = None
_unified_schema_cache: dict | None = None


# ── Shared helpers ─────────────────────────────────────────────────────


def _truncate_on_stop(text: str, stop: list[str] | None) -> tuple[str, bool]:
    if not stop:
        return text, False
    cut = len(text)
    hit = False
    for s in stop:
        idx = text.find(s)
        if idx != -1 and idx < cut:
            cut = idx
            hit = True
    return text[:cut], hit


# ── Transformers + PEFT backend ────────────────────────────────────────


class TransformersLLM:
    """Callable wrapper around transformers generate() that mimics the
    llama_cpp.Llama response schema used by the rest of the app."""

    def __init__(self, base_model: str | None = None, adapter: str | None = None):
        import torch
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer

        if base_model is None:
            base_model = _resolve_base_model()
        # Resolved at call time, not as a default argument. A default binds once
        # at class-definition time, so setting LFED_ADAPTER_REPO after import
        # (as eval.run_eval does before clearing the model singleton) would be
        # silently ignored and the eval would run against the import-time
        # adapter. Passing adapter="" still means "base model only, no LoRA".
        if adapter is None:
            adapter = _resolve_adapter()

        self.torch = torch
        use_cuda = torch.cuda.is_available()
        use_mps = (
            not use_cuda
            and getattr(torch.backends, "mps", None)
            and torch.backends.mps.is_available()
        )
        device_label = "cuda" if use_cuda else ("mps" if use_mps else "cpu")
        print(f"🤖 Loading base model: {base_model} (device={device_label})")

        # Tokenizer comes from the adapter repo (carries the fine-tune's
        # chat template); falls back to the base model.
        try:
            self.tokenizer = AutoTokenizer.from_pretrained(adapter)
        except Exception:
            self.tokenizer = AutoTokenizer.from_pretrained(base_model)

        load_kwargs = {"low_cpu_mem_usage": True}
        if use_cuda:
            # Pre-quantized bnb-4bit checkpoint: no BitsAndBytesConfig needed.
            load_kwargs["device_map"] = "auto"
            load_kwargs["torch_dtype"] = torch.bfloat16
        elif use_mps:
            # Apple Silicon: fp16 base on Metal. device_map="auto" doesn't
            # support MPS, so we load to CPU then move to MPS.
            load_kwargs["torch_dtype"] = torch.float16
        else:
            # CPU fallback — fp16 weights loaded in float32.
            load_kwargs["torch_dtype"] = torch.float32

        model = AutoModelForCausalLM.from_pretrained(base_model, **load_kwargs)

        if use_mps:
            model = model.to("mps")

        if adapter:
            print(f"🔗 Applying LoRA adapter: {adapter}")
            # torch_device="cpu": load adapter weights to CPU first. On
            # ZeroGPU, safetensors loading straight to cuda fails at startup
            # ("No CUDA GPUs are available") — copying CPU tensors into the
            # model's (emulated) CUDA params works fine.
            model = PeftModel.from_pretrained(model, adapter, torch_device="cpu")
            if use_mps:
                model = model.to("mps")

        model.eval()
        self.model = model

    def _gen_kwargs(self, max_tokens: int, temperature: float) -> dict:
        eos_ids: list[int] = []
        base_eos = getattr(self.tokenizer, "eos_token_id", None)
        if isinstance(base_eos, int) and base_eos >= 0:
            eos_ids.append(base_eos)
        try:
            im_end_id = self.tokenizer.convert_tokens_to_ids("<|im_end|>")
            if isinstance(im_end_id, int) and im_end_id >= 0 and im_end_id not in eos_ids:
                eos_ids.append(im_end_id)
        except Exception:
            pass
        kwargs: dict = {
            "max_new_tokens": max_tokens,
            "pad_token_id": self.tokenizer.pad_token_id or self.tokenizer.eos_token_id,
        }
        if eos_ids:
            kwargs["eos_token_id"] = eos_ids if len(eos_ids) > 1 else eos_ids[0]
        if temperature and temperature > 0:
            kwargs.update(do_sample=True, temperature=temperature)
        else:
            kwargs.update(do_sample=False)
        return kwargs

    def __call__(
        self,
        prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        stop: list[str] | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        echo: bool = False,
        stream: bool = False,
        grammar: str | None = None,
    ):
        if stream:
            return self._stream(prompt, max_tokens, stop, temperature)

        with _infer_lock:
            inputs = self.tokenizer(prompt, return_tensors="pt").to(self.model.device)
            with self.torch.inference_mode():
                output_ids = self.model.generate(
                    **inputs, **self._gen_kwargs(max_tokens, temperature)
                )
            new_ids = output_ids[0][inputs["input_ids"].shape[1] :]
            raw_text = self.tokenizer.decode(new_ids, skip_special_tokens=False)
            if isinstance(raw_text, str):
                truncated, hit = _truncate_on_stop(raw_text, stop)
                if hit:
                    text = truncated
                    for sp in getattr(self.tokenizer, "all_special_tokens", None) or ():
                        if isinstance(sp, str) and sp:
                            text = text.replace(sp, "")
                else:
                    text = self.tokenizer.decode(new_ids, skip_special_tokens=True)
                    text, _ = _truncate_on_stop(text, stop)
            else:
                text = self.tokenizer.decode(new_ids, skip_special_tokens=True)
                text, _ = _truncate_on_stop(text, stop)
        return {"choices": [{"text": text}]}

    def _stream(
        self,
        prompt: str,
        max_tokens: int,
        stop: list[str] | None,
        temperature: float,
    ) -> Generator[dict, None, None]:
        from transformers import TextIteratorStreamer

        with _infer_lock:
            inputs = self.tokenizer(prompt, return_tensors="pt").to(self.model.device)
            streamer = TextIteratorStreamer(
                self.tokenizer, skip_prompt=True, skip_special_tokens=True
            )
            kwargs = dict(inputs, streamer=streamer, **self._gen_kwargs(max_tokens, temperature))
            thread = threading.Thread(target=self.model.generate, kwargs=kwargs)
            thread.start()
            for piece in streamer:
                yield {"choices": [{"text": piece}]}
            thread.join()


# ── llama.cpp + GGUF backend ───────────────────────────────────────────


class LlamaCppLLM:
    """llama.cpp wrapper with the same call/response schema as TransformersLLM.

    Loads a pre-merged GGUF (the LoRA adapter is already baked in, so no
    separate adapter load). Uses Metal on macOS (n_gpu_layers=-1) for
    GPU-accelerated inference on Apple Silicon.

    Prefers the local warehouse-r64 GGUF if present; falls back to the
    HF Hub v1 GGUF.
    """

    def __init__(self, repo_id: str = GGUF_REPO, filename: str = GGUF_FILENAME):
        from llama_cpp import Llama

        local_path, hf_repo = _resolve_gguf_path()

        if local_path:
            print(f"🤖 Loading local GGUF: {local_path}")
            model_path = local_path
        else:
            print(f"🤖 Loading GGUF from HF: {hf_repo}/{filename}")
            from huggingface_hub import hf_hub_download

            model_path = hf_hub_download(repo_id=hf_repo, filename=filename)

        # Detect Metal (MPS) for GPU layer offload
        n_gpu_layers = -1  # all layers on GPU; falls back to CPU if no Metal
        import platform

        is_mac = platform.system() == "Darwin"
        if not is_mac:
            n_gpu_layers = 0  # CPU-only on non-Mac without CUDA

        # Default to n_ctx=4096 on macOS so 14B Q4_K_M + KV cache stay well
        # under the 16 GB Metal wired memory ceiling (override via LFED_N_CTX).
        default_ctx = 4096 if is_mac else 8192
        try:
            n_ctx = int(os.environ.get("LFED_N_CTX", str(default_ctx)))
        except ValueError:
            n_ctx = default_ctx

        print(f"   n_gpu_layers={n_gpu_layers} n_ctx={n_ctx} ({'Metal' if is_mac else 'CPU'})")
        self._llama_cls = Llama
        self._llama_kwargs: dict = {
            "model_path": model_path,
            "n_ctx": n_ctx,
            "n_gpu_layers": n_gpu_layers,
            "n_threads": max(1, (os.cpu_count() or 2) // 2) if not is_mac else 2,
            "flash_attn": True,
            "verbose": False,
        }
        self._last_prompt = ""
        self.llm = self._build_llama()

    def _build_llama(self):
        try:
            return self._llama_cls(**self._llama_kwargs)
        except TypeError:
            # Older llama_cpp builds without flash_attn support
            fallback_kwargs = {k: v for k, v in self._llama_kwargs.items() if k != "flash_attn"}
            self._llama_kwargs = fallback_kwargs
            return self._llama_cls(**fallback_kwargs)

    def _clear_kv_cache(self) -> None:
        """Reset token cursor and explicitly clear llama.cpp KV memory.

        llama_cpp.Llama.reset() only calls llama_memory_clear() for recurrent/hybrid
        architectures, leaving Transformer KV caches populated across independent
        prompts and poisoned after a decode error.
        """
        try:
            self.llm.reset()
        except Exception:
            pass
        ctx = getattr(self.llm, "_ctx", None)
        if ctx is not None and hasattr(ctx, "kv_cache_clear"):
            try:
                ctx.kv_cache_clear()
            except Exception:
                pass

    def _recover_after_decode_error(self, exc: Exception) -> None:
        self._last_prompt = ""
        self._clear_kv_cache()
        if "-3" in str(exc):
            close_fn = getattr(self.llm, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            self.llm = self._build_llama()

    @staticmethod
    def _compile_grammar(grammar: str | None) -> dict:
        if not grammar:
            return {}
        try:
            from llama_cpp import LlamaGrammar

            return {"grammar": LlamaGrammar.from_string(grammar)}
        except Exception:
            return {}

    def __call__(
        self,
        prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        stop: list[str] | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        echo: bool = False,
        stream: bool = False,
        grammar: str | None = None,
    ):
        if stream:
            return self._stream(prompt, max_tokens, stop, temperature)

        with _infer_lock:
            # Keep KV-cache prefix reuse inside a multi-turn 2-hop loop, but
            # clear KV memory whenever starting a new independent prompt.
            if not self._last_prompt or not prompt.startswith(self._last_prompt):
                self._clear_kv_cache()

            extra_kwargs = self._compile_grammar(grammar)
            try:
                response = self.llm(
                    prompt,
                    max_tokens=max_tokens,
                    stop=stop or [],
                    temperature=temperature,
                    echo=echo,
                    **extra_kwargs,
                )
            except RuntimeError as exc:
                if "llama_decode" not in str(exc):
                    self._last_prompt = ""
                    raise
                self._recover_after_decode_error(exc)
                retry_kwargs = self._compile_grammar(grammar)
                response = self.llm(
                    prompt,
                    max_tokens=max_tokens,
                    stop=stop or [],
                    temperature=temperature,
                    echo=echo,
                    **retry_kwargs,
                )
            self._last_prompt = prompt
        text = response["choices"][0]["text"]
        text, _ = _truncate_on_stop(text, stop)
        return {"choices": [{"text": text}]}

    def _stream(
        self,
        prompt: str,
        max_tokens: int,
        stop: list[str] | None,
        temperature: float,
    ) -> Generator[dict, None, None]:
        with _infer_lock:
            for chunk in self.llm(
                prompt,
                max_tokens=max_tokens,
                stop=stop or [],
                temperature=temperature,
                stream=True,
            ):
                text = chunk["choices"][0].get("text", "")
                if text:
                    yield {"choices": [{"text": text}]}


# ── Ollama probe backend (probe-scoped — NOT the desktop path) ────────

# Stage-2 model-upgrade probe plumbing only: a stock Ollama model serves
# the two-hop loop so the bundle + guards can be evaluated in front of an
# un-fine-tuned model. The desktop path stays on LlamaCppLLM/TransformersLLM.
OLLAMA_DEFAULT_MODEL = "qwen3:14b"
OLLAMA_DEFAULT_HOST = "http://127.0.0.1:11434"
# The context-window pin: Ollama's default ctx silently truncated November's
# Path-A prompts mid-template and poisoned the run. 8192 matches the
# llama.cpp backend's n_ctx.
OLLAMA_NUM_CTX = 8192
# Generous read timeout (module-scope so the probe spec is inspectable):
# with stream=False Ollama buffers the whole generation server-side, so a
# 14B emitting ~384 tokens over an 8k-token prompt must land inside one
# read window — tens of seconds at stock-model speeds. Spec floor: ≥120 s.
OLLAMA_TIMEOUT_SECONDS = 300


def _normalize_ollama_host(host: str) -> str:
    """Accept OLLAMA_HOST with or without a scheme, and no trailing slash."""
    host = host.strip().rstrip("/")
    if not host.startswith(("http://", "https://")):
        host = f"http://{host}"
    return host


class OllamaLLM:
    """HTTP client for a stock Ollama model — probe-scoped, NOT the desktop path.

    Serves the Stage-2 model-upgrade probe (LFED_BACKEND=ollama): the
    existing two-hop loop runs unchanged against a stock `qwen3:14b`, with
    the bundle + guards in front of it. The loop calls its LLM with raw
    ChatML prompt strings, so this client posts a pure completion to
    {host}/api/generate with "raw": true — the chat endpoint would
    double-apply a template around the already-templated prompt.

    GBNF grammars do NOT apply through Ollama (a documented, accepted
    probe property): the grammar kwarg is accepted for loop compatibility
    and deliberately ignored.

    Response mapping: json["response"] → {"choices": [{"text": ...}]},
    byte-compatible with the llama_cpp.Llama schema the loop consumes.
    """

    def __init__(self, model: str | None = None, host: str | None = None):
        self.model = model or os.environ.get("LFED_OLLAMA_MODEL") or OLLAMA_DEFAULT_MODEL
        raw_host = host or os.environ.get("OLLAMA_HOST") or OLLAMA_DEFAULT_HOST
        self.host = _normalize_ollama_host(raw_host)

    def __call__(
        self,
        prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        stop: list[str] | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        echo: bool = False,
        stream: bool = False,
        grammar: str | None = None,
    ) -> dict:
        if stream:
            raise NotImplementedError(
                "OllamaLLM is probe-scoped: streaming is not supported "
                "(the two-hop loop only does buffered completions)."
            )
        payload = {
            "model": self.model,
            "prompt": prompt,
            # Raw completion — the loop's ChatML prompt is sent as-is and
            # the server must not wrap it in another template.
            "raw": True,
            "stream": False,
            # qwen3 is thinking-capable; the probe wants plain SQL out.
            "think": False,
            "options": {
                # November's lesson: pin the context window, don't inherit
                # Ollama's small default and silently truncate the prompt.
                "num_ctx": OLLAMA_NUM_CTX,
                "temperature": temperature,
                "num_predict": max_tokens,
                "stop": stop or [],
            },
        }
        request = urllib.request.Request(
            f"{self.host}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # Connection errors propagate untouched — a dead Ollama must fail
        # loudly, never surface as an empty completion.
        with urllib.request.urlopen(request, timeout=OLLAMA_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
        text = data["response"]
        if echo:
            text = prompt + text
        text, _ = _truncate_on_stop(text, stop)
        return {"choices": [{"text": text}]}


# ── Model loading ──────────────────────────────────────────────────────


def load_model(verbose: bool = False) -> TransformersLLM | LlamaCppLLM | OllamaLLM:
    """Load the model. Thread-safe global singleton.

    Backend is auto-selected by device (override with LFED_BACKEND):
      - CUDA      → transformers + bnb-4bit + LoRA
      - MPS / CPU → llama.cpp + GGUF (Q4_K_M, ~9 GB, Metal-accelerated)
      - 'ollama'  → OllamaLLM, probe-scoped (Stage-2 model-upgrade probe)
                    — NOT the desktop path; explicit LFED_BACKEND only.
    """
    global _llm

    if _llm is not None:
        return _llm

    with _lock:
        if _llm is not None:  # Double-check after acquiring lock
            return _llm

        backend = _resolve_backend()
        t0 = time.time()
        print(f"🔧 Backend: {backend}")
        if backend == "llamacpp":
            _llm = LlamaCppLLM()
        elif backend == "ollama":
            # Probe-scoped backend (Stage-2 model-upgrade probe) — NOT the
            # desktop path.
            _llm = OllamaLLM()
        else:
            _llm = TransformersLLM()
        print(f"✅ Model loaded in {time.time() - t0:.1f}s")
        return _llm


def get_model() -> TransformersLLM | LlamaCppLLM | OllamaLLM | None:
    """Return the cached model, or None if not loaded."""
    return _llm


# ── SQL generation ─────────────────────────────────────────────────────


def generate_sql(
    user_question: str,
    llm=None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = DEFAULT_TEMPERATURE,
    schema: dict | None = None,
) -> tuple[str, str]:
    """
    Generate SQL from a natural-language question.

    Returns:
        (raw_output, prompt) tuple — raw_output may include ```sql``` wrapping.
    """
    if llm is None:
        llm = get_model()
        if llm is None:
            llm = load_model()

    prompt = build_prompt(user_question, schema=schema)

    t0 = time.time()
    response = llm(
        prompt,
        max_tokens=max_tokens,
        stop=STOP_SEQUENCES,
        temperature=temperature,
        echo=False,
    )
    elapsed = time.time() - t0
    raw_text = response["choices"][0]["text"]
    print(f"⚡ Generated in {elapsed:.1f}s ({len(raw_text)} chars)")

    return raw_text, prompt


def generate_sql_streaming(
    user_question: str,
    llm=None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = DEFAULT_TEMPERATURE,
    schema: dict | None = None,
) -> Generator[str, None, None]:
    """
    Stream SQL tokens for interactive display. Yields the full accumulated
    text so far on each chunk; stops when a stop sequence appears.
    """
    if llm is None:
        llm = get_model()
        if llm is None:
            llm = load_model()

    prompt = build_prompt(user_question, schema=schema)

    stream = llm(
        prompt,
        max_tokens=max_tokens,
        stop=STOP_SEQUENCES,
        temperature=temperature,
        echo=False,
        stream=True,
    )

    accumulated = ""
    for chunk in stream:
        text = chunk["choices"][0].get("text", "")
        accumulated += text

        # Check accumulated text for stop sequences
        truncated = False
        for stop_seq in STOP_SEQUENCES:
            if stop_seq in accumulated:
                idx = accumulated.index(stop_seq)
                accumulated = accumulated[:idx]
                truncated = True
                break

        if accumulated:
            yield accumulated

        if truncated:
            return


# ── Two-Hop + Self-Healing Agent Loop (Milestone 4) ────────────────────


def synthesize_semantic_hop2_ui(user_question: str, result_summary: dict) -> dict:
    """Synthesize a canonical `render_workspace_ui` tool call matching `result_summary` shape rules.

    Used as the reference Hop 2 policy when evaluating SQL-only checkpoints or generating
    golden Split A / Split B Hop 2 targets.
    """
    columns = result_summary.get("columns", [])
    row_count = int(result_summary.get("row_count", 0))
    col_names = [c["name"] for c in columns if isinstance(c, dict) and "name" in c]

    if not col_names:
        return {
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "Query Result",
                "narrative_summary": f"Completed analysis for: {user_question}",
                "components": [],
            },
        }

    numeric_cols = [
        c["name"]
        for c in columns
        if any(
            k in str(c.get("type", "")).upper()
            for k in ("INT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC", "REAL")
        )
    ]
    temporal_cols = [
        c["name"]
        for c in columns
        if any(k in str(c.get("type", "")).upper() for k in ("DATE", "TIME"))
        or any(
            tok in c["name"].lower()
            for tok in ("date", "month", "year", "week", "quarter", "term", "period")
        )
    ]

    val_col = numeric_cols[-1] if numeric_cols else col_names[-1]
    val_fmt = (
        "currency"
        if any(k in val_col.lower() for k in ("spend", "amount", "balance", "budget", "cashflow"))
        else (
            "percent"
            if any(k in val_col.lower() for k in ("pct", "rate"))
            else "integer" if "count" in val_col.lower() else "decimal"
        )
    )

    # Archetype 1: Single-row scalar KPI result
    if row_count == 1 and numeric_cols:
        metrics = [
            {
                "label": c.replace("_", " ").title(),
                "value_column": c,
                "value_format": val_fmt,
            }
            for c in numeric_cols[:4]
        ]
        return {
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "Key Metric Summary",
                "narrative_summary": f"Scalar summary for {user_question}",
                "components": [{"component": "KPIGrid", "metrics": metrics}],
            },
        }

    components: list[dict] = []
    dim_col = col_names[0]

    # Include FilterBar when multi-row
    if row_count >= 2:
        ctrl_type = "date_range" if dim_col in temporal_cols else "multi_select"
        components.append(
            {
                "component": "FilterBar",
                "controls": [
                    {
                        "column": dim_col,
                        "control_type": ctrl_type,
                        "label": dim_col.replace("_", " ").title(),
                    }
                ],
            }
        )

    # Archetype 2: Budget vs Actual Variance
    if "actual_amount" in col_names and "budget_amount" in col_names:
        components.append(
            {
                "component": "BudgetVarianceChart",
                "category_column": dim_col,
                "actual_column": "actual_amount",
                "budget_column": "budget_amount",
                "value_format": "currency",
            }
        )
    # Archetype 3: Temporal TimeSeriesChart
    elif row_count >= 2 and temporal_cols and numeric_cols:
        x_col = temporal_cols[0]
        non_x_non_num = [c for c in col_names if c != x_col and c not in numeric_cols]
        ts_comp: dict = {
            "component": "TimeSeriesChart",
            "chart_variant": "stacked_bar" if non_x_non_num else "line",
            "x_column": x_col,
            "y_columns": [val_col],
        }
        if non_x_non_num:
            ts_comp["series_column"] = non_x_non_num[0]
        ts_comp["value_format"] = val_fmt
        components.append(ts_comp)
    # Archetype 4: Categorical Breakdown
    elif row_count >= 2 and numeric_cols:
        dim_meta = next((c for c in columns if c["name"] == dim_col), {})
        distinct_cnt = int(dim_meta.get("distinct_count", row_count))
        if 2 <= distinct_cnt <= 25:
            components.append(
                {
                    "component": "CategoryBarChart",
                    "chart_variant": "horizontal",
                    "category_column": dim_col,
                    "value_columns": numeric_cols[:2],
                    "value_format": val_fmt,
                }
            )

    # Always include DataTable for multi-row inspection
    components.append(
        {
            "component": "DataTable",
            "columns": col_names,
            "default_sort": {"column": col_names[0], "direction": "desc"},
        }
    )

    return {
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "Analytical Workspace",
            "narrative_summary": f"Returned {row_count} rows across {len(col_names)} columns.",
            "components": components[:4],
        },
    }


def build_guard_rejection_payload(guard_outcome: GuardResult | PostToolResult) -> dict:
    """The retry channel's synthetic error payload for one guard rejection.

    Mirrors `format_duckdb_error`'s keys (status / error_type / message)
    with the guard outcome's own `to_slm_feedback()` text in the message
    field — the exact tool-turn payload a live guard rejection feeds the
    model. The ONE composition site: the two-hop loop's retry channel and
    the D-split pair generator (training/generate_guard_repair.py) both
    call this, so the feedback string the model trains on is the string
    the runtime emits — never a reimplementation.
    """
    feedback = guard_outcome.to_slm_feedback()
    return {
        "status": "error",
        "error_type": "OntologyGuardError",
        "message": feedback,
    }


def generate_two_hop_turn(
    user_question: str,
    conn,
    llm=None,
    schema: dict | None = None,
    k_tables: int = 5,
    max_retries: int = 2,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    ontology_pack: OntologyPack | None = None,
) -> dict:
    """Run the Two-Hop + Self-Healing SQL & Generative UI loop in Python.

    Steps:
      1. Top-K Schema Pruning (`select_top_k_tables(user_question, schema, k=k_tables)`).
      2. Hop 1 SQL generation + in-process DuckDB `compute_result_summary`.
      3. Up to `max_retries` (default 2) Hop 1b self-healing retries on `BinderError`/`CatalogError`,
         appending DuckDB's `Candidate bindings` error hint onto the ChatML prompt.
      4. Dynamic `compile_hop2_gbnf(output_columns)` compilation and Hop 2 `render_workspace_ui`
         generation + `validate_hop2_call` verification.

    With `ontology_pack` set (the `--ontology-bundle` treatment arm), the packer
    runs once per turn: a concept-matched question swaps the pruned DDL for the
    packer's certified `prompt_block`, while a no-concept-match fallback keeps
    today's BM25 DDL and allowlists the pruned tables for the guards. The
    pre-tool SQL guard and post-tool result guard run around
    `compute_result_summary` — deliberately outside its try/except, so an
    unexpected guard exception is a loud failure, never a retry — and their
    rejections feed the same `append_tool_turn` self-healing channel DuckDB
    binder errors use. The turn dict gains `matched_concepts`,
    `ontology_fallback`, `ontology_tokens`, `guard_rejections`,
    `post_tool_violations`, `provenance`, and `hop2_ontology_valid` (the GenUI
    verdict, separate from the baseline `hop2_valid` accounting). With
    `ontology_pack=None` (the default) none of those keys exist and the turn
    is byte-identical to the pack-free path.
    """
    import sys

    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    from data_engine import compute_result_summary, extract_sql, format_duckdb_error
    from ontology_guards import (
        referenced_tables,
        validate_hop1_sql,
        validate_hop2_genui,
        validate_result_rows,
    )
    from prompts import append_tool_turn, build_two_hop_prompt

    from training.gbnf_compiler import (
        compile_hop1_gbnf,
        compile_hop2_gbnf,
        validate_hop2_call,
    )
    from training.schema_pruner import (
        format_pruned_ddl,
        load_unified_schema,
        select_top_k_tables,
    )

    if llm is None:
        llm = get_model()
        if llm is None:
            llm = load_model()

    global _unified_schema_cache
    if schema is not None:
        full_schema = schema
    else:
        if _unified_schema_cache is None:
            _unified_schema_cache = load_unified_schema(include_finance=True)
        full_schema = _unified_schema_cache

    pruned_schema = select_top_k_tables(user_question, full_schema, k=k_tables)
    packed = (
        ontology_pack.pack_for_query(user_question, pruned_tables=list(pruned_schema))
        if ontology_pack is not None
        else None
    )
    if packed is not None and not packed.fallback:
        # Treatment arm: the packer's certified block replaces the pruned DDL.
        context_block: str = packed.prompt_block
    else:
        # Flag off, or a no-concept-match fallback: today's BM25 DDL path.
        context_block = format_pruned_ddl(pruned_schema)
    chatml_prompt = build_two_hop_prompt(user_question, context_block)
    hop1_gbnf = compile_hop1_gbnf()

    def _invoke_with_optional_grammar(prompt_text: str, gbnf_text: str):
        try:
            return llm(
                prompt_text,
                max_tokens=max_tokens,
                stop=TWO_HOP_STOP_SEQUENCES,
                temperature=0.0,
                echo=False,
                grammar=gbnf_text,
            )
        except TypeError:
            return llm(
                prompt_text,
                max_tokens=max_tokens,
                stop=TWO_HOP_STOP_SEQUENCES,
                temperature=0.0,
                echo=False,
            )

    self_healing_errors: list[dict] = []
    guard_rejections: list[dict] = []
    post_tool_violations: list[dict] = []
    provenance: dict | None = None
    final_sql = ""
    raw_hop1 = ""
    result_summary: dict | None = None

    def _reject_via_retry_channel(
        prompt: str,
        target: list[dict],
        attempt: int,
        guard_outcome: GuardResult | PostToolResult,
        final_message: str,
        channel: str,
    ) -> str:
        """Record one guard rejection and feed it into the Hop 1b retry channel.

        The payload is the module-level `build_guard_rejection_payload`
        (same composition for the runtime and the D-split generator that
        trains on it), so a rejection consumes a retry exactly like a
        DuckDB binder error; the final attempt fails loudly instead of
        running a rejected query — and the accumulated record rides the
        raised OntologyGuardExhausted (channel names the turn-dict key)
        so the harness's exception path can keep it in the trace.
        """
        feedback = guard_outcome.to_slm_feedback()
        err_payload = build_guard_rejection_payload(guard_outcome)
        self_healing_errors.append(err_payload)
        target.append(
            {
                "attempt": attempt,
                "kind": ",".join(v.kind for v in guard_outcome.violations),
                "message": feedback,
            }
        )
        if attempt >= max_retries:
            raise OntologyGuardExhausted(
                f"{final_message}: {feedback}",
                channel=channel,
                rejections=target,
            )
        return append_tool_turn(prompt, raw_hop1, err_payload)

    for attempt in range(max_retries + 1):
        resp = _invoke_with_optional_grammar(chatml_prompt, hop1_gbnf)
        raw_hop1 = resp["choices"][0]["text"]

        # Pre-tool ontology guard — outside the try/except on purpose: a
        # rejection is a model error feeding the retry channel, but an
        # unexpected guard exception must propagate as a loud failure
        # instead of being mistaken for one. In fallback mode allow any
        # exposed non-PII catalog table (not just the top-K BM25 slice) so
        # valid joins like `dim_schools` are never spuriously blocked.
        if packed is not None:
            guard = validate_hop1_sql(
                extract_sql(raw_hop1),
                packed,
                extra_allowed_tables=list(full_schema.keys()) if packed.fallback else None,
            )
            if not guard.is_valid:
                chatml_prompt = _reject_via_retry_channel(
                    chatml_prompt,
                    guard_rejections,
                    attempt,
                    guard,
                    "Ontology guard rejected the final Hop 1 attempt",
                    channel="guard_rejections",
                )
                continue

        try:
            final_sql, result_df, result_summary = compute_result_summary(
                conn,
                raw_hop1,
                query_id=f"q_attempt_{attempt}",
            )
        except Exception as exc:
            err_payload = format_duckdb_error(exc)
            self_healing_errors.append(err_payload)
            if attempt >= max_retries:
                raise
            chatml_prompt = append_tool_turn(chatml_prompt, raw_hop1, err_payload)
            continue

        # Post-tool ontology guard on the executed rows — also outside the
        # try/except: k-anonymity / rate-bound violations reject the result
        # through the same retry channel, and the provenance record is
        # attached on success (fallback turns carry it too, concept-free).
        # query_tables scopes the concept-driven checks to the tables the
        # executed SQL actually touched (final-review C1: a co-matched
        # companion's k demand never rejects a mart-only result).
        if packed is not None:
            post = validate_result_rows(
                result_df,
                packed,
                query_tables=referenced_tables(final_sql),
            )
            if not post.is_valid:
                chatml_prompt = _reject_via_retry_channel(
                    chatml_prompt,
                    post_tool_violations,
                    attempt,
                    post,
                    "Ontology result guard rejected the final Hop 1 rows",
                    channel="post_tool_violations",
                )
                continue
            provenance = post.provenance

        chatml_prompt = append_tool_turn(chatml_prompt, raw_hop1, result_summary)
        break

    assert result_summary is not None
    output_cols = [c["name"] for c in result_summary.get("columns", [])]
    hop2_gbnf = compile_hop2_gbnf(output_cols)

    hop2_call: dict | None = None
    hop2_valid = False
    hop2_model_valid = False
    hop2_source = "fallback"
    hop2_errors: list[str] = []
    hop2_ontology_valid: bool | None = None
    try:
        import json

        hop2_resp = _invoke_with_optional_grammar(chatml_prompt, hop2_gbnf)
        raw_hop2 = hop2_resp["choices"][0]["text"].strip()
        brace_idx = raw_hop2.find("{")
        if brace_idx != -1:
            candidate_hop2, _ = json.JSONDecoder().raw_decode(raw_hop2, brace_idx)
            if isinstance(candidate_hop2, dict):
                ok, errs = validate_hop2_call(candidate_hop2, result_summary=result_summary)
                if ok:
                    hop2_call = candidate_hop2
                    hop2_valid = True
                    hop2_model_valid = True
                    hop2_source = "model"
                    hop2_errors = []
                    if packed is not None:
                        # Ontology GenUI verdict — recorded separately from
                        # hop2_valid so the baseline hop-2 accounting stays
                        # comparable: every component of the generated call
                        # must be a registered archetype the matched
                        # metric(s) permit (DataTable/FilterBar exempt).
                        hop2_ontology_valid = all(
                            validate_hop2_genui(component, packed)[0]
                            for component in candidate_hop2["arguments"]["components"]
                        )
    except Exception:
        hop2_call = None

    if hop2_call is None:
        hop2_call = synthesize_semantic_hop2_ui(user_question, result_summary)
        hop2_valid, hop2_errors = validate_hop2_call(hop2_call, result_summary=result_summary)
        hop2_source = "fallback"
        # hop2_ontology_valid stays None: the payload came from fallback
        # synthesis, not model generation.

    turn = {
        "question": user_question,
        "pruned_tables": list(pruned_schema.keys()),
        "raw_hop1": raw_hop1,
        "pred_sql": final_sql or extract_sql(raw_hop1),
        "retries_used": len(self_healing_errors),
        "self_healing_errors": self_healing_errors,
        "result_summary": result_summary,
        "hop1_gbnf": hop1_gbnf,
        "hop2_gbnf": hop2_gbnf,
        "hop2_call": hop2_call,
        "hop2_valid": hop2_valid,
        "hop2_model_valid": hop2_model_valid,
        "hop2_source": hop2_source,
        "hop2_errors": hop2_errors,
    }
    if packed is not None:
        # Treatment arm only — with ontology_pack=None none of these keys
        # exist and the turn dict is byte-identical to the pack-free path.
        # Fold-in 3: a fallback turn records the BM25 pruned DDL's token
        # estimate (ceil(len/3.8), the spec's estimate formula) instead
        # of 0, so the trace's context-size field compares across arms.
        turn.update(
            {
                "matched_concepts": [concept["id"] for concept in packed.matched_concepts],
                "ontology_fallback": packed.fallback,
                "ontology_tokens": (
                    max(1, math.ceil(len(context_block) / 3.8))
                    if packed.fallback
                    else packed.estimated_tokens
                ),
                "guard_rejections": guard_rejections,
                "post_tool_violations": post_tool_violations,
                "provenance": provenance,
                "hop2_ontology_valid": hop2_ontology_valid,
            }
        )
    return turn
