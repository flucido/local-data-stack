use crate::medallion::{
    extract_sql_from_input, DuckDBExecutionError, DuckDBResultSummary, MedallionEngine,
};
use crate::ontology_pruner::OntologyPack;
use crate::post_tool_guard::{validate_result_rows, Provenance};
use crate::schema_pruner::{
    compile_hop1_gbnf, compile_hop2_gbnf, format_pruned_ddl_ordered, select_top_k_tables_ordered,
    SchemaCatalog,
};
use crate::sql_guard::{
    referenced_tables, validate_hop1_sql, validate_hop2_genui, GuardViolation,
};
use anyhow::{anyhow, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

pub const TWO_HOP_SYSTEM_INSTRUCTIONS: &str = r#"You are a sovereign local-first analytical SQL and Generative UI agent.
Operate in a strict Two-Hop Tool-Calling Protocol:
1. Hop 1: Emit a JSON tool call to `execute_duckdb_query` with `explanation` and a valid read-only DuckDB `sql` query (`SELECT` or `WITH`).
2. Hop 1b (if `duckdb_execution_error` is returned): Read the `Candidate bindings` hint carefully and emit a corrected `execute_duckdb_query` tool call.
3. Hop 2 (after `duckdb_result_summary` is returned): Emit a JSON tool call to `render_workspace_ui` selecting 1 to 4 canonical components (`KPIGrid`, `TimeSeriesChart`, `CategoryBarChart`, `BudgetVarianceChart`, `DataTable`, `FilterBar`) bound strictly to the returned column names.
4. K-12 DuckDB SQL rules:
   - Aggregate when asked for averages, totals, trends across years, or per-group breakdowns: use GROUP BY with AVG/SUM/COUNT, include all intermediate years for ranges like '2021-22' to '2023-24', and compute per-student metrics in a CTE before grouping into tiers/bands (never put AVG/SUM inside GROUP BY).
   - On `main_analytics.mart_cde_school_accountability` (grain: 1 row per school × academic_year × reporting_category): whenever `school_name` or `cds_code` is NOT in SELECT (e.g., grouping by `academic_year`, `reporting_category_label`, `district_name`, or `county_name`), you MUST aggregate metrics with `AVG(...)`/`SUM(...)` and `GROUP BY` every non-aggregated SELECT column. Use CDE Style-A `reporting_category` codes (`TA`=All Students, `SE`=English Learners, `SS`=Socioeconomically Disadvantaged, `SD`=Students with Disabilities, `SH`=Homeless, `SF`=Foster, `RA`=Asian, `RB`=African American, `RH`=Hispanic or Latino, `RW`=White), filter `aggregate_level = 'S'` for school-level summaries, use `school_name` (never `school_id`, which is NULL), and use `hs_homeless_count` (never `hs_cumulative_enrollment`) for homeless student counts.
   - When joining `main_core.fact_academic_records` to `dim_students` or `fact_attendance`, match both `student_id_hash` AND year (`ar.school_year = s.academic_year` / `a.academic_year`); avoid fanout from multiple discipline incidents by filtering via `student_id_hash IN (SELECT ... FROM main_core.fact_discipline ...)`; use `QUANTILE_CONT(col, p)` for percentiles or quartiles."#;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GenerationHop {
    Hop1Sql { retry_attempt: usize },
    Hop2Ui,
}

/// Pluggable Small Language Model inference trait supporting in-process `llama.cpp` FFI,
/// local `llama-server` HTTP with `cache_prompt: true` + `grammar`, or deterministic test mocks.
pub trait SlmBackend: Send + Sync {
    fn generate_with_grammar(
        &self,
        chatml_prompt: &str,
        gbnf_grammar: &str,
        hop: GenerationHop,
    ) -> Result<String>;

