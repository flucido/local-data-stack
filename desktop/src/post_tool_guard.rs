//! Post-tool Arrow RecordBatch result guard (Phase 3D).
//!
//! Rust parity port of `validate_result_rows` in `nl_query/ontology_guards.py`:
//! inspects the executed Arrow IPC stream in memory (zero re-execution) for:
//!   1. `k_anonymity_breach` — when a table-scoped matched concept requires
//!      k-anonymity suppression, any cohort-count column containing a positive
//!      integer count `0 < v < k_anonymity_min` is rejected (supports Int8..64,
//!      UInt8..64, Decimal128 / DuckDB HUGEINT, and integer-valued Float32/64).
//!   2. `rate_out_of_bounds` — when scoped concepts declare `rate_0_1`
//!      (`[0.0, 1.0001]`) or `pct_0_100` (`[0.0, 100.001]`), any rate/pct/percent/
//!      ratio floating or scaled-decimal column outside bounds is rejected.
//!   3. `Provenance` — attached to every result (valid or rejected).

use crate::ontology_pruner::{OntologyConcept, PackedContext};
use crate::sql_guard::{concept_tables, feedback_line, scoped_concepts, GuardViolation};
use arrow::array::{
    Array, Decimal128Array, Float32Array, Float64Array, Int16Array, Int32Array, Int64Array,
    Int8Array, UInt16Array, UInt32Array, UInt64Array, UInt8Array,
};
use arrow::record_batch::RecordBatch;
use arrow_ipc::reader::StreamReader;
use arrow_schema::DataType;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeSet, HashSet};
use std::io::Cursor;

const RATE_0_1_MAX: f64 = 1.0001;
const PCT_0_100_MAX: f64 = 100.001;
const VALIDATED_BY: &str = "lfed-ontology-guard-rs";

