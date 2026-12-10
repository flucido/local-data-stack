//! Pre-tool DuckDB SQL AST guard and Hop-2 GenUI archetype guard (Phase 3D).
//!
//! Rust parity port of `nl_query/ontology_guards.py` backed directly by DuckDB's
//! native `json_serialize_sql(?)` AST (via `medallion::parse_sql_ast_json`), with
//! zero additional SQL parser dependencies:
//!
//!   1. Parse & Read-Only — single `SELECT` / `WITH ... SELECT` / set-operation
//!      statement; rejects DDL/DML, `PIVOT`/`UNPIVOT`, `DESCRIBE`/`SHOW`/`SUMMARIZE`.
//!   2. Table Allowlist   — every `BASE_TABLE` (outside CTE scope) must be in the
//!      active subgraph (`ctx.columns` tables ∪ `extra_allowed_tables`); every
//!      `TABLE_FUNCTION` except `unnest` is blocked.
//!   3. Projections       — blocks `SELECT *`, `alias.*`, `COLUMNS(...)`, whole-row
//!      table structs, and direct/wrapped/windowed/tainted-alias projections of
//!      restricted/hashed columns (allowing safe non-window cardinality aggregates,
//!      semi-joins, and inner key handoffs beneath aggregating outer queries).
//!   4. Required Filters  — table-scoped concept `required_filters` must appear as
//!      conjunctive predicates in active `WHERE` / `INNER JOIN ON` clauses (never
//!      comments, string literals, or `OR` disjunctions).
//!   5. k-Anonymity       — every outer query branch touching a `k`-suppressed
//!      concept must enforce `HAVING COUNT(...) >= k` (directly or via CTEs).
//!   6. Warehouse Grain   — rejects unaggregated fanout on
//!      `mart_cde_school_accountability` / `dim_student_demographics` and missing
//!      `school_year` temporal join keys on `fact_academic_records`.
//!   7. Hop-2 GenUI       — validates component archetype names against the 6
//!      registered React archetypes and matched concepts' allowed archetypes.

use crate::medallion::parse_sql_ast_json;
use crate::ontology_pruner::{OntologyConcept, PackedContext};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeSet, HashMap, HashSet};

/// The six registered React archetypes (`desktop/ui/src/components/registry/`).
pub const REGISTERED_ARCHETYPES: &[&str] = &[
    "KPIGrid",
    "TimeSeriesChart",
    "CategoryBarChart",
    "BudgetVarianceChart",
    "DataTable",
    "FilterBar",
];

/// Always-restricted student identifier / direct PII column names (even when
/// aliased on a view or missing from `ctx.columns`).
const ALWAYS_RESTRICTED_COLS: &[&str] = &[
    "student_id_hash",
    "student_key",
    "student_id_raw",
    "student_id",
    "first_name",
    "last_name",
    "date_of_birth",
    "ssn",
    "email",
    "phone",
    "address",
];

const ALLOWED_TABLE_FUNCTIONS: &[&str] = &["unnest"];

const SAFE_CARDINALITY_AGGS: &[&str] = &[
    "count",
    "count_star",
    "approx_count_distinct",
    "sum",
    "avg",
];

const SAFE_ID_AGGS: &[&str] = &["count", "count_star", "approx_count_distinct"];

const SAFE_COUNT_WRAPPERS: &[&str] = &["min", "max", "least"];

const AGG_FUNC_NAMES: &[&str] = &[
    "count",
    "count_star",
    "approx_count_distinct",
    "sum",
    "avg",
    "min",
    "max",
    "median",
    "quantile_cont",
    "quantile_disc",
    "stddev",
    "stddev_samp",
    "stddev_pop",
    "variance",
    "var_samp",
    "var_pop",
    "string_agg",
    "array_agg",
    "list",
    "first",
    "last",
    "any_value",
    "bool_and",
    "bool_or",
    "bit_and",
    "bit_or",
    "arg_min",
    "arg_max",
];

const MART_SCHOOL_GRAIN_COLS: &[&str] = &["school_name", "cds_code", "school_code", "school_id"];

const MART_COARSE_DIM_COLS: &[&str] = &[
    "academic_year",
    "reporting_category",
    "reporting_category_label",
    "district_name",
    "county_name",
    "aggregate_level",
    "aggregate_level_label",
];

const MART_METRIC_PREFIXES: &[&str] = &[
    "ca_",
    "su_",
    "ex_",
    "en_",
    "ar_",
    "hs_",
    "frpm_",
    "sbac_",
    "elpac_",
    "ela_curr",
    "rs_",
];

const DEMOGRAPHICS_CELL_COLS: &[&str] = &["gender", "ethnicity", "primary_race", "school_id"];

const DEMOGRAPHICS_METRIC_COLS: &[&str] = &[
    "student_count",
    "active_count",
    "avg_age",
    "min_age",
    "max_age",
    "active_rate",
];

const ACADEMIC_YEAR_TABLES: &[&str] = &["dim_students", "fact_attendance", "fact_discipline"];

