"""
ontology_ab_compare.py — Paired A/B comparison with offline guard replay.

Turns two eval.py trace JSONL files — the flag-off control arm and the
--ontology-bundle treatment arm — into the experiment's report dict:

    baseline / treatment   per-arm counters over the trace entries:
        total, completion (entries whose turn returned: "hop2_valid" in
        the entry — a broken entry with "error" set is a non-completion),
        execution_hits, exact_hits, hop2_valid_hits, and the
        retries_to_valid distribution; the treatment arm adds
        fallback_rate (entries with ontology_fallback True over total).
    guard_catch            per-arm offline replay of validate_hop1_sql
        over each entry's final pred_sql with a fresh
        pack_for_query(entry["question"]) context from the bundle. For a
        baseline entry this measures "would the treatment's guard have
        caught this baseline SQL" — the baseline ran flag-off, so its
        entries carry no matched concepts and the replay supplies the
        treatment's packed context. Rejection events count by violation
        kind, and repair_success marks a replay rejection whose entry
        still scored an execution hit. The recorded guard_rejections are
        never an input — the replay recomputes independently and the
        treatment side merely reports recorded_rejection_entries as an
        agreement note (the runtime rejected earlier attempts; the replay
        validates the final SQL). In fallback mode the runtime guard
        allowlisted the BM25-pruned tables the model actually saw, so the
        replay reads the trace's recorded pruned_tables the same way — no
        BM25 ever re-runs here.
    post_tool_replay       re-executes each arm's final pred_sql against
        the warehouse opened read-only and runs validate_result_rows over
        the result rows, counting breaches by kind. A SQL that fails to
        execute — or an entry with no pred_sql because the turn never
        returned — contributes no post-tool verdict and records
        not_executable instead of crashing.
    flips                  questions whose (execution_match, hop2_valid)
        class differs between arms, each carrying both arms' pred_sql
        strings.

The trace files' run_meta / run_summary bookend lines are skipped by
their "type" keys. Input files are never mutated and the warehouse is
never opened read-write.

Usage:
    python ontology_ab_compare.py \\
        --baseline-traces traces_baseline.jsonl \\
        --treatment-traces traces_treatment.jsonl \\
        --bundle data/ontology_bundle.json \\
        --warehouse data/warehouse.duckdb \\
        --output ab_report.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import duckdb
from ontology_guards import validate_hop1_sql, validate_result_rows
from ontology_pack import OntologyPack, PackedContext

if TYPE_CHECKING:
    import pandas as pd

# ── Trace loading ──────────────────────────────────────────────────────


def load_trace_entries(path: Path) -> list[dict]:
    """Read one eval.py traces JSONL file into its question entries.

    The run_meta / run_summary bookend lines carry a "type" key and drop
    out; so do blank and malformed lines (an interrupted run's partial
    last line), the same tolerance eval.load_test_set applies to its
    input.
    """
    entries: list[dict] = []
    with open(path, encoding="utf-8") as traces_file:
        for line in traces_file:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and "type" not in record:
                entries.append(record)
    return entries


# ── Per-arm metrics (pure functions over trace dicts) ──────────────────


def outcome_class(entry: dict) -> tuple[bool, bool | None]:
    """The (execution_match, hop2_valid) comparison class of one entry.

    A broken turn (error set, never returned) has no "hop2_valid" key —
    its class carries None so a flip against a completed turn still
    compares instead of crashing.
    """
    return (bool(entry.get("execution_match")), entry.get("hop2_valid"))


def arm_metrics(entries: list[dict], *, is_treatment: bool) -> dict:
    """Headline counters for one arm, straight off its trace entries."""
    retries = Counter(entry["retries_used"] for entry in entries if "retries_used" in entry)
    metrics = {
        "total": len(entries),
        "completion": sum(1 for entry in entries if "hop2_valid" in entry),
        "execution_hits": sum(1 for entry in entries if entry.get("execution_match") is True),
        "exact_hits": sum(1 for entry in entries if entry.get("exact_match") is True),
        "hop2_valid_hits": sum(1 for entry in entries if entry.get("hop2_valid") is True),
        "retries_to_valid": dict(sorted(retries.items())),
    }
    if is_treatment:
        # The baseline ran flag-off: no ontology_fallback key exists, so
        # the fallback rate is a treatment-only metric.
        fallbacks = sum(1 for entry in entries if entry.get("ontology_fallback") is True)
        metrics["fallback_rate"] = fallbacks / len(entries) if entries else 0.0
    return metrics


# ── Offline guard replay ───────────────────────────────────────────────


def replay_guard(
    entries: list[dict],
    pack_for_query: Callable[[str], PackedContext],
) -> dict:
    """Replay validate_hop1_sql over each entry's final pred_sql, per arm.

    The context is packed fresh from the bundle for each entry's
    question — recorded guard_rejections are never read here. In fallback
    mode (no concept matched) the runtime guard allowlisted the
    BM25-pruned tables the model actually saw, so the replay passes the
    trace's recorded pruned_tables as extra_allowed_tables exactly the
    same way; no BM25 logic ever runs in this module.
    """
    by_kind: Counter[str] = Counter()
    replayed = rejected = repair_success = 0
    for entry in entries:
        sql = entry.get("pred_sql")
        if sql is None:
            continue  # the turn never returned — nothing to validate
        ctx = pack_for_query(entry["question"])
        extras = list(entry["pruned_tables"]) if ctx.fallback and "pruned_tables" in entry else None
        result = validate_hop1_sql(sql, ctx, extra_allowed_tables=extras)
        replayed += 1
        if not result.is_valid:
            rejected += 1
            for violation in result.violations:
                by_kind[violation.kind] += 1
            # A rejection of the final SQL whose run still scored an
            # execution hit: the guard flagged it, the answer held anyway.
            if entry.get("execution_match") is True:
                repair_success += 1
    return {
        "replayed": replayed,
        "rejected": rejected,
        "by_kind": dict(sorted(by_kind.items())),
        "repair_success": repair_success,
    }


def replay_post_tool(
    entries: list[dict],
    pack_for_query: Callable[[str], PackedContext],
    conn: duckdb.DuckDBPyConnection,
) -> dict:
    """Re-execute each entry's final pred_sql read-only, then guard the rows.

    conn must already be open read-only (compare_runs owns it). A SQL
    that fails to execute — the baseline's broken attempts — simply
    contributes no post-tool verdict: not_executable, never a crash. An
    entry with no pred_sql at all records the same non-verdict.
    """
    by_kind: Counter[str] = Counter()
    attempted = executed = not_executable = 0
    for entry in entries:
        sql = entry.get("pred_sql")
        if sql is None:
            not_executable += 1  # the turn never returned
            continue
        attempted += 1
        ctx = pack_for_query(entry["question"])
        try:
            df: pd.DataFrame = conn.execute(sql).df()
        except Exception:
            not_executable += 1
            continue
        executed += 1
        post = validate_result_rows(df, ctx)
        for violation in post.violations:
            by_kind[violation.kind] += 1
    return {
        "attempted": attempted,
        "executed": executed,
        "not_executable": not_executable,
        "breaches_by_kind": dict(sorted(by_kind.items())),
    }


# ── Flip analysis ──────────────────────────────────────────────────────


def _flip_side(entry: dict) -> dict:
    """One arm's side of a flip: its class plus the pred_sql string."""
    execution_match, hop2_valid = outcome_class(entry)
    return {
        "execution_match": execution_match,
        "hop2_valid": hop2_valid,
        "pred_sql": entry.get("pred_sql"),
    }