    fn active_mode(&self) -> &'static str {
        "local_slm"
    }

    /// Whether to invoke the SLM for Hop 2 (`render_workspace_ui`). Returning
    /// `false` uses deterministic `<1 ms` layout synthesis (`synthesize_hop2_from_summary`),
    /// avoiding 7-11s of extra decode latency on local 14B hardware.
    fn use_llm_hop2(&self) -> bool {
        true
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TwoHopExecutionTrace {
    pub question: String,
    #[serde(default = "default_trace_mode")]
    pub mode: String,
    pub pruned_tables: Vec<String>,
    pub hop1_call: Value,
    pub self_healing_errors: Vec<DuckDBExecutionError>,
    pub retries_used: usize,
    pub arrow_uri: String,
    pub arrow_byte_len: usize,
    pub result_summary: DuckDBResultSummary,
    pub hop2_call: Value,
    pub total_latency_ms: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub matched_concepts: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ontology_fallback: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ontology_tokens: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub guard_rejections: Option<Vec<GuardViolation>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub post_tool_violations: Option<Vec<GuardViolation>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub provenance: Option<Provenance>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hop2_ontology_valid: Option<bool>,
}

fn default_trace_mode() -> String {
    "local_slm".to_string()
}

/// Format a ChatML turn block (`<|im_start|>role\ncontent<|im_end|>\n`), neutralizing any
/// embedded ChatML control tokens inside `content` so user text cannot forge turns.
pub fn format_chatml_turn(role: &str, content: &str) -> String {
    let safe_content = content
        .replace("<|im_start|>", "")
        .replace("<|im_end|>", "");
    format!("<|im_start|>{role}\n{safe_content}<|im_end|>\n")
}

/// Build the initial ChatML prefix (`system` + `pruned_ddl` + `user`) evaluated in the KV cache.
pub fn build_hop1_chatml_prefix(question: &str, pruned_ddl: &str) -> String {
    let sys_body = format!("{TWO_HOP_SYSTEM_INSTRUCTIONS}\n\n{pruned_ddl}");
    let mut prompt = String::new();
    prompt.push_str(&format_chatml_turn("system", &sys_body));
    prompt.push_str(&format_chatml_turn("user", question));
    prompt.push_str("<|im_start|>assistant\n");
    prompt
}

/// Append a tool output (`duckdb_execution_error` or `duckdb_result_summary`) onto the active
/// ChatML conversation buffer so `llama.cpp` reuses the existing KV cache prefix.
pub fn append_tool_response_chatml(
    active_conversation: &mut String,
    assistant_json: &str,
    tool_payload: &Value,
) {
    active_conversation.push_str(assistant_json.trim());
    active_conversation.push_str("<|im_end|>\n");
    let tool_str = serde_json::to_string(tool_payload).unwrap_or_else(|_| "{}".to_string());
    active_conversation.push_str(&format_chatml_turn("tool", &tool_str));
    active_conversation.push_str("<|im_start|>assistant\n");
}

/// Execute the full Two-Hop + Self-Healing Agent Loop without ontology packing
/// (backwards-compatible entrypoint delegating to `run_two_hop_agent_loop_with_ontology`).
pub fn run_two_hop_agent_loop(
    question: &str,
    engine: &Arc<MedallionEngine>,
    catalog: &SchemaCatalog,
    slm: &dyn SlmBackend,
    top_k: usize,
    max_retries: usize,
) -> Result<TwoHopExecutionTrace> {
    run_two_hop_agent_loop_with_ontology(question, engine, catalog, slm, top_k, max_retries, None)
}

/// Execute the full Two-Hop + Self-Healing Agent Loop with optional concept-first
/// ontology packing, pre-tool SQL AST guardrails, post-tool Arrow k-anonymity/rate
/// guardrails, and Hop-2 GenUI archetype verification (Phase 3D).
pub fn run_two_hop_agent_loop_with_ontology(
    question: &str,
    engine: &Arc<MedallionEngine>,
    catalog: &SchemaCatalog,
    slm: &dyn SlmBackend,
    top_k: usize,
    max_retries: usize,
    ontology_pack: Option<&OntologyPack>,
) -> Result<TwoHopExecutionTrace> {
    let start = Instant::now();

    // Step 1: Top-K Schema Pruning (<800 tokens DDL, preserving BM25 descending order)
    let pruned_ordered = select_top_k_tables_ordered(question, catalog, top_k.max(1));
    let pruned_tables: Vec<String> = pruned_ordered.iter().map(|(t, _)| t.clone()).collect();
    let all_catalog_tables: Vec<String> = catalog.keys().cloned().collect();
    let pruned_ddl = format_pruned_ddl_ordered(&pruned_ordered);

    // Optional Phase 3D Ontology Packing: concept-matched questions swap BM25 DDL
    // for the certified `[METRICS]`/`[TABLES]`/`[JOINS]`/`[RULES]` block; fallback
    // questions retain the BM25 DDL while keeping privacy/schema guards active.
    let packed = ontology_pack.map(|pack| pack.pack_for_query(question, Some(&pruned_tables)));
    let context_block: &str = match &packed {
        Some(ctx) if !ctx.fallback => &ctx.prompt_block,
        _ => &pruned_ddl,
    };

    // Step 2: Assemble KV-Cached ChatML Prefix
    let mut chatml_context = build_hop1_chatml_prefix(question, context_block);
    let hop1_gbnf = compile_hop1_gbnf();

    let mut self_healing_errors: Vec<DuckDBExecutionError> = Vec::new();
    let mut guard_rejections: Vec<GuardViolation> = Vec::new();
    let mut post_tool_violations: Vec<GuardViolation> = Vec::new();
    let mut final_provenance: Option<Provenance> = None;
    let mut final_hop1_call: Option<Value> = None;
    let mut cached_entry = None;

    // Step 3: Hop 1 + Hop 1b Self-Healing SQL Loop (capped at max_retries)
    for attempt in 0..=max_retries {
        let raw_hop1 = slm.generate_with_grammar(
            &chatml_context,
            &hop1_gbnf,
            GenerationHop::Hop1Sql {
                retry_attempt: attempt,
            },
        )?;

        let parsed_hop1: Value = serde_json::from_str(raw_hop1.trim()).map_err(|e| {
            anyhow!("Hop 1 output violated JSON grammar on attempt {attempt}: {e}")
        })?;

        // Pre-tool SQL AST guard (runs BEFORE DuckDB sees the query).
        if let Some(ref ctx) = packed {
            let candidate_sql = parsed_hop1
                .get("arguments")
                .and_then(|a| a.get("sql"))
                .and_then(|s| s.as_str())
                .map(str::to_string)
                .unwrap_or_else(|| extract_sql_from_input(&raw_hop1));
            // In fallback mode (no certified ontology concept matched), allow any of
            // the exposed non-PII catalog tables (`main_core.*` / `main_analytics.*`)
            // so valid joins (e.g. `dim_schools`) aren't blocked by top-5 BM25 cutoff;
            // `medallion.rs` and `ALWAYS_RESTRICTED_COLS` still hard-block PII & staging.
            let extra_tables = if ctx.fallback {
                Some(all_catalog_tables.as_slice())
            } else {
                None
            };
            let guard = validate_hop1_sql(&candidate_sql, ctx, extra_tables);
            if !guard.is_valid {
                let feedback = guard.to_slm_feedback();
                guard_rejections.extend(guard.violations);
                let guard_err = DuckDBExecutionError {
                    status: "error".to_string(),
                    error_type: "OntologyGuardError".to_string(),
                    message: feedback.clone(),
                };
                self_healing_errors.push(guard_err.clone());
                if attempt == max_retries {
                    return Err(anyhow!(
                        "Ontology SQL guard rejected query after {} retries: {}",
                        max_retries,
                        feedback
                    ));
                }
                let err_val = serde_json::to_value(&guard_err)?;
                append_tool_response_chatml(&mut chatml_context, &raw_hop1, &err_val);
                continue;
            }
        }

        match engine.execute_and_cache_arrow(&raw_hop1, None) {
            Ok(entry) => {
                // Post-tool Arrow RecordBatch guard (k-anonymity + rate bounds).
                if let Some(ref ctx) = packed {
                    let exec_tables = referenced_tables(&entry.base_sql);
                    let post =
                        validate_result_rows(&entry.arrow_ipc_bytes, ctx, Some(&exec_tables));
                    if !post.is_valid {
                        // Evict rejected result immediately so it cannot be fetched via arrow://
                        engine.arrow_cache.remove(&entry.query_id);
                        let feedback = post.to_slm_feedback();
                        post_tool_violations.extend(post.violations);
                        let post_err = DuckDBExecutionError {
                            status: "error".to_string(),
                            error_type: "OntologyGuardError".to_string(),
                            message: feedback.clone(),
                        };
                        self_healing_errors.push(post_err.clone());
                        if attempt == max_retries {
                            return Err(anyhow!(
                                "Ontology post-tool guard rejected result after {} retries: {}",
                                max_retries,
                                feedback
                            ));
                        }
                        let err_val = serde_json::to_value(&post_err)?;
                        append_tool_response_chatml(&mut chatml_context, &raw_hop1, &err_val);
                        continue;
                    }
                    final_provenance = Some(post.provenance);
                }

                // Append successful Hop 1 assistant turn + duckdb_result_summary onto KV cache
                let summary_val = serde_json::to_value(&entry.summary)?;
                append_tool_response_chatml(&mut chatml_context, &raw_hop1, &summary_val);
                final_hop1_call = Some(parsed_hop1);
                cached_entry = Some(entry);
                break;
            }
            Err(duck_err) => {
                self_healing_errors.push(duck_err.clone());
                if attempt == max_retries {
                    return Err(anyhow!(
                        "SQL execution failed after {} self-healing retries: {} ({})",
                        max_retries,
                        duck_err.message,
                        duck_err.error_type
                    ));
                }
                let err_val = serde_json::to_value(&duck_err)?;
                append_tool_response_chatml(&mut chatml_context, &raw_hop1, &err_val);
            }
        }
    }

    let entry = cached_entry.ok_or_else(|| anyhow!("Missing cached query entry after Hop 1"))?;
    let hop1_call = final_hop1_call.unwrap_or_else(|| json!({}));

    let hop1_mode = slm.active_mode().to_string();

    // Step 4: Compile dynamic Hop 2 GBNF with exact DuckDB output columns
    let output_cols: Vec<String> = entry
        .summary
        .columns
        .iter()
        .map(|c| c.name.clone())
        .collect();
    let hop2_gbnf = compile_hop2_gbnf(&output_cols);

    // Step 5: Build Hop 2 (`render_workspace_ui`). When `slm.use_llm_hop2()` is false
    // (default for LocalSlmBackend unless `LFED_LLM_HOP2=1`), synthesize the canonical
    // layout deterministically in <1 ms instead of paying 7-11s of extra 14B decode.
    let mut hop2_ontology_valid: Option<bool> = None;
    let synthesize_checked_hop2 = |ctx_opt: Option<&crate::ontology_pruner::PackedContext>| -> Result<(Value, Option<bool>)> {
        let mut fallback = synthesize_hop2_from_summary(&entry.summary);
        let ont_ok = if let Some(ctx) = ctx_opt {
            if !validate_hop2_genui(&fallback, ctx).0 {
                fallback = json!({
                    "tool": "render_workspace_ui",
                    "arguments": {
                        "title": "Analytical Result",
                        "narrative_summary": format!(
                            "Showing {} rows across {} columns.",
                            entry.summary.row_count,
                            output_cols.len()
                        ),
                        "components": [
                            {
                                "component": "DataTable",
                                "columns": if output_cols.is_empty() {
                                    vec!["result".to_string()]
                                } else {
                                    output_cols.clone()
                                }
                            }
                        ]
                    }
                });
            }
            Some(validate_hop2_genui(&fallback, ctx).0)
        } else {
            None
        };
        validate_hop2_column_bindings(&fallback, &output_cols)?;
        Ok((fallback, ont_ok))
    };

    let hop2_call: Value = if !slm.use_llm_hop2() {
        let (ui, ont_ok) = synthesize_checked_hop2(packed.as_ref())?;
        hop2_ontology_valid = ont_ok;
        ui
    } else {
        match slm
            .generate_with_grammar(&chatml_context, &hop2_gbnf, GenerationHop::Hop2Ui)
            .and_then(|raw_hop2| {
                let parsed: Value = serde_json::from_str(raw_hop2.trim())
                    .map_err(|e| anyhow!("Hop 2 output violated JSON grammar: {e}"))?;
                validate_hop2_column_bindings(&parsed, &output_cols)?;
                if let Some(ref ctx) = packed {
                    let (ok, errs) = validate_hop2_genui(&parsed, ctx);
                    hop2_ontology_valid = Some(ok);
                    if !ok {
                        return Err(anyhow!(
                            "Hop 2 GenUI archetype rejected by ontology guard: {}",
                            errs.join("; ")
                        ));
                    }
                }
                Ok(parsed)
            }) {
            Ok(valid) => valid,
            Err(_) => {
                let (ui, _) = synthesize_checked_hop2(packed.as_ref())?;
                ui
            }
        }
    };

    let total_latency_ms = (start.elapsed().as_secs_f64() * 1000.0 * 100.0).round() / 100.0;
    let final_mode = if hop1_mode == "local_slm" {
        hop1_mode
    } else {
        slm.active_mode().to_string()
    };

    let (
        matched_concepts,
        ontology_fallback,
        ontology_tokens,
        guard_rejections_opt,
        post_tool_violations_opt,
        provenance_opt,
    ) = if let Some(ref ctx) = packed {
        let tok_est = if ctx.fallback {
            ((context_block.len() as f64 / 3.8).ceil() as usize).max(1)
        } else {
            ctx.estimated_tokens
        };
        (
            Some(ctx.matched_concepts.iter().map(|c| c.id.clone()).collect()),
            Some(ctx.fallback),
            Some(tok_est),
            Some(guard_rejections),
            Some(post_tool_violations),
            final_provenance,
        )
    } else {
        (None, None, None, None, None, None)
    };

    Ok(TwoHopExecutionTrace {
        question: question.to_string(),
        mode: final_mode,
        pruned_tables,
        hop1_call,
        retries_used: self_healing_errors.len(),
        self_healing_errors,
        arrow_uri: format!("arrow://{}", entry.query_id),
        arrow_byte_len: entry.arrow_ipc_bytes.len(),
        result_summary: entry.summary,
        hop2_call,
        total_latency_ms,
        matched_concepts,
        ontology_fallback,
        ontology_tokens,
        guard_rejections: guard_rejections_opt,
        post_tool_violations: post_tool_violations_opt,
        provenance: provenance_opt,
        hop2_ontology_valid,
    })
}

pub fn validate_hop2_column_bindings(hop2_call: &Value, allowed_columns: &[String]) -> Result<()> {
    if hop2_call.get("tool").and_then(|t| t.as_str()) != Some("render_workspace_ui") {
        return Err(anyhow!("Hop 2 tool must be 'render_workspace_ui'"));
    }
    let args = hop2_call
        .get("arguments")
        .and_then(|a| a.as_object())
        .ok_or_else(|| anyhow!("Hop 2 'arguments' must be an object"))?;
    let title = args.get("title").and_then(|t| t.as_str()).unwrap_or("").trim();
    let narrative = args
        .get("narrative_summary")
        .and_then(|n| n.as_str())
        .unwrap_or("")
        .trim();
    if title.is_empty() || narrative.is_empty() {
        return Err(anyhow!(
            "Hop 2 'arguments.title' and 'arguments.narrative_summary' must be non-empty strings"
        ));
    }
    let components = args
        .get("components")
        .and_then(|c| c.as_array())
        .ok_or_else(|| anyhow!("Hop 2 'arguments.components' must be an array"))?;

    if components.is_empty() || components.len() > 4 {
        return Err(anyhow!("Hop 2 must contain 1 to 4 components"));
    }

    let check_col = |col: &str, ctx: &str| -> Result<()> {
        if col.trim().is_empty() {
            return Err(anyhow!("{ctx}: column name must not be empty"));
        }
        if !allowed_columns.is_empty() && !allowed_columns.iter().any(|c| c == col) {
            return Err(anyhow!(
                "{ctx}: column '{col}' is not in query output columns {allowed_columns:?}"
            ));
        }
        Ok(())
    };

    for (idx, comp) in components.iter().enumerate() {
        let comp_type = comp
            .get("component")
            .and_then(|c| c.as_str())
            .unwrap_or("");
        let ctx = format!("components[{idx}] ({comp_type})");
        match comp_type {
            "KPIGrid" => {
                let metrics = comp
                    .get("metrics")
                    .and_then(|m| m.as_array())
                    .ok_or_else(|| anyhow!("{ctx}: 'metrics' must be an array"))?;
                if metrics.is_empty() || metrics.len() > 4 {
                    return Err(anyhow!("{ctx}: 'metrics' must contain 1 to 4 items"));
                }
                for m in metrics {
                    let vc = m
                        .get("value_column")
                        .and_then(|v| v.as_str())
                        .ok_or_else(|| anyhow!("{ctx}: metric missing 'value_column'"))?;
                    check_col(vc, &ctx)?;
                    if let Some(dc) = m.get("delta_column").and_then(|v| v.as_str()) {
                        check_col(dc, &ctx)?;
                    }
                }
            }
            "TimeSeriesChart" => {
                let xc = comp
                    .get("x_column")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("{ctx}: missing 'x_column'"))?;
                check_col(xc, &ctx)?;
                let ycols = comp
                    .get("y_columns")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| anyhow!("{ctx}: 'y_columns' must be an array"))?;
                if ycols.is_empty() || ycols.len() > 3 {
                    return Err(anyhow!("{ctx}: 'y_columns' must contain 1 to 3 columns"));
                }
                for yval in ycols {
                    let yc = yval
                        .as_str()
                        .ok_or_else(|| anyhow!("{ctx}: 'y_columns' items must be strings"))?;
                    check_col(yc, &ctx)?;
                }
                if let Some(sc) = comp.get("series_column").and_then(|v| v.as_str()) {
                    check_col(sc, &ctx)?;
                }
            }
            "CategoryBarChart" => {
                let cc = comp
                    .get("category_column")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("{ctx}: missing 'category_column'"))?;
                check_col(cc, &ctx)?;
                let vcols = comp
                    .get("value_columns")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| anyhow!("{ctx}: 'value_columns' must be an array"))?;
                if vcols.is_empty() || vcols.len() > 3 {
                    return Err(anyhow!(
                        "{ctx}: 'value_columns' must contain 1 to 3 columns"
                    ));
                }
                for vval in vcols {
                    let vc = vval
                        .as_str()
                        .ok_or_else(|| anyhow!("{ctx}: 'value_columns' items must be strings"))?;
                    check_col(vc, &ctx)?;
                }
                if let Some(sc) = comp.get("series_column").and_then(|v| v.as_str()) {
                    check_col(sc, &ctx)?;
                }
            }
            "BudgetVarianceChart" => {
                for req_field in ["category_column", "actual_column", "budget_column"] {
                    let c = comp
                        .get(req_field)
                        .and_then(|v| v.as_str())
                        .ok_or_else(|| anyhow!("{ctx}: missing '{req_field}'"))?;
                    check_col(c, &ctx)?;
                }
                if let Some(vc) = comp.get("variance_column").and_then(|v| v.as_str()) {
                    check_col(vc, &ctx)?;
                }
            }
            "DataTable" => {
                let cols = comp
                    .get("columns")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| anyhow!("{ctx}: 'columns' must be an array"))?;
                if cols.is_empty() {
                    return Err(anyhow!("{ctx}: 'columns' must contain at least 1 column"));
                }
                for cval in cols {
                    let c = cval
                        .as_str()
                        .ok_or_else(|| anyhow!("{ctx}: 'columns' items must be strings"))?;
                    check_col(c, &ctx)?;
                }
                if let Some(sort_col) = comp
                    .get("default_sort")
                    .and_then(|ds| ds.get("column"))
                    .and_then(|v| v.as_str())
                {
                    check_col(sort_col, &ctx)?;
                }
            }
            "FilterBar" => {
                let ctrls = comp
                    .get("controls")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| anyhow!("{ctx}: 'controls' must be an array"))?;
                if ctrls.is_empty() || ctrls.len() > 4 {
                    return Err(anyhow!("{ctx}: 'controls' must contain 1 to 4 items"));
                }
                for ctrl in ctrls {
                    let c = ctrl
                        .get("column")
                        .and_then(|v| v.as_str())
                        .ok_or_else(|| anyhow!("{ctx}: filter control missing 'column'"))?;
                    check_col(c, &ctx)?;
                }
            }
            other => {
                return Err(anyhow!("Unknown component type '{other}'"));
            }
        }
    }
    Ok(())
}

