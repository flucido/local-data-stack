"""
eval.py — Evaluation harness for NL→SQL models.

Runs a held-out test set through the model, extracts SQL, executes it
against the real warehouse, and compares results to gold SQL.

Captures full per-question traces (raw model output, extracted SQL, gold
SQL, execution match, latency, device, errors) and optionally writes them
to a JSONL file for offline review.

Usage:
    python eval.py --test-set eval_test_set.jsonl
    python eval.py --test-set eval_test_set.jsonl --adapter KDDSTLC/lfed-qwen2.5-coder-14b-sql-lora-warehouse-r64
    python eval.py --test-set eval_test_set.jsonl --traces traces.jsonl
    python eval.py --test-set eval_test_set.jsonl --adapter KDDSTLC/lfed-qwen2.5-coder-14b-sql-lora  # old model
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import json
import os
import platform
import re
import threading
import time
from collections import Counter
from pathlib import Path

import duckdb
from data_engine import (
    MAX_RESULT_ROWS,
    QueryTimeoutError,
    _apply_sandbox_settings,
    extract_sql,
    validate_sql,
)
from model_inference import generate_sql
from ontology_pack import OntologyPack


@dataclasses.dataclass
class EvalResult:
    total: int = 0
    execution_hits: int = 0
    exact_hits: int = 0
    first_pass_hits: int = 0
    self_healed_hits: int = 0
    hop2_ui_valid_hits: int = 0
    errors: int = 0
    timeouts: int = 0
    per_question: list[dict] = dataclasses.field(default_factory=list)

    @property
    def execution_accuracy(self) -> float:
        return self.execution_hits / self.total if self.total > 0 else 0.0

    @property
    def exact_accuracy(self) -> float:
        return self.exact_hits / self.total if self.total > 0 else 0.0

    @property
    def ex_at_1(self) -> float:
        return self.first_pass_hits / self.total if self.total > 0 else 0.0

    @property
    def ex_at_3(self) -> float:
        return self.execution_hits / self.total if self.total > 0 else 0.0

    @property
    def hop2_semantic_accuracy(self) -> float:
        return self.hop2_ui_valid_hits / self.total if self.total > 0 else 0.0


def _detect_device() -> str:
    """Best-effort device label for trace context."""
    try:
        import torch

        if torch.cuda.is_available():
            return f"cuda:{torch.cuda.device_count()}"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
        return "cpu"
    except Exception:
        return "unknown"


def load_test_set(path: str) -> list[dict]:
    """Load a JSONL test set, skipping malformed and empty lines."""
    items = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return items


def _is_numeric_scalar(val: object) -> bool:
    from decimal import Decimal

    return isinstance(val, int | float | Decimal) and not isinstance(val, bool)


def _rows_approx_equal(
    gold_row: tuple,
    pred_row: tuple,
    *,
    abs_tol: float = 0.0051,
    rel_tol: float = 1e-4,
) -> bool:
    import math

    if len(gold_row) != len(pred_row):
        return False
    for g, p in zip(gold_row, pred_row, strict=True):
        if g == p:
            continue
        if _is_numeric_scalar(g) and _is_numeric_scalar(p):
            gf, pf = float(g), float(p)
            if math.isnan(gf) and math.isnan(pf):
                continue
            if not math.isclose(gf, pf, rel_tol=rel_tol, abs_tol=abs_tol):
                return False
        else:
            return False
    return True


def execution_match(gold_rows: list, pred_rows: list) -> bool:
    """Compare result sets as unordered multisets of tuples with 2-decimal float
    rounding tolerance (abs_tol=0.0051, rel_tol=1e-4).

    Row order is ignored but row *counts* are strictly enforced: a prediction
    returning one row never matches a gold query returning that row twice.
    """
    if len(gold_rows) != len(pred_rows):
        return False
    gold_tuples = [tuple(r) for r in gold_rows]
    pred_tuples = [tuple(r) for r in pred_rows]
    if Counter(gold_tuples) == Counter(pred_tuples):
        return True
    # Fallback: multiset matching with float tolerance for ROUND(..., 2) vs
    # unrounded IEEE-754 floats (e.g., 52.52 vs 52.51500000000001).
    remaining = list(pred_tuples)
    for g_row in gold_tuples:
        matched_idx = None
        for idx, p_row in enumerate(remaining):
            if _rows_approx_equal(g_row, p_row):
                matched_idx = idx
                break
        if matched_idx is None:
            return False
        remaining.pop(matched_idx)
    return True


def exact_match(gold_sql: str, pred_sql: str) -> bool:
    """Compare SQL strings after normalization (whitespace, case, semicolons)."""

    def normalize(s: str) -> str:
        s = s.strip().rstrip(";").lower()
        s = re.sub(r"\s+", " ", s)
        return s

    return normalize(gold_sql) == normalize(pred_sql)


def _query_rows_with_timeout(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    timeout_sec: int,
) -> list[tuple]:
    """Execute read-only SQL bounded by MAX_RESULT_ROWS and a watchdog interrupt."""
    clean_sql = sql.strip().rstrip(";")
    bounded_sql = f"SELECT * FROM (\n{clean_sql}\n) AS _eval_q LIMIT {MAX_RESULT_ROWS}"
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        try:
            conn.interrupt()
        except Exception:
            pass

    timer = threading.Timer(timeout_sec, _on_timeout)
    timer.daemon = True
    timer.start()
    try:
        rows = conn.execute(bounded_sql).fetchall()
    except Exception as exc:
        if timed_out.is_set():
            raise QueryTimeoutError(f"Query timed out after {timeout_sec}s.") from exc
        raise
    finally:
        timer.cancel()
    if timed_out.is_set():
        raise QueryTimeoutError(f"Query timed out after {timeout_sec}s.")
    return rows


def run_eval(
    adapter_repo: str,
    test_set_path: str,
    warehouse_path: str = "../oss_framework/data/analytics.duckdb",
    max_tokens: int = 256,
    timeout_sec: int = 30,
    traces_path: str | None = None,
    two_hop: bool = False,
    prune_k: int = 5,
    max_retries: int = 2,
    ontology_pack: OntologyPack | None = None,
) -> EvalResult:
    """Run the eval harness against a test set with a specified adapter.

    Args:
        traces_path: If set, write one JSON line per question with full
            trace data (raw output, extracted SQL, gold, match, latency,
            device, error) for offline review.
        ontology_pack: If set (the `--ontology-bundle` treatment arm), pass
            the packer into `generate_two_hop_turn` and copy the ontology
            turn keys (`matched_concepts`, `ontology_fallback`,
            `ontology_tokens`, `guard_rejections`, `post_tool_violations`,
            `provenance`, `hop2_ontology_valid`) into each trace entry.
            None (the default) keeps the flag-off path byte-identical.
    """
    items = load_test_set(test_set_path)
    result = EvalResult(total=len(items))

    import model_inference

    prev_adapter_env = os.environ.get("LFED_ADAPTER_REPO")
    prev_llm = model_inference._llm
    conn: duckdb.DuckDBPyConnection | None = None
    traces_file = None

    try:
        os.environ["LFED_ADAPTER_REPO"] = adapter_repo
        # Force model reload with the specified adapter
        model_inference._llm = None

        conn = duckdb.connect(warehouse_path, read_only=True)
        _apply_sandbox_settings(conn)

        device = _detect_device()
        run_meta = {
            "adapter": adapter_repo,
            "warehouse": warehouse_path,
            "device": device,
            "platform": platform.platform(),
            "max_tokens": max_tokens,
            "timeout_sec": timeout_sec,
            "started_at": _dt.datetime.now(_dt.UTC).isoformat(),
            "test_set": str(test_set_path),
            "n_items": len(items),
            "gguf_path": os.environ.get("LFED_GGUF_PATH"),
        }
        model_label = os.environ.get("LFED_GGUF_PATH") or adapter_repo
        print(f"📊 Eval run: device={device} items={len(items)} model={model_label}")

        traces_file = open(traces_path, "w") if traces_path else None
        if traces_file:
            traces_file.write(json.dumps({"type": "run_meta", **run_meta}) + "\n")

        for item in items:
            qid = item["id"]
            question = item["question"]
            gold_sql = item["gold_sql"]

            entry = {
                "id": qid,
                "question": question,
                "path": item.get("path", ""),
                "difficulty": item.get("difficulty", ""),
                "label": item.get("label", ""),
                "device": device,
                "timestamp": _dt.datetime.now(_dt.UTC).isoformat(),
            }

            t0 = time.time()
            try:
                if two_hop:
                    from model_inference import generate_two_hop_turn

                    turn = generate_two_hop_turn(
                        question,
                        conn=conn,
                        k_tables=prune_k,
                        max_retries=max_retries,
                        max_tokens=max_tokens,
                        ontology_pack=ontology_pack,
                    )
                    pred_sql = turn["pred_sql"]
                    raw_output = turn["raw_hop1"]
                    retries_used = int(turn["retries_used"])
                    entry["pred_sql"] = pred_sql
                    entry["raw_output"] = raw_output
                    entry["pruned_tables"] = turn["pruned_tables"]
                    entry["retries_used"] = retries_used
                    entry["hop2_valid"] = bool(turn["hop2_valid"])
                    entry["hop2_model_valid"] = bool(
                        turn.get("hop2_model_valid", turn["hop2_valid"])
                    )
                    entry["hop2_source"] = turn.get("hop2_source", "model")
                    entry["hop2_call"] = turn["hop2_call"]
                    # Ontology treatment arm only: copy the new turn keys into
                    # the trace (flag-off turns carry none of them).
                    for key in (
                        "matched_concepts",
                        "ontology_fallback",
                        "ontology_tokens",
                        "guard_rejections",
                        "post_tool_violations",
                        "provenance",
                        "hop2_ontology_valid",
                    ):
                        if key in turn:
                            entry[key] = turn[key]
                    entry["generation_sec"] = round(time.time() - t0, 2)
                    if turn["hop2_valid"]:
                        result.hop2_ui_valid_hits += 1
                else:
                    raw_output, prompt = generate_sql(question, max_tokens=max_tokens)
                    pred_sql = extract_sql(raw_output)
                    retries_used = 0
                    entry["pred_sql"] = pred_sql
                    entry["raw_output"] = raw_output
                    entry["prompt_len"] = len(prompt)
                    entry["generation_sec"] = round(time.time() - t0, 2)

                # Execute gold
                gold_rows = _query_rows_with_timeout(conn, gold_sql, timeout_sec=timeout_sec)
                entry["gold_row_count"] = len(gold_rows)

                # Validate and execute pred
                validate_sql(pred_sql, conn=conn)
                pred_rows = _query_rows_with_timeout(conn, pred_sql, timeout_sec=timeout_sec)
                entry["pred_row_count"] = len(pred_rows)

                if execution_match(gold_rows, pred_rows):
                    result.execution_hits += 1
                    if retries_used == 0:
                        result.first_pass_hits += 1
                    else:
                        result.self_healed_hits += 1
                    entry["execution_match"] = True
                else:
                    entry["execution_match"] = False
                    entry["gold_rows_sample"] = str(gold_rows[:3])
                    entry["pred_rows_sample"] = str(pred_rows[:3])

                if exact_match(gold_sql, pred_sql):
                    result.exact_hits += 1
                    entry["exact_match"] = True
                else:
                    entry["exact_match"] = False

            except Exception as e:
                result.errors += 1
                if isinstance(e, QueryTimeoutError):
                    result.timeouts += 1
                entry["error"] = str(e)[:300]
                entry["execution_match"] = False
                entry["exact_match"] = False
                entry["generation_sec"] = round(time.time() - t0, 2)
                # A guard-exhausted turn stashes its accumulated rejection
                # record on the raised exception (model_inference.
                # OntologyGuardExhausted carries guard_channel + the list):
                # keep it in the trace entry so the final rejection class
                # stays observable even though the turn never returned.
                guard_channel = getattr(e, "guard_channel", None)
                if guard_channel is not None:
                    entry[guard_channel] = list(getattr(e, "guard_rejections", []))

            entry["latency_sec"] = round(time.time() - t0, 2)
            result.per_question.append(entry)

            if traces_file:
                traces_file.write(json.dumps(entry) + "\n")
                traces_file.flush()

            status = "HIT" if entry.get("execution_match") else "MISS"
            print(
                f"  {qid}: {status} ({entry['latency_sec']}s) "
                f"[{item.get('path', '')}] {item.get('label', '')}"
            )

        if traces_file:
            summary = {
                "type": "run_summary",
                "total": result.total,
                "execution_hits": result.execution_hits,
                "execution_accuracy": round(result.execution_accuracy, 4),
                "exact_hits": result.exact_hits,
                "exact_accuracy": round(result.exact_accuracy, 4),
                "errors": result.errors,
                "timeouts": result.timeouts,
                "finished_at": _dt.datetime.now(_dt.UTC).isoformat(),
            }
            traces_file.write(json.dumps(summary) + "\n")
            print(f"📝 Traces written to {traces_path}")
    finally:
        if traces_file is not None:
            traces_file.close()
        if conn is not None:
            conn.close()
        if prev_adapter_env is None:
            os.environ.pop("LFED_ADAPTER_REPO", None)
        else:
            os.environ["LFED_ADAPTER_REPO"] = prev_adapter_env
        model_inference._llm = prev_llm

    print(f"\n{'=' * 60}")
    print(
        f"Results: {result.execution_hits}/{result.total} execution match ({result.execution_accuracy:.1%})"
    )
    print(f"         {result.exact_hits}/{result.total} exact match ({result.exact_accuracy:.1%})")
    print(f"         {result.errors} errors")
    print(f"{'=' * 60}")

    return result


def _load_ontology_pack(bundle_json_path: str | None) -> OntologyPack | None:
    """Construct the OntologyPack from --ontology-bundle's JSON artifact path.

    The runtime SQLite bundle is the same directory/stem with a `.db` suffix
    (compile_ontology.py's default artifact pair), so the flag takes the
    git-diffable JSON path and the packer opens the derived `.db`. A missing
    bundle fails fast here rather than silently running the control arm.
    """
    if not bundle_json_path:
        return None
    return OntologyPack(str(Path(bundle_json_path).with_suffix(".db")))


def main():
    parser = argparse.ArgumentParser(description="Run NL->SQL eval")
    parser.add_argument("--test-set", default="eval_test_set.jsonl")
    parser.add_argument(
        "--adapter",
        default=None,
        help="HF repo id or local path (default: current model_inference config)",
    )
    parser.add_argument("--warehouse", default="../oss_framework/data/analytics.duckdb")
    parser.add_argument("--output", default=None, help="Save detailed results as JSON")
    parser.add_argument(
        "--traces",
        default=None,
        help="Write per-question traces (raw output, SQL, match, latency, device) as JSONL",
    )
    parser.add_argument("--max-tokens", type=int, default=256, help="Max new tokens per generation")
    parser.add_argument(
        "--two-hop",
        action="store_true",
        help="Enable Two-Hop GBNF + Top-K Schema Pruning + Self-Healing SQL + Hop 2 UI evaluation",
    )
    parser.add_argument(
        "--ontology-bundle",
        default=None,
        help=(
            "Path to the compiled ontology bundle JSON. Swaps the pruned DDL for the "
            "packer's certified block and enables the ontology guards (the treatment "
            "arm); the SQLite packer path is derived by swapping the .json suffix "
            "for .db. Omit for the flag-off control arm."
        ),
    )
    parser.add_argument("--prune-k", type=int, default=5, help="Top-K tables to prune per prompt")
    parser.add_argument("--max-retries", type=int, default=2, help="Max self-healing SQL retries")
    args = parser.parse_args()

    if args.adapter is not None:
        adapter = args.adapter
    else:
        local_adapter = Path(__file__).resolve().parent.parent / "models" / "lora-warehouse-r64"
        adapter = (
            str(local_adapter)
            if local_adapter.exists()
            else "KDDSTLC/lfed-qwen2.5-coder-14b-sql-lora-warehouse-r64"
        )

    traces = args.traces
    if traces is None:
        # Default to a timestamped traces file next to the test set
        stem = Path(args.test_set).stem
        ts = _dt.datetime.now(_dt.UTC).strftime("%Y%m%d_%H%M%S")
        traces = f"traces_{stem}_{ts}.jsonl"

    result = run_eval(
        adapter,
        args.test_set,
        args.warehouse,
        max_tokens=args.max_tokens,
        traces_path=traces,
        two_hop=args.two_hop,
        prune_k=args.prune_k,
        max_retries=args.max_retries,
        ontology_pack=_load_ontology_pack(args.ontology_bundle),
    )

    if args.output:
        with open(args.output, "w") as f:
            json.dump(dataclasses.asdict(result), f, indent=2)
        print(f"Detailed results saved to {args.output}")


if __name__ == "__main__":
    main()
