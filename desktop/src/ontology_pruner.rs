//! Concept-first prompt packer over the compiled ontology bundle (Phase 3D).
//!
//! Rust parity port of `nl_query/ontology_pack.py`:
//!   1. Concepts  (<= 220 tokens) — FTS5 (`porter unicode61`) match over labels +
//!      synonyms with `MIN_TOKEN_OVERLAPS >= 2`, stopword/plural dedup, generic
//!      corroborator guard, distinctive K-12 acronyms, risk-view & attendance-rate
//!      disambiguation.
//!   2. Joins     (<= 100 tokens) — exact join edges with both endpoints active.
//!   3. Columns   (<= 370 tokens) — prioritized (concept SQL > key > dim/flag > rest),
//!      enforcing `select_ok` while keeping key columns packed for join/guard metadata.
//!   4. Footer    (<=  60 tokens) — FERPA k-anonymity rules.
//!
//! Accepts either `schema/ontology_bundle.json` (hydrated directly into an in-memory
//! SQLite FTS5 index with zero filesystem writes) or a precompiled `.db` SQLite bundle.

use anyhow::{anyhow, Context, Result};
use rusqlite::{params, Connection as SqliteConnection, OpenFlags};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::sync::Mutex;

pub const BUDGET_CONCEPTS: usize = 220;
pub const BUDGET_JOINS: usize = 100;
pub const BUDGET_COLUMNS: usize = 370;
pub const BUDGET_FOOTER: usize = 60;
pub const MAX_CONCEPTS: usize = 3;
pub const MIN_TOKEN_OVERLAPS: usize = 2;
pub const MAX_ANCHORS_PER_COL: usize = 8;

const FTS_STOPWORDS: &[&str] = &[
    "from", "by", "in", "to", "has", "show", "the", "of", "at", "for", "each", "and", "or", "a",
    "student", "students", "count", "counts", "level",
];

const GENERIC_CORROBORATOR_TOKENS: &[&str] = &["school", "schools", "rate", "rates"];

const DISTINCTIVE_ACRONYM_TOKENS: &[&str] =
    &["elpi", "elpac", "ela", "dfs", "caaspp", "sbac", "frpm", "oss"];

const SCHOOL_DIM_TABLE: &str = "main_core.dim_school";
const SCHOOL_DIM_PREFIX: &str = "dim_school";
const SCHOOL_KEYWORDS: &[&str] = &["school", "campus", "site", "elementary", "middle", "high"];

const ACADEMIC_TABLE: &str = "main_core.fact_academic_records";
const ACADEMIC_KEYWORDS: &[&str] = &[
    "gpa",
    "grade",
    "grades",
    "course",
    "courses",
    "failing",
    "honor roll",
];

const RISK_VIEW_PHRASES: &[&str] = &[
    "risk score",
    "risk level",
    "risk profile",
    "risk tier",
    "high-risk",
];

const CHRONIC_ABSENT_CONCEPT_IDS: &[&str] = &[
    "metric.cde_chronic_absenteeism",
    "metric.chronic_absenteeism_student_level",
];

const BUNDLE_DDL: &str = r#"
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE concepts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    sql_expr TEXT NOT NULL,
    required_tables_json TEXT NOT NULL,
    required_filters_json TEXT NOT NULL,
    unit TEXT,
    requires_k_suppression INTEGER NOT NULL DEFAULT 1,
    genui_archetypes_json TEXT NOT NULL,
    token_est INTEGER NOT NULL
);
CREATE VIRTUAL TABLE concepts_fts USING fts5(
    concept_id UNINDEXED,
    label,
    synonyms,
    tokenize = 'porter unicode61'
);
CREATE TABLE columns (
    table_name TEXT NOT NULL,
    table_alias TEXT NOT NULL,
    col_name TEXT NOT NULL,
    col_type TEXT NOT NULL,
    role TEXT NOT NULL,
    pii TEXT NOT NULL,
    select_ok INTEGER NOT NULL,
    anchors_json TEXT,
    token_est INTEGER NOT NULL,
    PRIMARY KEY (table_name, col_name)
);
CREATE TABLE joins (
    left_table TEXT NOT NULL,
    right_table TEXT NOT NULL,
    join_sql TEXT NOT NULL,
    cardinality TEXT NOT NULL,
    token_est INTEGER NOT NULL,
    PRIMARY KEY (left_table, right_table)
);
"#;