/// Extract the content of the last `<|im_start|>user\n...<|im_end|>` block from a ChatML prompt,
/// preventing system DDL table names from polluting keyword routing.
pub fn extract_last_user_turn(chatml_prompt: &str) -> &str {
    const USER_MARKER: &str = "<|im_start|>user\n";
    if let Some(pos) = chatml_prompt.rfind(USER_MARKER) {
        let after = &chatml_prompt[pos + USER_MARKER.len()..];
        return after.split("<|im_end|>").next().unwrap_or(after).trim();
    }
    chatml_prompt.trim()
}

/// Deterministic Heuristic Two-Hop Backend used when no GGUF server is attached or during offline smoke tests.
pub struct DeterministicTwoHopBackend;

impl SlmBackend for DeterministicTwoHopBackend {
    fn active_mode(&self) -> &'static str {
        "deterministic_demo"
    }

    fn generate_with_grammar(
        &self,
        chatml_prompt: &str,
        _gbnf_grammar: &str,
        hop: GenerationHop,
    ) -> Result<String> {
        let lower = extract_last_user_turn(chatml_prompt).to_lowercase();
        match hop {
            GenerationHop::Hop1Sql { .. } => {
                let (explanation, sql) = if lower.contains("subgroup")
                    || lower.contains("accountability")
                    || lower.contains("chronic")
                    || lower.contains("suspension")
                    || lower.contains("elpi")
                    || lower.contains("elpac")
                    || lower.contains("ela")
                {
                    (
                        "Compare chronic absenteeism and suspension rates across CDE reporting categories in 2023-24.",
                        "SELECT reporting_category_label, ROUND(AVG(ca_chronic_absent_rate_pct), 2) AS avg_chronic_absent_rate, ROUND(AVG(su_suspension_rate_pct), 2) AS avg_suspension_rate FROM main_analytics.mart_cde_school_accountability WHERE academic_year = '2023-24' AND aggregate_level = 'S' GROUP BY reporting_category_label ORDER BY avg_chronic_absent_rate DESC",
                    )
                } else if lower.contains("race") || lower.contains("equity") {
                    (
                        "Compare student counts, average GPA, and attendance rates by racial group in 2023-2024.",
                        "SELECT primary_race, student_count, avg_gpa, avg_attendance_rate, incident_count FROM main_analytics.equity_by_race WHERE academic_year = '2023-2024' ORDER BY student_count DESC",
                    )
                } else if lower.contains("english learner") {
                    (
                        "Calculate average attendance rate for English Learners in 2023-2024.",
                        "SELECT ROUND(AVG(a.attendance_rate), 4) AS avg_attendance_rate FROM main_core.fact_attendance a JOIN main_core.dim_students s ON a.student_id_hash = s.student_id_hash AND a.academic_year = s.academic_year WHERE a.academic_year = '2023-2024' AND s.ell_status = TRUE",
                    )
                } else {
                    (
                        "Compare school enrollment, average GPA, and attendance rate trends across academic years.",
                        "SELECT academic_year, school_name, total_students, avg_gpa, avg_attendance_rate FROM main_analytics.school_summary ORDER BY academic_year ASC, total_students DESC",
                    )
                };
                Ok(serde_json::to_string(&json!({
                    "tool": "execute_duckdb_query",
                    "arguments": {
                        "explanation": explanation,
                        "sql": sql
                    }
                }))?)
            }
            GenerationHop::Hop2Ui => {
                // Inspect the injected duckdb_result_summary in the last tool turn to synthesize a valid Hop 2 UI call
                let ui_call = synthesize_hop2_from_chatml(chatml_prompt);
                Ok(serde_json::to_string(&ui_call)?)
            }
        }
    }
}

