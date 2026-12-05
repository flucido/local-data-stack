
{#
  Macro: hash_pii

  Deterministically hashes PII for pseudonymization.
  Uses HMAC-SHA256 with a secret salt as the HMAC key to create reproducible
  hashes that enable record linkage while protecting identity.

  Security Improvements:
  - Upgraded from MD5 to HMAC-SHA256 (256-bit, salt never revealed)
  - FIPS 140-2 aligned
  - Aligns with SmarterApp Consortium guidelines

  Args:
    column_name: The column to hash (e.g., 'student_id')
    salt: Optional explicit salt override; defaults to none so PII_SALT is read
      inside the Python UDF (`pii_hmac_sha256_env`) without entering compiled SQL

  Returns:
    VARCHAR - SHA-256 hash as lowercase hexadecimal string (64 chars)

  Example:
    SELECT {{ hash_pii('student_id') }} FROM students
    SELECT {{ hash_pii('email', 'custom_salt') }} FROM contacts
#}

{%- macro hash_pii(column_name, salt=none) -%}
    {{ hash_pii_secure(column_name, salt) }}
{%- endmacro -%}