const CONCEPTS_SQL: &str = r#"
SELECT c.id, c.kind, c.label, c.sql_expr, c.required_tables_json,
       c.required_filters_json, c.unit, c.requires_k_suppression,
       c.genui_archetypes_json, c.token_est
FROM concepts_fts
JOIN concepts c ON c.id = concepts_fts.concept_id
WHERE concepts_fts MATCH ?1
ORDER BY bm25(concepts_fts), c.id
"#;

const TOKEN_SQL: &str = "SELECT concept_id FROM concepts_fts WHERE concepts_fts MATCH ?1";

const JOINS_SQL: &str =
    "SELECT left_table, right_table, join_sql, cardinality, token_est FROM joins";

const COLUMNS_SQL: &str = r#"
SELECT table_name, table_alias, col_name, col_type, role, pii,
       select_ok, anchors_json, token_est
FROM columns
"#;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct OntologyConcept {
    pub id: String,
    pub kind: String,
    pub label: String,
    pub sql_expr: String,
    pub required_tables: Vec<String>,
    pub required_filters: Vec<String>,
    pub unit: String,
    pub requires_k_suppression: bool,
    pub genui_archetypes: Vec<String>,
    pub token_est: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct OntologyColumn {
    pub table_name: String,
    pub table_alias: String,
    pub col_name: String,
    pub col_type: String,
    pub role: String,
    pub pii: String,
    pub select_ok: bool,
    pub anchors: Vec<String>,
    pub token_est: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct OntologyJoin {
    pub left_table: String,
    pub right_table: String,
    pub join_sql: String,
    pub cardinality: String,
    pub token_est: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PackedContext {
    pub bundle_version: String,
    pub k_anonymity_min: i64,
    pub matched_concepts: Vec<OntologyConcept>,
    pub joins: Vec<OntologyJoin>,
    pub columns: Vec<OntologyColumn>,
    pub prompt_block: String,
    pub estimated_tokens: usize,
    pub fallback: bool,
}

pub struct OntologyPack {
    conn: Mutex<SqliteConnection>,
    bundle_version: String,
    source_sha256: String,
    k_anonymity_min: i64,
    bundle_tables: HashSet<String>,
    school_dim_tables: Vec<String>,
}

impl OntologyPack {
    /// Open an ontology bundle from either a `.json` bundle (hydrated into an
    /// in-memory SQLite FTS5 index) or a precompiled `.db` SQLite bundle
    /// (falling back to the sibling `.json` if `.db` is missing).
    pub fn open(path: &Path) -> Result<Self> {
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();

        if ext == "json" {
            let raw = fs::read_to_string(path)
                .with_context(|| format!("Failed to read ontology bundle JSON {}", path.display()))?;
            return Self::from_bundle_json_str(&raw);
        }

        if path.exists() {
            let conn = SqliteConnection::open_with_flags(
                path,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )
            .with_context(|| format!("Failed to open ontology SQLite DB {}", path.display()))?;
            return Self::from_connection(conn);
        }

        let sibling_json = path.with_extension("json");
        if sibling_json.exists() {
            let raw = fs::read_to_string(&sibling_json).with_context(|| {
                format!(
                    "Failed to read sibling ontology JSON {}",
                    sibling_json.display()
                )
            })?;
            return Self::from_bundle_json_str(&raw);
        }

        Err(anyhow!(
            "Ontology bundle not found at {} (or sibling {})",
            path.display(),
            sibling_json.display()
        ))
    }

    /// Hydrate an in-memory SQLite FTS5 index directly from `ontology_bundle.json` text.
    pub fn from_bundle_json_str(raw_json: &str) -> Result<Self> {
        let bundle: Value =
            serde_json::from_str(raw_json).context("Invalid ontology_bundle.json")?;
        let conn = SqliteConnection::open_in_memory()
            .context("Failed to open in-memory SQLite for ontology FTS5")?;
        conn.execute_batch(BUNDLE_DDL)
            .context("Failed to initialize ontology SQLite FTS5 schema")?;

        let bundle_version = bundle
            .get("bundle_version")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown");
        let source_sha256 = bundle
            .get("source_sha256")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let compiled_at = bundle
            .get("compiled_at_utc")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let k_min = bundle
            .get("global_rules")
            .and_then(|r| r.get("k_anonymity_min"))
            .and_then(|v| v.as_i64())
            .unwrap_or(5);
        let blocked_schemas = bundle
            .get("global_rules")
            .and_then(|r| r.get("blocked_schemas"))
            .cloned()
            .unwrap_or_else(|| Value::Array(Vec::new()));

        let meta_rows = [
            ("bundle_version", bundle_version.to_string()),
            ("source_sha256", source_sha256.to_string()),
            ("compiled_at_utc", compiled_at.to_string()),
            ("k_anonymity_min", k_min.to_string()),
            (
                "blocked_schemas_json",
                serde_json::to_string(&blocked_schemas).unwrap_or_else(|_| "[]".to_string()),
            ),
        ];
        for (k, v) in meta_rows {
            conn.execute("INSERT INTO meta (key, value) VALUES (?1, ?2)", params![k, v])?;
        }

        if let Some(concepts) = bundle.get("concepts").and_then(|v| v.as_array()) {
            for c in concepts {
                let id = c
                    .get("id")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("Concept missing 'id'"))?;
                let kind = c.get("kind").and_then(|v| v.as_str()).unwrap_or("metric");
                let label = c
                    .get("label")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("Concept '{id}' missing 'label'"))?;
                let sql_expr = c
                    .get("sql_expr")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("Concept '{id}' missing 'sql_expr'"))?;
                let req_tables = serde_json::to_string(
                    c.get("required_tables")
                        .unwrap_or(&Value::Array(Vec::new())),
                )?;
                let req_filters = serde_json::to_string(
                    c.get("required_filters")
                        .unwrap_or(&Value::Array(Vec::new())),
                )?;
                let unit = c.get("unit").and_then(|v| v.as_str()).unwrap_or("count");
                let requires_k = if c
                    .get("requires_k_suppression")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true)
                {
                    1i64
                } else {
                    0i64
                };
                let archetypes = serde_json::to_string(
                    c.get("genui_archetypes")
                        .unwrap_or(&Value::Array(Vec::new())),
                )?;
                let token_est = c.get("token_est").and_then(|v| v.as_i64()).unwrap_or(1);

                conn.execute(
                    "INSERT INTO concepts (
                        id, kind, label, sql_expr, required_tables_json,
                        required_filters_json, unit, requires_k_suppression,
                        genui_archetypes_json, token_est
                     ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
                    params![
                        id,
                        kind,
                        label,
                        sql_expr,
                        req_tables,
                        req_filters,
                        unit,
                        requires_k,
                        archetypes,
                        token_est
                    ],
                )?;

                let synonyms = c
                    .get("synonyms")
                    .and_then(|v| v.as_array())
                    .map(|arr| {
                        arr.iter()
                            .filter_map(|s| s.as_str())
                            .collect::<Vec<_>>()
                            .join(" ")
                    })
                    .unwrap_or_default();
                conn.execute(
                    "INSERT INTO concepts_fts (concept_id, label, synonyms) VALUES (?1, ?2, ?3)",
                    params![id, label, synonyms],
                )?;
            }
        }

        if let Some(tables) = bundle.get("tables").and_then(|v| v.as_object()) {
            for (table_name, tmeta) in tables {
                let default_alias = table_name.rsplit('.').next().unwrap_or(table_name.as_str());
                let alias = tmeta
                    .get("alias")
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.is_empty())
                    .unwrap_or(default_alias);
                if let Some(cols) = tmeta.get("columns").and_then(|v| v.as_array()) {
                    for col in cols {
                        let col_name = col
                            .get("name")
                            .and_then(|v| v.as_str())
                            .ok_or_else(|| anyhow!("Column in '{table_name}' missing 'name'"))?;
                        let col_type = col
                            .get("type")
                            .and_then(|v| v.as_str())
                            .unwrap_or("VARCHAR");
                        let role = col.get("role").and_then(|v| v.as_str()).unwrap_or("dim");
                        let pii = col.get("pii").and_then(|v| v.as_str()).unwrap_or("none");
                        let select_ok = if col
                            .get("select_ok")
                            .and_then(|v| v.as_bool())
                            .unwrap_or(true)
                        {
                            1i64
                        } else {
                            0i64
                        };
                        let anchors = serde_json::to_string(
                            col.get("anchors").unwrap_or(&Value::Array(Vec::new())),
                        )?;
                        let token_est = col.get("token_est").and_then(|v| v.as_i64()).unwrap_or(1);
                        conn.execute(
                            "INSERT INTO columns (
                                table_name, table_alias, col_name, col_type, role, pii,
                                select_ok, anchors_json, token_est
                             ) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
                            params![
                                table_name, alias, col_name, col_type, role, pii, select_ok,
                                anchors, token_est
                            ],
                        )?;
                    }
                }
            }
        }

        if let Some(joins) = bundle.get("joins").and_then(|v| v.as_array()) {
            for j in joins {
                let left = j
                    .get("left")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("Join missing 'left'"))?;
                let right = j
                    .get("right")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("Join missing 'right'"))?;
                let sql = j
                    .get("sql")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow!("Join missing 'sql'"))?;
                let cardinality = j
                    .get("cardinality")
                    .and_then(|v| v.as_str())
                    .unwrap_or("many_to_one");
                let token_est = j.get("token_est").and_then(|v| v.as_i64()).unwrap_or(1);
                conn.execute(
                    "INSERT INTO joins (left_table, right_table, join_sql, cardinality, token_est)
                     VALUES (?1, ?2, ?3, ?4, ?5)",
                    params![left, right, sql, cardinality, token_est],
                )?;
            }
        }

        conn.execute(
            "INSERT INTO concepts_fts(concepts_fts) VALUES('optimize')",
            [],
        )?;

        Self::from_connection(conn)
    }

    fn from_connection(conn: SqliteConnection) -> Result<Self> {
        let bundle_version = read_meta(&conn, "bundle_version", "unknown");
        let source_sha256 = read_meta(&conn, "source_sha256", "");
        let k_anonymity_min = read_meta(&conn, "k_anonymity_min", "5")
            .parse::<i64>()
            .unwrap_or(5);

        let mut bundle_tables = HashSet::new();
        {
            let mut stmt = conn.prepare("SELECT DISTINCT table_name FROM columns")?;
            let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
            for r in rows {
                bundle_tables.insert(r?);
            }
        }
        let school_dim_tables = resolve_school_dim(&bundle_tables);

        Ok(Self {
            conn: Mutex::new(conn),
            bundle_version,
            source_sha256,
            k_anonymity_min,
            bundle_tables,
            school_dim_tables,
        })
    }

    pub fn bundle_version(&self) -> &str {
        &self.bundle_version
    }

    pub fn source_sha256(&self) -> &str {
        &self.source_sha256
    }

    pub fn k_anonymity_min(&self) -> i64 {
        self.k_anonymity_min
    }

    /// Pack the certified context block for one user question.
    ///
    /// When no concept matches (`fallback == true`), loads bundle column rows for
    /// any bundle-covered tables in `pruned_tables` so restricted-column guards
    /// stay live on fallback queries while `prompt_block` remains empty.
    pub fn pack_for_query(
        &self,
        question: &str,
        pruned_tables: Option<&[String]>,
    ) -> PackedContext {
        let conn = match self.conn.lock() {
            Ok(g) => g,
            Err(_) => {
                return PackedContext {
                    bundle_version: self.bundle_version.clone(),
                    k_anonymity_min: self.k_anonymity_min,
                    matched_concepts: Vec::new(),
                    joins: Vec::new(),
                    columns: Vec::new(),
                    prompt_block: String::new(),
                    estimated_tokens: 0,
                    fallback: true,
                };
            }
        };

        let (concepts, used_concepts) = select_concepts(&conn, question, BUDGET_CONCEPTS);
        if concepts.is_empty() {
            let fb_cols = fallback_columns(&conn, pruned_tables);
            return PackedContext {
                bundle_version: self.bundle_version.clone(),
                k_anonymity_min: self.k_anonymity_min,
                matched_concepts: Vec::new(),
                joins: Vec::new(),
                columns: fb_cols,
                prompt_block: String::new(),
                estimated_tokens: 0,
                fallback: true,
            };
        }

        let mut total_tokens = used_concepts;
        let mut active_tables: HashSet<String> = concepts
            .iter()
            .flat_map(|c| c.required_tables.iter().cloned())
            .collect();

        if mentions_school(question) {
            for t in &self.school_dim_tables {
                active_tables.insert(t.clone());
            }
        }

        if let Some(pruned) = pruned_tables {
            if self.bundle_tables.contains(ACADEMIC_TABLE) {
                let q_lower = question.to_lowercase();
                let pruned_lower: HashSet<String> =
                    pruned.iter().map(|t| t.to_lowercase()).collect();
                if pruned_lower.contains(ACADEMIC_TABLE)
                    && ACADEMIC_KEYWORDS.iter().any(|kw| q_lower.contains(kw))
                {
                    active_tables.insert(ACADEMIC_TABLE.to_string());
                }
            }
        }

        let (joins, used_joins) = select_joins(&conn, &active_tables, BUDGET_JOINS);
        total_tokens += used_joins;
        for j in &joins {
            active_tables.insert(j.left_table.clone());
            active_tables.insert(j.right_table.clone());
        }

        let (columns, used_columns) =
            select_columns(&conn, &active_tables, &concepts, BUDGET_COLUMNS);
        total_tokens += used_columns;

        let footer = format!(
            "[RULES]\n- DuckDB SQL only. Suppress groups with COUNT(DISTINCT student_id_hash) < {k}.\n- Place HAVING before ORDER BY/LIMIT: SELECT … GROUP BY x HAVING COUNT(DISTINCT student_id_hash) >= {k} ORDER BY …",
            k = self.k_anonymity_min
        );
        total_tokens += BUDGET_FOOTER.min(estimate_tokens(&footer));

        let prompt_block =
            format_hop1_block(&concepts, &columns, &joins, &footer, self.k_anonymity_min);

        PackedContext {
            bundle_version: self.bundle_version.clone(),
            k_anonymity_min: self.k_anonymity_min,
            matched_concepts: concepts,
            joins,
            columns,
            prompt_block,
            estimated_tokens: total_tokens,
            fallback: false,
        }
    }
}