/// Loopback-only Local SLM Backend (`llama-server` HTTP `/completion`) with automatic fallback
/// to `DeterministicTwoHopBackend` (`mode: "deterministic_demo"`).
///
/// Enforces the Zero Network Egress invariant: non-loopback endpoints are rejected.
pub struct LocalSlmBackend {
    loopback_addr: Option<(SocketAddr, String)>,
    resolved_mode: Mutex<&'static str>,
}

impl LocalSlmBackend {
    pub fn from_env() -> Self {
        Self::new(std::env::var("LFED_SLM_ENDPOINT").ok())
    }

    pub fn new(endpoint: Option<String>) -> Self {
        let raw = endpoint.unwrap_or_else(|| "http://127.0.0.1:8080".to_string());
        let parsed = parse_loopback_endpoint(&raw);
        let initial_mode = if parsed.is_some() {
            "local_slm"
        } else {
            "deterministic_demo"
        };
        Self {
            loopback_addr: parsed,
            resolved_mode: Mutex::new(initial_mode),
        }
    }

    fn call_loopback_llama_server(
        addr: &SocketAddr,
        path: &str,
        chatml_prompt: &str,
        gbnf_grammar: &str,
        temperature: f64,
    ) -> Result<String> {
        let mut stream = TcpStream::connect_timeout(addr, Duration::from_millis(200))?;
        let _ = stream.set_read_timeout(Some(Duration::from_secs(90)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));

        let body_json = serde_json::to_vec(&json!({
            "prompt": chatml_prompt,
            "grammar": gbnf_grammar,
            "n_predict": 768,
            "temperature": temperature,
            "cache_prompt": true,
            "stop": ["<|im_end|>", "<|im_start|>"]
        }))?;

        let req_path = if path.is_empty() || path == "/" {
            "/completion"
        } else {
            path
        };
        let host_header = match addr.ip() {
            std::net::IpAddr::V4(ip) => format!("{ip}:{}", addr.port()),
            std::net::IpAddr::V6(ip) => format!("[{ip}]:{}", addr.port()),
        };
        let req_header = format!(
            "POST {req_path} HTTP/1.1\r\nHost: {host_header}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body_json.len()
        );
        let mut full_req = Vec::with_capacity(req_header.len() + body_json.len());
        full_req.extend_from_slice(req_header.as_bytes());
        full_req.extend_from_slice(&body_json);
        stream.write_all(&full_req)?;
        stream.flush()?;

        let mut resp_bytes = Vec::new();
        stream.read_to_end(&mut resp_bytes)?;
        let hdr_end = resp_bytes
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .ok_or_else(|| anyhow!("Invalid HTTP response from local SLM server"))?;
        let headers = std::str::from_utf8(&resp_bytes[..hdr_end])
            .map_err(|_| anyhow!("Invalid non-ASCII HTTP headers from local SLM server"))?;
        if !headers.starts_with("HTTP/1.1 200") && !headers.starts_with("HTTP/1.0 200") {
            return Err(anyhow!("Local SLM server returned non-200 status"));
        }

        let raw_body_bytes = &resp_bytes[hdr_end + 4..];
        let is_chunked = headers.lines().any(|line| {
            let lower = line.to_ascii_lowercase();
            lower.starts_with("transfer-encoding:") && lower.contains("chunked")
        });
        let decoded_bytes: Vec<u8>;
        let body_bytes: &[u8] = if is_chunked {
            decoded_bytes = decode_http_chunked_bytes(raw_body_bytes)?;
            &decoded_bytes
        } else {
            raw_body_bytes
        };

        let parsed: Value = serde_json::from_slice(body_bytes)?;
        if let Some(content) = parsed.get("content").and_then(|v| v.as_str()) {
            return Ok(content.trim().to_string());
        }
        if let Some(choices) = parsed.get("choices").and_then(|v| v.as_array()) {
            if let Some(first) = choices.first() {
                if let Some(txt) = first.get("text").and_then(|v| v.as_str()) {
                    return Ok(txt.trim().to_string());
                }
                if let Some(txt) = first
                    .get("message")
                    .and_then(|m| m.get("content"))
                    .and_then(|v| v.as_str())
                {
                    return Ok(txt.trim().to_string());
                }
            }
        }
        Err(anyhow!("Missing completion text in local SLM response"))
    }
}

