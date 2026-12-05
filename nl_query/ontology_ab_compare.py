"""
ontology_ab_compare.py — Paired A/B comparison with offline guard replay.

Turns two eval.py trace JSONL files — the flag-off control arm and the
--ontology-bundle treatment arm — into the experiment's report dict:

    baseline / treatment   per-arm counters over the trace entries:
        total, completion (entries whose turn returned: "hop2_valid" in
        the entry — a broken entry with "error" set is a non-completion),
        execution_hits, exact_hits, hop2_valid_hits, and the
        retries_to_valid distribution; the treatment arm adds
        fallback_rate plus matched_entries/fallback_entries (from its
        recorded ontology_fallback — a turn-failed entry counts in
        neither).
    strata                 per-entry matched/fallback flags for both
        arms: the treatment's flag from its recorded ontology_fallback,
        the baseline's from the replay's fresh pack_for_query context
        (the baseline ran flag-off, so it carries no recorded flag).
    guard_catch            per-arm offline replay of validate_hop1_sql
        over each entry's final pred_sql with a fresh
        pack_for_query(entry["question"]) context from the bundle. For a
        baseline entry this measures "would the treatment's guard have
        caught this baseline SQL" — the baseline ran flag-off, so its
        entries carry no matched concepts and the replay supplies the
        treatment's packed context. Rejection events count by violation
        kind, and repair_success marks a replay rejection whose entry
        still scored an execution hit. Counters are ALSO kept per
        stratum (by_stratum.matched / by_stratum.fallback), so the
        spec's "matched stratum of baseline traces" criterion has an
        honest denominator. The recorded guard_rejections are
        never an input — the replay recomputes independently and the
        treatment side merely reports recorded_rejection_entries as an
        agreement note (the runtime rejected earlier attempts; the replay
        validates the final SQL). In fallback mode the runtime guard
        allowlisted the BM25-pruned tables the model actually saw, so the
        replay reads the trace's recorded pruned_tables the same way —
        and passes them to the packer so the fallback context carries
        the bundle-covered tables' restricted columns (final-review I3).
        No BM25 ever re-runs here.
    post_tool_replay       re-executes each arm's final pred_sql against
        the warehouse opened read-only and runs validate_result_rows over
        the result rows (scoped by the executed SQL's referenced tables,
        the same query_tables the live guard used), counting breaches by
        kind. A SQL that fails to
        execute — or an entry with no pred_sql because the turn never
        returned — contributes no post-tool verdict and records
        not_executable instead of crashing.
    flips                  questions whose (execution_match, hop2_valid)
        class differs between arms, each carrying both arms' pred_sql
        strings.
    certified_vs_gold    the pre-declared certified-vs-gold exclusion
        accounting (spec-settled 2026-12-01), over the matched-stratum
        treatment questions' GOLD SQL — read from the --test-set JSONL,
        never from the traces (eval records gold results, not gold
        SQL). Each gold replays through the same offline guard/packer
        path the arms' replay uses (a fresh pack_for_query(question)
        context, so the gold classifies against its own question's
        packed context) and classifies via Task 4's single
        classify_gold_rejections — imported from
        training/trajectory_context.py, never forked: "semantic" (the
        gold itself trips missing_required_filter /
        missing_k_anonymity_suppression / restricted_column_projection —
        a model trained to answer in the certified shape exec-misses it
        by design; the id leaves the adjusted comparison, and its
        guard-clean + turn-complete + exec-miss treatment answers are
        reported as the completion_win_certified_correct_exec_miss_
        by_design line), "coverage" (only unauthorized_table — the
        gold's tables live outside the bundle; counted in BOTH
        comparisons and listed, never excluded), or "clean" (counted
        normally, including the non-semantic/non-coverage edge such as
        a wildcard-only trip). A fallback question never enters the
        accounting.
    exec_vs_baseline     the exec gate in both forms, always both: the
        raw paired per-arm execution hits/totals, and the same
        comparison with the semantic class dropped from BOTH arms —
        paired-symmetric by design, because the h28 signature is a
        baseline exec HIT on an excluded id (the flag-off arm emitting
        the faithful gold the guard would reject), so a one-sided
        exclusion could only ever help the treatment arm.

The trace files' run_meta / run_summary bookend lines are skipped by
their "type" keys. Input files are never mutated and the warehouse is
never opened read-write.

Usage:
    python ontology_ab_compare.py \\
        --baseline-traces traces_baseline.jsonl \\
        --treatment-traces traces_treatment.jsonl \\
        --bundle data/ontology_bundle.json \\
        --warehouse data/warehouse.duckdb \\
        --test-set eval_two_hop_holdout.jsonl \\
        --output ab_report.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import duckdb
from ontology_guards import referenced_tables, validate_hop1_sql, validate_result_rows
from ontology_pack import OntologyPack, PackedContext

# Cross-package import (the same sys.path pattern training's own
# modules use in reverse): training/ is a namespace package rooted one
# level up, and the gold classifier is Task 4's pinned rule — consumed
# here, never forked.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from training.trajectory_context import classify_gold_rejections  # noqa: E402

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
        # Recorded stratum entry counts (final-review I1): a turn-failed
        # entry carries no recorded flag, so it counts in neither — its
        # replay-derived flag still shows up in report["strata"].
        metrics["matched_entries"] = sum(
            1 for entry in entries if entry.get("ontology_fallback") is False
        )
        metrics["fallback_entries"] = fallbacks
    return metrics


# ── Strata (final-review I1) ────────────────────────────────────────────


def _entry_stratum(entry: dict, ctx: PackedContext) -> str:
    """'matched' or 'fallback' — one entry's ontology stratum.

    The treatment arm records its runtime stratum (ontology_fallback),
    so the recorded flag decides; the baseline ran flag-off and carries
    no key, so the replay's freshly packed context decides — the same
    context the guard replay validates against.
    """
    if "ontology_fallback" in entry:
        return "fallback" if entry["ontology_fallback"] else "matched"
    return "fallback" if ctx.fallback else "matched"


def question_strata(
    entries: list[dict],
    pack_for_query: Callable[..., PackedContext],
) -> dict[str, str]:
    """Per-question matched/fallback flags for one arm's entries.

    Every entry is flagged — including turn-failed entries with no
    pred_sql — so the spec's 'matched stratum of baseline traces'
    criterion has an honest denominator.
    """
    strata: dict[str, str] = {}
    for entry in entries:
        ctx = pack_for_query(entry["question"], pruned_tables=entry.get("pruned_tables"))
        strata[entry["id"]] = _entry_stratum(entry, ctx)
    return strata


# ── Offline guard replay ───────────────────────────────────────────────


def _new_stratum_counters() -> dict:
    """One stratum's guard-catch counters (final-review I1)."""
    return {"replayed": 0, "rejected": 0, "by_kind": Counter(), "repair_success": 0}