fn read_meta(conn: &SqliteConnection, key: &str, default: &str) -> String {
    conn.query_row("SELECT value FROM meta WHERE key = ?1", [key], |r| {
        r.get::<_, String>(0)
    })
    .unwrap_or_else(|_| default.to_string())
}

fn estimate_tokens(text: &str) -> usize {
    if text.is_empty() {
        return 0;
    }
    ((text.len() as f64) / 3.8).ceil().max(1.0) as usize
}

pub fn content_tokens(user_query: &str) -> Vec<String> {
    let mut raw_tokens = Vec::new();
    let mut current = String::new();
    for ch in user_query.chars() {
        if ch.is_alphanumeric() || ch == '_' {
            current.push(ch);
        } else if !current.is_empty() {
            raw_tokens.push(std::mem::take(&mut current));
        }
    }
    if !current.is_empty() {
        raw_tokens.push(current);
    }

    let mut deduped = Vec::new();
    let mut seen = HashSet::new();
    for tok in raw_tokens {
        let lower = tok.to_lowercase();
        if lower.len() < 2 || FTS_STOPWORDS.contains(&lower.as_str()) {
            continue;
        }
        if seen.insert(lower.clone()) {
            deduped.push(lower);
        }
    }

    deduped
        .into_iter()
        .filter(|t| {
            if t.len() > 3 && t.ends_with('s') {
                !seen.contains(&t[..t.len() - 1])
            } else {
                true
            }
        })
        .collect()
}