impl SlmBackend for LocalSlmBackend {
    fn active_mode(&self) -> &'static str {
        self.resolved_mode
            .lock()
            .map(|g| *g)
            .unwrap_or("deterministic_demo")
    }

    fn use_llm_hop2(&self) -> bool {
        std::env::var("LFED_LLM_HOP2")
            .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
            .unwrap_or(false)
    }

    fn generate_with_grammar(
        &self,
        chatml_prompt: &str,
        gbnf_grammar: &str,
        hop: GenerationHop,
    ) -> Result<String> {
        // Keep initial SQL generation deterministic (0.0); nudge self-healing retries
        // slightly (0.15) so greedy decoding never loops on an identical rejected query.
        let temperature = match hop {
            GenerationHop::Hop1Sql { retry_attempt } if retry_attempt > 0 => 0.15,
            _ => 0.0,
        };
        if let Some((addr, ref path)) = self.loopback_addr {
            if let Ok(text) = Self::call_loopback_llama_server(
                &addr,
                path,
                chatml_prompt,
                gbnf_grammar,
                temperature,
            ) {
                if !text.is_empty() {
                    if let Ok(mut guard) = self.resolved_mode.lock() {
                        *guard = "local_slm";
                    }
                    return Ok(text);
                }
            }
        }
        if let Ok(mut guard) = self.resolved_mode.lock() {
            *guard = "deterministic_demo";
        }
        DeterministicTwoHopBackend.generate_with_grammar(chatml_prompt, gbnf_grammar, hop)
    }
}

