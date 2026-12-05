-- models/mart_privacy/privacy/priv_pii_lookup_table.sql
-- SENSITIVE: PII Lookup Table (AES-256-GCM encrypted at rest)
-- depends_on: {{ ref('priv_student_hashes') }}
-- Reads directly from raw_students so main_staging.stg_aeries__students never
-- holds plaintext names/DOB and Stage 3 stays 100% idempotent (PIPE-4).

{{ config(
    materialized='table',
    schema='privacy_sensitive',
    unique_key=['student_id_hash', 'academic_year'],
    tags=['privacy', 'sensitive_pii']
) }}

{% set raw_cols = (adapter.get_columns_in_relation(source('raw', 'raw_students')) | map(attribute='name') | map('lower') | list) if execute else [] %}

WITH deduped_students AS (
    SELECT
        CAST(s.student_id AS VARCHAR) as student_id_str,
        {% if 'first_name' in raw_cols %}COALESCE(CAST(s.first_name AS VARCHAR), ''){% else %}''{% endif %} as first_name_str,
        {% if 'last_name' in raw_cols %}COALESCE(CAST(s.last_name AS VARCHAR), ''){% else %}''{% endif %} as last_name_str,
        {% if 'date_of_birth' in raw_cols %}COALESCE(TRY_CAST(NULLIF(CAST(s.date_of_birth AS VARCHAR), '') AS DATE)::VARCHAR, ''){% else %}''{% endif %} as dob_str,
        COALESCE(
            {% if 'academic_year' in raw_cols %}NULLIF(CAST(s.academic_year AS VARCHAR), ''),{% endif %}
            {% if 'school_year' in raw_cols %}NULLIF(CAST(s.school_year AS VARCHAR), ''),{% endif %}
            CASE
                WHEN TRY_CAST(NULLIF(CAST(s.enrollment_date AS VARCHAR), '') AS DATE) IS NOT NULL THEN
                    CASE
                        WHEN MONTH(TRY_CAST(NULLIF(CAST(s.enrollment_date AS VARCHAR), '') AS DATE)) >= 7
                            THEN CAST(YEAR(TRY_CAST(NULLIF(CAST(s.enrollment_date AS VARCHAR), '') AS DATE)) AS VARCHAR) || '-' || CAST(YEAR(TRY_CAST(NULLIF(CAST(s.enrollment_date AS VARCHAR), '') AS DATE)) + 1 AS VARCHAR)
                        ELSE CAST(YEAR(TRY_CAST(NULLIF(CAST(s.enrollment_date AS VARCHAR), '') AS DATE)) - 1 AS VARCHAR) || '-' || CAST(YEAR(TRY_CAST(NULLIF(CAST(s.enrollment_date AS VARCHAR), '') AS DATE)) AS VARCHAR)
                    END
                ELSE NULL
            END,
            '2024-2025'
        ) as academic_year,
        {% if 'updated_at' in raw_cols %}s.updated_at{% else %}CAST(NULL AS VARCHAR){% endif %} as _sort_updated_at,
        {% if 'created_at' in raw_cols %}s.created_at{% else %}CAST(NULL AS VARCHAR){% endif %} as _sort_created_at
    FROM {{ source('raw', 'raw_students') }} s
    WHERE s.student_id IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY student_id_str, academic_year
        ORDER BY _sort_updated_at DESC NULLS LAST, _sort_created_at DESC NULLS LAST, student_id_str
    ) = 1
)

SELECT
    -- Hashed ID (key for linking)
    {{ hash_pii_secure('student_id_str') }} as student_id_hash,

    -- Identifiable data, encrypted at rest with AES-256-GCM
    aes_encrypt_pii(student_id_str) as student_id_enc,
    aes_encrypt_pii(first_name_str) as first_name_enc,
    aes_encrypt_pii(last_name_str) as last_name_enc,
    aes_encrypt_pii(dob_str) as date_of_birth_enc,
    academic_year,

    -- Access control fields
    'RESTRICTED' as access_level,
    CURRENT_TIMESTAMP as created_at,
    NULL as accessed_by,
    0 as access_count,

    -- Audit
    'AES_256_GCM_ENCRYPTED' as storage_note

FROM deduped_students
