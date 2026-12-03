"""test_assemble_dataset.py — the guard-aware training-dataset assembler (Task 14).

Covers training/assemble_dataset.py: the assembler that combines the
regenerated A–C trajectories (Modal output) with the validated D-split
guard-repair pairs (the local CLI's output) into the one published
training JSONL, enforcing the four gates the brief pins:

  1. mix counts — the assembled per-split counts must land within ±5%
     of the pinned spec constants (A′ 2300 / B′ 500 / C′ 500 /
     D′ 630): over-supply trims to the target in source order, an
     under-supplied split fails the assembly.
  2. matched-gold guard-clean — every selected matched-stratum A–C
     row's gold must pass the pre-tool guard against its own packed
     context (Task 4's certified rule, re-enforced at assembly); a
     guard-dirty matched gold fails the assembly. Fallback-stratum
     rows are exempt (the inference guard runs against the BM25
     allowlist, not the bundle — certified_gold's own convention).
  3. kind-validated D — every selected D pair must re-pass
     generate_guard_repair.validate_pair, the same kind-validating
     gate the CLI ran per pair; an unvalidated pair fails assembly.
  4. zero holdout overlap — the 30-prompt evaluation holdout must
     contribute ZERO questions to the dataset (Stage 4's paired A/B
     depends on it); any overlap in either source fails assembly,
     matched by normalized question text (case/whitespace-folded).

The A–C rows for the happy paths are the generator's emission shape
(split / question / gold_sql / stratum / disposition); the D fixtures
are real validated pairs from Task 6's generator over the same fixture
certification bundle test_generate_guard_repair.py uses.

Hermetic: the fixture certification YAML compiles into a session tmp
directory (test_ontology_pack.py pattern) over the SEEDED in-memory
warehouse (test_ontology_integration.py pattern, module-scoped —
seeding all 20 tables takes ~3s); no model is loaded, no network runs
(the publish path is a thin huggingface_hub wrapper the CLI gates
behind --publish and the tests never invoke).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NL_QUERY_DIR = REPO_ROOT / "nl_query"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(NL_QUERY_DIR) not in sys.path:
    sys.path.insert(0, str(NL_QUERY_DIR))

from ontology_pack import OntologyPack  # noqa: E402

from training.assemble_dataset import (  # noqa: E402
    A_C_SPLITS,
    MIX_TARGETS,
    MIX_TOLERANCE,
    SPLIT_A,
    SPLIT_B,
    SPLIT_C,
    SPLIT_D,
    AssemblyError,
    assemble_dataset,
    load_holdout_questions,
    mix_bounds,
    write_dataset,
)
from training.generate_guard_repair import (  # noqa: E402
    generate_guard_repair_pairs,
    validate_pair,
)
from training.schema_pruner import load_unified_schema  # noqa: E402
from training.seed_warehouses import seed_all_warehouses  # noqa: E402
from training.trajectory_context import certified_gold, pack_training_context  # noqa: E402

COMPILER_PATH = REPO_ROOT / "scripts" / "compile_ontology.py"

# ── Fixture certification bundle (test_generate_guard_repair.py's pattern) ──

BUNDLE_VERSION = "2026.12.01-assemble-fixture"
FACT_TABLE = "main_core.fact_attendance"
K_MIN = 5

FIXTURE_YAML = f"""\
version: {BUNDLE_VERSION}

datasets:
  - name: {FACT_TABLE}
    alias: att
    grain: student_year
    columns:
      - name: student_id_hash
        type: VARCHAR
        role: key
        pii: hashed
        select_ok: false
      - name: school_id
        type: VARCHAR
        role: key
        select_ok: true
        anchors: [SCH1, SCH2, SCH3, SCH4, SCH5, SCH6]
      - name: academic_year
        type: VARCHAR
        role: dim
        select_ok: true
        anchors: ["2021-2022", "2022-2023", "2023-2024", "2024-2025"]
      - name: days_absent
        type: HUGEINT
        role: measure
        select_ok: true
      - name: absence_rate
        type: DOUBLE
        role: measure
        select_ok: true