const FANOUT_SENSITIVE_METRICS: &[&str] = &[
    "attendance_rate",
    "absence_rate",
    "days_absent",
    "days_present",
    "days_enrolled",
    "gpa_points",
];

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct GuardViolation {
    pub kind: String,
    pub message: String,
    pub repair_hint: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct GuardResult {
    pub is_valid: bool,
    pub violations: Vec<GuardViolation>,
}

impl GuardResult {
    pub fn to_slm_feedback(&self) -> String {
        self.violations
            .iter()
            .map(|v| feedback_line(&v.kind, &v.message, &v.repair_hint))
            .collect::<Vec<_>>()
            .join("\n")
    }
}

pub fn feedback_line(kind: &str, message: &str, repair_hint: &str) -> String {
    format!("- [{kind}] {message} Fix: {repair_hint}")
}

/// Sorted full (lowercased) table names referenced by one SQL string (subqueries
/// and derived tables included; CTE names skipped). Unparseable or non-query
/// input returns an empty `Vec` so callers degrade to fail-closed scoping.
pub fn referenced_tables(sql: &str) -> Vec<String> {
    let Ok(ast) = parse_sql_ast_json(sql) else {
        return Vec::new();
    };
    if ast.get("error").and_then(|v| v.as_bool()) == Some(true) {
        return Vec::new();
    }
    let Some(stmts) = ast.get("statements").and_then(|v| v.as_array()) else {
        return Vec::new();
    };
    if stmts.len() != 1 {
        return Vec::new();
    }
    let Some(root) = stmts[0].get("node") else {
        return Vec::new();
    };
    let root_type = node_type(root);
    if !matches!(root_type, "SELECT_NODE" | "SET_OPERATION_NODE" | "CTE_NODE") {
        return Vec::new();
    }
    let mut cte_map = HashMap::new();
    collect_cte_map(root, &mut cte_map);
    let cte_names: HashSet<String> = cte_map.keys().cloned().collect();
    let known = HashSet::new();
    let refs = collect_referenced_tables(root, &known, &cte_names);
    let sorted: BTreeSet<String> = refs.into_iter().collect();
    sorted.into_iter().collect()
}

/// Validate one hop-1 SQL string against the packed ontology context.
///
/// `extra_allowed_tables` carries the BM25-pruned tables in fallback mode (or
/// alongside packed tables) so a no-concept-match question never runs against
/// an empty allowlist. Pure AST analysis — the SQL is never executed.
pub fn validate_hop1_sql(
    sql: &str,
    ctx: &PackedContext,
    extra_allowed_tables: Option<&[String]>,
) -> GuardResult {
    let mut violations: Vec<GuardViolation> = Vec::new();

    if sql.trim().is_empty() {
        violations.push(GuardViolation {
            kind: "non_read_only_statement".to_string(),
            message: "Expected 1 SQL statement, found 0.".to_string(),
            repair_hint: "Emit exactly one read-only SELECT query.".to_string(),
        });
        return GuardResult {
            is_valid: false,
            violations,
        };
    }

    let ast = match parse_sql_ast_json(sql) {
        Ok(v) => v,
        Err(err) => {
            violations.push(GuardViolation {
                kind: "parse_error".to_string(),
                message: format!("DuckDB SQL parse error: {}", err.message),
                repair_hint: "Return a single valid DuckDB SELECT statement.".to_string(),
            });
            return GuardResult {
                is_valid: false,
                violations,
            };
        }
    };

    if ast.get("error").and_then(|v| v.as_bool()) == Some(true) {
        let err_type = ast
            .get("error_type")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        let err_msg = ast
            .get("error_message")
            .and_then(|v| v.as_str())
            .unwrap_or("SQL syntax or statement error");
        let first_line = err_msg.lines().next().unwrap_or(err_msg).trim();
        if err_type == "not implemented" {
            violations.push(GuardViolation {
                kind: "non_read_only_statement".to_string(),
                message: format!("Disallowed statement type: {first_line}"),
                repair_hint: "Only read-only SELECT queries are permitted.".to_string(),
            });
        } else {
            violations.push(GuardViolation {
                kind: "parse_error".to_string(),
                message: format!("DuckDB SQL parse error: {first_line}"),
                repair_hint: "Return a single valid DuckDB SELECT statement.".to_string(),
            });
        }
        return GuardResult {
            is_valid: false,
            violations,
        };
    }

    let stmts = ast
        .get("statements")
        .and_then(|v| v.as_array())
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    if stmts.len() != 1 {
        violations.push(GuardViolation {
            kind: "non_read_only_statement".to_string(),
            message: format!("Expected 1 SQL statement, found {}.", stmts.len()),
            repair_hint: "Emit exactly one read-only SELECT query.".to_string(),
        });
        return GuardResult {
            is_valid: false,
            violations,
        };
    }

    let Some(root) = stmts[0].get("node") else {
        violations.push(GuardViolation {
            kind: "non_read_only_statement".to_string(),
            message: "Missing SELECT query AST node.".to_string(),
            repair_hint: "Only read-only SELECT queries are permitted.".to_string(),
        });
        return GuardResult {
            is_valid: false,
            violations,
        };
    };

    let root_type = node_type(root);
    if !matches!(root_type, "SELECT_NODE" | "SET_OPERATION_NODE" | "CTE_NODE") {
        violations.push(GuardViolation {
            kind: "non_read_only_statement".to_string(),
            message: format!("Disallowed statement type: {root_type}"),
            repair_hint: "Only read-only SELECT queries are permitted.".to_string(),
        });
        return GuardResult {
            is_valid: false,
            violations,
        };
    }

    if let Some(bad_construct) = find_disallowed_query_construct(root) {
        violations.push(GuardViolation {
            kind: "non_read_only_statement".to_string(),
            message: format!("Disallowed query construct: {bad_construct}"),
            repair_hint: "Use standard SELECT queries against listed warehouse tables only."
                .to_string(),
        });
        return GuardResult {
            is_valid: false,
            violations,
        };
    }

    // Active subgraph allowlist & restricted-column map.
    let mut allowed_tables: HashSet<String> = ctx
        .columns
        .iter()
        .map(|c| c.table_name.to_ascii_lowercase())
        .collect();
    if let Some(extras) = extra_allowed_tables {
        for name in extras {
            allowed_tables.insert(name.to_ascii_lowercase());
        }
    }

    let mut col_select_ok: HashMap<String, bool> = ALWAYS_RESTRICTED_COLS
        .iter()
        .map(|&c| (c.to_string(), false))
        .collect();
    for col in &ctx.columns {
        let key = col.col_name.to_ascii_lowercase();
        let prev = col_select_ok.get(&key).copied().unwrap_or(true);
        col_select_ok.insert(key, prev && col.select_ok);
    }

    let mut all_selects: Vec<&Value> = Vec::new();
    collect_all_selects(root, &mut all_selects);

    let mut outer_selects: Vec<&Value> = Vec::new();
    collect_outer_selects(root, &mut outer_selects);

    let mut cte_map: HashMap<String, &Value> = HashMap::new();
    collect_cte_map(root, &mut cte_map);
    let cte_names: HashSet<String> = cte_map.keys().cloned().collect();

    let mut semijoin_select_ids: HashSet<usize> = HashSet::new();
    collect_semijoin_select_ids(root, &mut semijoin_select_ids);

    // Table checks on every SELECT_NODE + whole-tree fallback sweep.
    for select in &all_selects {
        check_tables(select, &allowed_tables, &cte_names, &mut violations);
    }
    let mut existing_unauth_msgs: HashSet<String> = violations
        .iter()
        .filter(|v| v.kind == "unauthorized_table")
        .map(|v| v.message.clone())
        .collect();
    sweep_all_table_nodes(
        root,
        &allowed_tables,
        &cte_names,
        &mut existing_unauth_msgs,
        &mut violations,
    );

    // Propagate restricted-column taint through inner aliases (SEC-4).
    let effective_col_select_ok = propagate_restricted_aliases(&all_selects, &col_select_ok);
    let outer_select_ids: HashSet<usize> = outer_selects.iter().map(|&s| node_id(s)).collect();
    let outer_safe_agg_cols = collect_outer_safe_agg_cols(&outer_selects);
    let outer_aggregates = outer_is_aggregating(&outer_selects);

    for select in &all_selects {
        let sid = node_id(select);
        if outer_select_ids.contains(&sid) {
            check_projections(select, &effective_col_select_ok, &mut violations);
        } else {
            check_inner_projections(
                select,
                &effective_col_select_ok,
                &outer_safe_agg_cols,
                outer_aggregates,
                semijoin_select_ids.contains(&sid),
                &mut violations,
            );
        }
    }

    // Active selects = outer selects + reachable CTE selects (decoy CTEs ignored).
    let active_cte_names = reachable_ctes(&outer_selects, &cte_map);
    let mut active_selects: Vec<&Value> = Vec::new();
    let mut seen_select_ids: HashSet<usize> = HashSet::new();
    let mut active_roots: Vec<&Value> = outer_selects.clone();
    for cname in &active_cte_names {
        if let Some(&cte_node) = cte_map.get(cname) {
            active_roots.push(cte_node);
        }
    }
    for r in active_roots {
        let mut inner = Vec::new();
        collect_all_selects(r, &mut inner);
        for sel in inner {
            if seen_select_ids.insert(node_id(sel)) {
                active_selects.push(sel);
            }
        }
    }

    // Table-scoped concept demands.
    let mut known_tables = allowed_tables.clone();
    known_tables.extend(concept_tables(&ctx.matched_concepts));
    let referenced = collect_referenced_tables(root, &known_tables, &cte_names);
    let scoped = scoped_concepts(&ctx.matched_concepts, &referenced);

    check_required_filters(&active_selects, &scoped, &mut violations);
    check_mart_grain_aggregation(&outer_selects, &referenced, &mut violations);
    check_temporal_join_keys(root, &referenced, &mut violations);
    check_discipline_join_fanout(&outer_selects, &mut violations);

    let needs_k = scoped.iter().any(|c| c.requires_k_suppression);
    if needs_k
        && !statement_enforces_k_min(
            &outer_selects,
            &cte_map,
            &scoped,
            &known_tables,
            ctx.k_anonymity_min,
        )
    {
        violations.push(GuardViolation {
            kind: "missing_k_anonymity_suppression".to_string(),
            message: format!(
                "Query invokes a suppressed metric without a k >= {} cohort guard.",
                ctx.k_anonymity_min
            ),
            repair_hint: format!(
                "Place HAVING COUNT(DISTINCT student_id_hash) >= {} directly after GROUP BY, \
                 before ORDER BY/LIMIT: SELECT … GROUP BY x HAVING COUNT(DISTINCT student_id_hash) \
                 >= {} ORDER BY …",
                ctx.k_anonymity_min, ctx.k_anonymity_min
            ),
        });
    }

    GuardResult {
        is_valid: violations.is_empty(),
        violations,
    }
}

/// Validate a Hop-2 GenUI payload against the registered React archetypes and
/// matched ontology concepts' allowed archetypes.
///
/// Accepts both the desktop multi-component `render_workspace_ui` tool-call envelope
/// (`{"tool": "render_workspace_ui", "arguments": {"components": [...]}}`) and a
/// standalone single-component object (`{"archetype": ...}` / `{"component": ...}`).
pub fn validate_hop2_genui(payload: &Value, ctx: &PackedContext) -> (bool, Vec<String>) {
    let Some(obj) = payload.as_object() else {
        return (
            false,
            vec![feedback_line(
                "invalid_genui_json",
                "Hop 2 payload is not a JSON object.",
                "Return a single valid JSON object with an `archetype` or `components` field.",
            )],
        );
    };

    // Multi-component desktop `render_workspace_ui` payload.
    if let Some(components) = obj
        .get("arguments")
        .and_then(|a| a.get("components"))
        .and_then(|c| c.as_array())
    {
        if components.is_empty() {
            return (
                false,
                vec![feedback_line(
                    "invalid_genui_json",
                    "Hop 2 `arguments.components` array is empty.",
                    "Include 1 to 4 registered React components.",
                )],
            );
        }
        let mut errors = Vec::new();
        for comp in components {
            let (ok, comp_errs) = validate_single_genui_component(comp, ctx);
            if !ok {
                errors.extend(comp_errs);
            }
        }
        return (errors.is_empty(), errors);
    }

    validate_single_genui_component(payload, ctx)
}

fn validate_single_genui_component(comp: &Value, ctx: &PackedContext) -> (bool, Vec<String>) {
    let Some(obj) = comp.as_object() else {
        return (
            false,
            vec![feedback_line(
                "invalid_genui_json",
                "Hop 2 payload is not a JSON object.",
                "Return a single valid JSON object with an `archetype` field.",
            )],
        );
    };

    let candidate = if obj.contains_key("archetype") {
        obj.get("archetype")
    } else {
        obj.get("component")
    };
    let Some(archetype) = candidate.and_then(|v| v.as_str()) else {
        return (
            false,
            vec![feedback_line(
                "invalid_genui_json",
                "Missing `archetype` string in Hop 2 GenUI payload.",
                "Include `\"archetype\"` set to one of the registered React components.",
            )],
        );
    };

    let mut errors = Vec::new();
    if !REGISTERED_ARCHETYPES.contains(&archetype) {
        errors.push(feedback_line(
            "unknown_archetype",
            &format!("Archetype `{archetype}` is not registered in desktop/ui/."),
            &format!("Use one of: {}.", REGISTERED_ARCHETYPES.join(", ")),
        ));
    }

    // DataTable and FilterBar are always allowed; concepts with empty
    // `genui_archetypes` express no preference.
    if !ctx.matched_concepts.is_empty() && archetype != "DataTable" && archetype != "FilterBar" {
        let mut allowed: Vec<&str> = Vec::new();
        for concept in &ctx.matched_concepts {
            for arch in &concept.genui_archetypes {
                if !allowed.contains(&arch.as_str()) {
                    allowed.push(arch.as_str());
                }
            }
        }
        if !allowed.is_empty() && !allowed.contains(&archetype) {
            errors.push(feedback_line(
                "disallowed_archetype_for_metric",
                &format!(
                    "Archetype `{archetype}` is not permitted for the matched ontology metric(s)."
                ),
                &format!("Switch `archetype` to one of: {}.", allowed.join(", ")),
            ));
        }
    }

    (errors.is_empty(), errors)
}

// ── AST navigation helpers ─────────────────────────────────────────────────

fn node_id(val: &Value) -> usize {
    val as *const Value as usize
}

fn node_type(val: &Value) -> &str {
    val.get("type").and_then(|v| v.as_str()).unwrap_or("")
}

fn node_class(val: &Value) -> &str {
    val.get("class").and_then(|v| v.as_str()).unwrap_or("")
}

fn find_disallowed_query_construct(val: &Value) -> Option<String> {
    match val {
        Value::Array(arr) => arr.iter().find_map(find_disallowed_query_construct),
        Value::Object(map) => {
            let t = map.get("type").and_then(|v| v.as_str()).unwrap_or("");
            if t == "SHOW_REF" {
                let show_type = map
                    .get("show_type")
                    .and_then(|v| v.as_str())
                    .unwrap_or("SHOW");
                return Some(show_type.to_string());
            }
            if matches!(t, "PIVOT_REF" | "UNPIVOT_REF") {
                return Some(t.to_string());
            }
            map.values().find_map(find_disallowed_query_construct)
        }
        _ => None,
    }
}

fn collect_all_selects<'a>(val: &'a Value, out: &mut Vec<&'a Value>) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                collect_all_selects(item, out);
            }
        }
        Value::Object(map) => {
            if map.get("type").and_then(|v| v.as_str()) == Some("SELECT_NODE") {
                out.push(val);
            }
            for v in map.values() {
                collect_all_selects(v, out);
            }
        }
        _ => {}
    }
}