const NON_COUNT_COL_TOKENS: &[&str] = &[
    "rate", "pct", "percent", "ratio", "avg", "mean", "score", "gpa", "year", "grade", "days",
    "id",
];

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct Provenance {
    pub bundle_version: String,
    pub concept_ids: Vec<String>,
    pub source_tables: Vec<String>,
    pub k_anonymity_min: i64,
    pub row_count: usize,
    pub validated_by: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PostToolResult {
    pub is_valid: bool,
    pub violations: Vec<GuardViolation>,
    pub provenance: Provenance,
}

impl PostToolResult {
    pub fn to_slm_feedback(&self) -> String {
        self.violations
            .iter()
            .map(|v| feedback_line(&v.kind, &v.message, &v.repair_hint))
            .collect::<Vec<_>>()
            .join("\n")
    }
}

/// Validate the serialized Arrow IPC stream returned by DuckDB against the
/// packed ontology context.
///
/// `query_tables` carries the executed SQL's referenced tables (from
/// `sql_guard::referenced_tables`). When `None` or empty, fails closed by
/// applying every matched concept's demands.
pub fn validate_result_rows(
    arrow_ipc_bytes: &[u8],
    ctx: &PackedContext,
    query_tables: Option<&[String]>,
) -> PostToolResult {
    let mut violations: Vec<GuardViolation> = Vec::new();

    let (schema, batches) = match decode_arrow_ipc(arrow_ipc_bytes) {
        Ok(decoded) => decoded,
        Err(msg) => {
            violations.push(GuardViolation {
                kind: "post_tool_decode_error".to_string(),
                message: format!("Failed to decode Arrow IPC stream for post-tool validation: {msg}"),
                repair_hint: "Re-run a valid SELECT query returning tabular columns.".to_string(),
            });
            return PostToolResult {
                is_valid: false,
                violations,
                provenance: build_provenance(ctx, query_tables, 0),
            };
        }
    };

    let row_count: usize = batches.iter().map(RecordBatch::num_rows).sum();
    let scoped = scoped_concepts_for_rows(ctx, query_tables);
    let needs_k = scoped.iter().any(|c| c.requires_k_suppression);
    let rate_bound = rate_column_bound(&scoped);

    for (col_idx, field) in schema.fields().iter().enumerate() {
        let col_name = field.name();
        let lower = col_name.to_ascii_lowercase();
        let dtype = field.data_type();

        if needs_k && is_cohort_count_col(&lower) {
            if let Some(min_val) = min_positive_integer_value(&batches, col_idx, dtype) {
                let k_min = ctx.k_anonymity_min as i128;
                if min_val > 0 && min_val < k_min {
                    violations.push(GuardViolation {
                        kind: "k_anonymity_breach".to_string(),
                        message: format!(
                            "Column `{col_name}` contains a cohort of size {min_val} \
                             (minimum is {}).",
                            ctx.k_anonymity_min
                        ),
                        repair_hint: format!(
                            "Filter out cohorts with fewer than {} students before returning rows.",
                            ctx.k_anonymity_min
                        ),
                    });
                }
            }
        }

        if let Some((upper, nominal_range)) = rate_bound {
            if is_rate_col(&lower) {
                if let Some((min_f, max_f)) = min_max_float_value(&batches, col_idx, dtype) {
                    if min_f < 0.0 || max_f > upper {
                        violations.push(GuardViolation {
                            kind: "rate_out_of_bounds".to_string(),
                            message: format!(
                                "Rate column `{col_name}` has values outside {nominal_range} \
                                 (min={min_f:.4}, max={max_f:.4})."
                            ),
                            repair_hint: "Compute rate as numerator * 1.0 / NULLIF(denominator, 0) \
                                          without multiplying by 100 or summing pre-computed rates."
                                .to_string(),
                        });
                    }
                }
            }
        }
    }

    let provenance = build_provenance(ctx, query_tables, row_count);
    PostToolResult {
        is_valid: violations.is_empty(),
        violations,
        provenance,
    }
}

fn decode_arrow_ipc(bytes: &[u8]) -> Result<(arrow_schema::SchemaRef, Vec<RecordBatch>), String> {
    let cursor = Cursor::new(bytes);
    let reader = StreamReader::try_new(cursor, None).map_err(|e| e.to_string())?;
    let schema = reader.schema();
    let mut batches = Vec::new();
    for batch_res in reader {
        batches.push(batch_res.map_err(|e| e.to_string())?);
    }
    Ok((schema, batches))
}

fn build_provenance(
    ctx: &PackedContext,
    query_tables: Option<&[String]>,
    row_count: usize,
) -> Provenance {
    let mut tables: BTreeSet<String> = ctx
        .columns
        .iter()
        .map(|c| c.table_name.clone())
        .collect();
    if tables.is_empty() {
        if let Some(qt) = query_tables {
            for t in qt {
                tables.insert(t.clone());
            }
        }
    }
    Provenance {
        bundle_version: ctx.bundle_version.clone(),
        concept_ids: ctx.matched_concepts.iter().map(|c| c.id.clone()).collect(),
        source_tables: tables.into_iter().collect(),
        k_anonymity_min: ctx.k_anonymity_min,
        row_count,
        validated_by: VALIDATED_BY.to_string(),
    }
}

fn scoped_concepts_for_rows<'a>(
    ctx: &'a PackedContext,
    query_tables: Option<&[String]>,
) -> Vec<&'a OntologyConcept> {
    let Some(qt) = query_tables else {
        return ctx.matched_concepts.iter().collect();
    };
    if qt.is_empty() {
        return ctx.matched_concepts.iter().collect();
    }
    let c_tables = concept_tables(&ctx.matched_concepts);
    let mut resolved = HashSet::new();
    for name in qt {
        let lowered = name.to_ascii_lowercase();
        if !lowered.contains('.') {
            for ct in &c_tables {
                if ct.rsplit('.').next() == Some(lowered.as_str()) {
                    resolved.insert(ct.clone());
                }
            }
        } else {
            resolved.insert(lowered);
        }
    }
    scoped_concepts(&ctx.matched_concepts, &resolved)
}

fn is_cohort_count_col(name: &str) -> bool {
    if name == "n" {
        return true;
    }
    if ["count", "student_n", "cohort", "headcount"]
        .iter()
        .any(|tok| name.contains(tok))
    {
        return true;
    }
    if NON_COUNT_COL_TOKENS.iter().any(|excl| name.contains(excl)) {
        return false;
    }
    ["cnt", "students", "enrollment", "denom", "size"]
        .iter()
        .any(|tok| name.contains(tok))
}

fn is_rate_col(name: &str) -> bool {
    name.contains("rate")
        || name.contains("pct")
        || name.contains("percent")
        || name.contains("ratio")
}

