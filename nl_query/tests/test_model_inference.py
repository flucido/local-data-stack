"""test_model_inference.py — Model inference and prompt assembly tests.

Covers:
  - Prompt assembly (system prompt, schema context, few-shot examples)
  - Model singleton caching (load_model, get_model)
  - SQL generation with mocked LLM
  - Streaming generator behavior
  - JSON envelope parsing via extract_sql

These tests mock the LLM so no 14B model is loaded.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from data_engine import extract_sql
from prompts import (
    DEFAULT_SCHEMA,
    FEW_SHOT_EXAMPLES,
    SYSTEM_PROMPT,
    build_few_shot_block,
    build_prompt,
    build_schema_context,
)

# ── Prompt assembly ────────────────────────────────────────────────────


class TestBuildPrompt:
    """build_prompt() should assemble all prompt components correctly."""

    def test_includes_system_prompt(self):
        prompt = build_prompt("test question")
        assert "expert DuckDB SQL developer" in prompt

    def test_includes_user_question(self):
        prompt = build_prompt("How many students?")
        assert "How many students?" in prompt

    def test_includes_schema_tables(self):
        prompt = build_prompt("test")
        assert "main_core.dim_students" in prompt
        assert "main_core.fact_attendance" in prompt

    def test_includes_column_names(self):
        prompt = build_prompt("test")
        assert "student_id_hash" in prompt
        assert "academic_year" in prompt
        assert "attendance_rate" in prompt

    def test_includes_few_shot_examples(self):
        prompt = build_prompt("test")
        assert "Examples:" in prompt
        assert FEW_SHOT_EXAMPLES[0]["question"] in prompt

    def test_terminates_with_assistant_turn(self):
        prompt = build_prompt("test")
        assert prompt.rstrip().endswith("<|im_start|>assistant")

    def test_question_in_user_turn(self):
        prompt = build_prompt("UNIQUE_QUESTION_123")
        assert "Question: UNIQUE_QUESTION_123" in prompt

    def test_custom_schema(self):
        custom_schema = {"test_table": [("col_a", "INTEGER", "A column")]}
        custom_examples = [{"question": "Q", "sql": "SELECT 1 FROM test_table"}]
        prompt = build_prompt("test", schema=custom_schema, examples=custom_examples)
        assert "test_table" in prompt
        assert "col_a" in prompt
        assert FEW_SHOT_EXAMPLES[0]["question"] not in prompt

    def test_custom_examples(self):
        custom_examples = [{"question": "Q1", "sql": "SELECT 1"}]
        prompt = build_prompt("test", examples=custom_examples)
        assert "Q1" in prompt
        assert "SELECT 1" in prompt


# ── Schema context builder ─────────────────────────────────────────────


class TestBuildSchemaContext:
    """build_schema_context() should format table docs correctly."""

    def test_formats_single_table(self):
        tables = {"t": [("c1", "INT", "desc1")]}
        result = build_schema_context(tables)
        assert "Table: t" in result
        assert "c1 (INT)" in result
        assert "desc1" in result

    def test_formats_multiple_tables(self):
        tables = {"t1": [("a", "INT", "col a")], "t2": [("b", "VARCHAR", "col b")]}
        result = build_schema_context(tables)
        assert "1. Table: t1" in result
        assert "2. Table: t2" in result

    def test_handles_empty_description(self):
        """Live introspection passes empty descriptions; should still render."""
        tables = {"t": [("c1", "VARCHAR", "")]}
        result = build_schema_context(tables)
        assert "c1 (VARCHAR)" in result

    def test_default_schema_is_complete(self):
        result = build_schema_context(DEFAULT_SCHEMA)
        assert "main_core.dim_students" in result
        assert "student_id_hash" in result
        assert "academic_year" in result


# ── Few-shot block builder ─────────────────────────────────────────────


class TestBuildFewShotBlock:
    def test_includes_all_examples(self):
        result = build_few_shot_block()
        for ex in FEW_SHOT_EXAMPLES:
            assert ex["question"] in result
            assert ex["sql"] in result

    def test_sql_in_code_blocks(self):
        result = build_few_shot_block()
        assert "```sql" in result

    def test_custom_examples(self):
        custom = [{"question": "Q", "sql": "S"}]
        result = build_few_shot_block(custom)
        assert "Q" in result
        assert "S" in result
        assert FEW_SHOT_EXAMPLES[0]["question"] not in result


# ── Adapter resolution ─────────────────────────────────────────────────


class TestAdapterResolution:
    """The adapter repo should resolve from env, local path, or HF."""

    def test_env_override_takes_priority(self, monkeypatch):
        import model_inference

        monkeypatch.setenv("LFED_ADAPTER_REPO", "my-org/my-adapter")
        assert model_inference._resolve_adapter() == "my-org/my-adapter"

    def test_local_path_used_when_present(self, monkeypatch, tmp_path):
        import model_inference

        monkeypatch.delenv("LFED_ADAPTER_REPO", raising=False)
        fake = tmp_path / "fake-adapter"
        fake.mkdir()
        monkeypatch.setattr(model_inference, "_LOCAL_ADAPTER", str(fake))
        assert model_inference._resolve_adapter() == str(fake)

    def test_hf_fallback_when_local_absent(self, monkeypatch, tmp_path):
        import model_inference

        monkeypatch.delenv("LFED_ADAPTER_REPO", raising=False)
        monkeypatch.setattr(model_inference, "_LOCAL_ADAPTER", "/nonexistent/path")
        result = model_inference._resolve_adapter()
        assert result == model_inference._HF_ADAPTER
        assert "KDDSTLC" in result


def _stub_transformers_llm_loading(monkeypatch, captured: dict):
    """Let TransformersLLM.__init__ run without torch/peft/transformers.

    Records the adapter the constructor resolved and the adapter it passed to
    AutoTokenizer, so a test can assert on the value that actually reaches
    model loading rather than on internal attributes.
    """
    import sys
    import types

    import model_inference

    fake_tokenizer_cls = MagicMock()
    fake_tokenizer_cls.from_pretrained.side_effect = lambda name, *a, **k: captured.setdefault(
        "tokenizer_source", name
    )

    fake_torch = types.SimpleNamespace(
        cuda=types.SimpleNamespace(is_available=lambda: False),
        backends=types.SimpleNamespace(mps=None),
        float32="float32",
        float16="float16",
        bfloat16="bfloat16",
    )
    fake_transformers = types.SimpleNamespace(
        AutoTokenizer=fake_tokenizer_cls,
        AutoModelForCausalLM=MagicMock(),
    )
    fake_peft = types.SimpleNamespace(PeftModel=MagicMock())

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.setitem(sys.modules, "peft", fake_peft)

    original_init = model_inference.TransformersLLM.__init__

    def recording_init(self, base_model=None, adapter=None):
        captured["ctor_adapter_arg"] = adapter
        return original_init(self, base_model=base_model, adapter=adapter)

    monkeypatch.setattr(model_inference.TransformersLLM, "__init__", recording_init)


class TestAdapterResolvedAtCallTime:
    """The adapter must be resolved when the model loads, not at import.

    A default argument (``adapter: str = ADAPTER_REPO``) binds once at class
    definition, so ``eval.run_eval`` setting LFED_ADAPTER_REPO after import had
    no effect and the eval silently ran against the import-time adapter.
    """

    def test_adapter_set_after_import_is_picked_up(self, monkeypatch, tmp_path):
        import model_inference

        monkeypatch.delenv("LFED_ADAPTER_REPO", raising=False)
        monkeypatch.setattr(model_inference, "_LOCAL_ADAPTER", "/nonexistent/path")

        later_adapter = str(tmp_path / "exported-for-this-eval")
        monkeypatch.setenv("LFED_ADAPTER_REPO", later_adapter)

        captured: dict = {}
        _stub_transformers_llm_loading(monkeypatch, captured)
        model_inference.TransformersLLM(base_model="fake/base")

        assert captured["tokenizer_source"] == later_adapter, (
            "TransformersLLM ignored LFED_ADAPTER_REPO set after import — the "
            "adapter default is still bound at class-definition time"
        )

    def test_default_argument_is_not_the_import_time_value(self):
        import inspect

        import model_inference

        default = (
            inspect.signature(model_inference.TransformersLLM.__init__)
            .parameters["adapter"]
            .default
        )
        assert default is None, (
            f"adapter default is {default!r}; it must be None so the value is "
            "resolved per instantiation"
        )

    def test_explicit_adapter_still_wins(self, monkeypatch, tmp_path):
        import model_inference

        monkeypatch.setenv("LFED_ADAPTER_REPO", str(tmp_path / "from-env"))

        captured: dict = {}
        _stub_transformers_llm_loading(monkeypatch, captured)
        explicit = str(tmp_path / "explicit")
        model_inference.TransformersLLM(base_model="fake/base", adapter=explicit)

        assert captured["tokenizer_source"] == explicit


# ── Model singleton ────────────────────────────────────────────────────


class TestModelSingleton:
    def test_get_model_returns_none_before_load(self):
        import model_inference

        model_inference._llm = None
        assert model_inference.get_model() is None

    def test_load_model_caches_instance(self):
        import model_inference

        original = model_inference._llm
        with patch("model_inference.TransformersLLM") as mock_class:
            with patch("model_inference.LlamaCppLLM"):
                with patch("model_inference._resolve_backend", return_value="transformers"):
                    mock_llama = MagicMock()
                    mock_class.return_value = mock_llama
                    model_inference._llm = None
                    result = model_inference.load_model()
                    assert result is mock_llama
                    assert model_inference.get_model() is mock_llama
                    assert model_inference.load_model() is mock_llama
                    mock_class.assert_called_once()
        model_inference._llm = original


# ── SQL generation (mocked) ────────────────────────────────────────────


class TestGenerateSql:
    def test_generates_sql_with_mock_llm(self):
        import model_inference

        mock_llm = MagicMock()
        mock_llm.return_value = {"choices": [{"text": "```sql\nSELECT 1\n```"}]}
        raw, prompt = model_inference.generate_sql("How many students?", llm=mock_llm)
        assert "SELECT 1" in raw
        assert "How many students?" in prompt
        mock_llm.assert_called_once()

    def test_generates_sql_with_custom_params(self):
        import model_inference

        mock_llm = MagicMock()
        mock_llm.return_value = {"choices": [{"text": "SELECT 2"}]}
        raw, _ = model_inference.generate_sql("test", llm=mock_llm, max_tokens=100, temperature=0.5)
        call_kwargs = mock_llm.call_args.kwargs
        assert call_kwargs["max_tokens"] == 100
        assert call_kwargs["temperature"] == 0.5


# ── Streaming generation (mocked) ──────────────────────────────────────


class TestGenerateSqlStreaming:
    def test_yields_accumulated_text(self):
        import model_inference

        mock_llm = MagicMock()
        mock_llm.return_value = iter(
            [
                {"choices": [{"text": "SE"}]},
                {"choices": [{"text": "LECT"}]},
                {"choices": [{"text": " 1"}]},
            ]
        )
        chunks = list(model_inference.generate_sql_streaming("test question", llm=mock_llm))
        assert len(chunks) >= 1
        assert chunks[-1] == "SELECT 1"

    def test_stops_on_double_newline(self):
        import model_inference

        mock_llm = MagicMock()
        mock_llm.return_value = iter(
            [
                {"choices": [{"text": "SELECT 1\n"}]},
                {"choices": [{"text": "\n"}]},
                {"choices": [{"text": "SHOULD NOT APPEAR"}]},
            ]
        )
        chunks = list(model_inference.generate_sql_streaming("test", llm=mock_llm))
        full = "".join(chunks)
        assert "SHOULD NOT APPEAR" not in full
        assert "SELECT 1" in full


# ── JSON envelope → SQL extraction ─────────────────────────────────────


class TestJsonEnvelopeExtraction:
    def test_extracts_sql_from_json(self):
        raw = '{"sql": "SELECT COUNT(*) FROM main_core.fact_attendance", "explanation": "counts"}'
        assert extract_sql(raw) == "SELECT COUNT(*) FROM main_core.fact_attendance"

    def test_json_with_newlines_in_sql(self):
        raw = '{"sql": "SELECT a,\\nb\\nFROM t", "explanation": "multi-line"}'
        assert "SELECT a," in extract_sql(raw)

    def test_json_fallback_to_sql_block(self):
        raw = '{"not_sql": "value"}\n```sql\nSELECT 42\n```'
        assert extract_sql(raw) == "SELECT 42"


# ── System prompt quality ──────────────────────────────────────────────


class TestSystemPrompt:
    def test_mentions_duckdb(self):
        assert "DuckDB" in SYSTEM_PROMPT

    def test_forbids_destructive_ops(self):
        assert "INSERT" in SYSTEM_PROMPT or "SELECT statements" in SYSTEM_PROMPT

    def test_requires_sql_blocks(self):
        assert "```sql" in SYSTEM_PROMPT

    def test_mentions_boolean_syntax(self):
        assert "TRUE" in SYSTEM_PROMPT or "BOOLEAN" in SYSTEM_PROMPT


# ── Ollama probe backend (LFED_BACKEND=ollama) ─────────────────────────


class _FakeHTTPResponse:
    """Minimal stand-in for the http.client response urlopen() returns:
    a context manager whose read() yields a canned JSON body."""

    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestOllamaBackendResolution:
    """LFED_BACKEND=ollama must resolve the probe client (never auto-selected)."""

    def test_lfed_backend_ollama_resolves(self, monkeypatch):
        import model_inference

        monkeypatch.setenv("LFED_BACKEND", "ollama")
        assert model_inference._resolve_backend() == "ollama"

    def test_loader_constructs_ollama_backend(self, monkeypatch):
        import model_inference

        monkeypatch.setattr(model_inference, "_resolve_backend", lambda: "ollama")
        with patch("model_inference.OllamaLLM") as mock_class:
            mock_client = MagicMock()
            mock_class.return_value = mock_client
            original = model_inference._llm
            model_inference._llm = None
            try:
                result = model_inference.load_model()
                assert result is mock_client
                assert model_inference.get_model() is mock_client
                assert model_inference.load_model() is mock_client
                mock_class.assert_called_once()
            finally:
                model_inference._llm = original


class TestOllamaLLMDefaults:
    """Env defaults: LFED_OLLAMA_MODEL=qwen3:14b, OLLAMA_HOST / 127.0.0.1:11434."""

    def test_default_model_and_host(self, monkeypatch):
        import model_inference

        monkeypatch.delenv("LFED_OLLAMA_MODEL", raising=False)
        monkeypatch.delenv("OLLAMA_HOST", raising=False)
        llm = model_inference.OllamaLLM()
        assert llm.model == "qwen3:14b"
        assert llm.host == "http://127.0.0.1:11434"

    def test_env_overrides(self, monkeypatch):
        import model_inference

        monkeypatch.setenv("LFED_OLLAMA_MODEL", "llama3.2:3b")
        monkeypatch.setenv("OLLAMA_HOST", "http://gpu-box:11434")
        llm = model_inference.OllamaLLM()
        assert llm.model == "llama3.2:3b"
        assert llm.host == "http://gpu-box:11434"

    def test_schemeless_host_gets_http_prefix(self, monkeypatch):
        """OLLAMA_HOST is often set host:port without a scheme (Ollama's own
        convention) — the client must normalize it to a full URL."""
        import model_inference

        monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:11434")
        llm = model_inference.OllamaLLM()
        assert llm.host == "http://127.0.0.1:11434"


class TestOllamaLLMCalls:
    """Pins the probe payload (Review Focus 4) with urlopen monkeypatched —
    no live Ollama in tests."""

    def _install_fake_urlopen(self, monkeypatch, body: dict) -> dict:

        captured: dict = {}
        fake_response = _FakeHTTPResponse(json.dumps(body).encode("utf-8"))

        def fake_urlopen(req, timeout=None):
            captured["req"] = req
            captured["timeout"] = timeout
            return fake_response

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        return captured

    def test_payload_pins_generate_endpoint_raw_stream_think_options(self, monkeypatch):
        """All four Review-Focus pins + the model id, in one POST to
        {host}/api/generate — a pure completion, not the chat endpoint
        (which would double-apply a template around the raw ChatML prompt)."""
        import model_inference

        captured = self._install_fake_urlopen(monkeypatch, {"response": "SELECT 1", "done": True})
        llm = model_inference.OllamaLLM(model="qwen3:14b", host="http://127.0.0.1:11434")
        raw_chatml = "<|im_start|>user\nQuestion: Q<|im_end|>\n<|im_start|>assistant"
        llm(raw_chatml, max_tokens=384, stop=["\n\n", "Question:"], temperature=0.0, echo=False)

        req = captured["req"]
        assert req.full_url == "http://127.0.0.1:11434/api/generate"
        assert req.get_method() == "POST"
        assert req.headers.get("Content-type", "").lower() == "application/json"

        data = json.loads(req.data.decode("utf-8"))
        assert data["model"] == "qwen3:14b"
        assert data["prompt"] == raw_chatml
        # Pin 1: raw completion — the server must not wrap the prompt again.
        assert data["raw"] is True
        # Pin 2: one buffered response, no streaming.
        assert data["stream"] is False
        # Pin 3: qwen3 is thinking-capable; the probe wants plain SQL out.
        assert data["think"] is False
        # Pin 4: the options block — 8192 ctx (November's truncation lesson),
        # temperature passthrough, num_predict ← max_tokens, stop passthrough.
        assert data["options"] == {
            "num_ctx": 8192,
            "temperature": 0.0,
            "num_predict": 384,
            "stop": ["\n\n", "Question:"],
        }

    def test_generous_read_timeout(self, monkeypatch):
        """A stock 14B generation over an 8k-token context takes tens of
        seconds; urlopen must carry a module-scope timeout of ≥120 s."""
        import model_inference

        captured = self._install_fake_urlopen(monkeypatch, {"response": "x", "done": True})
        llm = model_inference.OllamaLLM()
        llm("p", max_tokens=8, stop=["\n\n"], temperature=0.0)
        assert captured["timeout"] == model_inference.OLLAMA_TIMEOUT_SECONDS
        assert model_inference.OLLAMA_TIMEOUT_SECONDS >= 120

    def test_response_mapped_to_llamacpp_schema(self, monkeypatch):
        """json["response"] → {"choices": [{"text": ...}]} — byte-compatible
        with what the two-hop loop consumes, so it never knows the difference."""
        import model_inference

        self._install_fake_urlopen(
            monkeypatch, {"response": "```sql\nSELECT 42\n```", "done": True}
        )
        llm = model_inference.OllamaLLM()
        out = llm("p", max_tokens=64, stop=["\n\n"], temperature=0.0, echo=False)
        assert out == {"choices": [{"text": "```sql\nSELECT 42\n```"}]}

    def test_truncates_on_stop_for_backend_parity(self, monkeypatch):
        """LlamaCppLLM/TransformersLLM both truncate client-side on stop —
        OllamaLLM must match so the loop sees identical text."""
        import model_inference

        self._install_fake_urlopen(monkeypatch, {"response": "SELECT 1\n\nleaked", "done": True})
        llm = model_inference.OllamaLLM()
        out = llm("p", max_tokens=8, stop=["\n\n"], temperature=0.0)
        assert out == {"choices": [{"text": "SELECT 1"}]}

    def test_connection_error_raises_cleanly(self, monkeypatch):
        """A dead Ollama must fail loudly — no swallowed exceptions, never an
        empty completion masquerading as model output."""
        import urllib.error

        import model_inference

        def fake_urlopen(req, timeout=None):
            raise urllib.error.URLError("[Errno 61] Connection refused")

        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        llm = model_inference.OllamaLLM()
        with pytest.raises(urllib.error.URLError, match="Connection refused"):
            llm("p", max_tokens=8, stop=["\n\n"], temperature=0.0)


class TestLlamaCppKvCacheAndRecovery:
    def test_clears_kv_cache_on_new_prompt_and_recovers_from_decode_minus_3(self):
        events: list[str] = []
        state = {"builds": 0, "fail_once": True}

        class _FakeCtx:
            def kv_cache_clear(self):
                events.append("kv_cache_clear")

        class _FakeLlama:
            def __init__(self, **kwargs):
                state["builds"] += 1
                self.kwargs = kwargs
                self._ctx = _FakeCtx()

            def reset(self):
                events.append("reset")

            def close(self):
                events.append("close")

            def __call__(self, prompt, **kwargs):
                if state["fail_once"] and "crash" in prompt:
                    state["fail_once"] = False
                    raise RuntimeError("llama_decode returned -3")
                return {"choices": [{"text": f"OK:{len(prompt)}"}]}

        from model_inference import LlamaCppLLM

        wrapper = LlamaCppLLM.__new__(LlamaCppLLM)
        wrapper._llama_cls = _FakeLlama
        wrapper._llama_kwargs = {"model_path": "fake.gguf", "n_ctx": 4096}
        wrapper._last_prompt = ""
        wrapper.llm = wrapper._build_llama()
        assert state["builds"] == 1

        # First call clears KV cache (empty _last_prompt)
        out1 = wrapper("prompt_a", max_tokens=16)
        assert out1["choices"][0]["text"] == "OK:8"
        assert events == ["reset", "kv_cache_clear"]

        # Prefix extension (same 2-hop turn) reuses KV cache without clearing
        events.clear()
        out2 = wrapper("prompt_a + hop2", max_tokens=16)
        assert out2["choices"][0]["text"] == "OK:15"
        assert events == []

        # New unrelated prompt clears KV cache; -3 triggers recreate + retry
        events.clear()
        out3 = wrapper("prompt_crash", max_tokens=16)
        assert out3["choices"][0]["text"] == "OK:12"
        assert state["builds"] == 2
        assert "close" in events
        assert events.count("kv_cache_clear") == 2