pub fn build_fts5_or_query(user_query: &str) -> Option<String> {
    let tokens = content_tokens(user_query);
    if tokens.is_empty() {
        return None;
    }
    let quoted: Vec<String> = tokens.into_iter().map(|t| format!("\"{t}\"")).collect();
    Some(quoted.join(" OR "))
}

pub fn mentions_school(question: &str) -> bool {
    let q = question.to_lowercase();
    SCHOOL_KEYWORDS.iter().any(|kw| q.contains(kw))
}

pub fn resolve_school_dim(tables: &HashSet<String>) -> Vec<String> {
    if tables.contains(SCHOOL_DIM_TABLE) {
        return vec![SCHOOL_DIM_TABLE.to_string()];
    }
    let mut matched: Vec<String> = tables
        .iter()
        .filter(|t| {
            t.rsplit('.')
                .next()
                .unwrap_or(t.as_str())
                .starts_with(SCHOOL_DIM_PREFIX)
        })
        .cloned()
        .collect();
    matched.sort();
    matched
}

fn parse_json_str_list(raw: Option<String>) -> Vec<String> {
    let Some(text) = raw else {
        return Vec::new();
    };
    serde_json::from_str::<Vec<String>>(&text).unwrap_or_default()
}

fn select_concepts(
    conn: &SqliteConnection,
    question: &str,
    budget: usize,
) -> (Vec<OntologyConcept>, usize) {
    let Some(fts_query) = build_fts5_or_query(question) else {
        return (Vec::new(), 0);
    };

    let mut overlap_counts: HashMap<String, usize> = HashMap::new();
    let mut specific_hits: HashSet<String> = HashSet::new();
    let mut acronym_hits: HashSet<String> = HashSet::new();

    for token in content_tokens(question) {
        let match_arg = format!("\"{token}\"");
        if let Ok(mut stmt) = conn.prepare(TOKEN_SQL) {
            if let Ok(rows) = stmt.query_map([&match_arg], |r| r.get::<_, String>(0)) {
                for concept_id in rows.flatten() {
                    *overlap_counts.entry(concept_id.clone()).or_insert(0) += 1;
                    if !GENERIC_CORROBORATOR_TOKENS.contains(&token.as_str()) {
                        specific_hits.insert(concept_id.clone());
                    }
                    if DISTINCTIVE_ACRONYM_TOKENS.contains(&token.as_str()) {
                        acronym_hits.insert(concept_id);
                    }
                }
            }
        }
    }

    let mut qualified: HashSet<String> = overlap_counts
        .into_iter()
        .filter(|(cid, hits)| {
            (*hits >= MIN_TOKEN_OVERLAPS && specific_hits.contains(cid))
                || acronym_hits.contains(cid)
        })
        .map(|(cid, _)| cid)
        .collect();

    let q_lower = question.to_lowercase();
    if RISK_VIEW_PHRASES.iter().any(|p| q_lower.contains(p)) {
        for cid in CHRONIC_ABSENT_CONCEPT_IDS {
            qualified.remove(*cid);
        }
    }
    if q_lower.contains("attendance rate")
        && !q_lower.contains("suspension rate")
        && !q_lower.contains("suspensions")
    {
        qualified.remove("metric.cde_suspension");
    }

    if qualified.is_empty() {
        return (Vec::new(), 0);
    }

    let mut selected = Vec::new();
    let mut used = 0usize;

    let Ok(mut stmt) = conn.prepare(CONCEPTS_SQL) else {
        return (Vec::new(), 0);
    };
    let Ok(rows) = stmt.query_map([&fts_query], |r| {
        Ok(OntologyConcept {
            id: r.get(0)?,
            kind: r.get(1)?,
            label: r.get(2)?,
            sql_expr: r.get(3)?,
            required_tables: parse_json_str_list(r.get(4).ok()),
            required_filters: parse_json_str_list(r.get(5).ok()),
            unit: r
                .get::<_, Option<String>>(6)?
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "count".to_string()),
            requires_k_suppression: r.get::<_, i64>(7)? != 0,
            genui_archetypes: parse_json_str_list(r.get(8).ok()),
            token_est: r.get::<_, i64>(9)?.max(1) as usize,
        })
    }) else {
        return (Vec::new(), 0);
    };

    for concept in rows.flatten() {
        if !qualified.contains(&concept.id) {
            continue;
        }
        if selected.len() >= MAX_CONCEPTS {
            break;
        }
        if used + concept.token_est <= budget {
            used += concept.token_est;
            selected.push(concept);
        }
    }

    (selected, used)
}