def _freeze_stratum_counters(bucket: dict) -> dict:
    return {
        "replayed": bucket["replayed"],
        "rejected": bucket["rejected"],
        "by_kind": dict(sorted(bucket["by_kind"].items())),
        "repair_success": bucket["repair_success"],
    }


def replay_guard(
    entries: list[dict],
    pack_for_query: Callable[..., PackedContext],
) -> dict:
    """Replay validate_hop1_sql over each entry's final pred_sql, per arm.

    The context is packed fresh from the bundle for each entry's
    question — recorded guard_rejections are never read here. In fallback
    mode (no concept matched) the runtime guard allowlisted the
    BM25-pruned tables the model actually saw, so the replay passes the
    trace's recorded pruned_tables as extra_allowed_tables exactly the
    same way; no BM25 logic ever runs in this module.

    Counters are kept per stratum as well (final-review I1): the
    matched-stratum buckets are the spec's guard-catch denominator, and
    the fallback buckets show the allowlisted re-hearings separately.
    """
    by_kind: Counter[str] = Counter()
    by_stratum = {"matched": _new_stratum_counters(), "fallback": _new_stratum_counters()}
    replayed = rejected = repair_success = 0
    for entry in entries:
        sql = entry.get("pred_sql")
        if sql is None:
            continue  # the turn never returned — nothing to validate
        ctx = pack_for_query(entry["question"], pruned_tables=entry.get("pruned_tables"))
        extras = list(entry["pruned_tables"]) if ctx.fallback and "pruned_tables" in entry else None
        result = validate_hop1_sql(sql, ctx, extra_allowed_tables=extras)
        stratum_bucket = by_stratum[_entry_stratum(entry, ctx)]
        replayed += 1
        stratum_bucket["replayed"] += 1
        if not result.is_valid:
            rejected += 1
            stratum_bucket["rejected"] += 1
            for violation in result.violations:
                by_kind[violation.kind] += 1
                stratum_bucket["by_kind"][violation.kind] += 1
            # A rejection of the final SQL whose run still scored an
            # execution hit: the guard flagged it, the answer held anyway.
            if entry.get("execution_match") is True:
                repair_success += 1
                stratum_bucket["repair_success"] += 1
    return {
        "replayed": replayed,
        "rejected": rejected,
        "by_kind": dict(sorted(by_kind.items())),
        "repair_success": repair_success,
        "by_stratum": {
            stratum: _freeze_stratum_counters(bucket) for stratum, bucket in by_stratum.items()
        },
    }


