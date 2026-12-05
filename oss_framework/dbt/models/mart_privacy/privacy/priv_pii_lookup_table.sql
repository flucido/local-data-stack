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

SELECT
    -- Hashed ID (key for linking)
    {{ hash_pii_secure('CAST(s.student_id AS VARCHAR)') }} as student_id_hash,

    -- Identifiable data, encrypted at rest with AES-256-GCM
    aes_encrypt_pii(CAST(s.student_id AS VARCHAR)) as student_id_enc,
    aes_encrypt_pii(CAST(s.first_name AS VARCHAR)) as first_name_enc,
    aes_encrypt_pii(CAST(s.last_name AS VARCHAR)) as last_name_enc,
    aes_encrypt_pii(CAST(NULLIF(CAST(s.date_of_birth AS VARCHAR), '') AS DATE)::VARCHAR) as date_of_birth_enc,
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

    -- Access control fields
    'RESTRICTED' as access_level,
    CURRENT_TIMESTAMP as created_at,
    NULL as accessed_by,
    0 as access_count,

    -- Audit
    'AES_256_GCM_ENCRYPTED' as storage_note

FROM {{ source('raw', 'raw_students') }} s