fn select_joins(
    conn: &SqliteConnection,
    active_tables: &HashSet<String>,
    budget: usize,
) -> (Vec<OntologyJoin>, usize) {
    if active_tables.len() < 2 {
        return (Vec::new(), 0);
    }
    let mut selected = Vec::new();
    let mut used = 0usize;

    let Ok(mut stmt) = conn.prepare(JOINS_SQL) else {
        return (Vec::new(), 0);
    };
    let Ok(rows) = stmt.query_map([], |r| {
        Ok(OntologyJoin {
            left_table: r.get(0)?,
            right_table: r.get(1)?,
            join_sql: r.get(2)?,
            cardinality: r.get(3)?,
            token_est: r.get::<_, i64>(4)?.max(1) as usize,
        })
    }) else {
        return (Vec::new(), 0);
    };

    for j in rows.flatten() {
        if !active_tables.contains(&j.left_table) || !active_tables.contains(&j.right_table) {
            continue;
        }
        if used + j.token_est <= budget {
            used += j.token_est;
            selected.push(j);
        }
    }
    (selected, used)
}

fn read_all_columns(conn: &SqliteConnection) -> Vec<OntologyColumn> {
    let Ok(mut stmt) = conn.prepare(COLUMNS_SQL) else {
        return Vec::new();
    };
    let Ok(rows) = stmt.query_map([], |r| {
        Ok(OntologyColumn {
            table_name: r.get(0)?,
            table_alias: r.get(1)?,
            col_name: r.get(2)?,
            col_type: r.get(3)?,
            role: r.get(4)?,
            pii: r.get(5)?,
            select_ok: r.get::<_, i64>(6)? != 0,
            anchors: parse_json_str_list(r.get(7).ok()),
            token_est: r.get::<_, i64>(8)?.max(1) as usize,
        })
    }) else {
        return Vec::new();
    };
    rows.flatten().collect()
}