fn decode_http_chunked_bytes(input: &[u8]) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut rest = input;
    loop {
        let Some(crlf_pos) = rest.windows(2).position(|w| w == b"\r\n") else {
            return Err(anyhow!("Malformed HTTP chunked response: missing size CRLF"));
        };
        let size_line = std::str::from_utf8(&rest[..crlf_pos])
            .map_err(|_| anyhow!("Invalid non-ASCII HTTP chunk size line"))?;
        let after_size = &rest[crlf_pos + 2..];
        let size_hex = size_line.split(';').next().unwrap_or("").trim();
        let chunk_len = usize::from_str_radix(size_hex, 16)
            .map_err(|_| anyhow!("Malformed HTTP chunk size: '{size_hex}'"))?;
        if chunk_len == 0 {
            break;
        }
        if after_size.len() < chunk_len + 2 {
            return Err(anyhow!("Truncated HTTP chunked response"));
        }
        out.extend_from_slice(&after_size[..chunk_len]);
        let remainder = &after_size[chunk_len..];
        if !remainder.starts_with(b"\r\n") {
            return Err(anyhow!("Malformed HTTP chunk terminator"));
        }
        rest = &remainder[2..];
    }
    Ok(out)
}

fn parse_loopback_endpoint(raw: &str) -> Option<(SocketAddr, String)> {
    let trimmed = raw.trim();
    let without_scheme = trimmed
        .strip_prefix("http://")
        .unwrap_or(trimmed);
    if trimmed.starts_with("https://") {
        // Local llama-server runs plain HTTP on loopback; external HTTPS is forbidden.
        return None;
    }
    let (host_port, path) = match without_scheme.find('/') {
        Some(idx) => (&without_scheme[..idx], without_scheme[idx..].to_string()),
        None => (without_scheme, "/completion".to_string()),
    };
    let host_only = if host_port.starts_with('[') {
        host_port.split(']').next().unwrap_or("").trim_start_matches('[')
    } else {
        host_port.split(':').next().unwrap_or("")
    };
    if !matches!(host_only.to_lowercase().as_str(), "127.0.0.1" | "localhost" | "::1") {
        return None;
    }
    let addr = host_port
        .to_socket_addrs()
        .ok()?
        .find(|a| a.ip().is_loopback())?;
    Some((addr, path))
}

fn is_numeric_sql_type(dtype: &str) -> bool {
    let upper = dtype.to_ascii_uppercase();
    [
        "INT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC", "REAL", "HUGEINT",
    ]
    .iter()
    .any(|k| upper.contains(k))
}

fn infer_value_format(col_name: &str, dtype: &str) -> &'static str {
    let lower = col_name.to_ascii_lowercase();
    if ["spend", "amount", "balance", "budget", "cost"]
        .iter()
        .any(|k| lower.contains(k))
    {
        return "currency";
    }
    if lower.contains("pct") || lower.contains("percent") || lower.contains("rate") {
        return "percent";
    }
    if lower.contains("count")
        || lower.contains("students")
        || lower.contains("suspensions")
        || lower.contains("expulsions")
        || lower.contains("incidents")
        || lower.contains("enrollment")
    {
        return "integer";
    }
    if dtype.to_ascii_uppercase().contains("INT") && !lower.contains("gpa") && !lower.contains("age")
    {
        return "integer";
    }
    "decimal"
}

fn is_temporal_column(col: &crate::medallion::ColumnSummary) -> bool {
    let lower = col.name.to_ascii_lowercase();
    let upper_type = col.data_type.to_ascii_uppercase();
    lower.contains("month")
        || lower.contains("date")
        || lower.contains("year")
        || lower.contains("term")
        || lower.contains("period")
        || upper_type.contains("DATE")
        || upper_type.contains("TIME")
}

fn is_categorical_numeric_column(col_name: &str) -> bool {
    let lower = col_name.to_ascii_lowercase();
    lower == "grade_level" || lower == "cds_code" || lower.ends_with("_id")
}