metrics:
  - id: metric.attendance_absence_rate
    label: Absence Rate
    synonyms:
      - absence rate
      - absenteeism
    sql_expr: "AVG(absence_rate)"
    required_tables:
      - {FACT_TABLE}
    required_filters:
      - "academic_year = '2023-2024'"
    unit: rate_0_1
    requires_k_suppression: true
"""

CONCEPT_QUESTION = "What is the average absence rate by school in 2023-2024?"

# Guard-clean certified shape: eligibility filter + k-suppression HAVING.
CLEAN_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE academic_year = '2023-2024' "
    "GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 "
    "ORDER BY school_id"
)
# The h28 class: misses the concept's required filter and k-suppression —
# guard-dirty on the matched stratum (certified_gold would repair it).
H28_GOLD = (
    "SELECT school_id, ROUND(AVG(absence_rate), 4) AS avg_absence_rate "
    f"FROM {FACT_TABLE} WHERE school_id = 'SCH1' "
    "GROUP BY school_id ORDER BY school_id"
)

FALLBACK_QUESTION = "What is the capital of France?"
# Guard-dirty if it were matched (restricted column projection); a
# fallback-stratum row carrying it must stay exempt.
FALLBACK_DIRTY_GOLD = f"SELECT student_id_hash FROM {FACT_TABLE}"

UNRELATED_HOLDOUT_QUESTION = "Which school had the most absences overall?"


def _load_compiler():
    """Import scripts/compile_ontology.py by path (not a package member)."""
    spec = importlib.util.spec_from_file_location("compile_ontology", COMPILER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def fixture_bundle(tmp_path_factory):
    """The fixture certification bundle compiled into a session tmp dir —
    JSON artifact + .db sibling (the CLI's --bundle convention)."""
    out_dir = tmp_path_factory.mktemp("assemble_fixture")
    compiler = _load_compiler()
    yaml_path = out_dir / "fixture.yaml"
    yaml_path.write_text(FIXTURE_YAML, encoding="utf-8")
    json_out = out_dir / "fixture.json"
    db_out = out_dir / "fixture.db"
    compiler.compile_bundle(yaml_path, json_out, db_out, version=BUNDLE_VERSION)
    return {"root": out_dir, "json": json_out, "db": db_out}


@pytest.fixture(scope="module")
def pack(fixture_bundle):
    """OntologyPack over the fixture bundle."""
    return OntologyPack(str(fixture_bundle["db"]))


@pytest.fixture(scope="module")
def seeded_conn():
    """The seeded in-memory K-12 warehouse (test_ontology_integration.py
    pattern). Module-scoped: seeding all 20 tables takes ~3s and only
    read-only SELECTs run against it."""
    conn = duckdb.connect(":memory:")
    seed_all_warehouses(conn)
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def matched_ctx(pack):
    """The matched-stratum TrainingContext for the concept question."""
    ctx = pack_training_context(CONCEPT_QUESTION, pack, load_unified_schema())
    assert ctx.stratum == "matched"
    return ctx


@pytest.fixture(scope="module")
def certified(pack, seeded_conn, matched_ctx):
    """A guard-clean certified gold — the D fixtures' source."""
    gold = certified_gold(CONCEPT_QUESTION, CLEAN_GOLD, pack, matched_ctx, seeded_conn)
    assert gold.disposition == "clean"
    return gold


@pytest.fixture(scope="module")
def d_pairs(pack, seeded_conn, matched_ctx, certified):
    """Real validated D-split pairs (Task 6's generator over the fixture
    bundle) — the assembler's D source, in the catalog's kind order."""
    pairs = generate_guard_repair_pairs(CONCEPT_QUESTION, certified, matched_ctx, pack, seeded_conn)
    assert pairs, "fixture gold must support D pairs"
    assert all(validate_pair(pair, pack, seeded_conn) for pair in pairs)
    return pairs


# ── The pinned spec constants and the ±5% bound math ──────────────────────


def test_pinned_mix_constants():
    """The mix constants are the spec's pinned values; D is its own split,
    never an A–C label."""
    assert MIX_TARGETS == {
        "A_golden_two_hop": 2300,
        "B_self_healing": 500,
        "C_multi_turn": 500,
        "D_guard_repair": 630,
    }
    assert MIX_TOLERANCE == 0.05
    assert A_C_SPLITS == ("A_golden_two_hop", "B_self_healing", "C_multi_turn")
    assert SPLIT_D == "D_guard_repair"
    assert SPLIT_D not in A_C_SPLITS


def test_mix_bounds_ceil_floor_math():
    """The inclusive ±5% bounds: ceil on the low side, floor on the high
    side (630's true band is 598.5–661.5, so 599 is the first count
    inside and 661 the last), immune to float representation fuzz."""
    assert mix_bounds(2300) == (2185, 2415)
    assert mix_bounds(500) == (475, 525)
    assert mix_bounds(630) == (599, 661)
    assert mix_bounds(20) == (19, 21)
    assert mix_bounds(2) == (2, 2)


# ── Test-scale helpers ─────────────────────────────────────────────────────


def _ac_row(split, question, gold, stratum, disposition="clean", idx=0):
    """One A–C source row in modal_generate.py's emission shape (the
    fields the assembler's gates read)."""
    return {
        "id": f"{split}_{idx:04d}",
        "split": split,
        "domain": "k12",
        "question": question,
        "gold_sql": gold,
        "stratum": stratum,
        "disposition": disposition,
        "output_columns": ["student_count"],
        "messages": [],
        "text": "",
    }


TINY_TARGETS = {SPLIT_A: 4, SPLIT_B: 2, SPLIT_C: 2, SPLIT_D: 3}
CLEAN_HOLDOUT = {UNRELATED_HOLDOUT_QUESTION.lower()}


def _happy_ac_rows():
    """A–C sources around the tiny targets: A over-supplied (trim to 4,
    the trimmed tail carrying a second matched row), B and C exact —
    every split mixing matched-clean and (guard-dirty-but-exempt)
    fallback rows."""
    return {
        SPLIT_A: [
            _ac_row(SPLIT_A, CONCEPT_QUESTION, CLEAN_GOLD, "matched", idx=0),
            _ac_row(SPLIT_A, FALLBACK_QUESTION, "SELECT 1 AS n", "fallback", idx=1),
            _ac_row(SPLIT_A, "How many rows total?", FALLBACK_DIRTY_GOLD, "fallback", idx=2),
            _ac_row(SPLIT_A, CONCEPT_QUESTION, CLEAN_GOLD, "matched", idx=3),
            _ac_row(SPLIT_A, FALLBACK_QUESTION, "SELECT 2 AS n", "fallback", idx=4),
        ],
        SPLIT_B: [
            _ac_row(SPLIT_B, CONCEPT_QUESTION, CLEAN_GOLD, "matched", idx=0),
            _ac_row(SPLIT_B, FALLBACK_QUESTION, "SELECT 1 AS n", "fallback", idx=1),
        ],
        SPLIT_C: [
            _ac_row(SPLIT_C, FALLBACK_QUESTION, "SELECT 1 AS n", "fallback", idx=0),
            _ac_row(SPLIT_C, CONCEPT_QUESTION, CLEAN_GOLD, "matched", idx=1),
        ],
    }


def _happy_sources(d_pairs):
    a_c = _happy_ac_rows()
    return [row for split in A_C_SPLITS for row in a_c[split]], d_pairs[:4]


# ── Gate 1: mix counts (trim on over-supply, fail on under-supply) ─────────


def test_assemble_selects_and_trims_to_targets(pack, seeded_conn, d_pairs):
    """Over-supply trims to the target in source order; exact-supply
    passes through; the output lands in pinned split blocks (A, then B,
    then C, then D) with the manifest recording every gate."""
    a_c_rows, d_rows = _happy_sources(d_pairs)
    selected, report = assemble_dataset(
        a_c_rows,
        d_rows,
        pack=pack,
        conn=seeded_conn,
        holdout=CLEAN_HOLDOUT,
        targets=TINY_TARGETS,
    )

    counts = {split: sum(1 for row in selected if row["split"] == split) for split in TINY_TARGETS}
    assert counts == {SPLIT_A: 4, SPLIT_B: 2, SPLIT_C: 2, SPLIT_D: 3}
    # the trimmed tail (A row 4) never lands
    assert [row["id"] for row in selected[:4]] == [
        "A_golden_two_hop_0000",
        "A_golden_two_hop_0001",
        "A_golden_two_hop_0002",
        "A_golden_two_hop_0003",
    ]
    # pinned block order across the assembled output
    assert [row["split"] for row in selected] == [SPLIT_A] * 4 + [SPLIT_B] * 2 + [SPLIT_C] * 2 + [
        SPLIT_D
    ] * 3

    assert report["targets"] == TINY_TARGETS
    assert report["total_rows"] == 11
    for split, target in TINY_TARGETS.items():
        entry = report["splits"][split]
        assert entry["selected"] == target
        lo, hi = mix_bounds(target)
        assert entry["bounds"] == [lo, hi]
    assert report["splits"][SPLIT_A]["source_rows"] == 5
    assert report["splits"][SPLIT_D]["source_rows"] == 4

    # the D trim keeps the first three catalog kinds, per-kind reported
    assert report["d_kinds"] == {
        "clause_misplace": 1,
        "missing_k_anonymity_suppression": 1,
        "missing_required_filter": 1,
    }

    # every validation gate ran and is recorded
    validation = report["validation"]
    assert validation["matched_gold_checked"] == 4  # A×2 + B×1 + C×1 selected
    assert validation["fallback_rows_exempt"] == 4  # A×2 + B×1 + C×1 selected
    assert validation["d_pairs_validated"] == 3
    assert validation["holdout_overlap"] == 0
    assert validation["holdout_questions"] == 1

    # the same pool feeds A–C and D, so question overlap across sides is
    # informational, never a gate (the fixture D pairs share the concept
    # question with the selected matched A–C rows)
    assert report["ac_d_question_overlap"] == 1


def test_assemble_rejects_under_supplied_splits(pack, seeded_conn, d_pairs):
    """A split that cannot reach its ±5% lower bound fails the assembly
    with the split, the count, and the bounds in the error."""
    a_c_rows, d_rows = _happy_sources(d_pairs)

    short_b = [row for row in a_c_rows if row["split"] != SPLIT_B] + [
        _ac_row(SPLIT_B, CONCEPT_QUESTION, CLEAN_GOLD, "matched", idx=0)
    ]
    with pytest.raises(AssemblyError, match=r"B_self_healing.*\[2, 2\]"):
        assemble_dataset(
            short_b,
            d_rows,
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )

    with pytest.raises(AssemblyError, match=r"D_guard_repair.*\[3, 3\]"):
        assemble_dataset(
            a_c_rows,
            d_pairs[:2],
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )


def test_assemble_rejects_malformed_rows(pack, seeded_conn, d_pairs):
    """Structural failures fail loud: an unknown A–C split label, a bad
    stratum, and a D row that is not the D split."""
    a_c_rows, d_rows = _happy_sources(d_pairs)

    unknown_split = [dict(a_c_rows[0], split="E_unknown"), *a_c_rows[1:]]
    with pytest.raises(AssemblyError, match="unknown split"):
        assemble_dataset(
            unknown_split,
            d_rows,
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )

    bad_stratum = list(a_c_rows)
    bad_stratum[0] = dict(bad_stratum[0], stratum="matchedish")
    with pytest.raises(AssemblyError, match="stratum"):
        assemble_dataset(
            bad_stratum,
            d_rows,
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )

    mislabeled_d = [dict(d_pairs[0], split="B_self_healing")]
    with pytest.raises(AssemblyError, match="D source row 0"):
        assemble_dataset(
            a_c_rows,
            mislabeled_d,
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )


# ── Gate 2: matched-stratum golds are guard-clean (fallback exempt) ────────


def test_assemble_rejects_guard_dirty_matched_gold(pack, seeded_conn, d_pairs):
    """A matched-stratum row whose gold trips the pre-tool guard fails
    the assembly — named by split, id, question, and the violation
    kinds (the h28 class: missing eligibility filter + k-suppression)."""
    a_c_rows, d_rows = _happy_sources(d_pairs)
    dirty = _ac_row(SPLIT_A, CONCEPT_QUESTION, H28_GOLD, "matched", idx=0)

    with pytest.raises(AssemblyError) as excinfo:
        assemble_dataset(
            [dirty, *a_c_rows[1:]],
            d_rows,
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )
    message = str(excinfo.value)
    assert SPLIT_A in message
    assert CONCEPT_QUESTION in message
    assert "missing_required_filter" in message
    assert "missing_k_anonymity_suppression" in message


def test_assemble_exempts_fallback_stratum_golds(pack, seeded_conn, d_pairs):
    """The same guard-dirty SQL on a FALLBACK-stratum row assembles
    cleanly — the certified rule's own exemption (no concept matched,
    so no certified demands; the inference guard runs against the BM25
    allowlist, not the bundle)."""
    a_c_rows, d_rows = _happy_sources(d_pairs)
    fallback_dirty = _ac_row(
        SPLIT_A, "Show me the raw table.", FALLBACK_DIRTY_GOLD, "fallback", idx=0
    )

    selected, report = assemble_dataset(
        [fallback_dirty, *a_c_rows[1:]],
        d_rows,
        pack=pack,
        conn=seeded_conn,
        holdout=CLEAN_HOLDOUT,
        targets=TINY_TARGETS,
    )
    assert report["validation"]["fallback_rows_exempt"] >= 1
    # the raw D pairs carry no id — the id check scopes to the A–C rows
    assert fallback_dirty["id"] in {row["id"] for row in selected if row["split"] == SPLIT_A}


# ── Gate 3: every selected D pair is kind-validated ────────────────────────


def test_assemble_rejects_unvalidated_d_pair(pack, seeded_conn, d_pairs):
    """A D pair that fails validate_pair — a violating turn that never
    trips its kind, or a kind outside the catalog — fails assembly."""
    a_c_rows, d_rows = _happy_sources(d_pairs)

    no_trip = [dict(d_pairs[0]), *d_pairs[1:4]]
    no_trip[0]["messages"] = list(no_trip[0]["messages"])
    no_trip[0]["messages"][2] = dict(no_trip[0]["messages"][4])  # gold in the masked turn
    with pytest.raises(AssemblyError, match="kind-validation"):
        assemble_dataset(
            a_c_rows,
            no_trip,
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )

    bogus_kind = [dict(d_pairs[0], kind="not_a_real_kind"), *d_pairs[1:4]]
    with pytest.raises(AssemblyError, match="not_a_real_kind"):
        assemble_dataset(
            a_c_rows,
            bogus_kind,
            pack=pack,
            conn=seeded_conn,
            holdout=CLEAN_HOLDOUT,
            targets=TINY_TARGETS,
        )


# ── Gate 4: zero evaluation-holdout overlap ───────────────────────────────


def test_assemble_asserts_zero_holdout_overlap(pack, seeded_conn, d_pairs):
    """Any holdout question in either source — matched by normalized
    text, in either direction of the trim — fails the assembly with the
    overlap count and the offending question named."""
    a_c_rows, d_rows = _happy_sources(d_pairs)

    leaky_holdout = {CONCEPT_QUESTION.lower()}
    # the concept question rides 4 selected A–C rows + all 4 D pairs
    with pytest.raises(AssemblyError, match=r"overlap: 8 source rows"):
        assemble_dataset(
            a_c_rows,
            d_rows,
            pack=pack,
            conn=seeded_conn,
            holdout=leaky_holdout,
            targets=TINY_TARGETS,
        )

    # a D row carrying the holdout question (case/whitespace-variant) —
    # the overlap gate fires even for rows that would also fail
    # kind-validation, and before them.
    import copy as _copy

    leaky_pair = _copy.deepcopy(d_pairs[0])
    leaky_pair["question"] = f"  {CONCEPT_QUESTION.upper()} "
    with pytest.raises(AssemblyError, match="holdout"):
        assemble_dataset(
            a_c_rows,
            [leaky_pair, *d_pairs[1:4]],
            pack=pack,
            conn=seeded_conn,
            holdout=leaky_holdout,
            targets=TINY_TARGETS,
        )


def test_load_holdout_questions_normalizes_text(tmp_path):
    """The holdout loader folds case and edge whitespace — the same
    normalization the generator's own exclusion applies (internal
    whitespace runs are preserved: parity with its strip+lower match)."""
    holdout = tmp_path / "holdout.jsonl"
    holdout.write_text(
        json.dumps({"id": "h01", "question": "  What is the Average Absence rate? "})
        + "\n\n"
        + json.dumps({"id": "h02", "question": "Second question"})
        + "\n",
        encoding="utf-8",
    )
    loaded = load_holdout_questions([holdout])
    assert loaded == {"what is the average absence rate?", "second question"}


# ── The output artifact + manifest ────────────────────────────────────────


def test_write_dataset_records_sha256(tmp_path, pack, seeded_conn, d_pairs):
    """The assembled JSONL is written in the pinned block order and the
    write records the sha256 of the exact bytes on disk."""
    a_c_rows, d_rows = _happy_sources(d_pairs)
    selected, report = assemble_dataset(
        a_c_rows,
        d_rows,
        pack=pack,
        conn=seeded_conn,
        holdout=CLEAN_HOLDOUT,
        targets=TINY_TARGETS,
    )
    out_path = tmp_path / "assembled" / "train.jsonl"
    info = write_dataset(selected, out_path)

    assert info["rows"] == 11
    assert info["path"] == str(out_path)
    assert info["sha256"] == hashlib.sha256(out_path.read_bytes()).hexdigest()
    assert info["bytes"] == out_path.stat().st_size

    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 11
    rows = [json.loads(line) for line in lines]
    assert [row["split"] for row in rows] == [SPLIT_A] * 4 + [SPLIT_B] * 2 + [SPLIT_C] * 2 + [
        SPLIT_D
    ] * 3
    assert rows[0]["id"] == "A_golden_two_hop_0000"


def test_cli_end_to_end_on_fixture_bundle(tmp_path, fixture_bundle, d_pairs, monkeypatch):
    """The CLI wires the gates end-to-end: sources in, assembled JSONL +
    manifest out, the validation results and sha256 recorded; the mix
    constants stay the pinned spec unless scaled for the fixture."""
    a_c_rows, _ = _happy_sources(d_pairs)
    a_c_path = tmp_path / "a_c.jsonl"
    a_c_path.write_text("".join(json.dumps(row) + "\n" for row in a_c_rows), encoding="utf-8")
    d_path = tmp_path / "d.jsonl"
    d_path.write_text("".join(json.dumps(pair) + "\n" for pair in d_pairs[:4]), encoding="utf-8")
    holdout_path = tmp_path / "holdout.jsonl"
    holdout_path.write_text(
        json.dumps({"question": UNRELATED_HOLDOUT_QUESTION}) + "\n", encoding="utf-8"
    )
    out_path = tmp_path / "train.jsonl"
    manifest_path = tmp_path / "manifest.json"

    import training.assemble_dataset as assemble_module

    monkeypatch.setattr(assemble_module, "MIX_TARGETS", dict(TINY_TARGETS))
    manifest = assemble_module.main(
        [
            "--a-c",
            str(a_c_path),
            "--d",
            str(d_path),
            "--bundle",
            str(fixture_bundle["json"]),
            "--holdout",
            str(holdout_path),
            "--output",
            str(out_path),
            "--manifest",
            str(manifest_path),
        ]
    )

    assert manifest["total_rows"] == 11
    assert manifest["splits"][SPLIT_A]["selected"] == 4
    assert manifest["validation"]["holdout_overlap"] == 0
    assert manifest["validation"]["d_pairs_validated"] == 3
    assert manifest["output"]["rows"] == 11
    assert manifest["output"]["sha256"] == hashlib.sha256(out_path.read_bytes()).hexdigest()
    assert "publish" not in manifest  # never published from a test

    written = manifest_path.read_text(encoding="utf-8")
    assert json.loads(written)["output"]["sha256"] == manifest["output"]["sha256"]


# ── The --targets CLI flag (final review: the ruled mix must be reproducible) ─


RULED_MIX_SPEC = "A=1431,B=525,C=525,D=630"
RULED_MIX = {SPLIT_A: 1431, SPLIT_B: 525, SPLIT_C: 525, SPLIT_D: 630}


def test_parse_targets_accepts_the_ruled_mix():
    """The ruled-and-published mix parses into exactly the shape
    assemble_dataset accepts — the flag's whole point: the committed CLI
    can reproduce the published 3,111-row artifact's mix instead of the
    aspirational A'2300 the supply wall made unreachable. The four-value
    form keeps the ±5% bounds enforcement: every ruled target carries
    its own inclusive band."""
    from training.assemble_dataset import parse_targets

    parsed = parse_targets(RULED_MIX_SPEC)
    assert parsed == RULED_MIX
    assert sum(parsed.values()) == 3111
    assert [mix_bounds(parsed[split]) for split in (SPLIT_A, SPLIT_B, SPLIT_C, SPLIT_D)] == [
        (1360, 1502),
        (499, 551),
        (499, 551),
        (599, 661),
    ]


@pytest.mark.parametrize(
    "spec, complaint",
    [
        ("A=1431,B=525,C=525", "missing"),  # all four keys are required
        ("A=1431,B=525,C=525,D=630,E=99", "unknown"),
        ("A=1431,B=525,C=525,D=630,D=9", "duplicate"),
        ("A=1431,B=525,C=525,D=many", "integer"),
        ("A=0,B=525,C=525,D=630", "positive"),
        ("A:1431,B:525,C:525,D:630", "KEY=COUNT"),
    ],
)
def test_parse_targets_rejects_malformed_specs(spec, complaint):
    """Malformed --targets values fail loudly at validation — never
    reaching the assembler as a silently wrong mix."""
    from training.assemble_dataset import parse_targets

    with pytest.raises(ValueError, match=complaint):
        parse_targets(spec)


def test_cli_targets_flag_drives_assembly_and_bounds(
    tmp_path, fixture_bundle, d_pairs, monkeypatch, capsys
):
    """--targets flows through parse_targets into assemble_dataset: the
    manifest records THOSE targets and bounds (not the pinned
    constants), and the ±5% gate runs against them. Malformed specs exit
    at argument parsing with a usage error."""
    import training.assemble_dataset as assemble_module

    a_c_rows, d_rows = _happy_sources(d_pairs)
    a_c_path = tmp_path / "a_c.jsonl"
    a_c_path.write_text("".join(json.dumps(row) + "\n" for row in a_c_rows), encoding="utf-8")
    d_path = tmp_path / "d.jsonl"
    d_path.write_text("".join(json.dumps(pair) + "\n" for pair in d_rows[:4]), encoding="utf-8")
    holdout_path = tmp_path / "holdout.jsonl"
    holdout_path.write_text(json.dumps({"question": UNRELATED_HOLDOUT_QUESTION}) + "\n")

    def _run(targets_spec):
        return assemble_module.main(
            [
                "--a-c",
                str(a_c_path),
                "--d",
                str(d_path),
                "--bundle",
                str(fixture_bundle["json"]),
                "--holdout",
                str(holdout_path),
                "--output",
                str(tmp_path / "out.jsonl"),
                "--manifest",
                str(tmp_path / "out.manifest.json"),
                "--targets",
                targets_spec,
            ]
        )

    # the pinned constants stay the documented default (untouched);
    # the flag overrides them end-to-end
    tiny_spec = "A=4,B=2,C=2,D=3"
    tiny = {SPLIT_A: 4, SPLIT_B: 2, SPLIT_C: 2, SPLIT_D: 3}
    manifest = _run(tiny_spec)
    assert manifest["targets"] == tiny
    assert manifest["total_rows"] == 11
    for split, target in tiny.items():
        entry = manifest["splits"][split]
        assert entry["selected"] == target
        lo, hi = mix_bounds(target)
        assert entry["bounds"] == [lo, hi]

    # a malformed spec never reaches the assembler: usage error at parse
    with pytest.raises(SystemExit) as excinfo:
        _run("A=4,B=2")
    assert excinfo.value.code == 2
    assert "--targets" in capsys.readouterr().err


def test_cli_ruled_targets_pass_the_mix_gate(tmp_path, fixture_bundle, d_pairs):
    """The committed CLI reproduces the published artifact's ruled mix:
    --targets A=1431,B=525,C=525,D=630 assembles the 3,111 rows with
    every gate green — the ±5% bounds enforced against the ruled
    targets, the D gate re-validating all 630 selected pairs (real
    fixture pairs, repeated to supply), the holdout gate clean."""
    import copy as _copy

    import training.assemble_dataset as assemble_module

    def _fallback_rows(split, count):
        return [
            _ac_row(
                split,
                f"Ruled-mix synthetic {split} question {i:04d}",
                "SELECT 1 AS n",
                "fallback",
                idx=i,
            )
            for i in range(count)
        ]

    a_c_rows = (
        _fallback_rows(SPLIT_A, 1431) + _fallback_rows(SPLIT_B, 525) + _fallback_rows(SPLIT_C, 525)
    )
    d_rows = [_copy.deepcopy(d_pairs[i % len(d_pairs)]) for i in range(630)]
    a_c_path = tmp_path / "a_c.jsonl"
    a_c_path.write_text("".join(json.dumps(row) + "\n" for row in a_c_rows), encoding="utf-8")
    d_path = tmp_path / "d.jsonl"
    d_path.write_text("".join(json.dumps(pair) + "\n" for pair in d_rows), encoding="utf-8")
    holdout_path = tmp_path / "holdout.jsonl"
    holdout_path.write_text(json.dumps({"question": UNRELATED_HOLDOUT_QUESTION}) + "\n")

    manifest = assemble_module.main(
        [
            "--a-c",
            str(a_c_path),
            "--d",
            str(d_path),
            "--bundle",
            str(fixture_bundle["json"]),
            "--holdout",
            str(holdout_path),
            "--output",
            str(tmp_path / "ruled.jsonl"),
            "--manifest",
            str(tmp_path / "ruled.manifest.json"),
            "--targets",
            RULED_MIX_SPEC,
        ]
    )

    assert manifest["targets"] == RULED_MIX
    assert manifest["total_rows"] == 3111
    for split, target in RULED_MIX.items():
        entry = manifest["splits"][split]
        assert entry["selected"] == target, split
        lo, hi = mix_bounds(target)
        assert entry["bounds"] == [lo, hi], split
    validation = manifest["validation"]
    assert validation["holdout_overlap"] == 0
    assert validation["d_pairs_validated"] == 630
    assert validation["fallback_rows_exempt"] == 2481  # all synthetic A–C rows
    assert validation["matched_gold_checked"] == 0