fn fallback_columns(
    conn: &SqliteConnection,
    pruned_tables: Option<&[String]>,
) -> Vec<OntologyColumn> {
    let Some(pruned) = pruned_tables else {
        return Vec::new();
    };
    if pruned.is_empty() {
        return Vec::new();
    }
    let wanted: HashSet<String> = pruned.iter().map(|s| s.to_lowercase()).collect();
    let suffixes: HashSet<String> = wanted
        .iter()
        .map(|s| s.rsplit('.').next().unwrap_or(s.as_str()).to_string())
        .collect();

    read_all_columns(conn)
        .into_iter()
        .filter(|col| {
            let t_lower = col.table_name.to_lowercase();
            let t_suffix = t_lower.rsplit('.').next().unwrap_or(t_lower.as_str());
            wanted.contains(&t_lower) || suffixes.contains(t_suffix)
        })
        .collect()
}

fn select_columns(
    conn: &SqliteConnection,
    active_tables: &HashSet<String>,
    concepts: &[OntologyConcept],
    budget: usize,
) -> (Vec<OntologyColumn>, usize) {
    if active_tables.is_empty() {
        return (Vec::new(), 0);
    }

    let concept_sql_blob: String = concepts
        .iter()
        .map(|c| format!("{} {}", c.sql_expr, c.required_filters.join(" ")))
        .collect::<Vec<_>>()
        .join(" ");

    let mut candidates: Vec<(usize, OntologyColumn)> = read_all_columns(conn)
        .into_iter()
        .filter(|c| active_tables.contains(&c.table_name))
        .map(|col| {
            let priority = if concept_sql_blob.contains(&col.col_name) {
                0
            } else if col.role == "key" {
                1
            } else if col.role == "dim" || col.role == "flag" {
                2
            } else {
                3
            };
            (priority, col)
        })
        .collect();

    candidates.sort_by_key(|(prio, col)| (*prio, col.token_est));

    let mut selected = Vec::new();
    let mut used = 0usize;
    for (_, col) in candidates {
        if !col.select_ok && col.role != "key" {
            continue;
        }
        if used + col.token_est <= budget {
            used += col.token_est;
            selected.push(col);
        }
    }
    (selected, used)
}