fn collect_outer_selects<'a>(node: &'a Value, out: &mut Vec<&'a Value>) {
    match node_type(node) {
        "SELECT_NODE" => out.push(node),
        "SET_OPERATION_NODE" => {
            if let Some(left) = node.get("left") {
                collect_outer_selects(left, out);
            }
            if let Some(right) = node.get("right") {
                collect_outer_selects(right, out);
            }
            if let Some(children) = node.get("children").and_then(|v| v.as_array()) {
                for ch in children {
                    collect_outer_selects(ch, out);
                }
            }
        }
        "CTE_NODE" => {
            if let Some(child) = node.get("child") {
                collect_outer_selects(child, out);
            }
        }
        _ => {}
    }
}

fn collect_cte_map<'a>(val: &'a Value, out: &mut HashMap<String, &'a Value>) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                collect_cte_map(item, out);
            }
        }
        Value::Object(map) => {
            if let Some(entries) = map
                .get("cte_map")
                .and_then(|cm| cm.get("map"))
                .and_then(|m| m.as_array())
            {
                for entry in entries {
                    let key = entry.get("key").and_then(|v| v.as_str());
                    let query_node = entry.get("value").and_then(|v| {
                        v.get("query_node")
                            .or_else(|| v.get("query").and_then(|q| q.get("node")))
                    });
                    if let (Some(key), Some(query_node)) = (key, query_node) {
                        out.insert(key.to_ascii_lowercase(), query_node);
                    }
                }
            }
            for v in map.values() {
                collect_cte_map(v, out);
            }
        }
        _ => {}
    }
}

fn collect_semijoin_select_ids(val: &Value, out: &mut HashSet<usize>) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                collect_semijoin_select_ids(item, out);
            }
        }
        Value::Object(map) => {
            if map.get("class").and_then(|v| v.as_str()) == Some("SUBQUERY")
                || map.get("type").and_then(|v| v.as_str()) == Some("SUBQUERY")
            {
                let sub_type = map
                    .get("subquery_type")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                if matches!(sub_type, "ANY" | "EXISTS") {
                    let sub_node = map
                        .get("subquery")
                        .and_then(|s| s.get("node").or_else(|| s.get("query_node")))
                        .or_else(|| map.get("query_node"));
                    if let Some(sub_node) = sub_node {
                        let mut branches = Vec::new();
                        collect_outer_selects(sub_node, &mut branches);
                        for b in branches {
                            out.insert(node_id(b));
                        }
                    }
                }
            }
            for v in map.values() {
                collect_semijoin_select_ids(v, out);
            }
        }
        _ => {}
    }
}

// ── Table extraction & allowlist ───────────────────────────────────────────

fn base_table_parts(node: &Value) -> Vec<String> {
    let mut parts = Vec::with_capacity(3);
    for key in ["catalog_name", "schema_name", "table_name"] {
        if let Some(s) = node.get(key).and_then(|v| v.as_str()) {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                parts.push(trimmed.to_ascii_lowercase());
            }
        }
    }
    parts
}

fn collect_referenced_tables(
    root: &Value,
    known_tables: &HashSet<String>,
    cte_names: &HashSet<String>,
) -> HashSet<String> {
    let mut out = HashSet::new();
    collect_referenced_tables_rec(root, known_tables, cte_names, &mut out);
    out
}

fn collect_referenced_tables_rec(
    val: &Value,
    known_tables: &HashSet<String>,
    cte_names: &HashSet<String>,
    out: &mut HashSet<String>,
) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                collect_referenced_tables_rec(item, known_tables, cte_names, out);
            }
        }
        Value::Object(map) => {
            if map.get("type").and_then(|v| v.as_str()) == Some("BASE_TABLE") {
                let parts = base_table_parts(val);
                if !parts.is_empty() {
                    let full_name = parts.join(".");
                    if !(parts.len() == 1 && cte_names.contains(&full_name)) {
                        out.insert(full_name.clone());
                        if parts.len() == 1 {
                            for known in known_tables {
                                if known.rsplit('.').next() == Some(full_name.as_str()) {
                                    out.insert(known.clone());
                                }
                            }
                        }
                    }
                }
            }
            for v in map.values() {
                collect_referenced_tables_rec(v, known_tables, cte_names, out);
            }
        }
        _ => {}
    }
}

pub(crate) fn concept_tables(concepts: &[OntologyConcept]) -> HashSet<String> {
    concepts
        .iter()
        .flat_map(|c| c.required_tables.iter())
        .map(|t| t.to_ascii_lowercase())
        .collect()
}

pub(crate) fn scoped_concepts<'a>(
    concepts: &'a [OntologyConcept],
    tables: &HashSet<String>,
) -> Vec<&'a OntologyConcept> {
    concepts
        .iter()
        .filter(|c| {
            c.required_tables
                .iter()
                .any(|t| tables.contains(&t.to_ascii_lowercase()))
        })
        .collect()
}

fn check_tables(
    select: &Value,
    allowed_tables: &HashSet<String>,
    cte_names: &HashSet<String>,
    violations: &mut Vec<GuardViolation>,
) {
    if let Some(from_table) = select.get("from_table") {
        validate_from_tree(from_table, allowed_tables, cte_names, violations);
    }
}

fn validate_from_tree(
    factor: &Value,
    allowed_tables: &HashSet<String>,
    cte_names: &HashSet<String>,
    violations: &mut Vec<GuardViolation>,
) {
    match node_type(factor) {
        "JOIN" => {
            if let Some(left) = factor.get("left") {
                validate_from_tree(left, allowed_tables, cte_names, violations);
            }
            if let Some(right) = factor.get("right") {
                validate_from_tree(right, allowed_tables, cte_names, violations);
            }
        }
        "BASE_TABLE" => validate_base_table(factor, allowed_tables, cte_names, violations),
        "TABLE_FUNCTION" | "TABLE_FUNCTION_REF" => validate_table_function(factor, violations),
        _ => {}
    }
}

fn validate_base_table(
    node: &Value,
    allowed_tables: &HashSet<String>,
    cte_names: &HashSet<String>,
    violations: &mut Vec<GuardViolation>,
) {
    let parts = base_table_parts(node);
    if parts.is_empty() {
        return;
    }
    let full_name = parts.join(".");
    if parts.len() == 1 && cte_names.contains(&full_name) {
        return;
    }
    if allowed_tables.contains(&full_name) {
        return;
    }
    if parts.len() == 1
        && allowed_tables
            .iter()
            .any(|t| t.rsplit('.').next() == Some(full_name.as_str()))
    {
        return;
    }
    let mut sorted_allowed: Vec<&str> = allowed_tables.iter().map(String::as_str).collect();
    sorted_allowed.sort_unstable();
    let repair_hint = if sorted_allowed.is_empty() {
        "Use only the tables listed in the schema prompt.".to_string()
    } else {
        format!(
            "Use only permitted warehouse tables: {}.",
            sorted_allowed.join(", ")
        )
    };
    violations.push(GuardViolation {
        kind: "unauthorized_table".to_string(),
        message: format!("Table `{full_name}` is not in the active ontology subgraph."),
        repair_hint,
    });
}