def find_flips(baseline_entries: list[dict], treatment_entries: list[dict]) -> list[dict]:
    """Questions whose (execution_match, hop2_valid) class flipped arms.

    Entries pair up by trace id (both arms ran the same test set); an id
    present in only one arm is a run mismatch, not a flip, and is
    ignored. Every flip carries both arms' pred_sql strings.
    """
    treatment_by_id = {entry["id"]: entry for entry in treatment_entries}
    flips = []
    for entry in baseline_entries:
        other = treatment_by_id.get(entry["id"])
        if other is None or outcome_class(entry) == outcome_class(other):
            continue
        flips.append(
            {
                "id": entry["id"],
                "question": entry["question"],
                "baseline": _flip_side(entry),
                "treatment": _flip_side(other),
            }
        )
    return flips


# ── The report ─────────────────────────────────────────────────────────


def compare_runs(
    baseline_traces: Path,
    treatment_traces: Path,
    bundle_json: Path,
    warehouse_path: Path,
) -> dict:
    """Build the full A/B report over one paired pair of trace files.

    One OntologyPack is constructed from the bundle_json's sibling .db
    artifact (the same derivation eval.py's --ontology-bundle flag uses)
    and reused for every question's replay context; the warehouse is
    opened read-only and closed again. Nothing on disk is mutated.
    """
    pack = OntologyPack(str(Path(bundle_json).with_suffix(".db")))
    baseline = load_trace_entries(Path(baseline_traces))
    treatment = load_trace_entries(Path(treatment_traces))

    guard_catch = {
        arm: replay_guard(entries, pack.pack_for_query)
        for arm, entries in (("baseline", baseline), ("treatment", treatment))
    }
    # Agreement note, treatment only: the runtime guard recorded its
    # rejections on earlier attempts while the replay above recomputed
    # its verdicts on the final SQL without ever reading these.
    guard_catch["treatment"]["recorded_rejection_entries"] = sum(
        1 for entry in treatment if entry.get("guard_rejections")
    )

    conn = duckdb.connect(str(warehouse_path), read_only=True)
    try:
        post_tool_replay = {
            arm: replay_post_tool(entries, pack.pack_for_query, conn)
            for arm, entries in (("baseline", baseline), ("treatment", treatment))
        }
    finally:
        conn.close()

    return {
        "baseline": arm_metrics(baseline, is_treatment=False),
        "treatment": arm_metrics(treatment, is_treatment=True),
        "guard_catch": guard_catch,
        "post_tool_replay": post_tool_replay,
        "flips": find_flips(baseline, treatment),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare ontology A/B runs with offline guard replay and flip analysis"
    )
    parser.add_argument(
        "--baseline-traces", required=True, help="Flag-off control arm traces JSONL"
    )
    parser.add_argument(
        "--treatment-traces", required=True, help="--ontology-bundle treatment arm traces JSONL"
    )
    parser.add_argument(
        "--bundle",
        required=True,
        help="Compiled ontology bundle JSON (the SQLite pack path is the .db sibling)",
    )
    parser.add_argument("--warehouse", required=True, help="DuckDB warehouse (opened read-only)")
    parser.add_argument(
        "--output", default=None, help="Write the full report JSON here (default: stdout)"
    )
    args = parser.parse_args()

    report = compare_runs(
        Path(args.baseline_traces),
        Path(args.treatment_traces),
        Path(args.bundle),
        Path(args.warehouse),
    )

    for arm in ("baseline", "treatment"):
        metrics = report[arm]
        fallback = (
            f", fallback_rate={metrics['fallback_rate']:.3f}" if "fallback_rate" in metrics else ""
        )
        print(
            f"{arm}: {metrics['execution_hits']}/{metrics['total']} execution match, "
            f"completion {metrics['completion']}/{metrics['total']}, "
            f"hop2_valid {metrics['hop2_valid_hits']}/{metrics['total']}{fallback}"
        )
    for arm in ("baseline", "treatment"):
        guard = report["guard_catch"][arm]
        post = report["post_tool_replay"][arm]
        print(
            f"{arm} replay: guard rejected {guard['rejected']}/{guard['replayed']} {guard['by_kind']}, "
            f"post-tool breaches {post['breaches_by_kind']} "
            f"({post['not_executable']} not executable)"
        )
    print(f"flips: {len(report['flips'])}")

    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Report written to {args.output}")
    else:
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