fn humanize_col_label(col_name: &str) -> String {
    let raw_parts: Vec<String> = col_name
        .split('_')
        .filter(|s| !s.is_empty())
        .map(|s| s.to_ascii_lowercase())
        .collect();

    let mut cleaned: Vec<String> = Vec::with_capacity(raw_parts.len());
    for (idx, token) in raw_parts.iter().enumerate() {
        let next = raw_parts.get(idx + 1).map(String::as_str);
        let prev = idx.checked_sub(1).and_then(|i| raw_parts.get(i)).map(String::as_str);

        // Strip raw CDE domain table prefix codes when paired with their domain term.
        let is_cde_prefix = matches!(
            (token.as_str(), next),
            ("su", Some(n)) if n.starts_with("susp")
        ) || matches!(
            (token.as_str(), next),
            ("ca", Some(n)) if n.starts_with("chronic") || n.starts_with("absent")
        ) || matches!(
            (token.as_str(), next),
            ("ex", Some(n)) if n.starts_with("expul")
        ) || matches!(
            (token.as_str(), next),
            ("en", Some(n)) if n.starts_with("enroll")
        ) || matches!(
            (token.as_str(), next),
            ("hs", Some(n)) if n.starts_with("grad") || n.starts_with("cohort") || n.starts_with("drop")
        ) || matches!(
            (token.as_str(), next),
            ("rs", Some(n)) if n.starts_with("rate") || n.starts_with("status")
        );
        if is_cde_prefix {
            continue;
        }
        // Drop redundant trailing "pct" after "rate" (values already format with "%").
        if token == "pct" && prev == Some("rate") {
            continue;
        }
        // Drop redundant trailing "label" after "category" (e.g. reporting_category_label -> Reporting Category).
        if token == "label" && next.is_none() && prev == Some("category") {
            continue;
        }

        let formatted = match token.as_str() {
            "avg" => "Average".to_string(),
            "gpa" => "GPA".to_string(),
            "pct" => "%".to_string(),
            "id" => "ID".to_string(),
            "ela" => "ELA".to_string(),
            "elpi" => "ELPI".to_string(),
            "elpac" => "ELPAC".to_string(),
            "sbac" => "SBAC".to_string(),
            "cde" => "CDE".to_string(),
            "frpm" => "FRPM".to_string(),
            "ell" => "ELL".to_string(),
            "dfs" => "DFS".to_string(),
            "sed" => "SED".to_string(),
            "swd" => "SWD".to_string(),
            _ => {
                let mut chars = token.chars();
                match chars.next() {
                    Some(first) => first.to_uppercase().to_string() + chars.as_str(),
                    None => String::new(),
                }
            }
        };
        cleaned.push(formatted);
    }

    if cleaned.is_empty() {
        col_name.to_string()
    } else {
        cleaned.join(" ")
    }
}