fn validate_table_function(node: &Value, violations: &mut Vec<GuardViolation>) {
    let fn_name = node
        .get("function")
        .and_then(|f| f.get("function_name"))
        .and_then(|v| v.as_str())
        .unwrap_or("unknown")
        .to_ascii_lowercase();
    if !ALLOWED_TABLE_FUNCTIONS.contains(&fn_name.as_str()) {
        violations.push(GuardViolation {
            kind: "unauthorized_table".to_string(),
            message: format!("Table function `{fn_name}` is not permitted in warehouse queries."),
            repair_hint: "Use only the tables listed under [TABLES].".to_string(),
        });
    }
}

fn sweep_all_table_nodes(
    val: &Value,
    allowed_tables: &HashSet<String>,
    cte_names: &HashSet<String>,
    existing_msgs: &mut HashSet<String>,
    violations: &mut Vec<GuardViolation>,
) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                sweep_all_table_nodes(item, allowed_tables, cte_names, existing_msgs, violations);
            }
        }
        Value::Object(map) => {
            let t = map.get("type").and_then(|v| v.as_str()).unwrap_or("");
            if t == "BASE_TABLE" || t == "TABLE_FUNCTION" || t == "TABLE_FUNCTION_REF" {
                let mut extra = Vec::new();
                if t == "BASE_TABLE" {
                    validate_base_table(val, allowed_tables, cte_names, &mut extra);
                } else {
                    validate_table_function(val, &mut extra);
                }
                for v in extra {
                    if existing_msgs.insert(v.message.clone()) {
                        violations.push(v);
                    }
                }
            }
            for v in map.values() {
                sweep_all_table_nodes(v, allowed_tables, cte_names, existing_msgs, violations);
            }
        }
        _ => {}
    }
}

// ── Projections & restricted column tainting (SEC-4) ───────────────────────

fn select_relation_bindings(
    select: &Value,
    col_select_ok: &HashMap<String, bool>,
) -> HashSet<String> {
    let mut bindings = HashSet::new();
    if let Some(ft) = select.get("from_table") {
        collect_from_bindings(ft, col_select_ok, &mut bindings);
    }
    bindings
}

fn collect_from_bindings(
    factor: &Value,
    col_select_ok: &HashMap<String, bool>,
    out: &mut HashSet<String>,
) {
    match node_type(factor) {
        "JOIN" => {
            if let Some(left) = factor.get("left") {
                collect_from_bindings(left, col_select_ok, out);
            }
            if let Some(right) = factor.get("right") {
                collect_from_bindings(right, col_select_ok, out);
            }
        }
        "BASE_TABLE" => {
            if let Some(alias) = factor.get("alias").and_then(|v| v.as_str()) {
                let a = alias.trim().to_ascii_lowercase();
                if !a.is_empty() {
                    out.insert(a);
                }
            }
            if let Some(tname) = factor.get("table_name").and_then(|v| v.as_str()) {
                let t = tname.trim().to_ascii_lowercase();
                if !t.is_empty() && !col_select_ok.contains_key(&t) {
                    out.insert(t);
                }
            }
        }
        "SUBQUERY" | "TABLE_FUNCTION" | "TABLE_FUNCTION_REF" => {
            if let Some(alias) = factor.get("alias").and_then(|v| v.as_str()) {
                let a = alias.trim().to_ascii_lowercase();
                if !a.is_empty() {
                    out.insert(a);
                }
            }
        }
        _ => {}
    }
}

fn is_safe_cardinality_agg(node: &Value) -> bool {
    if node_type(node) != "FUNCTION" {
        return false;
    }
    let fn_name = node
        .get("function_name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    SAFE_CARDINALITY_AGGS.contains(&fn_name.as_str())
}

fn is_safe_id_agg(node: &Value) -> bool {
    if node_type(node) != "FUNCTION" {
        return false;
    }
    let fn_name = node
        .get("function_name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    SAFE_ID_AGGS.contains(&fn_name.as_str())
}

fn is_window_node(node: &Value) -> bool {
    node_class(node) == "WINDOW" || node_type(node).starts_with("WINDOW")
}

fn is_subquery_or_select(node: &Value) -> bool {
    let t = node_type(node);
    let c = node_class(node);
    c == "SUBQUERY" || matches!(t, "SUBQUERY" | "SELECT_NODE" | "SET_OPERATION_NODE" | "CTE_NODE")
}

fn column_ref_parts(node: &Value) -> Option<Vec<String>> {
    if node_type(node) != "COLUMN_REF" && node_class(node) != "COLUMN_REF" {
        return None;
    }
    let arr = node.get("column_names")?.as_array()?;
    let parts: Vec<String> = arr
        .iter()
        .filter_map(|v| v.as_str())
        .map(|s| s.to_ascii_lowercase())
        .collect();
    if parts.is_empty() {
        None
    } else {
        Some(parts)
    }
}

fn expr_tainted_by_restricted(expr: &Value, col_select_ok: &HashMap<String, bool>) -> bool {
    expr_tainted_rec(expr, col_select_ok, false)
}

fn expr_tainted_rec(
    val: &Value,
    col_select_ok: &HashMap<String, bool>,
    in_window: bool,
) -> bool {
    match val {
        Value::Array(arr) => arr
            .iter()
            .any(|v| expr_tainted_rec(v, col_select_ok, in_window)),
        Value::Object(map) => {
            if is_subquery_or_select(val) {
                return false;
            }
            if is_window_node(val) {
                return map
                    .values()
                    .any(|v| expr_tainted_rec(v, col_select_ok, true));
            }
            if !in_window && is_safe_cardinality_agg(val) {
                return false;
            }
            if let Some(parts) = column_ref_parts(val) {
                if let Some(bare) = parts.last() {
                    return col_select_ok.get(bare) == Some(&false);
                }
                return false;
            }
            map.values()
                .any(|v| expr_tainted_rec(v, col_select_ok, in_window))
        }
        _ => false,
    }
}

fn propagate_restricted_aliases(
    all_selects: &[&Value],
    col_select_ok: &HashMap<String, bool>,
) -> HashMap<String, bool> {
    let mut effective = col_select_ok.clone();
    for _ in 0..5 {
        let mut changed = false;
        for select in all_selects {
            let Some(items) = select.get("select_list").and_then(|v| v.as_array()) else {
                continue;
            };
            for item in items {
                let alias_name = item
                    .get("alias")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                if alias_name.is_empty() || effective.get(&alias_name) == Some(&false) {
                    continue;
                }
                if expr_tainted_by_restricted(item, &effective) {
                    effective.insert(alias_name, false);
                    changed = true;
                }
            }
        }
        if !changed {
            break;
        }
    }
    effective
}

fn collect_outer_safe_agg_cols(outer_selects: &[&Value]) -> HashSet<String> {
    let mut agg_cols = HashSet::new();
    for select in outer_selects {
        if let Some(items) = select.get("select_list").and_then(|v| v.as_array()) {
            for item in items {
                collect_safe_id_agg_cols_rec(item, false, &mut agg_cols);
            }
        }
        if let Some(having) = select.get("having") {
            if !having.is_null() {
                collect_safe_id_agg_cols_rec(having, false, &mut agg_cols);
            }
        }
    }
    agg_cols
}

fn collect_safe_id_agg_cols_rec(val: &Value, in_window: bool, out: &mut HashSet<String>) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                collect_safe_id_agg_cols_rec(item, in_window, out);
            }
        }
        Value::Object(map) => {
            if is_subquery_or_select(val) {
                return;
            }
            if is_window_node(val) {
                for v in map.values() {
                    collect_safe_id_agg_cols_rec(v, true, out);
                }
                return;
            }
            if !in_window && is_safe_id_agg(val) {
                collect_bare_column_names(val, out);
                return;
            }
            for v in map.values() {
                collect_safe_id_agg_cols_rec(v, in_window, out);
            }
        }
        _ => {}
    }
}

fn collect_bare_column_names(val: &Value, out: &mut HashSet<String>) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                collect_bare_column_names(item, out);
            }
        }
        Value::Object(map) => {
            if let Some(parts) = column_ref_parts(val) {
                if let Some(bare) = parts.last() {
                    out.insert(bare.clone());
                }
            }
            for v in map.values() {
                collect_bare_column_names(v, out);
            }
        }
        _ => {}
    }
}

fn outer_is_aggregating(outer_selects: &[&Value]) -> bool {
    if outer_selects.is_empty() {
        return false;
    }
    for select in outer_selects {
        let has_group = select
            .get("group_expressions")
            .and_then(|v| v.as_array())
            .is_some_and(|a| !a.is_empty());
        if has_group {
            continue;
        }
        let has_agg = select
            .get("select_list")
            .and_then(|v| v.as_array())
            .is_some_and(|items| items.iter().any(expr_has_safe_cardinality_agg));
        if !has_agg {
            return false;
        }
    }
    true
}

