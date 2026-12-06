"""assemble_dataset.py — the guard-aware training-dataset assembler (Task 14).

Combines the regenerated A–C trajectories (``modal run
training/modal_generate.py`` — the certified-card contexts, the
certified-shape gold rule at emission) with the validated D-split
guard-repair pairs (``training/generate_guard_repair.py``'s local CLI)
into the one published training JSONL for the Qwen2.5-Coder-14B
retraining branch, enforcing the four gates the spec pins:

  1. mix counts — the assembled per-split counts land within ±5% of the
     pinned constants (A′ 2300 golden / B′ 500 self-healing / C′ 500
     refinement / D′ 630 guard-repair). Over-supply trims to the target
     in source order (the generator's fixed 70/15/15 shape emits more A
     than the mix wants); a split that cannot reach its lower bound
     fails the assembly.
  2. matched-gold guard-clean — every selected matched-stratum A–C
     row's gold re-passes the pre-tool guard against its own packed
     context (Task 4's certified rule, enforced again at assembly: a
     matched gold the guard would reject never trains). Fallback rows
     are exempt — no concept matched, so no certified demands, exactly
     like ``certified_gold``'s trivial fallback verdict.
  3. kind-validated D — every selected D pair re-passes
     ``generate_guard_repair.validate_pair``, the same kind-validating
     gate the CLI ran per pair (intended-kind trip on its channel,
     repaired SQL guard-clean and executing with rows, loss masks
     intact).
  4. zero holdout overlap — the evaluation holdout's questions
     (``nl_query/eval_two_hop_holdout.jsonl``; the eval test set rides
     the same exclusion) contribute ZERO rows to the dataset, matched by
     normalized text. The D-split pool is the same programmatic pool
     the A–C generation draws from, so the gate guards both sources;
     Stage 4's paired A/B depends on it.

The assembled JSONL is written in pinned split blocks (A, B, C, D) with
a manifest recording per-split counts and bounds, per-kind D counts,
every validation result, and the dataset sha256. ``--publish`` uploads
the exact assembled file to a NEW Hub dataset repo (the
``KDDSTLC/lfed-*-trajectories`` scheme's Qwen2.5-Coder-14B entry) via
``huggingface_hub`` from local.

Usage:
    uv run python training/assemble_dataset.py \\
        --a-c .superpowers/spike-model-upgrade/task14/lfm3_two_hop_3k.jsonl \\
        --d .superpowers/spike-model-upgrade/task14/guard_repair_pairs.jsonl \\
        --bundle schema/ontology_bundle.json \\
        --output .superpowers/spike-model-upgrade/task14/guard_aware_train.jsonl \\
        --publish
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_NL_QUERY_ROOT = PROJECT_ROOT / "nl_query"
# Cross-package imports: the nl_query packer/guards are flat modules and
# training/ is a namespace package — the same sys.path pattern
# training/generate_guard_repair.py already uses.
for _path in (str(PROJECT_ROOT), str(_NL_QUERY_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from ontology_guards import validate_hop1_sql  # noqa: E402
from ontology_pack import OntologyPack  # noqa: E402

from training.generate_guard_repair import validate_pair  # noqa: E402
from training.seed_warehouses import seed_all_warehouses  # noqa: E402
from training.trajectory_context import (  # noqa: E402
    STRATUM_FALLBACK,
    STRATUM_MATCHED,
)

# ── Pinned constants (the spec's mix, verbatim) ───────────────────────────

SPLIT_A = "A_golden_two_hop"
SPLIT_B = "B_self_healing"
SPLIT_C = "C_multi_turn"
SPLIT_D = "D_guard_repair"

A_C_SPLITS = (SPLIT_A, SPLIT_B, SPLIT_C)
ALL_SPLITS = (SPLIT_A, SPLIT_B, SPLIT_C, SPLIT_D)

MIX_TARGETS: dict[str, int] = {
    SPLIT_A: 2300,
    SPLIT_B: 500,
    SPLIT_C: 500,
    SPLIT_D: 630,
}
MIX_TOLERANCE = 0.05

VALID_STRATA = (STRATUM_MATCHED, STRATUM_FALLBACK)

DEFAULT_BUNDLE = PROJECT_ROOT / "schema" / "ontology_bundle.json"
DEFAULT_HOLDOUT = PROJECT_ROOT / "nl_query" / "eval_two_hop_holdout.jsonl"
# The eval harness's other test set rides the same exclusion the A–C
# generator applies (it excludes both files at pool load).
DEFAULT_EVAL_TEST_SET = PROJECT_ROOT / "nl_query" / "eval_test_set.jsonl"

# The publish target: a NEW Hub dataset repo mirroring the existing
# KDDSTLC/lfed-*-trajectories scheme (the spec's left-to-builder call).
DEFAULT_HF_DATASET_REPO = "KDDSTLC/lfed-qwen2.5-coder-14b-two-hop-guard-aware-trajectories"


class AssemblyError(RuntimeError):
    """A dataset failed an assembly gate — never assemble a dataset that
    would train the model on a gate-violating row."""


# ── Mix-bound math ───────────────────────────────────────────────────────


def mix_bounds(target: int, tolerance: float = MIX_TOLERANCE) -> tuple[int, int]:
    """The inclusive ±tolerance integer bounds around ``target``: ceil on
    the low side, floor on the high side (630's true band is 598.5–661.5,
    so 599 is the first count inside and 661 the last). The operands
    round to 9 decimals first so float representation fuzz at the exact
    multiples (2300 × 0.95) cannot shave a legitimate count off."""
    low = math.ceil(round(target * (1.0 - tolerance), 9))
    high = math.floor(round(target * (1.0 + tolerance), 9))
    return low, high


# ── Loading helpers ──────────────────────────────────────────────────────


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Read one JSONL file of trajectory rows (blank lines tolerated)."""
    rows: list[dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def load_holdout_questions(paths: list[str | Path]) -> set[str]:
    """The evaluation questions that must contribute ZERO rows, folded to
    the generator's own normalization (strip + lowercase) so the match
    agrees with its exclusion."""
    questions: set[str] = set()
    for path in paths:
        for row in load_jsonl(path):
            question = row.get("question")
            if isinstance(question, str) and question.strip():
                questions.add(question.strip().lower())
    return questions


def _question(row: dict[str, Any]) -> str:
    return str(row["question"]).strip().lower()


# ── The assembler ────────────────────────────────────────────────────────


def assemble_dataset(
    a_c_rows: list[dict[str, Any]],
    d_rows: list[dict[str, Any]],
    *,
    pack: OntologyPack,
    conn,
    holdout: set[str],
    targets: dict[str, int] | None = None,
    tolerance: float = MIX_TOLERANCE,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Assemble the pinned mix from the A–C and D sources, enforcing the
    four gates; returns ``(selected_rows, report)``.

    The selected rows come out in pinned split blocks (A, then B, C, D),
    each block in source order. Gates, in fail-fast order:

      structural  — every A–C row carries a known split label, a
                    question, a gold, and a stratum; every D row is the
                    D split.
      holdout     — ZERO source rows (selected or trimmed-away — a leak
                    anywhere in a source is a leak signal) carry an
                    evaluation question.
      mix counts  — over-supply trims to the target in source order; a
                    split under its ±tolerance lower bound fails.
      gold-clean  — every selected matched-stratum A–C gold re-passes
                    the pre-tool guard against its own packed context.
      D validity  — every selected D pair re-passes validate_pair on the
                    seeded warehouse.
    """
    if targets is None:
        targets = dict(MIX_TARGETS)
    unknown = [split for split in targets if split not in ALL_SPLITS]
    if unknown:
        raise AssemblyError(f"unknown split targets: {unknown}")
    missing = [split for split in ALL_SPLITS if split not in targets]
    if missing:
        raise AssemblyError(f"missing split targets: {missing}")

    # ── structural: group the A–C sources, validate the D source ──
    grouped: dict[str, list[dict[str, Any]]] = {split: [] for split in A_C_SPLITS}
    for position, row in enumerate(a_c_rows):
        split = row.get("split")
        if split not in grouped:
            raise AssemblyError(
                f"A–C source row {position}: unknown split label {split!r} "
                f"(expected one of {A_C_SPLITS})"
            )
        question, gold, stratum = row.get("question"), row.get("gold_sql"), row.get("stratum")
        if not isinstance(question, str) or not question.strip():
            raise AssemblyError(f"{split} source row {position}: missing question")
        if not isinstance(gold, str) or not gold.strip():
            raise AssemblyError(f"{split} source row {position}: missing gold_sql")
        if stratum not in VALID_STRATA:
            raise AssemblyError(
                f"{split} source row {position}: bad stratum {stratum!r} "
                f"(expected one of {VALID_STRATA})"
            )
        grouped[split].append(row)

    d_source: list[dict[str, Any]] = []
    for position, row in enumerate(d_rows):
        if row.get("split") != SPLIT_D:
            raise AssemblyError(
                f"D source row {position}: split {row.get('split')!r} is not {SPLIT_D!r}"
            )
        question = row.get("question")
        if not isinstance(question, str) or not question.strip():
            raise AssemblyError(f"D source row {position}: missing question")
        if not isinstance(row.get("kind"), str) or not row["kind"].strip():
            raise AssemblyError(f"D source row {position}: missing kind")
        d_source.append(row)

    sources: dict[str, list[dict[str, Any]]] = {**grouped, SPLIT_D: d_source}

    # ── gate: zero evaluation-holdout overlap, across every source row ──
    overlap_by_split: dict[str, int] = Counter()
    overlap_examples: list[str] = []
    for split in ALL_SPLITS:
        for row in sources[split]:
            if _question(row) in holdout:
                overlap_by_split[split] += 1
                if len(overlap_examples) < 3:
                    overlap_examples.append(f"{split}: {row['question']!r}")
    total_overlap = sum(overlap_by_split.values())
    if total_overlap:
        detail = "; ".join(overlap_examples)
        raise AssemblyError(
            f"evaluation-holdout overlap: {total_overlap} source rows carry holdout "
            f"questions ({detail}) — the holdout must contribute ZERO questions "
            f"to the training dataset"
        )

    # ── selection: trim to the target in source order ──
    selected: dict[str, list[dict[str, Any]]] = {
        split: sources[split][: targets[split]] for split in ALL_SPLITS
    }

    # ── gate: mix counts within the ±tolerance bounds ──
    bounds: dict[str, tuple[int, int]] = {
        split: mix_bounds(targets[split], tolerance) for split in ALL_SPLITS
    }
    for split in ALL_SPLITS:
        low, high = bounds[split]
        count = len(selected[split])
        if not low <= count <= high:
            raise AssemblyError(
                f"{split}: assembled {count} rows from {len(sources[split])} source "
                f"rows — outside the ±{tolerance:.0%} mix bounds [{low}, {high}] "
                f"around the pinned target {targets[split]}"
            )

    # ── gate: matched-stratum golds re-pass the pre-tool guard ──
    matched_gold_checked = 0
    fallback_rows_exempt = 0
    for split in A_C_SPLITS:
        for row in selected[split]:
            if row["stratum"] != STRATUM_MATCHED:
                fallback_rows_exempt += 1
                continue
            packed = pack.pack_for_query(row["question"])
            outcome = validate_hop1_sql(row["gold_sql"], packed)
            if not outcome.is_valid:
                kinds = ", ".join(violation.kind for violation in outcome.violations)
                raise AssemblyError(
                    f"{split} row {row.get('id')!r} ({row['question']!r}): "
                    f"matched-stratum gold is guard-dirty [{kinds}] — the "
                    f"certified-shape rule forbids training on it"
                )
            matched_gold_checked += 1

    # ── gate: every selected D pair re-passes the kind-validating gate ──
    for position, row in enumerate(selected[SPLIT_D]):
        if not validate_pair(row, pack, conn):
            raise AssemblyError(
                f"{SPLIT_D} pair {position} (kind={row.get('kind')!r}, "
                f"question={row.get('question')!r}) failed kind-validation — "
                f"the D source must carry only validate_pair-passing pairs"
            )

    # ── the report ──
    d_kinds = Counter(row["kind"] for row in selected[SPLIT_D])
    ac_questions = {_question(row) for split in A_C_SPLITS for row in selected[split]}
    d_questions = {_question(row) for row in selected[SPLIT_D]}
    report: dict[str, Any] = {
        "targets": dict(targets),
        "tolerance": tolerance,
        "splits": {
            split: {
                "source_rows": len(sources[split]),
                "selected": len(selected[split]),
                "bounds": list(bounds[split]),
            }
            for split in ALL_SPLITS
        },
        "total_rows": sum(len(selected[split]) for split in ALL_SPLITS),
        "d_kinds": dict(d_kinds),
        "validation": {
            "matched_gold_checked": matched_gold_checked,
            "fallback_rows_exempt": fallback_rows_exempt,
            "d_pairs_validated": len(selected[SPLIT_D]),
            "holdout_questions": len(holdout),
            "holdout_overlap": total_overlap,
            "holdout_overlap_by_split": dict(overlap_by_split),
        },
        # informational: the same programmatic pool feeds both sides, so
        # a question can legitimately appear in A–C and D (never a gate)
        "ac_d_question_overlap": len(ac_questions & d_questions),
    }

    rows_out: list[dict[str, Any]] = []
    for split in ALL_SPLITS:
        rows_out.extend(selected[split])
    return rows_out, report


# ── The output artifact + publish ────────────────────────────────────────


def write_dataset(
    selected: list[dict[str, Any]],
    output_path: str | Path,
) -> dict[str, Any]:
    """Write the assembled JSONL and record the sha256 of the exact bytes
    on disk — the digest the publish manifest pins."""
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as out_file:
        for row in selected:
            out_file.write(json.dumps(row) + "\n")
    digest = hashlib.sha256(out_path.read_bytes()).hexdigest()
    return {
        "path": str(out_path),
        "rows": len(selected),
        "sha256": digest,
        "bytes": out_path.stat().st_size,
    }


def publish_dataset(
    output_path: str | Path,
    repo_id: str = DEFAULT_HF_DATASET_REPO,
    rows: int | None = None,
    sha256: str | None = None,
) -> dict[str, Any]:
    """Publish the assembled JSONL from local to the Hub dataset repo
    (created on demand) via huggingface_hub — a NEW repo id mirroring
    the KDDSTLC/lfed-*-trajectories scheme, never the LFM3-era repo."""
    from huggingface_hub import HfApi

    api = HfApi()
    api.create_repo(repo_id=repo_id, repo_type="dataset", exist_ok=True)
    api.upload_file(
        path_or_fileobj=str(output_path),
        path_in_repo="train.jsonl",
        repo_id=repo_id,
        repo_type="dataset",
        commit_message=(
            f"Upload {rows} guard-aware two-hop trajectories "
            f"(Qwen2.5-Coder-14B mix, sha256={sha256})"
            if rows is not None
            else "Upload guard-aware two-hop trajectories (Qwen2.5-Coder-14B mix)"
        ),
    )
    return {
        "repo_id": repo_id,
        "repo_type": "dataset",
        "path_in_repo": "train.jsonl",
        "url": f"https://huggingface.co/datasets/{repo_id}",
        "rows": rows,
        "sha256": sha256,
    }


# ── The CLI ──────────────────────────────────────────────────────────────


# The --targets spec's short keys, in pinned split order.
_TARGET_FLAG_KEYS = {SPLIT_A: "A", SPLIT_B: "B", SPLIT_C: "C", SPLIT_D: "D"}
_SHORT_TO_SPLIT = {short: split for split, short in _TARGET_FLAG_KEYS.items()}


def parse_targets(spec: str) -> dict[str, int]:
    """Parse a ``--targets A=1431,B=525,C=525,D=630`` spec into the
    ``{split: count}`` shape ``assemble_dataset`` accepts.

    All four keys (A, B, C, D) must be present exactly once, each as a
    positive integer — anything else raises ValueError so the CLI can
    fail loudly at argument parsing, never assembling a silently wrong
    mix. The four-value form keeps the ±MIX_TOLERANCE bounds enforcement:
    ``assemble_dataset`` runs its mix gate against exactly these numbers.
    """
    targets: dict[str, int] = {}
    for token in spec.split(","):
        token = token.strip()
        if not token:
            continue
        key, sep, raw = token.partition("=")
        if not sep:
            raise ValueError(f"target {token!r} is not KEY=COUNT (expected e.g. A=1431)")
        split = _SHORT_TO_SPLIT.get(key.strip())
        if split is None:
            raise ValueError(
                f"unknown target key {key.strip()!r} (expected one of "
                f"{', '.join(_TARGET_FLAG_KEYS.values())})"
            )
        if split in targets:
            raise ValueError(f"duplicate target for key {key.strip()!r}")
        try:
            count = int(raw.strip())
        except ValueError:
            raise ValueError(f"target {token!r}: count {raw.strip()!r} is not an integer") from None
        if count <= 0:
            raise ValueError(f"target {token!r}: count must be positive")
        targets[split] = count
    missing = [short for split, short in _TARGET_FLAG_KEYS.items() if split not in targets]
    if missing:
        raise ValueError(f"missing target keys: {', '.join(missing)} (all four are required)")
    return targets


def main(argv: list[str] | None = None) -> dict[str, Any]:
    """Assemble, validate, write (and optionally publish) the dataset.

    ``--bundle`` takes the compiled bundle JSON path; the SQLite pack is
    its ``.db`` sibling (the same convention generate_guard_repair's CLI
    uses). ``--holdout`` (repeatable) replaces the default exclusion set
    — the two committed eval files — with the given paths; every listed
    file's questions must contribute ZERO rows. ``--targets`` overrides
    the pinned mix constants with a ``A=<n>,B=<n>,C=<n>,D=<n>`` spec
    (all four keys required — the ruled A=1431/B=525/C=525/D=630 mix
    publishes through it; the ±5% bounds gate runs against exactly
    those numbers). ``--publish`` uploads the exact assembled file to
    ``--repo-id`` (the new pinned repo by default) and records the
    upload in the manifest.
    """
    parser = argparse.ArgumentParser(
        description="Assemble the guard-aware training dataset (pinned 2300/500/500/630 ±5%) "
        "from regenerated A–C + validated D sources"
    )
    parser.add_argument(
        "--a-c", required=True, help="Regenerated A–C trajectories JSONL (Modal output)"
    )
    parser.add_argument("--d", required=True, help="Validated D-split guard-repair pairs JSONL")
    parser.add_argument(
        "--bundle",
        default=str(DEFAULT_BUNDLE),
        help="Compiled ontology bundle JSON (the SQLite pack path is the .db sibling)",
    )
    parser.add_argument(
        "--holdout",
        dest="holdover_paths",
        action="append",
        default=None,
        help="Evaluation questions JSONL that must contribute ZERO rows (repeatable; "
        "default: the two committed eval files)",
    )
    parser.add_argument("--output", required=True, help="Assembled dataset JSONL output path")
    parser.add_argument(
        "--targets",
        default=None,
        help="Per-split mix targets, A=<n>,B=<n>,C=<n>,D=<n> with all four keys present "
        "(e.g. A=1431,B=525,C=525,D=630 — the ruled mix). Default: the pinned "
        f"constants {MIX_TARGETS}.",
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help="Assembly manifest JSON path (default: <output>.manifest.json)",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Upload the assembled JSONL to the Hugging Face Hub dataset repo",
    )
    parser.add_argument(
        "--repo-id",
        default=DEFAULT_HF_DATASET_REPO,
        help=f"HF dataset repo id (default: {DEFAULT_HF_DATASET_REPO})",
    )
    args = parser.parse_args(argv)

    targets: dict[str, int] | None = None
    if args.targets is not None:
        try:
            targets = parse_targets(args.targets)
        except ValueError as exc:
            parser.error(f"--targets: {exc}")

    holdout_paths = args.holdover_paths or [DEFAULT_HOLDOUT, DEFAULT_EVAL_TEST_SET]
    a_c_rows = load_jsonl(args.a_c)
    d_rows = load_jsonl(args.d)
    holdout = load_holdout_questions(holdout_paths)
    pack = OntologyPack(str(Path(args.bundle).with_suffix(".db")))

    conn = duckdb.connect(":memory:")
    try:
        seed_all_warehouses(conn)
        rows, report = assemble_dataset(
            a_c_rows, d_rows, pack=pack, conn=conn, holdout=holdout, targets=targets
        )
    finally:
        conn.close()

    output_info = write_dataset(rows, args.output)
    report["output"] = output_info
    if args.publish:
        report["publish"] = publish_dataset(
            Path(args.output),
            repo_id=args.repo_id,
            rows=len(rows),
            sha256=output_info["sha256"],
        )

    manifest_path = (
        Path(args.manifest) if args.manifest else Path(args.output).with_suffix(".manifest.json")
    )
    manifest_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    report["manifest_path"] = str(manifest_path)

    print(f"Assembled {report['total_rows']} rows -> {args.output}")
    for split in ALL_SPLITS:
        entry = report["splits"][split]
        print(
            f"  {split}: {entry['selected']}/{entry['source_rows']} "
            f"(target {report['targets'][split]}, bounds {entry['bounds'][0]}..{entry['bounds'][1]})"
        )
    print(f"  D kinds: {report['d_kinds']}")
    validation = report["validation"]
    print(
        f"  validation: matched_gold_checked={validation['matched_gold_checked']} "
        f"fallback_rows_exempt={validation['fallback_rows_exempt']} "
        f"d_pairs_validated={validation['d_pairs_validated']} "
        f"holdout_overlap={validation['holdout_overlap']}"
    )
    print(f"  sha256={output_info['sha256']}")
    if args.publish:
        print(f"Published -> {report['publish']['url']}")
    return report


if __name__ == "__main__":
    main()