fn render_column(col: &OntologyColumn) -> String {
    if !col.anchors.is_empty() {
        let vals: Vec<String> = col
            .anchors
            .iter()
            .take(MAX_ANCHORS_PER_COL)
            .map(|a| format!("'{a}'"))
            .collect();
        format!(
            "{} ({}; values: {})",
            col.col_name,
            col.col_type,
            vals.join(",")
        )
    } else {
        format!("{} ({})", col.col_name, col.col_type)
    }
}

fn format_hop1_block(
    concepts: &[OntologyConcept],
    columns: &[OntologyColumn],
    joins: &[OntologyJoin],
    footer: &str,
    k_anonymity_min: i64,
) -> String {
    let mut out = Vec::new();

    if !concepts.is_empty() {
        out.push("[METRICS]".to_string());
        for c in concepts {
            let k_note = if c.requires_k_suppression {
                format!(", k>={k_anonymity_min}")
            } else {
                String::new()
            };
            out.push(format!("- {} (unit: {}{}):", c.label, c.unit, k_note));
            out.push(format!("  SQL: {}", c.sql_expr));
            if !c.required_filters.is_empty() {
                out.push(format!(
                    "  REQUIRED FILTER: {}",
                    c.required_filters.join(" AND ")
                ));
            }
        }
        out.push(String::new());
    }

    if !columns.is_empty() {
        out.push("[TABLES]".to_string());
        let mut by_table: BTreeMap<(String, String), Vec<&OntologyColumn>> = BTreeMap::new();
        for col in columns {
            by_table
                .entry((col.table_name.clone(), col.table_alias.clone()))
                .or_default()
                .push(col);
        }
        for ((table, alias), cols) in by_table {
            let rendered: Vec<String> = cols
                .into_iter()
                .filter(|c| c.select_ok)
                .map(render_column)
                .collect();
            out.push(format!("- {table} ({alias}):"));
            out.push(format!("  {}", rendered.join(", ")));
        }
        out.push(String::new());
    }

    if !joins.is_empty() {
        out.push("[JOINS]".to_string());
        for j in joins {
            out.push(format!("- {}", j.join_sql));
        }
        out.push(String::new());
    }

    out.push(footer.to_string());
    out.join("\n")
}