fn expr_has_safe_cardinality_agg(val: &Value) -> bool {
    match val {
        Value::Array(arr) => arr.iter().any(expr_has_safe_cardinality_agg),
        Value::Object(map) => {
            if is_subquery_or_select(val) || is_window_node(val) {
                return false;
            }
            if is_safe_cardinality_agg(val) {
                return true;
            }
            map.values().any(expr_has_safe_cardinality_agg)
        }
        _ => false,
    }
}

fn select_group_by_cols(select: &Value) -> HashSet<String> {
    let mut cols = HashSet::new();
    if let Some(groups) = select.get("group_expressions") {
        collect_bare_column_names(groups, &mut cols);
    }
    cols
}

fn is_wildcard_projection(expr: &Value) -> bool {
    node_class(expr) == "STAR" || node_type(expr) == "STAR"
}

fn check_projections(
    select: &Value,
    col_select_ok: &HashMap<String, bool>,
    violations: &mut Vec<GuardViolation>,
) {
    let relation_bindings = select_relation_bindings(select, col_select_ok);
    let Some(items) = select.get("select_list").and_then(|v| v.as_array()) else {
        return;
    };
    for item in items {
        if is_wildcard_projection(item) {
            violations.push(GuardViolation {
                kind: "wildcard_projection_blocked".to_string(),
                message: "SELECT * is blocked to prevent leaking non-selectable columns."
                    .to_string(),
                repair_hint: "Explicitly list only permitted columns in the SELECT clause."
                    .to_string(),
            });
        } else {
            check_direct_column_projection(item, col_select_ok, &relation_bindings, violations);
        }
    }
}

fn check_inner_projections(
    select: &Value,
    col_select_ok: &HashMap<String, bool>,
    outer_safe_agg_cols: &HashSet<String>,
    outer_aggregates: bool,
    is_semijoin: bool,
    violations: &mut Vec<GuardViolation>,
) {
    let relation_bindings = select_relation_bindings(select, col_select_ok);
    let inner_group_cols = if outer_aggregates {
        select_group_by_cols(select)
    } else {
        HashSet::new()
    };
    let Some(items) = select.get("select_list").and_then(|v| v.as_array()) else {
        return;
    };
    for item in items {
        if is_wildcard_projection(item) {
            violations.push(GuardViolation {
                kind: "wildcard_projection_blocked".to_string(),
                message: "SELECT * is blocked to prevent leaking non-selectable columns."
                    .to_string(),
                repair_hint: "Explicitly list only permitted columns in the SELECT clause."
                    .to_string(),
            });
            continue;
        }
        if is_semijoin {
            continue;
        }
        if let Some(parts) = column_ref_parts(item) {
            if let Some(raw_col) = parts.last() {
                let alias = item
                    .get("alias")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                let projected_name = if alias.is_empty() {
                    raw_col.as_str()
                } else {
                    alias.as_str()
                };
                if !projected_name.is_empty() && outer_safe_agg_cols.contains(projected_name) {
                    continue;
                }
                if outer_aggregates && inner_group_cols.contains(raw_col) {
                    continue;
                }
            }
        }
        check_direct_column_projection(item, col_select_ok, &relation_bindings, violations);
    }
}

fn check_direct_column_projection(
    expr: &Value,
    col_select_ok: &HashMap<String, bool>,
    relation_bindings: &HashSet<String>,
    violations: &mut Vec<GuardViolation>,
) {
    let mut seen: HashSet<String> = HashSet::new();
    let mut wildcard_flagged = false;
    check_direct_col_rec(
        expr,
        col_select_ok,
        relation_bindings,
        false,
        &mut seen,
        &mut wildcard_flagged,
        violations,
    );
}

fn check_direct_col_rec(
    val: &Value,
    col_select_ok: &HashMap<String, bool>,
    relation_bindings: &HashSet<String>,
    in_window: bool,
    seen: &mut HashSet<String>,
    wildcard_flagged: &mut bool,
    violations: &mut Vec<GuardViolation>,
) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                check_direct_col_rec(
                    item,
                    col_select_ok,
                    relation_bindings,
                    in_window,
                    seen,
                    wildcard_flagged,
                    violations,
                );
            }
        }
        Value::Object(map) => {
            if is_subquery_or_select(val) {
                return;
            }
            if is_window_node(val) {
                for v in map.values() {
                    check_direct_col_rec(
                        v,
                        col_select_ok,
                        relation_bindings,
                        true,
                        seen,
                        wildcard_flagged,
                        violations,
                    );
                }
                return;
            }
            if !in_window && is_safe_cardinality_agg(val) {
                return;
            }
            if is_wildcard_projection(val) {
                if !*wildcard_flagged {
                    *wildcard_flagged = true;
                    violations.push(GuardViolation {
                        kind: "wildcard_projection_blocked".to_string(),
                        message:
                            "Wildcard expression is blocked to prevent leaking non-selectable columns."
                                .to_string(),
                        repair_hint:
                            "Explicitly list only permitted columns in the SELECT clause."
                                .to_string(),
                    });
                }
                return;
            }
            if let Some(parts) = column_ref_parts(val) {
                let bare = parts.last().unwrap();
                let is_qualified = parts.len() > 1;
                if !is_qualified && relation_bindings.contains(bare) {
                    let key = format!("__rel__:{bare}");
                    if seen.insert(key) {
                        violations.push(GuardViolation {
                            kind: "restricted_column_projection".to_string(),
                            message: format!(
                                "Whole-row projection of table/alias `{bare}` is blocked."
                            ),
                            repair_hint:
                                "Explicitly list only permitted columns in the SELECT clause."
                                    .to_string(),
                        });
                    }
                    return;
                }
                if col_select_ok.get(bare) == Some(&false) && seen.insert(bare.clone()) {
                    let repair_hint = if is_qualified {
                        format!("Aggregate `{bare}` instead of selecting it directly.")
                    } else {
                        format!(
                            "Aggregate `{bare}` (e.g., COUNT(DISTINCT {bare})) instead of selecting it directly."
                        )
                    };
                    violations.push(GuardViolation {
                        kind: "restricted_column_projection".to_string(),
                        message: format!(
                            "Direct projection of restricted/hashed column `{bare}` is blocked."
                        ),
                        repair_hint,
                    });
                }
                return;
            }
            for v in map.values() {
                check_direct_col_rec(
                    v,
                    col_select_ok,
                    relation_bindings,
                    in_window,
                    seen,
                    wildcard_flagged,
                    violations,
                );
            }
        }
        _ => {}
    }
}

// ── Warehouse grain & temporal join correctness guards ─────────────────────

fn select_has_distinct(select: &Value) -> bool {
    select
        .get("modifiers")
        .and_then(|v| v.as_array())
        .is_some_and(|mods| {
            mods.iter()
                .any(|m| node_type(m) == "DISTINCT_MODIFIER")
        })
}

