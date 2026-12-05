{{ config(
    materialized='view',
    schema='staging'
) }}

{#
  Staging model for CDE CAASPP (SBAC) Assessment data.
  Source style: ZIP / caret-delimited files with spaced column names.
  Original columns: County Code, District Code, School Code, Test Year, Student Group ID, etc.
  Source has a GRADE dimension not present in other assessment models.

  Grain: source is school × year × student_group_id × grade × test_type.
  This model summarizes to school × year × student_group_id × test_type grain
  (aggregate across grades) using:
    - AVG for mean_scale_score and percentage_* columns
    - SUM for student counts (students_enrolled, students_tested, students_with_scores)

  Build cds_code from county/district/school codes via macro.
  Map student_group_id → reporting_category.
  Source: cde_raw.cde_sbac_caaspp
#}

{% set cde_table = adapter.get_relation(database=target.database, schema='cde_raw', identifier='cde_sbac_caaspp') %}

{% if cde_table is none %}

SELECT
    CAST(NULL AS VARCHAR) as cds_code,
    CAST(NULL AS VARCHAR) as county_code,
    CAST(NULL AS VARCHAR) as district_code,
    CAST(NULL AS VARCHAR) as school_code,
    CAST(NULL AS VARCHAR) as reporting_category,
    CAST(NULL AS VARCHAR) as reporting_category_label,
    CAST(NULL AS VARCHAR) as test_year,
    CAST(NULL AS VARCHAR) as test_type,
    CAST(NULL AS VARCHAR) as test_id,
    CAST(NULL AS INTEGER) as total_tested_at_reporting_level,
    CAST(NULL AS INTEGER) as total_tested_with_scores_at_reporting_level,
    CAST(NULL AS INTEGER) as students_enrolled,
    CAST(NULL AS INTEGER) as students_tested,
    CAST(NULL AS INTEGER) as students_with_scores,
    CAST(NULL AS DOUBLE) as mean_scale_score,
    CAST(NULL AS DOUBLE) as pct_standard_exceeded,
    CAST(NULL AS DOUBLE) as pct_standard_met,
    CAST(NULL AS DOUBLE) as pct_standard_met_and_above,
    CAST(NULL AS DOUBLE) as pct_standard_nearly_met,
    CAST(NULL AS DOUBLE) as pct_standard_not_met,
    CAST(NULL AS DOUBLE) as area_1_pct_above_standard,
    CAST(NULL AS DOUBLE) as area_1_pct_near_standard,
    CAST(NULL AS DOUBLE) as area_1_pct_below_standard,
    CAST(NULL AS DOUBLE) as area_2_pct_above_standard,
    CAST(NULL AS DOUBLE) as area_2_pct_near_standard,
    CAST(NULL AS DOUBLE) as area_2_pct_below_standard,
    CAST(NULL AS DOUBLE) as area_3_pct_above_standard,
    CAST(NULL AS DOUBLE) as area_3_pct_near_standard,
    CAST(NULL AS DOUBLE) as area_3_pct_below_standard,
    CAST(NULL AS DOUBLE) as area_4_pct_above_standard,
    CAST(NULL AS DOUBLE) as area_4_pct_near_standard,
    CAST(NULL AS DOUBLE) as area_4_pct_below_standard,
    CAST(NULL AS TIMESTAMP) as dlt_loaded_at,
    CAST(NULL AS VARCHAR) as source_filename,
    CAST(NULL AS VARCHAR) as academic_year,
    CAST(NULL AS BOOLEAN) as is_race_ethnicity_subgroup,
    CAST(NULL AS BOOLEAN) as is_gender_subgroup,
    CAST(NULL AS BOOLEAN) as is_atrisk_subgroup,
    CAST(NULL AS BOOLEAN) as is_grade_level_subgroup,
    CURRENT_TIMESTAMP as dbt_loaded_at
WHERE 1 = 0

{% else %}

{% set src_cols = (adapter.get_columns_in_relation(cde_table) | map(attribute='name') | map('lower') | list) if execute else [] %}

WITH source AS (
    SELECT * FROM {{ source('cde_raw', 'cde_sbac_caaspp') }}
),

renamed AS (
    SELECT
        -- Build the 14-char CDS code from county/district/school parts
        {{ cde_build_cds_code('county_code', 'district_code', 'school_code') }} as cds_code,
        county_code,
        district_code,
        school_code,

        -- Demographic / subgroup
        student_group_id as reporting_category,
        {{ cde_reporting_category_label('student_group_id') }} as reporting_category_label,

        -- Time & test identifiers
        test_year,
        test_type,
        {% if 'test_id' in src_cols or not src_cols %}CAST(test_id AS VARCHAR){% else %}CAST(NULL AS VARCHAR){% endif %} as test_id,

        -- Grade (kept from source — the source has a grade dimension;
        -- we carry it through to the summarization step where it is aggregated out)
        grade,

        -- Student counts (will be SUMmed across grades)
        TRY_CAST(total_tested_at_reporting_level AS INTEGER) as total_tested_at_reporting_level,
        TRY_CAST(total_tested_with_scores_at_reporting_level AS INTEGER) as total_tested_with_scores_at_reporting_level,
        TRY_CAST(students_enrolled AS INTEGER) as students_enrolled,
        TRY_CAST(students_tested AS INTEGER) as students_tested,
        TRY_CAST(students_with_scores AS INTEGER) as students_with_scores,

        -- Score & percentage metrics (will be AVG'd across grades)
        TRY_CAST(mean_scale_score AS DOUBLE) as mean_scale_score,
        TRY_CAST(percentage_standard_exceeded AS DOUBLE) as pct_standard_exceeded,
        TRY_CAST(percentage_standard_met AS DOUBLE) as pct_standard_met,
        TRY_CAST(percentage_standard_met_and_above AS DOUBLE) as pct_standard_met_and_above,
        TRY_CAST(percentage_standard_nearly_met AS DOUBLE) as pct_standard_nearly_met,
        TRY_CAST(percentage_standard_not_met AS DOUBLE) as pct_standard_not_met,

        -- Area-level percentages (optional across CAASPP file variants)
        {% if 'area_1_percentage_above_standard' in src_cols %}TRY_CAST(area_1_percentage_above_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_1_pct_above_standard,
        {% if 'area_1_percentage_near_standard' in src_cols %}TRY_CAST(area_1_percentage_near_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_1_pct_near_standard,
        {% if 'area_1_percentage_below_standard' in src_cols %}TRY_CAST(area_1_percentage_below_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_1_pct_below_standard,
        {% if 'area_2_percentage_above_standard' in src_cols %}TRY_CAST(area_2_percentage_above_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_2_pct_above_standard,
        {% if 'area_2_percentage_near_standard' in src_cols %}TRY_CAST(area_2_percentage_near_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_2_pct_near_standard,
        {% if 'area_2_percentage_below_standard' in src_cols %}TRY_CAST(area_2_percentage_below_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_2_pct_below_standard,
        {% if 'area_3_percentage_above_standard' in src_cols %}TRY_CAST(area_3_percentage_above_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_3_pct_above_standard,
        {% if 'area_3_percentage_near_standard' in src_cols %}TRY_CAST(area_3_percentage_near_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_3_pct_near_standard,
        {% if 'area_3_percentage_below_standard' in src_cols %}TRY_CAST(area_3_percentage_below_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_3_pct_below_standard,
        {% if 'area_4_percentage_above_standard' in src_cols %}TRY_CAST(area_4_percentage_above_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_4_pct_above_standard,
        {% if 'area_4_percentage_near_standard' in src_cols %}TRY_CAST(area_4_percentage_near_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_4_pct_near_standard,
        {% if 'area_4_percentage_below_standard' in src_cols %}TRY_CAST(area_4_percentage_below_standard AS DOUBLE){% else %}CAST(NULL AS DOUBLE){% endif %} as area_4_pct_below_standard,

        -- Metadata
        {% if '_loaded_at' in src_cols %}TRY_CAST(_loaded_at AS TIMESTAMP){% else %}CAST(NULL AS TIMESTAMP){% endif %} as dlt_loaded_at,
        {% if '_source_file' in src_cols %}CAST(_source_file AS VARCHAR){% else %}CAST(NULL AS VARCHAR){% endif %} as source_filename

    FROM source
),

-- Summarize to school × year × student_group_id × test_type grain
-- (aggregate across grades)
summarized AS (
    SELECT
        cds_code,
        county_code,
        district_code,
        school_code,
        reporting_category,
        reporting_category_label,
        test_year,
        test_type,
        test_id,

        -- Student counts: exclude grade = '13' ("All Grades" rollup) so per-grade rows are never 2x double-counted
        MAX(total_tested_at_reporting_level) as total_tested_at_reporting_level,
        MAX(total_tested_with_scores_at_reporting_level) as total_tested_with_scores_at_reporting_level,
        SUM(students_enrolled) as students_enrolled,
        SUM(students_tested) as students_tested,
        SUM(students_with_scores) as students_with_scores,

        -- Score & percentage metrics: weighted by students_with_scores across grades
        COALESCE(
            SUM(mean_scale_score * COALESCE(students_with_scores, 0))
            / NULLIF(SUM(CASE WHEN mean_scale_score IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0),
            AVG(mean_scale_score)
        ) as mean_scale_score,
        COALESCE(
            SUM(pct_standard_exceeded * COALESCE(students_with_scores, 0))
            / NULLIF(SUM(CASE WHEN pct_standard_exceeded IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0),
            AVG(pct_standard_exceeded)
        ) as pct_standard_exceeded,
        COALESCE(
            SUM(pct_standard_met * COALESCE(students_with_scores, 0))
            / NULLIF(SUM(CASE WHEN pct_standard_met IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0),
            AVG(pct_standard_met)
        ) as pct_standard_met,
        COALESCE(
            SUM(pct_standard_met_and_above * COALESCE(students_with_scores, 0))
            / NULLIF(SUM(CASE WHEN pct_standard_met_and_above IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0),
            AVG(pct_standard_met_and_above)
        ) as pct_standard_met_and_above,
        COALESCE(
            SUM(pct_standard_nearly_met * COALESCE(students_with_scores, 0))
            / NULLIF(SUM(CASE WHEN pct_standard_nearly_met IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0),
            AVG(pct_standard_nearly_met)
        ) as pct_standard_nearly_met,
        COALESCE(
            SUM(pct_standard_not_met * COALESCE(students_with_scores, 0))
            / NULLIF(SUM(CASE WHEN pct_standard_not_met IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0),
            AVG(pct_standard_not_met)
        ) as pct_standard_not_met,

        -- Area-level percentages: weighted by students_with_scores across grades
        COALESCE(SUM(area_1_pct_above_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_1_pct_above_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_1_pct_above_standard)) as area_1_pct_above_standard,
        COALESCE(SUM(area_1_pct_near_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_1_pct_near_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_1_pct_near_standard)) as area_1_pct_near_standard,
        COALESCE(SUM(area_1_pct_below_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_1_pct_below_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_1_pct_below_standard)) as area_1_pct_below_standard,
        COALESCE(SUM(area_2_pct_above_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_2_pct_above_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_2_pct_above_standard)) as area_2_pct_above_standard,
        COALESCE(SUM(area_2_pct_near_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_2_pct_near_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_2_pct_near_standard)) as area_2_pct_near_standard,
        COALESCE(SUM(area_2_pct_below_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_2_pct_below_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_2_pct_below_standard)) as area_2_pct_below_standard,
        COALESCE(SUM(area_3_pct_above_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_3_pct_above_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_3_pct_above_standard)) as area_3_pct_above_standard,
        COALESCE(SUM(area_3_pct_near_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_3_pct_near_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_3_pct_near_standard)) as area_3_pct_near_standard,
        COALESCE(SUM(area_3_pct_below_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_3_pct_below_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_3_pct_below_standard)) as area_3_pct_below_standard,
        COALESCE(SUM(area_4_pct_above_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_4_pct_above_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_4_pct_above_standard)) as area_4_pct_above_standard,
        COALESCE(SUM(area_4_pct_near_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_4_pct_near_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_4_pct_near_standard)) as area_4_pct_near_standard,
        COALESCE(SUM(area_4_pct_below_standard * COALESCE(students_with_scores, 0)) / NULLIF(SUM(CASE WHEN area_4_pct_below_standard IS NOT NULL THEN COALESCE(students_with_scores, 0) ELSE 0 END), 0), AVG(area_4_pct_below_standard)) as area_4_pct_below_standard,

        -- Metadata (take from any row in the group)
        MIN(dlt_loaded_at) as dlt_loaded_at,
        MIN(source_filename) as source_filename

    FROM renamed
    WHERE grade != '13'
    GROUP BY
        cds_code,
        county_code,
        district_code,
        school_code,
        reporting_category,
        reporting_category_label,
        test_year,
        test_type,
        test_id
),

final AS (
    SELECT
        *,
        test_year as academic_year,
        CURRENT_TIMESTAMP as dbt_loaded_at,
        {{ cde_reporting_category_flags('reporting_category') }}
    FROM summarized
)

SELECT * FROM final

{% endif %}
