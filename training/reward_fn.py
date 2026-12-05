"""
reward_fn.py — Execution-Guided Verifiable Reward Function for Two-Hop GRPO Alignment.

Scores candidate `LiquidAI/LFM3-1.7B` completions during online GRPO training:
  - Hop 1 (`execute_duckdb_query`):
      * +0.5 for valid Hop 1 JSON tool-call envelope (`validate_hop1_call`)
      * +1.0 for clean DuckDB execution with `row_count > 0`
      * +1.5 for exact result-set execution match (`EX`) against `gold_sql`
      * -1.0 for malformed JSON or DuckDB `BinderError` / `CatalogError` / `ParserError`
      * guard terms (optional `guard_ctx` — additive shaping around the
        execution core; matched-stratum rollouts only, fallback skips them
        entirely): +0.25 guard-clean first attempt, +0.5 guard-clean
        repair after a guard rejection, -0.5 a guard violation surviving
        on the final attempt, -1.0 guard exhaustion (every attempt
        rejected — the flat malformed-SQL shape). Ordering rules
        (spec 3b): exec-match (+1.5) stays the largest single positive
        term, the repair bonus stays below it, and the exhaustion
        penalty matches the malformed-SQL penalty.
  - Hop 2 (`render_workspace_ui`):
      * +1.0 for valid Hop 2 JSON tool-call envelope (`validate_hop2_call`) with 100% valid
        column bindings against the Hop 1 `output_columns`
      * +1.0 for semantic chart fit (`TimeSeriesChart` on temporal series, `BudgetVarianceChart`
        on budget/actual columns, `KPIGrid` on single-row summaries, `CategoryBarChart` on
        categorical breakdowns)
      * -1.0 for hallucinated column names or invalid component props
      * -0.5 for charting a 1-row scalar result as `TimeSeriesChart` or `CategoryBarChart`
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
# The ontology guard/packer are flat nl_query/ modules — the same
# cross-package path pattern training/seed_warehouses.py and
# training/trajectory_context.py already use. The guard itself is
# imported lazily (inside _apply_guard_terms) so reward_fn's import
# footprint — and the Modal GRPO image's dependency set — stays exactly
# today's until a caller actually passes guard_ctx.
if str(PROJECT_ROOT / "nl_query") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "nl_query"))

from training.gbnf_compiler import validate_hop1_call, validate_hop2_call  # noqa: E402
from training.seed_warehouses import seed_all_warehouses  # noqa: E402

if TYPE_CHECKING:
    from ontology_pack import PackedContext

_REWARD_CONN: duckdb.DuckDBPyConnection | None = None


def get_reward_conn() -> duckdb.DuckDBPyConnection:
    """Lazy-initialize a sandboxed, seeded in-memory DuckDB connection for GRPO reward evaluation."""
    global _REWARD_CONN
    if _REWARD_CONN is None:
        conn = duckdb.connect(":memory:")
        seed_all_warehouses(conn)
        # Sandbox the reward connection so GRPO rollouts cannot read local files
        # or modify DuckDB configuration (ML-5).
        from data_engine import _apply_sandbox_settings

        _apply_sandbox_settings(conn)
        _REWARD_CONN = conn
    return _REWARD_CONN


# ── Guard terms (spike spec §3b) ─────────────────────────────────────────
#
# Additive shaping around the execution core: the deterministic pre-tool
# ontology guards (nl_query/ontology_guards.py) become cheap, non-gameable
# GRPO signal. Orderings are spec-pinned: exec-match (+1.5) stays the
# largest single positive term, the repair bonus stays below it, and the
# exhaustion penalty matches the malformed-SQL penalty.

GUARD_CLEAN_FIRST_BONUS = 0.25
GUARD_REPAIR_BONUS = 0.5
GUARD_FINAL_VIOLATION_PENALTY = -0.5
GUARD_EXHAUSTION_PENALTY = -1.0

# Task 4's TrainingContext stratum vocabulary ("matched" | "fallback");
# duplicated as a literal so reward_fn's import footprint stays unchanged
# (trajectory_context pulls sqlglot at module import).
_GUARD_STRATUM_MATCHED = "matched"


@dataclass
class GuardRewardContext:
    """Per-rollout guard state for the hop-1 guard reward terms.

    packed is the question's PackedContext — the packer's per-question
    output carrying the allowlists/units the guard checks against, the
    same object the runtime pre-tool gate validates with. None means no
    certified context is at hand, so no guard term can fire. stratum is
    the rollout's routing stratum; fallback-stratum rollouts skip guard
    terms entirely, mirroring inference where the fallback-mode guard
    runs context-free. attempt_index is 0-based, the final attempt is
    attempt_index == max_attempts - 1, and guard_rejection_in_prompt
    says the retry prompt already carries an ontology guard rejection
    (a repair state — and, on a dirty final attempt, the signature that
    every attempt was guard-rejected).
    """

    packed: PackedContext | None
    stratum: str
    attempt_index: int
    max_attempts: int
    guard_rejection_in_prompt: bool


def _apply_guard_terms(
    base: float,
    pred_sql: str,
    guard_ctx: GuardRewardContext,
    pred_df: Any | None = None,
) -> float:
    """Shape one hop-1 score with the guard terms.

    Additive around the execution core — whatever it scored — with one
    terminal exception: exhaustion REPLACES the score with the flat
    malformed-SQL shape, because a rollout whose every attempt the
    guard rejected never executed anything (a counterfactual
    execution-match must not rescue it).

    The guard is the runtime's own entry function run on the completion's
    extracted SQL (plus post-tool row validation when executed rows exist) —
    detection is never reimplemented here. Lazy import so the module's
    import-time dependencies stay today's until a caller actually wires
    guard terms in.
    """
    if guard_ctx.packed is None or guard_ctx.stratum != _GUARD_STRATUM_MATCHED:
        # Fallback-stratum rollouts skip guard terms entirely (Review
        # Focus 2: the inference guards run context-free in fallback
        # mode); a matched rollout without a packed context has nothing
        # to validate against either.
        return base

    from ontology_guards import referenced_tables, validate_hop1_sql, validate_result_rows

    guard = validate_hop1_sql(pred_sql, guard_ctx.packed)
    post_valid = True
    if guard.is_valid and pred_df is not None:
        post = validate_result_rows(
            pred_df,
            guard_ctx.packed,
            query_tables=referenced_tables(pred_sql),
        )
        post_valid = post.is_valid

    if guard.is_valid and post_valid:
        # Close SELECT 1 reward hack (ML-5): a trivial table-free query must
        # never earn guard-clean or guard-repair bonuses.
        if not referenced_tables(pred_sql):
            return base
        if guard_ctx.attempt_index == 0 and not guard_ctx.guard_rejection_in_prompt:
            return base + GUARD_CLEAN_FIRST_BONUS
        if guard_ctx.guard_rejection_in_prompt:
            return base + GUARD_REPAIR_BONUS
        return base

    if guard_ctx.attempt_index != guard_ctx.max_attempts - 1:
        # An intermediate guard rejection costs the retry the runtime
        # already feeds back through the repair channel; the eventual
        # repair bonus or final penalty scores the outcome.
        return base
    if guard_ctx.guard_rejection_in_prompt:
        # The prompt carries the earlier rejections and the final
        # attempt is dirty too: every attempt was guard-rejected.
        return GUARD_EXHAUSTION_PENALTY
    return base + GUARD_FINAL_VIOLATION_PENALTY


def _clean_completion(text: str) -> str:
    """Strip trailing `<|im_end|>` or whitespace from a model completion."""
    cleaned = text.strip()
    if cleaned.endswith("<|im_end|>"):
        cleaned = cleaned[: -len("<|im_end|>")].strip()
    return cleaned


def _query_with_interrupt(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    timeout_sec: float = 5.0,
) -> tuple[list[tuple[Any, ...]], list[str]]:
    """Execute read-only SQL with a watchdog interrupt without closing the connection."""
    import threading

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
        cur = conn.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchall()
    except Exception as exc:
        if timed_out.is_set():
            from data_engine import QueryTimeoutError

            raise QueryTimeoutError(f"Query timed out after {timeout_sec}s.") from exc
        raise
    finally:
        timer.cancel()
    if timed_out.is_set():
        from data_engine import QueryTimeoutError

        raise QueryTimeoutError(f"Query timed out after {timeout_sec}s.")
    return rows, cols


def score_hop1_completion(
    completion: str,
    gold_sql: str | None = None,
    conn: duckdb.DuckDBPyConnection | None = None,
    guard_ctx: GuardRewardContext | None = None,
) -> float:
    """Compute verifiable reward for a Hop 1 `execute_duckdb_query` completion.

    guard_ctx (None by default) turns on the guard terms — additive
    shaping around the unchanged execution core, matched-stratum
    rollouts only; None keeps this function byte-identical to the
    un-guarded scorer the existing GRPO path and tests consume.
    """
    cleaned = _clean_completion(completion)
    is_valid, err = validate_hop1_call(cleaned)
    if not is_valid:
        return -1.0

    reward = 0.5
    payload = json.loads(cleaned)
    pred_sql = payload["arguments"]["sql"].strip().rstrip(";")

    db = conn or get_reward_conn()
    pred_df: Any | None = None
    try:
        from data_engine import validate_sql

        validate_sql(pred_sql, conn=db)
        pred_rows, pred_cols = _query_with_interrupt(
            db, f"SELECT * FROM (\n{pred_sql}\n) AS _pred LIMIT 500", timeout_sec=5.0
        )
        if guard_ctx is not None:
            import pandas as pd

            pred_df = pd.DataFrame.from_records(pred_rows, columns=pred_cols)
    except Exception:
        # The execution core's flat failure. pred_sql stays alive so the
        # guard terms can still shape this completion — the guard verdict
        # is orthogonal to the execution verdict (a guard-clean shape
        # must not tie with a guard-dirty one inside a GRPO group of
        # execution failures).
        reward = -1.0
    else:
        if len(pred_rows) > 0:
            reward += 1.0
        else:
            reward += 0.1

        if gold_sql:
            try:
                gold_clean = gold_sql.strip().rstrip(";")
                gold_rows, _ = _query_with_interrupt(
                    db, f"SELECT * FROM (\n{gold_clean}\n) AS _gold LIMIT 500", timeout_sec=5.0
                )
                # Multiset, not set: duplicate rows and row counts are part of the
                # result. Collapsing to a set let a lost GROUP BY or a fan-out join
                # collect the full execution-match reward.
                if Counter(tuple(r) for r in pred_rows) == Counter(tuple(r) for r in gold_rows):
                    reward += 1.5
            except Exception:
                pass

    if guard_ctx is not None:
        reward = _apply_guard_terms(reward, pred_sql, guard_ctx, pred_df=pred_df)

    return round(reward, 4)


def score_hop2_completion(
    completion: str,
    output_columns: list[str],
    row_count: int = 5,
    column_types: dict[str, str] | None = None,
) -> float:
    """Compute verifiable reward for a Hop 2 `render_workspace_ui` completion."""
    cleaned = _clean_completion(completion)
    hop2_summary = (
        {
            "row_count": row_count,
            "columns": [{"name": c, "type": column_types.get(c, "")} for c in output_columns],
        }
        if column_types is not None
        else None
    )
    is_valid, _ = validate_hop2_call(
        cleaned,
        valid_columns=output_columns,
        result_summary=hop2_summary,
    )
    if not is_valid:
        return -1.0

    reward = 1.0
    payload = json.loads(cleaned)
    components = payload["arguments"].get("components", payload["arguments"].get("panels", []))
    comp_types = [p["component"] for p in components]

    col_set = {c.lower() for c in output_columns}
    col_types_upper = {k.lower(): v.upper() for k, v in (column_types or {}).items()}

    # Semantic chart appropriateness checks
    if row_count == 1:
        if any(
            c in ("TimeSeriesChart", "CategoryBarChart", "BudgetVarianceChart") for c in comp_types
        ):
            reward -= 0.5
        elif "KPIGrid" in comp_types:
            reward += 1.0
        return round(reward, 4)

    has_budget_cols = ("actual_amount" in col_set and "budget_amount" in col_set) or any(
        "variance" in c for c in col_set
    )
    has_temporal = any(
        "DATE" in col_types_upper.get(c, "")
        or "TIME" in col_types_upper.get(c, "")
        or c in ("spend_month", "transaction_date", "academic_year", "school_year", "incident_date")
        for c in col_set
    )

    if has_budget_cols and "BudgetVarianceChart" in comp_types:
        reward += 1.0
    elif has_temporal and "TimeSeriesChart" in comp_types:
        reward += 1.0
    elif row_count > 1 and ("CategoryBarChart" in comp_types or "DataTable" in comp_types):
        reward += 1.0

    return round(reward, 4)


def two_hop_grpo_reward_func(
    prompts: list[str],
    completions: list[str],
    gold_sql: list[str | None] | None = None,
    output_columns: list[list[str] | None] | None = None,
    guard_ctxs: list[GuardRewardContext | None] | None = None,
    row_counts: list[int | None] | None = None,
    column_types: list[dict[str, str] | None] | None = None,
    **kwargs: Any,
) -> list[float]:
    """TRL `GRPOTrainer`-compatible batch reward function."""
    db = get_reward_conn()
    rewards: list[float] = []

    for idx, (prompt, comp) in enumerate(zip(prompts, completions, strict=False)):
        comp_str = comp if isinstance(comp, str) else str(comp)
        g_sql = gold_sql[idx] if (gold_sql and idx < len(gold_sql)) else None
        out_cols = output_columns[idx] if (output_columns and idx < len(output_columns)) else None
        g_ctx = guard_ctxs[idx] if (guard_ctxs and idx < len(guard_ctxs)) else None
        r_cnt = row_counts[idx] if (row_counts and idx < len(row_counts)) else None
        c_types = column_types[idx] if (column_types and idx < len(column_types)) else None

        # Detect whether this prompt is asking for Hop 2 (`duckdb_result_summary` in last tool turn)
        if '"status":"ok"' in prompt and '"sample_rows":' in prompt and out_cols:
            r = score_hop2_completion(
                comp_str,
                output_columns=out_cols,
                row_count=r_cnt if r_cnt is not None else 5,
                column_types=c_types,
            )
        else:
            r = score_hop1_completion(comp_str, gold_sql=g_sql, conn=db, guard_ctx=g_ctx)
        rewards.append(r)

    return rewards