fn expr_has_any_agg_or_window(val: &Value) -> bool {
    match val {
        Value::Array(arr) => arr.iter().any(expr_has_any_agg_or_window),
        Value::Object(map) => {
            if is_subquery_or_select(val) {
                return false;
            }
            if is_window_node(val) {
                return true;
            }
            if node_type(val) == "FUNCTION" {
                let fn_name = map
                    .get("function_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_ascii_lowercase();
                if AGG_FUNC_NAMES.contains(&fn_name.as_str()) {
                    return true;
                }
            }
            map.values().any(expr_has_any_agg_or_window)
        }
        _ => false,
    }
}

fn collect_unaggregated_select_cols_ordered(items: &[Value]) -> Vec<String> {
    let mut cols = Vec::new();
    let mut seen = HashSet::new();
    for item in items {
        if !expr_has_any_agg_or_window(item) {
            let mut item_cols = HashSet::new();
            collect_bare_column_names(item, &mut item_cols);
            let mut sorted: Vec<String> = item_cols.into_iter().collect();
            sorted.sort();
            for c in sorted {
                if seen.insert(c.clone()) {
                    cols.push(c);
                }
            }
        }
    }
    cols
}

fn suggest_mart_agg_expr(col: &str) -> String {
    if col.ends_with("_pct")
        || col.contains("rate")
        || col.contains("status")
        || col.contains("score")
    {
        format!("ROUND(AVG({col}), 2) AS avg_{col}")
    } else {
        format!("SUM({col}) AS total_{col}")
    }
}

fn suggest_demo_agg_expr(col: &str) -> String {
    match col {
        "min_age" => "MIN(min_age) AS min_age".to_string(),
        "max_age" => "MAX(max_age) AS max_age".to_string(),
        "avg_age" | "active_rate" => format!("ROUND(AVG({col}), 2) AS {col}"),
        _ => format!("SUM({col}) AS total_{col}"),
    }
}

fn check_mart_grain_aggregation(
    outer_selects: &[&Value],
    referenced: &HashSet<String>,
    violations: &mut Vec<GuardViolation>,
) {
    if referenced
        .iter()
        .any(|t| t.ends_with("mart_cde_school_accountability"))
    {
        for select in outer_selects {
            if select_has_distinct(select) {
                continue;
            }
            let Some(items) = select.get("select_list").and_then(|v| v.as_array()) else {
                continue;
            };
            let mut projected_cols = HashSet::new();
            for item in items {
                collect_bare_column_names(item, &mut projected_cols);
            }
            if MART_SCHOOL_GRAIN_COLS
                .iter()
                .any(|&c| projected_cols.contains(c))
            {
                continue;
            }
            let unagg_ordered = collect_unaggregated_select_cols_ordered(items);
            let dim_cols: Vec<&str> = unagg_ordered
                .iter()
                .map(String::as_str)
                .filter(|c| MART_COARSE_DIM_COLS.contains(c))
                .collect();
            let metric_cols: Vec<&str> = unagg_ordered
                .iter()
                .map(String::as_str)
                .filter(|c| MART_METRIC_PREFIXES.iter().any(|&p| c.starts_with(p)))
                .collect();
            if !dim_cols.is_empty() && !metric_cols.is_empty() {
                let agg_exprs: Vec<String> = metric_cols
                    .iter()
                    .map(|&m| suggest_mart_agg_expr(m))
                    .collect();
                let dims_csv = dim_cols.join(", ");
                let metrics_backticked = metric_cols
                    .iter()
                    .map(|m| format!("`{m}`"))
                    .collect::<Vec<_>>()
                    .join(", ");
                violations.push(GuardViolation {
                    kind: "unaggregated_mart_grain".to_string(),
                    message: format!(
                        "Column(s) {metrics_backticked} on `main_analytics.mart_cde_school_accountability` \
                         are unaggregated without `school_name`/`cds_code`."
                    ),
                    repair_hint: format!(
                        "Rewrite SELECT as `SELECT {dims_csv}, {}` and add `GROUP BY {dims_csv}` \
                         before ORDER BY (do not put metric columns in GROUP BY).",
                        agg_exprs.join(", ")
                    ),
                });
                break;
            }
        }
    }

    if referenced
        .iter()
        .any(|t| t.ends_with("dim_student_demographics"))
    {
        for select in outer_selects {
            if select_has_distinct(select) {
                continue;
            }
            let Some(items) = select.get("select_list").and_then(|v| v.as_array()) else {
                continue;
            };
            let mut projected_cols = HashSet::new();
            for item in items {
                collect_bare_column_names(item, &mut projected_cols);
            }
            if DEMOGRAPHICS_CELL_COLS
                .iter()
                .any(|&c| projected_cols.contains(c))
            {
                continue;
            }
            let unagg_ordered = collect_unaggregated_select_cols_ordered(items);
            let metric_cols: Vec<&str> = unagg_ordered
                .iter()
                .map(String::as_str)
                .filter(|c| DEMOGRAPHICS_METRIC_COLS.contains(c))
                .collect();
            if projected_cols.contains("grade_level") && !metric_cols.is_empty() {
                let agg_exprs: Vec<String> = metric_cols
                    .iter()
                    .map(|&m| suggest_demo_agg_expr(m))
                    .collect();
                let metrics_backticked = metric_cols
                    .iter()
                    .map(|m| format!("`{m}`"))
                    .collect::<Vec<_>>()
                    .join(", ");
                violations.push(GuardViolation {
                    kind: "unaggregated_mart_grain".to_string(),
                    message: format!(
                        "Column(s) {metrics_backticked} on `main_core.dim_student_demographics` \
                         are unaggregated when summarizing by `grade_level`."
                    ),
                    repair_hint: format!(
                        "Rewrite SELECT as `SELECT grade_level, {}` and add `GROUP BY grade_level` \
                         before ORDER BY (do not put metric columns in GROUP BY).",
                        agg_exprs.join(", ")
                    ),
                });
                break;
            }
        }
    }
}

fn check_discipline_join_fanout(outer_selects: &[&Value], violations: &mut Vec<GuardViolation>) {
    for select in outer_selects {
        let direct_tables: HashSet<String> = direct_from_join_names(select)
            .into_iter()
            .filter_map(|(name, _)| name.rsplit('.').next().map(str::to_string))
            .collect();
        if !direct_tables.contains("fact_discipline") {
            continue;
        }
        if !direct_tables.contains("fact_attendance")
            && !direct_tables.contains("fact_academic_records")
        {
            continue;
        }
        let Some(items) = select.get("select_list").and_then(|v| v.as_array()) else {
            continue;
        };
        let aggregates_sensitive = items.iter().any(expr_aggregates_fanout_metric);
        if aggregates_sensitive {
            violations.push(GuardViolation {
                kind: "discipline_join_fanout".to_string(),
                message: "Directly JOINing `main_core.fact_discipline` while averaging or summing \
                          attendance/GPA rows double-counts students who have multiple discipline \
                          incidents."
                    .to_string(),
                repair_hint: "Filter with a semi-join instead of JOINing fact_discipline directly: \
                              WHERE a.student_id_hash IN (SELECT DISTINCT student_id_hash FROM \
                              main_core.fact_discipline WHERE academic_year = 'YYYY-YYYY' AND \
                              suspension_days > 0)."
                    .to_string(),
            });
            return;
        }
    }
}

fn expr_aggregates_fanout_metric(val: &Value) -> bool {
    match val {
        Value::Array(arr) => arr.iter().any(expr_aggregates_fanout_metric),
        Value::Object(map) => {
            if is_subquery_or_select(val) {
                return false;
            }
            if node_type(val) == "FUNCTION" {
                let fn_name = map
                    .get("function_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_ascii_lowercase();
                if matches!(fn_name.as_str(), "avg" | "sum") {
                    let mut cols = HashSet::new();
                    for arg in function_arg_exprs(val) {
                        collect_bare_column_names(arg, &mut cols);
                    }
                    if FANOUT_SENSITIVE_METRICS.iter().any(|&m| cols.contains(m)) {
                        return true;
                    }
                }
            }
            map.values().any(expr_aggregates_fanout_metric)
        }
        _ => false,
    }
}

fn check_temporal_join_keys(
    root: &Value,
    referenced: &HashSet<String>,
    violations: &mut Vec<GuardViolation>,
) {
    let bare_refs: HashSet<&str> = referenced
        .iter()
        .filter_map(|t| t.rsplit('.').next())
        .collect();
    if !bare_refs.contains("fact_academic_records")
        || !ACADEMIC_YEAR_TABLES.iter().any(|t| bare_refs.contains(t))
    {
        return;
    }
    let mut all_cols = HashSet::new();
    collect_bare_column_names(root, &mut all_cols);
    if all_cols.contains("academic_year") && !all_cols.contains("school_year") {
        violations.push(GuardViolation {
            kind: "missing_temporal_join_key".to_string(),
            message: "Joining `main_core.fact_academic_records` (`school_year`) to a multi-year \
                      student table (`academic_year`) without matching `school_year = academic_year` \
                      mixes grades from multiple academic years."
                .to_string(),
            repair_hint: "Join on BOTH student_id_hash AND year (`ar.school_year = s.academic_year`) \
                          and filter `ar.school_year = 'YYYY-YYYY'`."
                .to_string(),
        });
    }
}

// ── Required filters (conjunctive WHERE / INNER JOIN ON predicates) ────────

fn check_required_filters(
    active_selects: &[&Value],
    concepts: &[&OntologyConcept],
    violations: &mut Vec<GuardViolation>,
) {
    let mut conjunctive_preds: Vec<&Value> = Vec::new();
    for select in active_selects {
        if let Some(where_clause) = select.get("where_clause") {
            if !where_clause.is_null() {
                flatten_conjuncts(where_clause, &mut conjunctive_preds);
            }
        }
        if let Some(from_table) = select.get("from_table") {
            collect_inner_join_conjuncts(from_table, &mut conjunctive_preds);
        }
    }

    let mut canonical_preds: HashSet<(String, String, String)> = HashSet::new();
    let mut complex_signatures: HashSet<String> = HashSet::new();
    for pred in &conjunctive_preds {
        if let Some(canon) = canonical_predicate(pred) {
            canonical_preds.insert(canon);
        }
        complex_signatures.insert(canonical_expr_signature(pred));
    }

    for concept in concepts {
        for required_filter in &concept.required_filters {
            if !required_filter_satisfied(required_filter, &canonical_preds, &complex_signatures) {
                violations.push(GuardViolation {
                    kind: "missing_required_filter".to_string(),
                    message: format!(
                        "Metric `{}` requires filter `{}`.",
                        concept.label, required_filter
                    ),
                    repair_hint: format!("Include `{required_filter}` in the WHERE clause."),
                });
            }
        }
    }
}

fn flatten_conjuncts<'a>(expr: &'a Value, out: &mut Vec<&'a Value>) {
    if node_type(expr) == "CONJUNCTION_AND" {
        if let Some(children) = expr.get("children").and_then(|v| v.as_array()) {
            for ch in children {
                flatten_conjuncts(ch, out);
            }
            return;
        }
    }
    out.push(expr);
}

fn collect_inner_join_conjuncts<'a>(factor: &'a Value, out: &mut Vec<&'a Value>) {
    if node_type(factor) != "JOIN" {
        return;
    }
    if let Some(left) = factor.get("left") {
        collect_inner_join_conjuncts(left, out);
    }
    if let Some(right) = factor.get("right") {
        collect_inner_join_conjuncts(right, out);
    }
    let join_type = factor
        .get("join_type")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_ascii_uppercase();
    if !matches!(join_type.as_str(), "LEFT" | "RIGHT" | "OUTER" | "FULL") {
        if let Some(cond) = factor.get("condition") {
            if !cond.is_null() {
                flatten_conjuncts(cond, out);
            }
        }
    }
}

