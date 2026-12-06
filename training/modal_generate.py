"""
modal_generate.py — Multi-Turn Two-Hop K-12 Education Trajectory Synthesis & Validation Pipeline.

Synthesizes and validates 3,000 execution-verified multi-turn Two-Hop trajectories
for `LiquidAI/LFM3-1.7B` across our 20-table K-12 Education Analytics Warehouse
(`main_core`, `main_analytics`, `main_staging` — Aeries SIS + California Dept. of Education):

  - Split A (70% / 2,100 trajectories): Golden 2-Hop
      System (packed context: the packer's certified card on a concept
      match, the BM25-pruned DDL on a no-concept-match fallback)
      -> User
      -> Assistant Hop 1 (`execute_duckdb_query`)
      -> Tool (`duckdb_result_summary` from populated K-12 DuckDB warehouse)
      -> Assistant Hop 2 (`render_workspace_ui` validated against exact output columns)

  - Split B (15% / 450 trajectories): Self-Healing SQL Recovery
      System (packed context, stratum recorded)
      -> User
      -> Assistant Turn 1 (perturbed SQL with realistic K-12 column/table mistake)
      -> Tool (`duckdb_execution_error` with real DuckDB `BinderError` + `Candidate bindings`)
      -> Assistant Turn 1b (corrected `execute_duckdb_query`)
      -> Tool (`duckdb_result_summary`)
      -> Assistant Turn 2 (`render_workspace_ui`)

  - Split C (15% / 450 trajectories): Conversational Multi-Turn Refinement
      Full Golden 2-Hop Turn 1
      -> User Turn 2 (follow-up filter, subgroup breakdown, year comparison, or top-N refinement)
      -> Assistant Turn 2 Hop 1 (`execute_duckdb_query` with refined SQL)
      -> Tool (`duckdb_result_summary`)
      -> Assistant Turn 2 Hop 2 (`render_workspace_ui`)

Every A–C system block is the packed context the model sees at inference
(`training/trajectory_context.pack_training_context`): a concept-matching
question trains on the packer's certified card, a no-concept-match on the
BM25-pruned DDL the two-hop loop builds — never the gold-peeking
distractor variant. The certified-shape gold rule runs at pool
composition: each matched question's faithful gold is certified against
its own packed context (`certified_gold`) — a clean gold emits as-is, a
repaired gold carries the REPAIRED SQL with the result summary
recomputed from its real execution (Split B's perturbation and Split
C's follow-up derive from the repaired gold), and a gold that cannot
certify re-stratifies to the fallback path on its faithful gold. Each
emitted trajectory's metadata carries its `stratum` and `disposition`,
and the question pool composes to `MATCHED_FRACTION` (~2/3 matched,
mirroring the two-hop holdout's composition, counted AFTER
re-stratification). The compiled ontology bundle ships in the Modal
image (the `schema/` mount); a missing bundle fails fast rather than
silently emitting bare-DDL contexts for matched questions.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from pathlib import Path
from typing import Any

import duckdb
import modal

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# `modal run` mounts the entry script flat at /root/<basename>, where the
# __file__-derived root carries no training/ package — fall back to
# /root/project (the image mounts the repo itself there) so in-container
# hydration imports this module from the location its own math expects.
if not (PROJECT_ROOT / "training").is_dir():
    PROJECT_ROOT = Path("/root/project")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(PROJECT_ROOT / "nl_query") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "nl_query"))

from ontology_pack import OntologyPack  # noqa: E402

from training.gbnf_compiler import validate_hop1_call, validate_hop2_call  # noqa: E402
from training.schema_pruner import (  # noqa: E402
    format_pruned_ddl,
    load_unified_schema,
    select_top_k_tables,
)
from training.seed_warehouses import (  # noqa: E402
    RACES,
    REPORTING_CATEGORIES,
    SCHOOLS,
    seed_all_warehouses,
)
from training.trajectory_context import (  # noqa: E402
    DISPOSITION_CLEAN,
    DISPOSITION_REPAIRED,
    DISPOSITION_RESTRATIFIED,
    STRATUM_FALLBACK,
    STRATUM_MATCHED,
    TrainingContext,
    certified_gold,
    pack_training_context,
)

MODAL_VOLUME_NAME = "lfed-training-data"
REMOTE_JSONL_NAME = "lfm3_two_hop_3k.jsonl"

# The compiled ontology bundle the packed contexts load from — the JSON
# artifact path; the SQLite pack opens its .db sibling (the same
# derivation eval.py's --ontology-bundle uses).
DEFAULT_ONTOLOGY_BUNDLE = PROJECT_ROOT / "schema" / "ontology_bundle.json"

# The question-pool composition: route ~2/3 of admitted questions to the
# matched stratum, mirroring the two-hop holdout's matched/fallback mix.
MATCHED_FRACTION = 2 / 3

# The BM25 pruner width the inference loop's two-hop turn runs with
# (generate_two_hop_turn's k_tables default) — context parity.
K_TABLES = 5

app = modal.App("lfed-two-hop-datagen")
volume = modal.Volume.from_name(MODAL_VOLUME_NAME, create_if_missing=True)

datagen_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "duckdb>=1.1.0",
        "pandas>=2.2.0",
        "numpy>=1.26.0",
        "huggingface_hub>=0.28.0",
        "datasets>=3.2.0",
        # the certified-shape gold rule runs at pool composition now:
        # trajectory_context -> ontology_guards -> sqlglot (Task 4/7).
        "sqlglot>=29",
    )
    .add_local_dir(
        str(PROJECT_ROOT / "training"),
        remote_path="/root/project/training",
        ignore=["*.jsonl", "__pycache__", "*.pyc"],
    )
    .add_local_dir(
        str(PROJECT_ROOT / "nl_query"),
        remote_path="/root/project/nl_query",
        ignore=["*.jsonl", "__pycache__", "*.pyc", ".coverage"],
    )
    .add_local_dir(
        str(PROJECT_ROOT / "schema"),
        remote_path="/root/project/schema",
        # No *.json/*.db ignores: the compiled bundle and its .db sibling
        # must both ship so the --ontology-bundle default resolves
        # in-container (PROJECT_ROOT = /root/project).
        ignore=["__pycache__", "*.pyc"],
    )
)


# ── Candidate SQL Sanitizer (Blocks Staging, Style-B Codes, NULL school_id, Spurious LIMIT 10) ──

_BLOCKED_STAGING_RE = re.compile(
    r"\b(?:main_staging\.|stg_cde__|stg_aeries__)",
    re.IGNORECASE,
)
_STYLE_B_CODE_RE = re.compile(
    r"'(?:EL|HOM|SWD|FOS|SED|ALL)'",
    re.IGNORECASE,
)
_NON_MART_SCHOOL_ID_TABLE_RE = re.compile(
    r"\b(?:dim_schools|dim_students|dim_student_demographics|fact_attendance|"
    r"fact_academic_records|fact_discipline|fact_enrollment|school_summary)\b",
    re.IGNORECASE,
)
_TRAILING_LIMIT_10_RE = re.compile(r"\s+LIMIT\s+10\s*$", re.IGNORECASE)
_TOP_N_QUESTION_CUE_RE = re.compile(
    r"\b(?:top|highest|lowest|most|least|first|bottom|limit|fewest|"
    r"largest|smallest|worst|best|rank|ranking|leading|10|ten)\b",
    re.IGNORECASE,
)
_SED_QUESTION_RE = re.compile(
    r"socioeconomic|economically\s+disadvantaged",
    re.IGNORECASE,
)
_EL_QUESTION_RE = re.compile(r"english\s+learner|\bell\b", re.IGNORECASE)


def sanitize_k12_candidate(question: str, sql: str) -> str | None:
    """Reject poisoned K-12 candidate SQL and strip unprompted LIMIT 10 clauses.

    Drops:
      1. Blocked ``main_staging.*`` / ``stg_cde__*`` / ``stg_aeries__*`` references.
      2. Queries referencing ``school_id`` on ``mart_cde_school_accountability``
         without joining a SIS table (``school_id`` is NULL on CDE-only rows).
      3. Wrong CDE Style-B ``reporting_category`` codes (``'EL'``, ``'HOM'``,
         ``'SWD'``, ``'FOS'``, ``'SED'``, ``'ALL'``).
      4. Legacy inverted ``'SE'`` = Socioeconomically Disadvantaged pairs
         (real CDE Style-A ``'SE'`` = English Learners, ``'SS'`` = SED).
    Normalizes:
      5. Strips trailing ``LIMIT 10`` when the question carries no top-N/limit cue.
    """
    cleaned = sql.strip().rstrip(";")
    if not cleaned:
        return None
    if _BLOCKED_STAGING_RE.search(cleaned):
        return None
    lowered = cleaned.lower()
    if (
        "mart_cde_school_accountability" in lowered
        and not _NON_MART_SCHOOL_ID_TABLE_RE.search(cleaned)
        and re.search(r"\bschool_id\b", cleaned, re.IGNORECASE)
    ):
        return None
    if "reporting_category" in lowered:
        if _STYLE_B_CODE_RE.search(cleaned):
            return None
        if (
            "'SE'" in cleaned
            and _SED_QUESTION_RE.search(question)
            and not _EL_QUESTION_RE.search(question)
        ):
            return None
    if _TRAILING_LIMIT_10_RE.search(cleaned) and not _TOP_N_QUESTION_CUE_RE.search(question):
        cleaned = _TRAILING_LIMIT_10_RE.sub("", cleaned).rstrip()
    return cleaned


# ── Diverse K-12 Education Multi-Table Query Generator ─────────────────


def generate_extra_k12_pairs() -> list[dict[str, str]]:
    """Generate diverse, realistic K-12 Education NL->SQL pairs across curated
    analytics marts (`mart_cde_school_accountability`, `v_chronic_absenteeism_risk`,
    `v_equity_outcomes_by_demographics`, `equity_by_race`, `school_summary`) and
    `main_core` student/fact tables using verified CDE Style-A codes.
    """
    pairs: list[dict[str, str]] = []

    aeries_years = ["2021-2022", "2022-2023", "2023-2024", "2024-2025"]
    cde_years = ["2020-21", "2021-22", "2022-23", "2023-24", "2024-25"]

    # 1. v_chronic_absenteeism_risk & v_equity_outcomes_by_demographics
    for yr in aeries_years:
        pairs.extend(
            [
                {
                    "question": f"Show student counts and average chronic absenteeism risk scores by risk level in {yr}.",
                    "sql": f"SELECT risk_level, COUNT(*) AS student_count, ROUND(AVG(chronic_absenteeism_risk_score), 2) AS avg_risk_score FROM main_analytics.v_chronic_absenteeism_risk WHERE academic_year = '{yr}' GROUP BY risk_level ORDER BY avg_risk_score DESC",
                    "domain": "k12",
                },
                {
                    "question": f"How does the 30-day attendance rate compare across 90-day attendance trends in {yr}?",
                    "sql": f"SELECT attendance_trend_90d, COUNT(*) AS student_count, ROUND(AVG(attendance_rate_30d), 4) AS avg_30d_attendance, ROUND(AVG(chronic_absenteeism_risk_score), 2) AS avg_risk_score FROM main_analytics.v_chronic_absenteeism_risk WHERE academic_year = '{yr}' GROUP BY attendance_trend_90d ORDER BY avg_risk_score DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Break down chronic absenteeism risk score and 30-day unexcused absence rate by school in {yr}.",
                    "sql": f"SELECT school_id, COUNT(*) AS student_count, ROUND(AVG(chronic_absenteeism_risk_score), 2) AS avg_risk_score, ROUND(AVG(unexcused_absence_rate_30d), 4) AS avg_unexcused_rate FROM main_analytics.v_chronic_absenteeism_risk WHERE academic_year = '{yr}' GROUP BY school_id ORDER BY avg_risk_score DESC",
                    "domain": "k12",
                },
                {
                    "question": f"For economically disadvantaged students in {yr}, what is the average chronic absenteeism risk score by race/ethnicity?",
                    "sql": f"SELECT race_ethnicity, COUNT(*) AS student_count, ROUND(AVG(chronic_absenteeism_risk_score), 2) AS avg_risk_score FROM main_analytics.v_chronic_absenteeism_risk WHERE academic_year = '{yr}' AND economically_disadvantaged = TRUE GROUP BY race_ethnicity ORDER BY avg_risk_score DESC",
                    "domain": "k12",
                },
            ]
        )

    for race, _, _ in RACES:
        pairs.extend(
            [
                {
                    "question": f"Show equity outcomes (good attendance percentage, no-discipline percentage, and average GPA) for {race} students by English Learner status.",
                    "sql": f"SELECT race_ethnicity, english_learner, cohort_size, pct_good_attendance, pct_no_discipline, avg_gpa FROM main_analytics.v_equity_outcomes_by_demographics WHERE race_ethnicity = '{race}' ORDER BY english_learner DESC",
                    "domain": "k12",
                },
                {
                    "question": f"What are the student count, special education count, FRL count, and average GPA for {race} students in equity_by_race?",
                    "sql": f"SELECT primary_race, student_count, special_ed_count, frl_count, ell_count, avg_attendance_rate, avg_gpa, pct_suspended FROM main_analytics.equity_by_race WHERE primary_race = '{race}'",
                    "domain": "k12",
                },
            ]
        )

    # 2. school_summary + dim_schools joins
    for sid, sname, _, _dname, _, _county, _, _ in SCHOOLS:
        pairs.extend(
            [
                {
                    "question": f"Show key summary metrics (student count, FRL %, ELL %, average GPA, and high-risk %) for {sname} ({sid}).",
                    "sql": f"SELECT d.school_name, d.cde_district_name, s.student_count, s.pct_frl, s.pct_ell, s.avg_attendance_rate, s.avg_gpa, s.pct_high_risk FROM main_analytics.school_summary s JOIN main_core.dim_schools d ON s.school_id = d.school_id WHERE s.school_id = '{sid}'",
                    "domain": "k12",
                },
                {
                    "question": f"Compare average GPA and attendance rate by grade level at {sname} ({sid}) in 2023-2024.",
                    "sql": f"SELECT st.grade_level, COUNT(DISTINCT st.student_id_hash) AS student_count, ROUND(AVG(a.attendance_rate), 4) AS avg_attendance_rate, ROUND(AVG(ar.gpa_points), 2) AS avg_gpa FROM main_core.dim_students st JOIN main_core.fact_attendance a ON st.student_id_hash = a.student_id_hash AND st.academic_year = a.academic_year JOIN main_core.fact_academic_records ar ON st.student_id_hash = ar.student_id_hash AND st.academic_year = ar.school_year WHERE st.school_id = '{sid}' AND st.academic_year = '2023-2024' GROUP BY st.grade_level ORDER BY st.grade_level ASC",
                    "domain": "k12",
                },
            ]
        )

    # 3. CDE Accountability Mart across all 12 Style-A subgroups and years
    for cde_yr in cde_years:
        for rc_code, rc_label, _, _, _ in REPORTING_CATEGORIES:
            pairs.extend(
                [
                    {
                        "question": f"Compare chronic absenteeism rate, suspension rate, and SBAC proficiency for {rc_label} ({rc_code}) across schools in {cde_yr}.",
                        "sql": f"SELECT school_name, district_name, ca_chronic_absent_rate_pct, su_suspension_rate_pct, sbac_pct_standard_met_above FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND reporting_category = '{rc_code}' AND aggregate_level = 'S' ORDER BY ca_chronic_absent_rate_pct DESC",
                        "domain": "k12",
                    },
                    {
                        "question": f"Show CAASPP mean scale score and percentage meeting or exceeding standard for {rc_label} ({rc_code}) in {cde_yr}.",
                        "sql": f"SELECT cds_code, reporting_category_label, sbac_students_tested, sbac_mean_scale_score, sbac_pct_standard_met_above, sbac_pct_standard_not_met FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND reporting_category = '{rc_code}' AND aggregate_level = 'S' ORDER BY sbac_mean_scale_score DESC",
                        "domain": "k12",
                    },
                ]
            )

        pairs.extend(
            [
                {
                    "question": f"Show total expulsions and expulsion rate by school in {cde_yr}.",
                    "sql": f"SELECT school_name, district_name, en_cumulative_enrollment, ex_total_expulsions, ex_expulsion_rate_pct FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' ORDER BY ex_total_expulsions DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Show physical and mechanical restraint counts by school and county in {cde_yr}.",
                    "sql": f"SELECT school_name, county_name, rs_physical_restraints, rs_mechanical_restraints, rs_seclusions FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' ORDER BY rs_physical_restraints DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Which schools had at least one physical restraint reported in {cde_yr}?",
                    "sql": f"SELECT school_name, district_name, county_name, rs_physical_restraints, rs_seclusions FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' AND rs_physical_restraints > 0 ORDER BY rs_physical_restraints DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Compare free meal count and FRPM eligibility percentage across schools in {cde_yr}.",
                    "sql": f"SELECT school_name, district_name, frpm_enrollment_k12, frpm_free_count_k12, frpm_free_pct_k12, frpm_reduced_pct_k12 FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND reporting_category = 'TA' AND aggregate_level = 'S' ORDER BY frpm_free_pct_k12 DESC",
                    "domain": "k12",
                },
                {
                    "question": f"What is the county-level average suspension rate and total suspensions across schools in {cde_yr}?",
                    "sql": f"SELECT county_name, COUNT(DISTINCT cds_code) AS school_count, SUM(su_total_suspensions) AS total_suspensions, ROUND(AVG(su_suspension_rate_pct), 2) AS avg_suspension_rate FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' GROUP BY county_name ORDER BY avg_suspension_rate DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Show average chronic absenteeism rate and total chronically absent students by district in {cde_yr}.",
                    "sql": f"SELECT district_name, SUM(ca_chronic_absent_count) AS total_chronic_absent, ROUND(AVG(ca_chronic_absent_rate_pct), 2) AS avg_chronic_absent_rate FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' AND is_suppressed = FALSE GROUP BY district_name ORDER BY avg_chronic_absent_rate DESC",
                    "domain": "k12",
                },
                {
                    "question": f"List schools with non-suppressed chronic absenteeism rates and enrollment in {cde_yr}.",
                    "sql": f"SELECT school_name, district_name, ca_eligible_enrollment, ca_chronic_absent_count, ca_chronic_absent_rate_pct FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' AND is_suppressed = FALSE AND ca_chronic_absent_rate_pct IS NOT NULL ORDER BY ca_chronic_absent_rate_pct DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Which schools recorded zero total suspensions for all students in {cde_yr}?",
                    "sql": f"SELECT school_name, district_name, en_cumulative_enrollment, su_total_suspensions FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' AND su_total_suspensions = 0 ORDER BY school_name ASC",
                    "domain": "k12",
                },
                {
                    "question": f"Show homeless student counts and average doubled-up and unsheltered percentages by county in {cde_yr}.",
                    "sql": f"SELECT county_name, SUM(hs_homeless_count) AS total_homeless, ROUND(AVG(hs_doubled_up_pct), 2) AS avg_doubled_up_pct, ROUND(AVG(hs_unsheltered_pct), 2) AS avg_unsheltered_pct FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' GROUP BY county_name ORDER BY total_homeless DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Rank the top 3 schools per county by suspension rate in {cde_yr}.",
                    "sql": f"WITH ranked AS (SELECT county_name, school_name, su_suspension_rate_pct, ROW_NUMBER() OVER (PARTITION BY county_name ORDER BY su_suspension_rate_pct DESC, school_name ASC) AS rn FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '{cde_yr}' AND aggregate_level = 'S' AND reporting_category = 'TA' AND su_suspension_rate_pct IS NOT NULL) SELECT county_name, school_name, su_suspension_rate_pct FROM ranked WHERE rn <= 3 ORDER BY county_name ASC, rn ASC",
                    "domain": "k12",
                },
            ]
        )

    # 4. Multi-year Style-A subgroup trends on mart_cde_school_accountability
    subgroup_pairs = [
        ("SE", "SD", "English Learners", "Students with Disabilities"),
        ("SS", "SH", "Socioeconomically Disadvantaged", "Homeless"),
        ("SF", "SH", "Foster", "Homeless"),
        ("RH", "RW", "Hispanic or Latino", "White"),
        ("RB", "RA", "African American", "Asian"),
        ("GM", "GF", "Male", "Female"),
        ("SE", "TA", "English Learners", "All Students"),
        ("SS", "TA", "Socioeconomically Disadvantaged", "All Students"),
    ]
    for c1, c2, l1, l2 in subgroup_pairs:
        pairs.extend(
            [
                {
                    "question": f"Compare average suspension rates across academic years for {l1} versus {l2} students.",
                    "sql": f"SELECT academic_year, reporting_category_label, ROUND(AVG(su_suspension_rate_pct), 2) AS avg_suspension_rate FROM main_analytics.mart_cde_school_accountability WHERE reporting_category IN ('{c1}', '{c2}') AND aggregate_level = 'S' GROUP BY academic_year, reporting_category_label ORDER BY academic_year ASC, reporting_category_label ASC",
                    "domain": "k12",
                },
                {
                    "question": f"Track average SBAC proficiency percentage across academic years for {l1} compared to {l2} students.",
                    "sql": f"SELECT academic_year, reporting_category_label, ROUND(AVG(sbac_pct_standard_met_above), 2) AS avg_sbac_proficiency FROM main_analytics.mart_cde_school_accountability WHERE reporting_category IN ('{c1}', '{c2}') AND aggregate_level = 'S' GROUP BY academic_year, reporting_category_label ORDER BY academic_year ASC, reporting_category_label ASC",
                    "domain": "k12",
                },
                {
                    "question": f"How has average chronic absenteeism changed by year for {l1} vs {l2} across schools?",
                    "sql": f"SELECT academic_year, reporting_category_label, ROUND(AVG(ca_chronic_absent_rate_pct), 2) AS avg_chronic_absent_rate FROM main_analytics.mart_cde_school_accountability WHERE reporting_category IN ('{c1}', '{c2}') AND aggregate_level = 'S' GROUP BY academic_year, reporting_category_label ORDER BY academic_year ASC, reporting_category_label ASC",
                    "domain": "k12",
                },
            ]
        )

    # 5. Multi-table core analytical patterns (year-aligned joins, semi-joins, quantiles, CTE tiers)
    for yr in aeries_years:
        pairs.extend(
            [
                {
                    "question": f"What is the average GPA by gender in {yr}?",
                    "sql": f"SELECT s.gender, ROUND(AVG(ar.gpa_points), 2) AS avg_gpa FROM main_core.fact_academic_records ar JOIN main_core.dim_students s ON ar.student_id_hash = s.student_id_hash AND ar.school_year = s.academic_year WHERE s.academic_year = '{yr}' GROUP BY s.gender ORDER BY avg_gpa DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Compare average attendance rate and average GPA by school for special education students in {yr}.",
                    "sql": f"SELECT s.school_id, ROUND(AVG(a.attendance_rate), 4) AS avg_attendance_rate, ROUND(AVG(ar.gpa_points), 2) AS avg_gpa FROM main_core.dim_students s JOIN main_core.fact_attendance a ON s.student_id_hash = a.student_id_hash AND s.academic_year = a.academic_year JOIN main_core.fact_academic_records ar ON s.student_id_hash = ar.student_id_hash AND s.academic_year = ar.school_year WHERE s.academic_year = '{yr}' AND s.special_education_flag = TRUE GROUP BY s.school_id ORDER BY avg_gpa DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Compare average attendance rate and average GPA by primary race for free or reduced lunch students in {yr}.",
                    "sql": f"SELECT s.primary_race, ROUND(AVG(a.attendance_rate), 4) AS avg_attendance_rate, ROUND(AVG(ar.gpa_points), 2) AS avg_gpa FROM main_core.dim_students s JOIN main_core.fact_attendance a ON s.student_id_hash = a.student_id_hash AND s.academic_year = a.academic_year JOIN main_core.fact_academic_records ar ON s.student_id_hash = ar.student_id_hash AND s.academic_year = ar.school_year WHERE s.academic_year = '{yr}' AND s.free_reduced_lunch_flag = TRUE GROUP BY s.primary_race ORDER BY avg_gpa DESC",
                    "domain": "k12",
                },
                {
                    "question": f"What is the average attendance rate for students with a serious discipline incident in {yr}?",
                    "sql": f"SELECT ROUND(AVG(a.attendance_rate), 4) AS avg_attendance_rate FROM main_core.fact_attendance a WHERE a.academic_year = '{yr}' AND a.student_id_hash IN (SELECT DISTINCT student_id_hash FROM main_core.fact_discipline WHERE academic_year = '{yr}' AND severity = 'Serious')",
                    "domain": "k12",
                },
                {
                    "question": f"What is the average GPA for students with two or more discipline incidents in {yr}?",
                    "sql": f"SELECT ROUND(AVG(ar.gpa_points), 2) AS avg_gpa FROM main_core.fact_academic_records ar WHERE ar.school_year = '{yr}' AND ar.student_id_hash IN (SELECT student_id_hash FROM main_core.fact_discipline WHERE academic_year = '{yr}' GROUP BY student_id_hash HAVING COUNT(*) >= 2)",
                    "domain": "k12",
                },
                {
                    "question": f"What is the 25th and 75th percentile of student GPA across schools in {yr}?",
                    "sql": f"SELECT school_id, ROUND(QUANTILE_CONT(gpa_points, 0.25), 2) AS p25_gpa, ROUND(QUANTILE_CONT(gpa_points, 0.75), 2) AS p75_gpa FROM main_core.fact_academic_records WHERE school_year = '{yr}' GROUP BY school_id ORDER BY p25_gpa ASC",
                    "domain": "k12",
                },
                {
                    "question": f"Group students into attendance tiers (High >= 0.95, Moderate 0.90-0.95, Low < 0.90) and count students per tier in {yr}.",
                    "sql": f"WITH student_att AS (SELECT student_id_hash, AVG(attendance_rate) AS avg_att FROM main_core.fact_attendance WHERE academic_year = '{yr}' GROUP BY student_id_hash) SELECT CASE WHEN avg_att >= 0.95 THEN 'High' WHEN avg_att >= 0.90 THEN 'Moderate' ELSE 'Low' END AS attendance_tier, COUNT(DISTINCT student_id_hash) AS student_count FROM student_att GROUP BY attendance_tier ORDER BY student_count DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Classify students into GPA bands (Honor >= 3.5, Satisfactory 2.5-3.5, Support < 2.5) and count distinct students per band in {yr}.",
                    "sql": f"WITH student_gpa AS (SELECT student_id_hash, AVG(gpa_points) AS mean_gpa FROM main_core.fact_academic_records WHERE school_year = '{yr}' GROUP BY student_id_hash) SELECT CASE WHEN mean_gpa >= 3.5 THEN 'Honor' WHEN mean_gpa >= 2.5 THEN 'Satisfactory' ELSE 'Support' END AS gpa_band, COUNT(DISTINCT student_id_hash) AS student_count FROM student_gpa GROUP BY gpa_band ORDER BY student_count DESC",
                    "domain": "k12",
                },
                {
                    "question": f"Show discipline incident counts and total suspension days by school and severity in {yr}.",
                    "sql": f"SELECT school_id, severity, COUNT(*) AS incident_count, SUM(suspension_days) AS total_suspension_days FROM main_core.fact_discipline WHERE academic_year = '{yr}' GROUP BY school_id, severity ORDER BY incident_count DESC",
                    "domain": "k12",
                },
            ]
        )

    return pairs


# ── Perturbation Engine for Split B (Self-Healing K-12 SQL Recovery) ────

PERTURBATION_RULES: list[tuple[str, str]] = [
    (r"\bstudent_id_hash\b", "student_id"),
    (r"\bca_chronic_absent_rate_pct\b", "chronic_absenteeism_rate"),
    (r"\bsu_suspension_rate_pct\b", "suspension_rate"),
    (r"\battendance_rate\b", "avg_attendance_pct"),
    (r"\bgpa_points\b", "student_gpa"),
    (r"\bschool_year\b", "academic_year"),
    (r"\bprimary_race\b", "student_race"),
    (r"\breporting_category\b", "subgroup_code"),
    (r"\bfrpm_free_pct_k12\b", "free_lunch_pct"),
    (r"\bsuspension_days\b", "days_suspended_count"),
    (r"\bchronic_absent_rate_pct\b", "chronic_absence_pct"),
    (r"\bsbac_pct_standard_met_above\b", "sbac_proficiency_pct"),
    (r"\bhomeless_student_enrollment\b", "homeless_count"),
]


def create_perturbed_sql(gold_sql: str) -> str | None:
    """Introduce a realistic K-12 column identifier mistake that triggers a DuckDB `BinderError` with `Candidate bindings`."""
    for pattern, wrong_col in PERTURBATION_RULES:
        if re.search(pattern, gold_sql):
            return re.sub(pattern, wrong_col, gold_sql, count=1)
    return None


# ── Follow-Up Engine for Split C (2-Turn K-12 Conversational Refinement) ──


def create_followup_turn(question: str, gold_sql: str) -> tuple[str, str] | None:
    """Create a realistic 2nd user turn (`followup_question`, `followup_sql`) that refines `gold_sql`."""
    sql_clean = gold_sql.strip().rstrip(";")

    # Case 1: Query without LIMIT -> add LIMIT 5
    if "ORDER BY" in sql_clean.upper() and "LIMIT" not in sql_clean.upper():
        return (
            "Limit those results to the top 5 entries only.",
            f"{sql_clean}\nLIMIT 5",
        )

    # Case 2: Query with LIMIT 10 or LIMIT 20 -> refine to top 3
    if re.search(r"\bLIMIT\s+(?:10|20)\b", sql_clean, flags=re.IGNORECASE):
        refined = re.sub(r"\bLIMIT\s+(?:10|20)\b", "LIMIT 3", sql_clean, flags=re.IGNORECASE)
        return (
            "Actually, just show me the top 3 results.",
            refined,
        )

    # Case 3: Query filtering on 2023-2024 -> switch comparison to 2022-2023
    if "'2023-2024'" in sql_clean:
        return (
            "How did that look in the prior 2022-2023 academic year?",
            sql_clean.replace("'2023-2024'", "'2022-2023'"),
        )

    # Case 4: Query filtering on 2023-24 -> switch to 2024-25
    if "'2023-24'" in sql_clean:
        return (
            "Now run the exact same breakdown for the 2024-25 academic year.",
            sql_clean.replace("'2023-24'", "'2024-25'"),
        )

    return None


# ── Trajectory Assembler ────────────────────────────────────────────────


def load_ontology_pack(bundle_json_path: str | Path) -> OntologyPack:
    """Open the compiled ontology bundle from its JSON artifact path.

    The SQLite pack path is the .db sibling of the JSON path (the same
    derivation eval.py's --ontology-bundle uses). Fails fast when either
    artifact is missing: a missing bundle must never silently degrade
    matched questions to bare-DDL contexts.
    """
    json_path = Path(bundle_json_path)
    db_path = json_path.with_suffix(".db")
    if not json_path.exists():
        raise FileNotFoundError(f"ontology bundle JSON not found: {json_path}")
    if not db_path.exists():
        raise FileNotFoundError(f"ontology bundle database not found: {db_path}")
    return OntologyPack(str(db_path))


def fallback_training_context(
    question: str,
    schema: dict[str, Any],
    k_tables: int = K_TABLES,
) -> TrainingContext:
    """The fallback context for a re-stratified question: the BM25-pruned
    DDL the inference loop builds for a no-concept-match — byte-identical
    to pack_training_context's fallback arm (the same pruner pair, the
    same k). pack_training_context itself always returns the matched card
    for a concept-matching question, so the re-stratified routing composes
    the fallback arm directly; re-stratification is recorded through the
    disposition, not fallback_reason (trajectory_context's convention).
    """
    pruned = select_top_k_tables(question, schema, k=k_tables)
    return TrainingContext(
        system_block=format_pruned_ddl(pruned),
        stratum=STRATUM_FALLBACK,
        matched_concepts=[],
        fallback_reason=None,
    )


def compose_training_pool(
    candidates: list[dict[str, str]],
    pack: OntologyPack,
    schema: dict[str, Any],
    conn,
    target_total: int,
    k_tables: int = K_TABLES,
) -> list[dict[str, Any]]:
    """Route the candidate question pool to the holdout-mirroring mix,
    applying the certified-shape gold rule to every matched candidate.

    Each candidate is classified the way its trajectory will be built:
    ``pack_training_context`` first, then — for a matched question —
    ``certified_gold`` against its own packed context. A clean gold keeps
    the matched stratum; a repaired gold carries the REPAIRED SQL along
    (``certified_sql``); a gold that cannot certify re-stratifies to the
    fallback context on its faithful gold. The pool then admits questions
    in candidate order until the matched quota
    (``round(MATCHED_FRACTION * target_total)``) and the fallback quota
    fill — counting POST-re-stratification strata, so the composition
    lands ~2/3 matched after the re-stratification flow. A stratum short
    of supply is topped up from the other side's leftovers, so the pool
    lands at ``min(target_total, supply)``. Each admitted item carries
    its routed ``context``, ``stratum``, ``disposition``, and
    ``certified_sql`` (the repaired gold on a repaired disposition,
    None otherwise).
    """
    matched_quota = round(target_total * MATCHED_FRACTION)
    fallback_quota = target_total - matched_quota

    pool: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    matched_left = matched_quota
    fallback_left = fallback_quota
    for item in candidates:
        ctx = pack_training_context(item["question"], pack, schema, k_tables=k_tables)
        disposition = DISPOSITION_CLEAN
        certified_sql: str | None = None
        if ctx.stratum == STRATUM_MATCHED:
            # The certified-shape gold rule: never emit a matched gold the
            # pre-tool guard would reject.
            gold = certified_gold(item["question"], item["sql"], pack, ctx, conn)
            disposition = gold.disposition
            if disposition == DISPOSITION_RESTRATIFIED:
                ctx = fallback_training_context(item["question"], schema, k_tables)
            elif disposition == DISPOSITION_REPAIRED:
                certified_sql = gold.sql
        routed = {
            **item,
            "stratum": ctx.stratum,
            "disposition": disposition,
            "context": ctx,
            "certified_sql": certified_sql,
        }
        if ctx.stratum == STRATUM_MATCHED and matched_left > 0:
            matched_left -= 1
            pool.append(routed)
        elif ctx.stratum == STRATUM_FALLBACK and fallback_left > 0:
            fallback_left -= 1
            pool.append(routed)
        else:
            deferred.append(routed)
    pool.extend(deferred[: max(0, target_total - len(pool))])
    return pool


def build_verified_trajectories(
    target_total: int = 3000,
    k12_pairs_path: str | Path = "/tmp/pairs_warehouse.jsonl",
    seed: int = 42,
    ontology_bundle: str | Path = DEFAULT_ONTOLOGY_BUNDLE,
) -> list[dict[str, Any]]:
    """Build and validate `target_total` multi-turn 2-hop K-12 Education trajectories:
    - 70% Split A (Golden 2-Hop)
    - 15% Split B (Self-Healing SQL Recovery with real DuckDB BinderError)
    - 15% Split C (2-Turn Conversational Follow-Up Refinement)

    Every system block is the packed context the model sees at inference
    (`pack_training_context` over `ontology_bundle`): the certified card on
    a matched question, the BM25-pruned DDL on a fallback, with the stratum
    and the certified-gold disposition recorded in each trajectory's
    metadata. The certified-shape gold rule runs at pool composition:
    matched golds certify against their own packed context (clean golds
    emit as-is; repaired golds carry the repaired SQL, its real
    execution driving the result summary and the Split B/C derivations;
    golds that cannot certify re-stratify to the fallback path on their
    faithful gold). The question pool composes to `MATCHED_FRACTION`
    (~2/3 matched, the holdout-mirroring mix, counted after
    re-stratification).
    """
    from data_engine import compute_result_summary, format_duckdb_error
    from model_inference import synthesize_semantic_hop2_ui
    from prompts import TWO_HOP_SYSTEM_PROMPT, append_tool_turn, build_two_hop_prompt

    rng = random.Random(seed)
    schema = load_unified_schema()
    pack = load_ontology_pack(ontology_bundle)
    conn = duckdb.connect(":memory:")
    seed_all_warehouses(conn)

    # Exclude holdout questions so there is zero train/test contamination
    holdout_questions: set[str] = set()
    for hp in [
        PROJECT_ROOT / "nl_query" / "eval_test_set.jsonl",
        PROJECT_ROOT / "nl_query" / "eval_two_hop_holdout.jsonl",
    ]:
        if hp.exists():
            for line in hp.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    holdout_questions.add(json.loads(line)["question"].strip().lower())

    # Load candidate pairs (100% K-12 Education: pairs_warehouse.jsonl + generate_extra_k12_pairs)
    candidates: list[dict[str, str]] = []
    seen_questions: set[str] = set()

    k12_file = Path(k12_pairs_path)
    if k12_file.exists():
        for line in k12_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                q = obj["question"].strip()
                raw_sql = obj["sql"].strip().rstrip(";")
                if q.lower() in holdout_questions or q.lower() in seen_questions:
                    continue
                s = sanitize_k12_candidate(q, raw_sql)
                if s is None:
                    continue
                seen_questions.add(q.lower())
                candidates.append({"question": q, "sql": s, "domain": "k12"})
            except Exception:
                continue

    for extra_item in generate_extra_k12_pairs():
        q = extra_item["question"].strip()
        raw_sql = extra_item["sql"].strip().rstrip(";")
        if q.lower() in holdout_questions or q.lower() in seen_questions:
            continue
        s = sanitize_k12_candidate(q, raw_sql)
        if s is None:
            continue
        seen_questions.add(q.lower())
        candidates.append({"question": q, "sql": s, "domain": extra_item.get("domain", "k12")})

    rng.shuffle(candidates)

    # Compose the question pool to the holdout-mirroring mix (~2/3
    # matched, counted AFTER the certified-shape gold rule
    # re-stratifies what cannot certify): matched questions train on the
    # packer's certified card, fallback questions on the BM25-pruned DDL
    # the inference loop builds.
    candidates = compose_training_pool(candidates, pack, schema, conn, target_total)

    target_a = int(target_total * 0.70)  # 2,100
    target_b = int(target_total * 0.15)  # 450
    target_c = target_total - target_a - target_b  # 450

    split_a: list[dict[str, Any]] = []
    split_b: list[dict[str, Any]] = []
    split_c: list[dict[str, Any]] = []

    for idx, item in enumerate(candidates):
        if len(split_a) >= target_a and len(split_b) >= target_b and len(split_c) >= target_c:
            break

        question = item["question"]
        # The certified gold: the repaired SQL on a repaired disposition;
        # the faithful gold otherwise (clean, re-stratified, fallback).
        gold_sql = item["certified_sql"] or item["sql"]

        # Execute gold SQL and compute result summary (must return > 0 rows and non-null first value)
        try:
            cleaned_sql, df, summary = compute_result_summary(
                conn, gold_sql, query_id=f"q_train_{idx:05d}"
            )
            if summary["row_count"] <= 0 or not summary["columns"]:
                continue
            if summary["sample_rows"] and all(v is None for v in summary["sample_rows"][0]):
                continue
        except Exception:
            continue

        output_cols = [c["name"] for c in summary["columns"]]
        # The routed packed context (post-certification): the certified
        # card on a matched question, the BM25-pruned DDL on a fallback
        # or a re-stratified one — never the training-only distractor
        # variant.
        ctx = item["context"]
        system_content = f"{TWO_HOP_SYSTEM_PROMPT}\n\n{ctx.system_block}"

        hop1_obj = {
            "tool": "execute_duckdb_query",
            "arguments": {
                "explanation": f"Query the K-12 education warehouse to answer: {question}",
                "sql": cleaned_sql,
            },
        }
        hop1_json = json.dumps(hop1_obj, separators=(",", ":"))
        valid_h1, _ = validate_hop1_call(hop1_json)
        if not valid_h1:
            continue

        hop2_obj = synthesize_semantic_hop2_ui(question, summary)
        hop2_json = json.dumps(hop2_obj, separators=(",", ":"))
        valid_h2, _ = validate_hop2_call(hop2_json, valid_columns=output_cols)
        if not valid_h2:
            continue

        summary_json = json.dumps(summary, separators=(",", ":"))

        # Try Split B (Self-Healing) if needed
        if len(split_b) < target_b:
            bad_sql = create_perturbed_sql(cleaned_sql)
            if bad_sql and bad_sql != cleaned_sql:
                try:
                    conn.execute(bad_sql).fetchall()
                except Exception as exc:
                    err_payload = format_duckdb_error(exc)
                    if err_payload.get("error_type") in ("BinderError", "CatalogError"):
                        bad_hop1_obj = {
                            "tool": "execute_duckdb_query",
                            "arguments": {
                                "explanation": f"Initial query attempt for: {question}",
                                "sql": bad_sql,
                            },
                        }
                        bad_hop1_json = json.dumps(bad_hop1_obj, separators=(",", ":"))
                        err_json = json.dumps(err_payload, separators=(",", ":"))

                        p0 = build_two_hop_prompt(question, ctx.system_block)
                        p1 = append_tool_turn(p0, bad_hop1_json, err_payload)
                        p2 = append_tool_turn(p1, hop1_json, summary)
                        full_text = f"{p2}{hop2_json}<|im_end|>\n"

                        split_b.append(
                            {
                                "id": f"split_b_{len(split_b):04d}",
                                "split": "B_self_healing",
                                "domain": "k12",
                                "stratum": ctx.stratum,
                                "disposition": item["disposition"],
                                "question": question,
                                "gold_sql": cleaned_sql,
                                "output_columns": output_cols,
                                "messages": [
                                    {"role": "system", "content": system_content},
                                    {"role": "user", "content": question},
                                    {
                                        "role": "assistant",
                                        "content": bad_hop1_json,
                                        "loss_mask": False,
                                    },
                                    {"role": "tool", "content": err_json},
                                    {"role": "assistant", "content": hop1_json, "loss_mask": True},
                                    {"role": "tool", "content": summary_json},
                                    {"role": "assistant", "content": hop2_json, "loss_mask": True},
                                ],
                                "text": full_text,
                            }
                        )
                        continue

        # Try Split C (2-Turn Conversational Refinement) if needed
        if len(split_c) < target_c:
            followup = create_followup_turn(question, cleaned_sql)
            if followup is not None:
                f_q, f_sql = followup
                try:
                    f_cleaned_sql, _, f_summary = compute_result_summary(
                        conn, f_sql, query_id=f"q_train_{idx:05d}_t2"
                    )
                    if f_summary["row_count"] > 0 and f_summary["columns"]:
                        f_cols = [c["name"] for c in f_summary["columns"]]
                        f_hop1_obj = {
                            "tool": "execute_duckdb_query",
                            "arguments": {
                                "explanation": f"Refine previous query to answer follow-up: {f_q}",
                                "sql": f_cleaned_sql,
                            },
                        }
                        f_hop1_json = json.dumps(f_hop1_obj, separators=(",", ":"))
                        f_hop2_obj = synthesize_semantic_hop2_ui(f_q, f_summary)
                        f_hop2_json = json.dumps(f_hop2_obj, separators=(",", ":"))
                        ok1, _ = validate_hop1_call(f_hop1_json)
                        ok2, _ = validate_hop2_call(f_hop2_json, valid_columns=f_cols)
                        if ok1 and ok2:
                            f_summary_json = json.dumps(f_summary, separators=(",", ":"))
                            p0 = build_two_hop_prompt(question, ctx.system_block)
                            p1 = append_tool_turn(p0, hop1_json, summary)
                            turn1_done = f"{p1}{hop2_json}<|im_end|>\n"
                            turn2_start = f"{turn1_done}<|im_start|>user\n{f_q}<|im_end|>\n<|im_start|>assistant\n"
                            turn2_after_tool = append_tool_turn(turn2_start, f_hop1_json, f_summary)
                            full_text = f"{turn2_after_tool}{f_hop2_json}<|im_end|>\n"

                            split_c.append(
                                {
                                    "id": f"split_c_{len(split_c):04d}",
                                    "split": "C_multi_turn",
                                    "domain": "k12",
                                    "stratum": ctx.stratum,
                                    "disposition": item["disposition"],
                                    "question": question,
                                    "gold_sql": cleaned_sql,
                                    "output_columns": f_cols,
                                    "messages": [
                                        {"role": "system", "content": system_content},
                                        {"role": "user", "content": question},
                                        {
                                            "role": "assistant",
                                            "content": hop1_json,
                                            "loss_mask": True,
                                        },
                                        {"role": "tool", "content": summary_json},
                                        {
                                            "role": "assistant",
                                            "content": hop2_json,
                                            "loss_mask": True,
                                        },
                                        {"role": "user", "content": f_q},
                                        {
                                            "role": "assistant",
                                            "content": f_hop1_json,
                                            "loss_mask": True,
                                        },
                                        {"role": "tool", "content": f_summary_json},
                                        {
                                            "role": "assistant",
                                            "content": f_hop2_json,
                                            "loss_mask": True,
                                        },
                                    ],
                                    "text": full_text,
                                }
                            )
                            continue
                except Exception:
                    pass

        # Otherwise add to Split A (Golden 2-Hop)
        if len(split_a) < target_a:
            p0 = build_two_hop_prompt(question, ctx.system_block)
            p1 = append_tool_turn(p0, hop1_json, summary)
            full_text = f"{p1}{hop2_json}<|im_end|>\n"
            split_a.append(
                {
                    "id": f"split_a_{len(split_a):04d}",
                    "split": "A_golden_two_hop",
                    "domain": "k12",
                    "stratum": ctx.stratum,
                    "disposition": item["disposition"],
                    "question": question,
                    "gold_sql": cleaned_sql,
                    "output_columns": output_cols,
                    "messages": [
                        {"role": "system", "content": system_content},
                        {"role": "user", "content": question},
                        {"role": "assistant", "content": hop1_json, "loss_mask": True},
                        {"role": "tool", "content": summary_json},
                        {"role": "assistant", "content": hop2_json, "loss_mask": True},
                    ],
                    "text": full_text,
                }
            )

    conn.close()
    combined = split_a + split_b + split_c
    rng.shuffle(combined)
    print(
        f"Built {len(combined)} verified K-12 trajectories: "
        f"Split A={len(split_a)}, Split B={len(split_b)}, Split C={len(split_c)}"
    )
    return combined


@app.function(
    image=datagen_image,
    volumes={"/data": volume},
    secrets=[modal.Secret.from_name("huggingface-secret")],
    timeout=3600,
    cpu=4.0,
    memory=16384,
)
def synthesize_and_publish_remote(
    target_total: int = 3000, publish_repo: str = ""
) -> dict[str, Any]:
    """Modal function that synthesizes verified K-12 Two-Hop trajectories on `/data`,
    commits to `lfed-training-data`, and pushes them to the Hugging Face Hub
    dataset repo named by the REQUIRED ``publish_repo`` — there is no
    default: the frozen LFM3-1.7B dataset repos are read-only, so an
    unset target is a hard error, never a silent default.
    """
    if not publish_repo or not publish_repo.strip():
        raise ValueError(
            "synthesize_and_publish_remote requires an explicit publish_repo "
            "(e.g. KDDSTLC/lfed-qwen2.5-coder-14b-two-hop-guard-aware-trajectories) "
            "— no default exists; the frozen LFM3-1.7B dataset repos must not "
            "be overwritten"
        )
    import os

    from huggingface_hub import HfApi

    k12_source = "/data/pairs_warehouse.jsonl"
    # The ontology bundle stays at its default — PROJECT_ROOT/schema/
    # ontology_bundle.json — which the image's schema/ mount ships
    # (JSON + .db sibling) so it resolves in-container.
    trajectories = build_verified_trajectories(
        target_total=target_total,
        k12_pairs_path=k12_source,
    )

    out_path = Path(f"/data/{REMOTE_JSONL_NAME}")
    with out_path.open("w", encoding="utf-8") as f:
        for row in trajectories:
            f.write(json.dumps(row) + "\n")
    volume.commit()

    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    api = HfApi(token=hf_token)
    api.create_repo(repo_id=publish_repo, repo_type="dataset", exist_ok=True)
    api.upload_file(
        path_or_fileobj=str(out_path),
        path_in_repo="train.jsonl",
        repo_id=publish_repo,
        repo_type="dataset",
        commit_message=f"Upload {len(trajectories)} verified K-12 Education Two-Hop trajectories",
    )
    return {
        "total": len(trajectories),
        "volume_path": str(out_path),
        "hf_dataset_repo": publish_repo,
    }


def main(argv: list[str] | None = None) -> None:
    """The local CLI: build trajectories to ``--output``, and — only when
    ``--publish-repo`` names an explicit Hub dataset id — upload them via
    ``--push-hf``. No default target exists: the frozen LFM3-1.7B dataset
    repos are read-only, so ``--push-hf`` without ``--publish-repo`` is a
    usage error before any synthesis runs."""
    parser = argparse.ArgumentParser(
        description="Build & publish verified K-12 Two-Hop trajectories"
    )
    parser.add_argument("--total", type=int, default=3000)
    parser.add_argument(
        "--pairs",
        type=str,
        default="/tmp/pairs_warehouse.jsonl",
        help="Input K-12 NL->SQL seed pairs JSONL path",
    )
    parser.add_argument(
        "--ontology-bundle",
        type=str,
        default=str(DEFAULT_ONTOLOGY_BUNDLE),
        help="Compiled ontology bundle JSON (the SQLite pack path is the .db sibling)",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=str(PROJECT_ROOT / "training" / REMOTE_JSONL_NAME),
    )
    parser.add_argument("--push-hf", action="store_true", help="Upload dataset to Hugging Face Hub")
    parser.add_argument(
        "--publish-repo",
        type=str,
        default=None,
        help="HF dataset repo id --push-hf uploads to. REQUIRED with --push-hf — "
        "there is no default (the frozen LFM3-1.7B dataset repos are read-only)",
    )
    args = parser.parse_args(argv)
    if args.push_hf and not (args.publish_repo and args.publish_repo.strip()):
        parser.error(
            "--push-hf requires an explicit --publish-repo — no default exists "
            "(the frozen LFM3-1.7B dataset repos are read-only)"
        )

    trajectories = build_verified_trajectories(
        target_total=args.total,
        k12_pairs_path=args.pairs,
        ontology_bundle=args.ontology_bundle,
    )
    out_file = Path(args.output)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with out_file.open("w", encoding="utf-8") as f:
        for item in trajectories:
            f.write(json.dumps(item) + "\n")
    print(f"Saved {len(trajectories)} trajectories -> {out_file}")

    if args.push_hf:
        from huggingface_hub import HfApi

        api = HfApi()
        api.create_repo(repo_id=args.publish_repo, repo_type="dataset", exist_ok=True)
        api.upload_file(
            path_or_fileobj=str(out_file),
            path_in_repo="train.jsonl",
            repo_id=args.publish_repo,
            repo_type="dataset",
            commit_message=f"Upload {len(trajectories)} verified K-12 Education Two-Hop trajectories",
        )
        print(f"Published dataset to https://huggingface.co/datasets/{args.publish_repo}")


if __name__ == "__main__":
    main()