def replay_post_tool(
    entries: list[dict],
    pack_for_query: Callable[..., PackedContext],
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
        ctx = pack_for_query(entry["question"], pruned_tables=entry.get("pruned_tables"))
        try:
            df: pd.DataFrame = conn.execute(sql).df()
        except Exception:
            not_executable += 1
            continue
        executed += 1
        # Runtime parity (final-review C1): the replay scopes the
        # concept-driven row checks by the tables of the SQL it just
        # executed, exactly the way the live guard scoped them.
        post = validate_result_rows(df, ctx, query_tables=referenced_tables(sql))
        for violation in post.violations:
            by_kind[violation.kind] += 1
    return {
        "attempted": attempted,
        "executed": executed,
        "not_executable": not_executable,
        "breaches_by_kind": dict(sorted(by_kind.items())),
    }


# ── Certified-vs-gold exclusion accounting (the pre-declared class) ────

# The exclusion line's pinned label (spec-settled 2026-12-01): a
# treatment answer in the semantic class that is guard-clean,
# turn-complete, and exec-miss against the raw gold — a completion
# win, certified-correct, missing the gold's execution by design.
EXCLUSION_LINE_LABEL = "completion_win_certified_correct_exec_miss_by_design"


def load_test_set_golds(path: Path) -> dict[str, str]:
    """Read one eval test-set JSONL into {question id: gold SQL}.

    The same tolerance load_trace_entries applies to trace lines: blank
    and malformed lines drop, and a row without both an id and a
    gold_sql drops too — the accounting simply never sees that id (a
    matched question it belongs to is reported under
    matched_without_gold instead of guessed at).
    """
    golds: dict[str, str] = {}
    with open(path, encoding="utf-8") as test_set_file:
        for line in test_set_file:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and row.get("id") and row.get("gold_sql"):
                golds[str(row["id"])] = str(row["gold_sql"])
    return golds


def certified_vs_gold(
    treatment_entries: list[dict],
    gold_sql_by_id: dict[str, str],
    pack_for_query: Callable[..., PackedContext],
) -> dict:
    """The pre-declared certified-vs-gold accounting over matched questions.

    Every matched-stratum treatment question with a test-set gold replays
    its GOLD SQL through the same offline guard path the arms' replay
    uses — a fresh pack_for_query(question) context, so the gold
    classifies against its own question's packed context — and the
    violation kinds go through Task 4's one classifier:

      semantic   the gold trips any of missing_required_filter /
                 missing_k_anonymity_suppression /
                 restricted_column_projection: the gold itself is
                 guard-rejectable against the certified concepts, so a
                 model trained to answer in the certified shape
                 exec-misses it by design. Pre-declared exclusion: the
                 id leaves the adjusted exec comparison, and the
                 semantic-class treatment answers that are guard-clean
                 + turn-complete + exec-miss are reported as the
                 completion_win_certified_correct_exec_miss_by_design
                 line, listed by question id.
      coverage   the gold trips only unauthorized_table: its tables
                 live outside the bundle. NOT excluded — counted in
                 both comparisons exactly as December counted it, and
                 listed so the pre-declared exclusion cannot silently
                 swallow real product gaps (Review Focus 3).
      clean      anything else — no kinds, or a non-semantic,
                 non-coverage-only kind (a wildcard or parse trip, the
                 defensible reading): counted normally.

    A fallback question never enters the accounting (no certified
    demands applied to the BM25 allowlist it ran against); a matched
    question with no test-set gold row lands in matched_without_gold
    and counts normally in both comparisons.
    """
    gold_class: dict[str, str] = {}
    gold_kinds: dict[str, list[str]] = {}
    semantic_ids: list[str] = []
    coverage_ids: list[str] = []
    without_gold: list[str] = []
    by_design_ids: list[str] = []

    for entry in treatment_entries:
        ctx = pack_for_query(entry["question"], pruned_tables=entry.get("pruned_tables"))
        if _entry_stratum(entry, ctx) != "matched":
            continue
        gold_sql = gold_sql_by_id.get(entry["id"])
        if gold_sql is None:
            without_gold.append(entry["id"])
            continue
        kinds = [violation.kind for violation in validate_hop1_sql(gold_sql, ctx).violations]
        verdict = classify_gold_rejections(kinds)
        gold_class[entry["id"]] = verdict
        gold_kinds[entry["id"]] = kinds
        if verdict == "coverage":
            coverage_ids.append(entry["id"])
            continue
        if verdict != "semantic":
            continue
        semantic_ids.append(entry["id"])
        # The exclusion line's membership: the treatment's FINAL SQL is
        # guard-clean (the same guard path again — no fallback extras,
        # the class is matched-only), the turn completed, and the
        # answer still exec-missed the raw gold.
        pred_sql = entry.get("pred_sql")
        guard_clean = pred_sql is not None and validate_hop1_sql(pred_sql, ctx).is_valid
        if guard_clean and "hop2_valid" in entry and entry.get("execution_match") is not True:
            by_design_ids.append(entry["id"])

    class_counts = Counter(gold_class.values())
    return {
        "gold_class": gold_class,
        "gold_rejection_kinds": gold_kinds,
        "gold_class_counts": {
            verdict: class_counts.get(verdict, 0) for verdict in ("clean", "coverage", "semantic")
        },
        "semantic_question_ids": semantic_ids,
        "coverage_question_ids": coverage_ids,
        "matched_without_gold": without_gold,
        EXCLUSION_LINE_LABEL: {"count": len(by_design_ids), "question_ids": by_design_ids},
    }


def exec_vs_baseline(
    baseline_entries: list[dict],
    treatment_entries: list[dict],
    semantic_question_ids: list[str],
) -> dict:
    """The exec gate in both forms — raw, and excluding the semantic class.

    Both forms always appear. The adjusted form drops the pre-declared
    semantic class from BOTH arms: a paired comparison must exclude the
    same question ids from both sides, or the exclusion could only ever
    help the treatment arm (a baseline exec hit on an excluded id is
    exactly the h28 signature — the flag-off arm emitting the faithful
    gold the guard would reject). The coverage class is never dropped
    here; its questions stay counted in both forms.
    """
    excluded = set(semantic_question_ids)

    def arm_counts(entries: list[dict], *, drop_excluded: bool) -> dict:
        kept = [entry for entry in entries if not drop_excluded or entry["id"] not in excluded]
        return {
            "execution_hits": sum(1 for entry in kept if entry.get("execution_match") is True),
            "total": len(kept),
        }

    return {
        "raw": {
            "baseline": arm_counts(baseline_entries, drop_excluded=False),
            "treatment": arm_counts(treatment_entries, drop_excluded=False),
        },
        "excluding_semantic_class": {
            "baseline": arm_counts(baseline_entries, drop_excluded=True),
            "treatment": arm_counts(treatment_entries, drop_excluded=True),
            "excluded_question_ids": list(semantic_question_ids),
        },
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
    test_set: Path,
) -> dict:
    """Build the full A/B report over one paired pair of trace files.

    One OntologyPack is constructed from the bundle_json's sibling .db
    artifact (the same derivation eval.py's --ontology-bundle flag uses)
    and reused for every question's replay context; test_set is the eval
    test-set JSONL (id/question/gold_sql rows) the certified-vs-gold
    accounting reads each matched question's gold SQL from — the traces
    carry only gold results, never gold SQL. The warehouse is opened
    read-only and closed again. Nothing on disk is mutated.
    """
    pack = OntologyPack(str(Path(bundle_json).with_suffix(".db")))
    baseline = load_trace_entries(Path(baseline_traces))
    treatment = load_trace_entries(Path(treatment_traces))
    gold_sql_by_id = load_test_set_golds(Path(test_set))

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

    # Per-entry stratum flags (final-review I1): the treatment's from its
    # recorded ontology_fallback, the baseline's from the replay's fresh
    # pack_for_query — the same context the guard replay validates against.
    strata = {
        arm: question_strata(entries, pack.pack_for_query)
        for arm, entries in (("baseline", baseline), ("treatment", treatment))
    }

    conn = duckdb.connect(str(warehouse_path), read_only=True)
    try:
        post_tool_replay = {
            arm: replay_post_tool(entries, pack.pack_for_query, conn)
            for arm, entries in (("baseline", baseline), ("treatment", treatment))
        }
    finally:
        conn.close()

    # The pre-declared certified-vs-gold accounting: the matched
    # treatment questions' gold SQL replays through the same
    # guard/packer paths above, classifies via the one classifier, and
    # drives both forms of the exec-vs-baseline comparison.
    certified = certified_vs_gold(treatment, gold_sql_by_id, pack.pack_for_query)
    exec_comparison = exec_vs_baseline(baseline, treatment, certified["semantic_question_ids"])

    return {
        "baseline": arm_metrics(baseline, is_treatment=False),
        "treatment": arm_metrics(treatment, is_treatment=True),
        "guard_catch": guard_catch,
        "post_tool_replay": post_tool_replay,
        "strata": strata,
        "flips": find_flips(baseline, treatment),
        "certified_vs_gold": certified,
        "exec_vs_baseline": exec_comparison,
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
        "--test-set",
        required=True,
        help=(
            "Eval test-set JSONL (id/question/gold_sql rows) — the gold SQL "
            "source for the certified-vs-gold exclusion accounting"
        ),
    )
    parser.add_argument(
        "--output", default=None, help="Write the full report JSON here (default: stdout)"
    )
    args = parser.parse_args()

    report = compare_runs(
        Path(args.baseline_traces),
        Path(args.treatment_traces),
        Path(args.bundle),
        Path(args.warehouse),
        Path(args.test_set),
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
        matched = guard["by_stratum"]["matched"]
        print(
            f"{arm} replay: guard rejected {guard['rejected']}/{guard['replayed']} {guard['by_kind']}, "
            f"post-tool breaches {post['breaches_by_kind']} "
            f"({post['not_executable']} not executable)"
        )
        print(
            f"{arm} matched stratum: rejected {matched['rejected']}/{matched['replayed']} "
            f"{matched['by_kind']}"
        )
    print(f"flips: {len(report['flips'])}")

    gold = report["certified_vs_gold"]
    counts = gold["gold_class_counts"]
    print(
        "certified-vs-gold gold_class: "
        f"clean {counts['clean']}, coverage {counts['coverage']} (counted, documented), "
        f"semantic {counts['semantic']} (pre-declared exclusion)"
    )
    line = gold[EXCLUSION_LINE_LABEL]
    print(f"{EXCLUSION_LINE_LABEL}: {line['count']} {line['question_ids']}")
    raw = report["exec_vs_baseline"]["raw"]
    adjusted = report["exec_vs_baseline"]["excluding_semantic_class"]
    print(
        "exec vs baseline: raw "
        f"treatment {raw['treatment']['execution_hits']}/{raw['treatment']['total']} "
        f"vs baseline {raw['baseline']['execution_hits']}/{raw['baseline']['total']}; "
        "excluding semantic class "
        f"treatment {adjusted['treatment']['execution_hits']}/{adjusted['treatment']['total']} "
        f"vs baseline {adjusted['baseline']['execution_hits']}/{adjusted['baseline']['total']}"
    )

    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Report written to {args.output}")
    else:
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