fn rate_column_bound(concepts: &[&OntologyConcept]) -> Option<(f64, &'static str)> {
    let units: HashSet<&str> = concepts.iter().map(|c| c.unit.as_str()).collect();
    if units.contains("rate_0_1") {
        return Some((RATE_0_1_MAX, "[0.0, 1.0]"));
    }
    if units.contains("pct_0_100") {
        return Some((PCT_0_100_MAX, "[0.0, 100.0]"));
    }
    None
}

/// Minimum strictly positive integer value across all batches for a column.
/// Supports Int8..64, UInt8..64, Decimal128 (DuckDB HUGEINT / DECIMAL), and
/// all-integral Float32/Float64 columns.
fn min_positive_integer_value(
    batches: &[RecordBatch],
    col_idx: usize,
    dtype: &DataType,
) -> Option<i128> {
    let mut min_pos: Option<i128> = None;
    let mut update = |v: i128| {
        if v > 0 {
            min_pos = Some(min_pos.map_or(v, |m| m.min(v)));
        }
    };

    match dtype {
        DataType::Int8 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Int8Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::Int16 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Int16Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::Int32 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Int32Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::Int64 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Int64Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::UInt8 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<UInt8Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::UInt16 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<UInt16Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::UInt32 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<UInt32Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::UInt64 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<UInt64Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as i128);
                    }
                }
            }
            min_pos
        }
        DataType::Decimal128(_, scale) => {
            let scale_val = *scale;
            if scale_val <= 0 {
                let mult = 10_i128.saturating_pow((-scale_val) as u32);
                for b in batches {
                    let a = b
                        .column(col_idx)
                        .as_any()
                        .downcast_ref::<Decimal128Array>()?;
                    for i in 0..a.len() {
                        if !a.is_null(i) {
                            update(a.value(i).saturating_mul(mult));
                        }
                    }
                }
                min_pos
            } else {
                let divisor = 10_i128.checked_pow(scale_val as u32)?;
                for b in batches {
                    let a = b
                        .column(col_idx)
                        .as_any()
                        .downcast_ref::<Decimal128Array>()?;
                    for i in 0..a.len() {
                        if !a.is_null(i) {
                            let raw = a.value(i);
                            if raw % divisor != 0 {
                                return None;
                            }
                            update(raw / divisor);
                        }
                    }
                }
                min_pos
            }
        }
        DataType::Float32 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Float32Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        let f = a.value(i) as f64;
                        if f.is_finite() {
                            if f.fract() != 0.0 {
                                return None;
                            }
                            update(f as i128);
                        }
                    }
                }
            }
            min_pos
        }
        DataType::Float64 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Float64Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        let f = a.value(i);
                        if f.is_finite() {
                            if f.fract() != 0.0 {
                                return None;
                            }
                            update(f as i128);
                        }
                    }
                }
            }
            min_pos
        }
        _ => None,
    }
}

/// `(min, max)` finite values for floating-point (and scaled Decimal128) rate
/// columns. Pure integer columns return `None` (matching Python `dtype_kind == "f"`).
fn min_max_float_value(
    batches: &[RecordBatch],
    col_idx: usize,
    dtype: &DataType,
) -> Option<(f64, f64)> {
    let mut min_f: Option<f64> = None;
    let mut max_f: Option<f64> = None;
    let mut update = |f: f64| {
        if f.is_finite() {
            min_f = Some(min_f.map_or(f, |m| m.min(f)));
            max_f = Some(max_f.map_or(f, |m| m.max(f)));
        }
    };

    match dtype {
        DataType::Float32 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Float32Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i) as f64);
                    }
                }
            }
        }
        DataType::Float64 => {
            for b in batches {
                let a = b.column(col_idx).as_any().downcast_ref::<Float64Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update(a.value(i));
                    }
                }
            }
        }
        DataType::Decimal128(_, scale) if *scale > 0 => {
            let denom = 10_f64.powi(*scale as i32);
            for b in batches {
                let a = b
                    .column(col_idx)
                    .as_any()
                    .downcast_ref::<Decimal128Array>()?;
                for i in 0..a.len() {
                    if !a.is_null(i) {
                        update((a.value(i) as f64) / denom);
                    }
                }
            }
        }
        _ => return None,
    }

    match (min_f, max_f) {
        (Some(lo), Some(hi)) => Some((lo, hi)),
        _ => None,
    }
}