fn flip_op(op: &str) -> &'static str {
    match op {
        ">=" => "<=",
        "<=" => ">=",
        ">" => "<",
        "<" => ">",
        "=" => "=",
        "!=" => "!=",
        _ => "=",
    }
}

fn canonical_predicate(expr: &Value) -> Option<(String, String, String)> {
    let mut op = match node_type(expr) {
        "COMPARE_GREATERTHANOREQUALTO" => ">=",
        "COMPARE_GREATERTHAN" => ">",
        "COMPARE_LESSTHANOREQUALTO" => "<=",
        "COMPARE_LESSTHAN" => "<",
        "COMPARE_EQUAL" => "=",
        "COMPARE_NOTEQUAL" => "!=",
        _ => return None,
    };
    let left = expr.get("left")?;
    let right = expr.get("right")?;

    let (col, mut val) = if let (Some(lparts), Some(rlit)) =
        (column_ref_parts(left), canonical_literal(right))
    {
        (lparts.last()?.clone(), rlit)
    } else if let (Some(rparts), Some(llit)) = (column_ref_parts(right), canonical_literal(left)) {
        op = flip_op(op);
        (rparts.last()?.clone(), llit)
    } else {
        return None;
    };

    // Normalize strict integer bounds (`col > 30` <-> `col >= 31`).
    if op == ">" {
        if let Ok(n) = val.parse::<i64>() {
            op = ">=";
            val = (n + 1).to_string();
        }
    } else if op == "<" {
        if let Ok(n) = val.parse::<i64>() {
            op = "<=";
            val = (n - 1).to_string();
        }
    }

    Some((col, op.to_string(), val))
}

fn function_arg_exprs(expr: &Value) -> Vec<&Value> {
    if let Some(args) = expr.get("arguments").and_then(|v| v.as_array()) {
        return args.iter().filter_map(|a| a.get("expression")).collect();
    }
    if let Some(children) = expr.get("children").and_then(|v| v.as_array()) {
        return children.iter().collect();
    }
    Vec::new()
}