pub fn synthesize_hop2_from_summary(summary: &DuckDBResultSummary) -> Value {
    let col_names: Vec<String> = summary.columns.iter().map(|c| c.name.clone()).collect();
    if summary.row_count == 0 && !col_names.is_empty() {
        return json!({
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "Analytical Result",
                "narrative_summary": "No matching records were returned for this query.",
                "components": [
                    {
                        "component": "DataTable",
                        "columns": col_names
                    }
                ]
            }
        });
    }

    let numeric_cols: Vec<(&str, &str)> = summary
        .columns
        .iter()
        .filter(|c| is_numeric_sql_type(&c.data_type))
        .map(|c| (c.name.as_str(), c.data_type.as_str()))
        .collect();

    let numeric_metric_cols: Vec<(&str, &str)> = summary
        .columns
        .iter()
        .filter(|c| {
            is_numeric_sql_type(&c.data_type)
                && !is_temporal_column(c)
                && !is_categorical_numeric_column(&c.name)
        })
        .map(|c| (c.name.as_str(), c.data_type.as_str()))
        .collect();

    if summary.row_count == 1 && !col_names.is_empty() {
        let kpi_sources: Vec<(&str, &str)> = if !numeric_metric_cols.is_empty() {
            numeric_metric_cols.iter().take(4).copied().collect()
        } else if !numeric_cols.is_empty() {
            numeric_cols.iter().take(4).copied().collect()
        } else {
            let last = summary.columns.last().unwrap();
            vec![(last.name.as_str(), last.data_type.as_str())]
        };
        let metrics: Vec<Value> = kpi_sources
            .iter()
            .map(|(name, dtype)| {
                json!({
                    "label": humanize_col_label(name),
                    "value_column": name,
                    "value_format": infer_value_format(name, dtype)
                })
            })
            .collect();
        let primary_label = humanize_col_label(kpi_sources[0].0);
        return json!({
            "tool": "render_workspace_ui",
            "arguments": {
                "title": format!("{primary_label} Summary"),
                "narrative_summary": format!("Single-row K-12 analytical summary for {primary_label}."),
                "components": [
                    {
                        "component": "KPIGrid",
                        "metrics": metrics
                    }
                ]
            }
        });
    }

    if col_names.len() >= 2 {
        let temporal_col = summary.columns.iter().find(|c| is_temporal_column(c));
        let categorical_cols: Vec<&crate::medallion::ColumnSummary> = summary
            .columns
            .iter()
            .filter(|c| {
                !is_temporal_column(c)
                    && (!is_numeric_sql_type(&c.data_type)
                        || is_categorical_numeric_column(&c.name))
            })
            .collect();

        let table_only_with_filters = |filter_cols: Vec<&str>| {
            let controls: Vec<Value> = filter_cols
                .into_iter()
                .take(3)
                .map(|c| {
                    json!({
                        "column": c,
                        "control_type": "multi_select",
                        "label": humanize_col_label(c)
                    })
                })
                .collect();
            let lead_label = humanize_col_label(&col_names[0]);
            let cols_human = col_names
                .iter()
                .map(|c| humanize_col_label(c))
                .collect::<Vec<_>>()
                .join(", ");
            json!({
                "tool": "render_workspace_ui",
                "arguments": {
                    "title": format!("{lead_label} Overview"),
                    "narrative_summary": format!(
                        "Showing {cols_human} ({} rows).",
                        summary.row_count
                    ),
                    "components": [
                        {
                            "component": "FilterBar",
                            "controls": controls
                        },
                        {
                            "component": "DataTable",
                            "columns": col_names
                        }
                    ]
                }
            })
        };

        // If there are no numeric columns at all, render FilterBar + DataTable rather than an all-zero chart.
        if numeric_cols.is_empty() {
            let filter_cols: Vec<&str> = col_names.iter().map(String::as_str).take(2).collect();
            return table_only_with_filters(filter_cols);
        }

        // Only use TimeSeriesChart when a temporal column spans multiple periods (or distinct_count != 1).
        let use_time_series = match temporal_col {
            Some(tc) => tc.distinct_count != 1 || categorical_cols.is_empty(),
            None => false,
        };

        if use_time_series {
            let x_col = temporal_col.unwrap();
            let series_col = categorical_cols
                .iter()
                .copied()
                .find(|c| c.distinct_count >= 2 && c.distinct_count <= 12)
                .or_else(|| {
                    categorical_cols
                        .iter()
                        .copied()
                        .find(|c| c.distinct_count != 1)
                })
                .or_else(|| categorical_cols.first().copied());

            let max_y = if series_col.is_some() { 1 } else { 2 };
            let metric_pool = if !numeric_metric_cols.is_empty() {
                &numeric_metric_cols
            } else {
                &numeric_cols
            };
            let chart_metrics: Vec<(&str, &str)> = metric_pool
                .iter()
                .filter(|(name, _)| {
                    *name != x_col.name.as_str()
                        && series_col.map(|sc| sc.name.as_str() != *name).unwrap_or(true)
                })
                .take(max_y)
                .copied()
                .collect();

            if chart_metrics.is_empty() {
                let mut fcols = vec![x_col.name.as_str()];
                if let Some(sc) = series_col {
                    fcols.push(sc.name.as_str());
                }
                return table_only_with_filters(fcols);
            }

            let primary_fmt = infer_value_format(chart_metrics[0].0, chart_metrics[0].1);
            let metric_names: Vec<String> =
                chart_metrics.iter().map(|(n, _)| (*n).to_string()).collect();

            let mut chart_comp = json!({
                "component": "TimeSeriesChart",
                "chart_variant": "line",
                "x_column": x_col.name,
                "y_columns": metric_names,
                "value_format": primary_fmt
            });
            if let Some(sc) = series_col {
                chart_comp["series_column"] = json!(sc.name);
            }

            let x_label = humanize_col_label(&x_col.name);
            let metric_label = humanize_col_label(&metric_names[0]);
            let mut filter_controls = vec![json!({
                "column": x_col.name,
                "control_type": "multi_select",
                "label": x_label
            })];
            if let Some(sc) = series_col {
                filter_controls.push(json!({
                    "column": sc.name,
                    "control_type": "multi_select",
                    "label": humanize_col_label(&sc.name)
                }));
            }
            for extra_cat in &categorical_cols {
                if filter_controls.len() >= 3 {
                    break;
                }
                if series_col.map(|sc| sc.name == extra_cat.name).unwrap_or(false) {
                    continue;
                }
                filter_controls.push(json!({
                    "column": extra_cat.name,
                    "control_type": "multi_select",
                    "label": humanize_col_label(&extra_cat.name)
                }));
            }

            let (title, narrative_summary) = if let Some(sc) = series_col {
                let series_label = humanize_col_label(&sc.name);
                (
                    format!("{metric_label} by {series_label} Over Time"),
                    format!(
                        "Tracking {metric_label} across {x_label} broken down by {series_label} ({} rows).",
                        summary.row_count
                    ),
                )
            } else {
                (
                    format!("{metric_label} Over {x_label}"),
                    format!(
                        "Tracking {metric_label} across {x_label} ({} rows).",
                        summary.row_count
                    ),
                )
            };

            return json!({
                "tool": "render_workspace_ui",
                "arguments": {
                    "title": title,
                    "narrative_summary": narrative_summary,
                    "components": [
                        {
                            "component": "FilterBar",
                            "controls": filter_controls
                        },
                        chart_comp,
                        {
                            "component": "DataTable",
                            "columns": col_names
                        }
                    ]
                }
            });
        }

        // Categorical breakdown (non-temporal, or single-period temporal snapshot)
        let cat_col = categorical_cols
            .first()
            .copied()
            .unwrap_or(&summary.columns[0]);
        let series_col = categorical_cols
            .iter()
            .copied()
            .find(|c| c.name != cat_col.name && c.distinct_count != 1);

        let max_v = if series_col.is_some() { 1 } else { 2 };
        let metric_pool = if !numeric_metric_cols.is_empty() {
            &numeric_metric_cols
        } else {
            &numeric_cols
        };
        let chart_metrics: Vec<(&str, &str)> = metric_pool
            .iter()
            .filter(|(name, _)| {
                *name != cat_col.name.as_str()
                    && series_col.map(|sc| sc.name.as_str() != *name).unwrap_or(true)
            })
            .take(max_v)
            .copied()
            .collect();
        if chart_metrics.is_empty() {
            let mut fcols = vec![cat_col.name.as_str()];
            if let Some(sc) = series_col {
                fcols.push(sc.name.as_str());
            }
            return table_only_with_filters(fcols);
        }

        let primary_fmt = infer_value_format(chart_metrics[0].0, chart_metrics[0].1);
        let metric_names: Vec<String> =
            chart_metrics.iter().map(|(n, _)| (*n).to_string()).collect();

        let mut chart_comp = json!({
            "component": "CategoryBarChart",
            "chart_variant": if series_col.is_some() { "grouped" } else { "horizontal" },
            "category_column": cat_col.name,
            "value_columns": metric_names,
            "value_format": primary_fmt
        });
        if let Some(sc) = series_col {
            chart_comp["series_column"] = json!(sc.name);
        }

        let cat_label = humanize_col_label(&cat_col.name);
        let metric_label = humanize_col_label(&metric_names[0]);
        let mut filter_controls = vec![json!({
            "column": cat_col.name,
            "control_type": "multi_select",
            "label": cat_label
        })];
        if let Some(sc) = series_col {
            filter_controls.push(json!({
                "column": sc.name,
                "control_type": "multi_select",
                "label": humanize_col_label(&sc.name)
            }));
        }

        let (title, narrative_summary) = if let Some(sc) = series_col {
            let series_label = humanize_col_label(&sc.name);
            (
                format!("{metric_label} by {cat_label} & {series_label}"),
                format!(
                    "Comparing {metric_label} across {cat_label} and {series_label} ({} rows).",
                    summary.row_count
                ),
            )
        } else {
            (
                format!("{metric_label} by {cat_label}"),
                format!(
                    "Visualizing {metric_label} across {cat_label} ({} rows).",
                    summary.row_count
                ),
            )
        };

        return json!({
            "tool": "render_workspace_ui",
            "arguments": {
                "title": title,
                "narrative_summary": narrative_summary,
                "components": [
                    {
                        "component": "FilterBar",
                        "controls": filter_controls
                    },
                    chart_comp,
                    {
                        "component": "DataTable",
                        "columns": col_names
                    }
                ]
            }
        });
    }

    let safe_cols = if col_names.is_empty() {
        vec!["result".to_string()]
    } else {
        col_names
    };
    json!({
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "Analytical Result",
            "narrative_summary": format!("Showing {} ({} rows).", safe_cols.join(", "), summary.row_count),
            "components": [
                {
                    "component": "DataTable",
                    "columns": safe_cols
                }
            ]
        }
    })
}

pub fn synthesize_hop2_from_chatml(chatml_prompt: &str) -> Value {
    // Parse the last `<|im_start|>tool\n{...}<|im_end|>` block
    for segment in chatml_prompt.rsplit("<|im_start|>tool\n") {
        if let Some(end_idx) = segment.find("<|im_end|>") {
            let json_slice = &segment[..end_idx];
            if let Ok(parsed) = serde_json::from_str::<DuckDBResultSummary>(json_slice) {
                return synthesize_hop2_from_summary(&parsed);
            }
        }
    }
    json!({
        "tool": "render_workspace_ui",
        "arguments": {
            "title": "Analytical Result",
            "narrative_summary": "Query executed.",
            "components": [
                {
                    "component": "DataTable",
                    "columns": ["result"]
                }
            ]
        }
    })
}