fn canonical_literal(expr: &Value) -> Option<String> {
    match node_type(expr) {
        "VALUE_CONSTANT" => {
            // DuckDB 1.5+ (`libduckdb-sys 1.20000+`) emits `literal: { kind, text }`.
            if let Some(lit_obj) = expr.get("literal") {
                let kind = lit_obj
                    .get("kind")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_ascii_uppercase();
                let text = lit_obj.get("text").and_then(|v| v.as_str())?;
                return match kind.as_str() {
                    "NULL" => None,
                    "BOOLEAN" => match text.to_ascii_lowercase().as_str() {
                        "t" | "true" | "1" => Some("true".to_string()),
                        "f" | "false" | "0" => Some("false".to_string()),
                        _ => None,
                    },
                    "INTEGER" => text.parse::<i64>().ok().map(|i| i.to_string()),
                    "NUMERIC" | "FLOAT" | "DOUBLE" | "DECIMAL" => {
                        let f = text.parse::<f64>().ok()?;
                        if !f.is_finite() {
                            return None;
                        }
                        if f.fract() == 0.0 && f >= i64::MIN as f64 && f <= i64::MAX as f64 {
                            Some((f as i64).to_string())
                        } else {
                            Some(f.to_string())
                        }
                    }
                    "STRING" | "VARCHAR" => Some(format!("'{}'", text.to_ascii_lowercase())),
                    _ => Some(format!("'{}'", text.to_ascii_lowercase())),
                };
            }

            // DuckDB 1.4 schema: `value: { type: { id }, is_null, value }`.
            let val_obj = expr.get("value")?;
            if val_obj.get("is_null").and_then(|v| v.as_bool()) == Some(true) {
                return None;
            }
            let type_id = val_obj
                .get("type")
                .and_then(|t| t.get("id"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_ascii_uppercase();
            let raw = val_obj.get("value")?;
            if type_id == "BOOLEAN" {
                if let Some(b) = raw.as_bool() {
                    return Some(if b { "true" } else { "false" }.to_string());
                }
                if let Some(s) = raw.as_str() {
                    return match s.to_ascii_lowercase().as_str() {
                        "t" | "true" | "1" => Some("true".to_string()),
                        "f" | "false" | "0" => Some("false".to_string()),
                        _ => None,
                    };
                }
                return None;
            }
            if let Some(i) = raw.as_i64() {
                return Some(i.to_string());
            }
            if let Some(u) = raw.as_u64() {
                return Some(u.to_string());
            }
            if let Some(f) = raw.as_f64() {
                if !f.is_finite() {
                    return None;
                }
                if f.fract() == 0.0 && f >= i64::MIN as f64 && f <= i64::MAX as f64 {
                    return Some((f as i64).to_string());
                }
                return Some(f.to_string());
            }
            if let Some(s) = raw.as_str() {
                return Some(format!("'{}'", s.to_ascii_lowercase()));
            }
            None
        }
        "OPERATOR_CAST" => {
            // DuckDB 1.4 serializes SQL `TRUE`/`FALSE` as `CAST('t'/'f' AS BOOLEAN)`.
            let cast_id = expr
                .get("cast_type")
                .and_then(|t| t.get("id"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_ascii_uppercase();
            if cast_id == "BOOLEAN" {
                let child = expr.get("child")?;
                if let Some(s) = child
                    .get("value")
                    .and_then(|v| v.get("value"))
                    .and_then(|v| v.as_str())
                {
                    return match s.to_ascii_lowercase().as_str() {
                        "t" | "true" | "1" => Some("true".to_string()),
                        "f" | "false" | "0" => Some("false".to_string()),
                        _ => None,
                    };
                }
            }
            None
        }
        _ => None,
    }
}

/// Deterministic structural signature for complex predicates (e.g. `IS NOT NULL`,
/// `IN (...)`) that strips query_location and table qualifiers.
fn canonical_expr_signature(expr: &Value) -> String {
    if let Some((col, op, val)) = canonical_predicate(expr) {
        return format!("cmp({col},{op},{val})");
    }
    if let Some(lit) = canonical_literal(expr) {
        return format!("lit({lit})");
    }
    if let Some(parts) = column_ref_parts(expr) {
        let bare = parts.last().map(String::as_str).unwrap_or("");
        return format!("col({bare})");
    }
    let t = node_type(expr).to_ascii_lowercase();
    match t.as_str() {
        "operator_is_not_null" | "operator_is_null" | "operator_not" => {
            let child_sig = expr
                .get("children")
                .and_then(|v| v.as_array())
                .and_then(|a| a.first())
                .map(canonical_expr_signature)
                .unwrap_or_default();
            format!("{t}({child_sig})")
        }
        "compare_in" | "compare_not_in" => {
            let args: Vec<String> = expr
                .get("children")
                .and_then(|v| v.as_array())
                .map(|a| a.iter().map(canonical_expr_signature).collect())
                .unwrap_or_default();
            format!("{t}({})", args.join(","))
        }
        "function" => {
            let fn_name = expr
                .get("function_name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            let args: Vec<String> = function_arg_exprs(expr)
                .into_iter()
                .map(canonical_expr_signature)
                .collect();
            format!("fn:{fn_name}({})", args.join(","))
        }
        _ => {
            if let Some(left) = expr.get("left") {
                if let Some(right) = expr.get("right") {
                    return format!(
                        "{t}({},{})",
                        canonical_expr_signature(left),
                        canonical_expr_signature(right)
                    );
                }
            }
            if let Some(children) = expr.get("children").and_then(|v| v.as_array()) {
                let args: Vec<String> = children.iter().map(canonical_expr_signature).collect();
                return format!("{t}({})", args.join(","));
            }
            t
        }
    }
}

fn required_filter_satisfied(
    required_filter: &str,
    canonical_preds: &HashSet<(String, String, String)>,
    complex_signatures: &HashSet<String>,
) -> bool {
    let probe_sql = format!("SELECT 1 WHERE {required_filter}");
    let parsed_where = parse_sql_ast_json(&probe_sql).ok().and_then(|ast| {
        if ast.get("error").and_then(|v| v.as_bool()) == Some(true) {
            return None;
        }
        ast.get("statements")?
            .as_array()?
            .first()?
            .get("node")?
            .get("where_clause")
            .cloned()
    });

    if let Some(where_node) = parsed_where {
        if !where_node.is_null() {
            // Support multi-conjunct required_filter strings (e.g. `a = 1 AND b = 2`).
            let mut target_conjuncts = Vec::new();
            flatten_conjuncts(&where_node, &mut target_conjuncts);
            return target_conjuncts.iter().all(|target| {
                if let Some((col, op, val)) = canonical_predicate(target) {
                    if canonical_preds.contains(&(col.clone(), op.clone(), val.clone())) {
                        return true;
                    }
                    if op == "=" && (val == "1" || val == "true") {
                        return canonical_preds.contains(&(
                            col.clone(),
                            "=".to_string(),
                            "1".to_string(),
                        )) || canonical_preds.contains(&(
                            col,
                            "=".to_string(),
                            "true".to_string(),
                        ));
                    }
                    if op == "=" && (val == "0" || val == "false") {
                        return canonical_preds.contains(&(
                            col.clone(),
                            "=".to_string(),
                            "0".to_string(),
                        )) || canonical_preds.contains(&(
                            col,
                            "=".to_string(),
                            "false".to_string(),
                        ));
                    }
                    return false;
                }
                let sig = canonical_expr_signature(target);
                complex_signatures.contains(&sig)
            });
        }
    }
    false
}

// ── k-Anonymity suppression enforcement ────────────────────────────────────

fn reachable_ctes(outer_selects: &[&Value], cte_map: &HashMap<String, &Value>) -> HashSet<String> {
    let mut reachable: HashSet<String> = HashSet::new();
    let mut frontier: Vec<&Value> = outer_selects.to_vec();
    while let Some(node) = frontier.pop() {
        let mut bare_names = Vec::new();
        collect_bare_base_table_names(node, &mut bare_names);
        for name in bare_names {
            if let Some(&cte_node) = cte_map.get(&name) {
                if reachable.insert(name) {
                    frontier.push(cte_node);
                }
            }
        }
    }
    reachable
}

fn collect_bare_base_table_names(val: &Value, out: &mut Vec<String>) {
    match val {
        Value::Array(arr) => {
            for item in arr {
                collect_bare_base_table_names(item, out);
            }
        }
        Value::Object(map) => {
            if map.get("type").and_then(|v| v.as_str()) == Some("BASE_TABLE") {
                let parts = base_table_parts(val);
                if parts.len() == 1 {
                    out.push(parts[0].clone());
                }
            }
            for v in map.values() {
                collect_bare_base_table_names(v, out);
            }
        }
        _ => {}
    }
}

fn statement_enforces_k_min(
    outer_selects: &[&Value],
    cte_map: &HashMap<String, &Value>,
    scoped_concepts: &[&OntologyConcept],
    known_tables: &HashSet<String>,
    k_min: i64,
) -> bool {
    let k_tables: HashSet<String> = scoped_concepts
        .iter()
        .filter(|c| c.requires_k_suppression)
        .flat_map(|c| c.required_tables.iter())
        .map(|t| t.to_ascii_lowercase())
        .collect();
    let cte_names: HashSet<String> = cte_map.keys().cloned().collect();
    let mut checked_any = false;

    for &branch in outer_selects {
        let mut branch_refs = collect_referenced_tables(branch, known_tables, &cte_names);
        for cname in reachable_ctes(&[branch], cte_map) {
            if let Some(&cte_node) = cte_map.get(&cname) {
                branch_refs.extend(collect_referenced_tables(cte_node, known_tables, &cte_names));
            }
        }
        if !branch_refs.iter().any(|t| k_tables.contains(t)) {
            continue;
        }
        checked_any = true;
        let mut visiting = HashSet::new();
        if !branch_enforces_k(branch, cte_map, &k_tables, known_tables, k_min, &mut visiting) {
            return false;
        }
    }

    checked_any
}

fn cte_enforces_k(
    cname: &str,
    cte_map: &HashMap<String, &Value>,
    k_tables: &HashSet<String>,
    known_tables: &HashSet<String>,
    k_min: i64,
    visiting: &mut HashSet<String>,
) -> bool {
    if visiting.contains(cname) {
        return false;
    }
    let Some(&cte_node) = cte_map.get(cname) else {
        return false;
    };
    let mut cte_selects = Vec::new();
    collect_outer_selects(cte_node, &mut cte_selects);
    if cte_selects.is_empty() {
        return false;
    }
    visiting.insert(cname.to_string());
    let ok = cte_selects
        .iter()
        .all(|&s| branch_enforces_k(s, cte_map, k_tables, known_tables, k_min, visiting));
    visiting.remove(cname);
    ok
}

fn branch_enforces_k(
    select: &Value,
    cte_map: &HashMap<String, &Value>,
    k_tables: &HashSet<String>,
    known_tables: &HashSet<String>,
    k_min: i64,
    visiting: &mut HashSet<String>,
) -> bool {
    if having_enforces_k_min(select, k_min) {
        return true;
    }
    let direct_tables = direct_from_join_names(select);
    if direct_tables.is_empty() {
        return false;
    }
    let mut used_k_cte = false;
    for (tname, is_qualified) in direct_tables {
        if !is_qualified && cte_map.contains_key(&tname) {
            if cte_enforces_k(&tname, cte_map, k_tables, known_tables, k_min, visiting) {
                used_k_cte = true;
            } else {
                return false;
            }
        } else {
            let mut resolved = HashSet::new();
            resolved.insert(tname.clone());
            if !is_qualified {
                for kt in known_tables {
                    if kt.rsplit('.').next() == Some(tname.as_str()) {
                        resolved.insert(kt.clone());
                    }
                }
            }
            if resolved.iter().any(|r| k_tables.contains(r)) {
                return false;
            }
        }
    }
    used_k_cte
}

fn direct_from_join_names(select: &Value) -> Vec<(String, bool)> {
    let mut names = Vec::new();
    if let Some(ft) = select.get("from_table") {
        collect_direct_from_names_rec(ft, &mut names);
    }
    names
}

fn collect_direct_from_names_rec(factor: &Value, out: &mut Vec<(String, bool)>) {
    match node_type(factor) {
        "JOIN" => {
            if let Some(left) = factor.get("left") {
                collect_direct_from_names_rec(left, out);
            }
            if let Some(right) = factor.get("right") {
                collect_direct_from_names_rec(right, out);
            }
        }
        "BASE_TABLE" => {
            let parts = base_table_parts(factor);
            if !parts.is_empty() {
                out.push((parts.join("."), parts.len() > 1));
            }
        }
        _ => {}
    }
}

fn having_enforces_k_min(select: &Value, k_min: i64) -> bool {
    let Some(having) = select.get("having") else {
        return false;
    };
    !having.is_null() && expr_enforces_k_min(having, k_min)
}

fn expr_enforces_k_min(expr: &Value, k_min: i64) -> bool {
    match node_type(expr) {
        "COMPARE_GREATERTHANOREQUALTO" => {
            let left = expr.get("left");
            let right = expr.get("right");
            left.is_some_and(is_count_fn)
                && right.and_then(literal_i64).is_some_and(|v| v >= k_min)
        }
        "COMPARE_GREATERTHAN" => {
            let left = expr.get("left");
            let right = expr.get("right");
            left.is_some_and(is_count_fn)
                && right
                    .and_then(literal_i64)
                    .is_some_and(|v| v.saturating_add(1) >= k_min)
        }
        "COMPARE_LESSTHANOREQUALTO" => {
            let left = expr.get("left");
            let right = expr.get("right");
            right.is_some_and(is_count_fn)
                && left.and_then(literal_i64).is_some_and(|v| v >= k_min)
        }
        "COMPARE_LESSTHAN" => {
            let left = expr.get("left");
            let right = expr.get("right");
            right.is_some_and(is_count_fn)
                && left
                    .and_then(literal_i64)
                    .is_some_and(|v| v.saturating_add(1) >= k_min)
        }
        "CONJUNCTION_AND" => expr
            .get("children")
            .and_then(|v| v.as_array())
            .is_some_and(|children| children.iter().any(|ch| expr_enforces_k_min(ch, k_min))),
        _ => false,
    }
}

fn is_count_fn(expr: &Value) -> bool {
    if node_type(expr) != "FUNCTION" {
        return false;
    }
    let fn_name = expr
        .get("function_name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if matches!(
        fn_name.as_str(),
        "count" | "count_star" | "approx_count_distinct"
    ) {
        return true;
    }
    if SAFE_COUNT_WRAPPERS.contains(&fn_name.as_str()) {
        let args = function_arg_exprs(expr);
        return !args.is_empty() && args.into_iter().all(is_count_fn);
    }
    false
}

fn literal_i64(expr: &Value) -> Option<i64> {
    if node_type(expr) != "VALUE_CONSTANT" {
        return None;
    }
    // DuckDB 1.5+ (`libduckdb-sys 1.20000+`) emits `literal: { kind, text }`.
    if let Some(lit_obj) = expr.get("literal") {
        let kind = lit_obj
            .get("kind")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_ascii_uppercase();
        if kind == "INTEGER" {
            let i = lit_obj.get("text")?.as_str()?.parse::<i64>().ok()?;
            return (i >= 0).then_some(i);
        }
        return None;
    }
    // DuckDB 1.4 schema: `value: { is_null, value }`.
    let val_obj = expr.get("value")?;
    if val_obj.get("is_null").and_then(|v| v.as_bool()) == Some(true) {
        return None;
    }
    let raw = val_obj.get("value")?;
    if let Some(i) = raw.as_i64() {
        return (i >= 0).then_some(i);
    }
    if let Some(u) = raw.as_u64() {
        return i64::try_from(u).ok();
    }
    None
}
