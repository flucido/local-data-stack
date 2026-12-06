use anyhow::{anyhow, Result};
use arrow::array::{
    Array, BooleanArray, Float32Array, Float64Array, Int16Array, Int32Array, Int64Array, Int8Array,
    LargeStringArray, StringArray, UInt32Array, UInt64Array,
};
use arrow::record_batch::RecordBatch;
use arrow::util::display::ArrayFormatter;
use arrow_ipc::writer::StreamWriter;
use duckdb::Connection as DuckConnection;
use regex::Regex;
use rusqlite::{params, Connection as SqliteConnection};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock, RwLock};
use uuid::Uuid;

const MAX_RESULT_ROWS: usize = 1000;
const MAX_CACHE_ENTRIES: usize = 64;
const MAX_CACHE_BYTES: usize = 128 * 1024 * 1024;

const FORBIDDEN_TOKENS: &[&str] = &[
    "drop",
    "delete",
    "insert",
    "update",
    "alter",
    "truncate",
    "create",
    "attach",
    "detach",
    "pragma",
    "copy",
    "export",
    "import",
    "call",
    "set",
    "reset",
    "load",
    "install",
    "use",
    "execute",
    "prepare",
    "checkpoint",
    "vacuum",
    "pivot",
    "unpivot",
    "summarize",
    "describe",
    "show",
];

const FORBIDDEN_FUNCTIONS: &[&str] = &[
    "read_parquet",
    "parquet_scan",
    "query_parquet",
    "read_csv",
    "read_csv_auto",
    "csv_scan",
    "query_csv",
    "from_csv",
    "sniff_csv",
    "read_text",
    "read_blob",
    "read_json",
    "read_json_auto",
    "read_json_objects",
    "read_ndjson",
    "json_scan",
    "query_json",
    "read_xlsx",
    "from_excel",
    "glob",
    "iceberg_scan",
    "delta_scan",
    "query",
    "query_table",
    "getenv",
    "current_setting",
    "set_config",
    "http_get",
];

const ALLOWED_TABLE_FUNCTIONS: &[&str] = &["unnest"];

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ColumnSummary {
    pub name: String,
    #[serde(rename = "type")]
    pub data_type: String,
    pub distinct_count: usize,
    pub null_count: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub min: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sample_values: Option<Vec<Value>>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DuckDBResultSummary {
    pub status: String,
    pub query_id: String,
    pub row_count: usize,
    pub columns: Vec<ColumnSummary>,
    pub sample_rows: Vec<Vec<Value>>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DuckDBExecutionError {
    pub status: String,
    pub error_type: String,
    pub message: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FilterSpec {
    pub column: String,
    pub control_type: String,
    #[serde(default)]
    pub min: Option<Value>,
    #[serde(default)]
    pub max: Option<Value>,
    #[serde(default)]
    pub values: Option<Vec<Value>>,
    #[serde(default)]
    pub value: Option<Value>,
    #[serde(default)]
    pub query: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BronzeAttendanceInput {
    pub student_id_hash: String,
    pub school_id: String,
    pub academic_year: String,
    pub days_enrolled: i64,
    pub days_present: i64,
    pub days_absent: i64,
    pub unexcused_absences: i64,
    pub attendance_rate: f64,
}

#[derive(Debug, Clone)]
pub struct CachedQueryEntry {
    pub query_id: String,
    pub base_sql: String,
    pub arrow_ipc_bytes: Arc<Vec<u8>>,
    pub summary: DuckDBResultSummary,
}

#[derive(Default)]
struct ArrowCacheInner {
    entries: HashMap<String, CachedQueryEntry>,
    lru_order: VecDeque<String>,
    total_bytes: usize,
}

#[derive(Default, Clone)]
pub struct ArrowCache {
    inner: Arc<RwLock<ArrowCacheInner>>,
}

impl ArrowCache {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(RwLock::new(ArrowCacheInner::default())),
        }
    }

    pub fn len(&self) -> usize {
        self.inner.read().map(|g| g.entries.len()).unwrap_or(0)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn insert(&self, entry: CachedQueryEntry) {
        if let Ok(mut guard) = self.inner.write() {
            let entry_bytes = entry.arrow_ipc_bytes.len();
            let qid = entry.query_id.clone();

            if let Some(prev) = guard.entries.remove(&qid) {
                guard.total_bytes = guard.total_bytes.saturating_sub(prev.arrow_ipc_bytes.len());
                guard.lru_order.retain(|k| k != &qid);
            }

            while !guard.lru_order.is_empty()
                && (guard.entries.len() >= MAX_CACHE_ENTRIES
                    || guard.total_bytes.saturating_add(entry_bytes) > MAX_CACHE_BYTES)
            {
                if let Some(oldest_key) = guard.lru_order.pop_front() {
                    if let Some(evicted) = guard.entries.remove(&oldest_key) {
                        guard.total_bytes = guard
                            .total_bytes
                            .saturating_sub(evicted.arrow_ipc_bytes.len());
                    }
                }
            }

            guard.total_bytes = guard.total_bytes.saturating_add(entry_bytes);
            guard.lru_order.push_back(qid.clone());
            guard.entries.insert(qid, entry);
        }
    }

    pub fn get(&self, query_id: &str) -> Option<CachedQueryEntry> {
        if let Ok(mut guard) = self.inner.write() {
            if let Some(found) = guard.entries.get(query_id).cloned() {
                guard.lru_order.retain(|k| k != query_id);
                guard.lru_order.push_back(query_id.to_string());
                return Some(found);
            }
        }
        None
    }

    pub fn remove(&self, query_id: &str) -> bool {
        if let Ok(mut guard) = self.inner.write() {
            if let Some(removed) = guard.entries.remove(query_id) {
                guard.total_bytes = guard
                    .total_bytes
                    .saturating_sub(removed.arrow_ipc_bytes.len());
                guard.lru_order.retain(|k| k != query_id);
                return true;
            }
        }
        false
    }

    pub fn clear(&self) {
        if let Ok(mut guard) = self.inner.write() {
            guard.entries.clear();
            guard.lru_order.clear();
            guard.total_bytes = 0;
        }
    }
}

pub struct MedallionEngine {
    bronze_path: PathBuf,
    duck_conn: Mutex<DuckConnection>,
    edu_snapshot_path: Mutex<Option<PathBuf>>,
    warehouse_attached: AtomicBool,
    pub arrow_cache: ArrowCache,
}

impl Drop for MedallionEngine {
    fn drop(&mut self) {
        if let Ok(duck) = self.duck_conn.lock() {
            let _ = duck.execute("DETACH IF EXISTS \"edu_wh\"", []);
        }
        if let Ok(mut guard) = self.edu_snapshot_path.lock() {
            if let Some(snap) = guard.take() {
                let _ = std::fs::remove_file(&snap);
                let wal = PathBuf::from(format!("{}.wal", snap.display()));
                let _ = std::fs::remove_file(wal);
            }
        }
    }
}

impl MedallionEngine {
    pub fn new(bronze_path: impl AsRef<Path>, edu_warehouse_path: Option<&Path>) -> Result<Self> {
        let bronze_path = bronze_path.as_ref().to_path_buf();
        Self::init_bronze_sqlite(&bronze_path)?;

        let duck_conn = DuckConnection::open_in_memory()?;
        let engine = Self {
            bronze_path,
            duck_conn: Mutex::new(duck_conn),
            edu_snapshot_path: Mutex::new(None),
            warehouse_attached: AtomicBool::new(false),
            arrow_cache: ArrowCache::new(),
        };

        engine.sync_bronze_to_silver_and_gold()?;
        if let Some(edu_path) = edu_warehouse_path {
            if edu_path.exists() {
                engine.attach_education_warehouse(edu_path)?;
                engine.warehouse_attached.store(true, Ordering::SeqCst);
                engine.apply_persisted_school_overrides()?;
            }
        }
        // Must come after the ATTACH above: attaching reads the warehouse file
        // from disk, which ``enable_external_access = false`` forbids. Doing it
        // last also means the engine never runs a query with disk/network
        // access available.
        engine.lock_down_duckdb()?;
        Ok(engine)
    }

    /// Close off DuckDB's external surface, then freeze the configuration.
    ///
    /// ``FORBIDDEN_TOKENS``/``FORBIDDEN_FUNCTIONS`` are a blocklist, so any
    /// read/write function missing from them (``read_blob``, ``read_text``,
    /// ``COPY ... TO``, extension installs) would otherwise still reach the
    /// filesystem or network with LLM-authored SQL. This is the engine-level
    /// counterpart of ``_apply_sandbox_settings`` in nl_query/data_engine.py.
    ///
    /// The order matters: ``enable_external_access`` is itself a configuration
    /// option, so it cannot be changed once ``lock_configuration`` is set.
    ///
    /// Every connection opened on this database instance shares the setting,
    /// and a failure here is fatal — serving queries behind a blocklist alone
    /// is exactly what this method exists to stop.
    fn lock_down_duckdb(&self) -> Result<()> {
        let duck = self
            .duck_conn
            .lock()
            .map_err(|_| anyhow!("DuckDB mutex poisoned"))?;
        duck.execute_batch("SET enable_external_access = false;\nSET lock_configuration = true;")?;
        Ok(())
    }

    fn init_bronze_sqlite(bronze_path: &Path) -> Result<()> {
        if let Some(parent) = bronze_path.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent)?;
            }
        }
        let conn = SqliteConnection::open(bronze_path)?;
        conn.execute_batch(
            r#"
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS bronze_schools (
                school_id TEXT PRIMARY KEY,
                school_name TEXT NOT NULL,
                school_type TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bronze_students (
                student_id_hash TEXT NOT NULL,
                academic_year TEXT NOT NULL,
                grade_level INTEGER NOT NULL,
                gender TEXT NOT NULL,
                ethnicity TEXT NOT NULL,
                primary_race TEXT NOT NULL,
                sed_status INTEGER NOT NULL,
                ell_status INTEGER NOT NULL,
                sped_status INTEGER NOT NULL,
                PRIMARY KEY (student_id_hash, academic_year)
            );
            CREATE TABLE IF NOT EXISTS bronze_attendance (
                student_id_hash TEXT NOT NULL,
                school_id TEXT NOT NULL,
                academic_year TEXT NOT NULL,
                days_enrolled INTEGER NOT NULL,
                days_present INTEGER NOT NULL,
                days_absent INTEGER NOT NULL,
                unexcused_absences INTEGER NOT NULL,
                attendance_rate REAL NOT NULL,
                PRIMARY KEY (student_id_hash, academic_year)
            );
            CREATE TABLE IF NOT EXISTS bronze_school_name_overrides (
                school_id TEXT PRIMARY KEY,
                override_school_name TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS bronze_school_summary (
                school_id TEXT NOT NULL,
                academic_year TEXT NOT NULL,
                school_name TEXT NOT NULL,
                school_type TEXT NOT NULL,
                total_students INTEGER NOT NULL,
                avg_gpa REAL NOT NULL,
                avg_attendance_rate REAL NOT NULL,
                total_incidents INTEGER NOT NULL,
                students_with_incidents INTEGER NOT NULL,
                PRIMARY KEY (school_id, academic_year)
            );
            CREATE TABLE IF NOT EXISTS bronze_equity_by_race (
                academic_year TEXT NOT NULL,
                primary_race TEXT NOT NULL,
                student_count INTEGER NOT NULL,
                avg_gpa REAL NOT NULL,
                avg_attendance_rate REAL NOT NULL,
                incident_count INTEGER NOT NULL,
                PRIMARY KEY (academic_year, primary_race)
            );
            CREATE TABLE IF NOT EXISTS bronze_cde_accountability (
                academic_year TEXT NOT NULL,
                cds_code TEXT NOT NULL,
                school_name TEXT NOT NULL,
                reporting_category TEXT NOT NULL,
                reporting_category_label TEXT NOT NULL,
                ca_chronic_absent_rate_pct REAL NOT NULL,
                su_suspension_rate_pct REAL NOT NULL,
                ex_total_expulsions INTEGER NOT NULL,
                PRIMARY KEY (academic_year, cds_code, reporting_category)
            );
            "#,
        )?;

        // Idempotent migration for legacy local bronze_k12.db files where
        // `bronze_cde_accountability` used `exp_total_expulsions`.
        let mut cde_cols: HashSet<String> = HashSet::new();
        {
            let mut stmt = conn.prepare("PRAGMA table_info(bronze_cde_accountability)")?;
            let names = stmt.query_map([], |r| r.get::<_, String>(1))?;
            for name in names.flatten() {
                cde_cols.insert(name);
            }
        }
        if !cde_cols.contains("ex_total_expulsions") {
            if cde_cols.contains("exp_total_expulsions") {
                conn.execute_batch(
                    "ALTER TABLE bronze_cde_accountability RENAME COLUMN exp_total_expulsions TO ex_total_expulsions;",
                )?;
            } else {
                conn.execute_batch(
                    "ALTER TABLE bronze_cde_accountability ADD COLUMN ex_total_expulsions INTEGER NOT NULL DEFAULT 0;",
                )?;
            }
        }

        let count: i64 =
            conn.query_row("SELECT COUNT(*) FROM bronze_schools", [], |r| r.get(0))?;
        if count == 0 {
            conn.execute_batch(
                r#"
                INSERT INTO bronze_schools VALUES
                    ('1', 'Lincoln High School', 'High'),
                    ('2', 'Roosevelt Middle School', 'Middle'),
                    ('3', 'Washington Elementary School', 'Elementary'),
                    ('4', 'Jefferson High School', 'High');

                INSERT INTO bronze_students VALUES
                    ('stu_001', '2023-2024', 10, 'F', 'Hispanic', 'Hispanic/Latino', 1, 1, 0),
                    ('stu_002', '2023-2024', 11, 'M', 'Hispanic', 'Hispanic/Latino', 1, 1, 0),
                    ('stu_003', '2023-2024', 9,  'F', 'Not Hispanic', 'Black/African American', 1, 0, 1),
                    ('stu_004', '2023-2024', 12, 'M', 'Not Hispanic', 'White', 0, 0, 0),
                    ('stu_005', '2023-2024', 10, 'F', 'Not Hispanic', 'Asian', 0, 1, 0),
                    ('stu_006', '2024-2025', 11, 'F', 'Hispanic', 'Hispanic/Latino', 1, 1, 0),
                    ('stu_007', '2024-2025', 12, 'M', 'Hispanic', 'Hispanic/Latino', 1, 0, 0),
                    ('stu_008', '2024-2025', 10, 'F', 'Not Hispanic', 'Black/African American', 1, 0, 1);

                INSERT INTO bronze_attendance VALUES
                    ('stu_001', '1', '2023-2024', 180, 166, 14, 4, 0.9222),
                    ('stu_002', '1', '2023-2024', 180, 160, 20, 7, 0.8889),
                    ('stu_003', '2', '2023-2024', 180, 155, 25, 9, 0.8611),
                    ('stu_004', '4', '2023-2024', 180, 173, 7,  1, 0.9611),
                    ('stu_005', '3', '2023-2024', 180, 175, 5,  0, 0.9722),
                    ('stu_006', '1', '2024-2025', 180, 168, 12, 3, 0.9333),
                    ('stu_007', '1', '2024-2025', 180, 164, 16, 5, 0.9111),
                    ('stu_008', '2', '2024-2025', 180, 158, 22, 8, 0.8778);

                INSERT INTO bronze_school_summary VALUES
                    ('1', '2021-2022', 'Lincoln High School', 'High', 1180, 2.86, 0.912, 128, 86),
                    ('2', '2021-2022', 'Roosevelt Middle School', 'Middle', 810, 2.94, 0.924, 94, 65),
                    ('3', '2021-2022', 'Washington Elementary School', 'Elementary', 590, 3.21, 0.941, 24, 19),
                    ('4', '2021-2022', 'Jefferson High School', 'High', 1050, 2.79, 0.903, 142, 98),
                    ('1', '2022-2023', 'Lincoln High School', 'High', 1205, 2.89, 0.916, 121, 82),
                    ('2', '2022-2023', 'Roosevelt Middle School', 'Middle', 835, 2.98, 0.929, 88, 61),
                    ('3', '2022-2023', 'Washington Elementary School', 'Elementary', 605, 3.25, 0.945, 21, 17),
                    ('4', '2022-2023', 'Jefferson High School', 'High', 1080, 2.83, 0.908, 134, 91),
                    ('1', '2023-2024', 'Lincoln High School', 'High', 1240, 2.92, 0.918, 115, 78),
                    ('2', '2023-2024', 'Roosevelt Middle School', 'Middle', 860, 3.04, 0.934, 82, 54),
                    ('3', '2023-2024', 'Washington Elementary School', 'Elementary', 620, 3.28, 0.948, 19, 15),
                    ('4', '2023-2024', 'Jefferson High School', 'High', 1120, 2.85, 0.909, 132, 89),
                    ('1', '2024-2025', 'Lincoln High School', 'High', 1265, 2.96, 0.924, 108, 72),
                    ('2', '2024-2025', 'Roosevelt Middle School', 'Middle', 875, 3.09, 0.938, 76, 50),
                    ('3', '2024-2025', 'Washington Elementary School', 'Elementary', 635, 3.31, 0.952, 16, 13),
                    ('4', '2024-2025', 'Jefferson High School', 'High', 1145, 2.90, 0.915, 124, 83);

                INSERT INTO bronze_equity_by_race VALUES
                    ('2023-2024', 'Hispanic/Latino', 1650, 2.84, 0.915, 168),
                    ('2023-2024', 'White', 980, 3.18, 0.942, 72),
                    ('2023-2024', 'Asian', 540, 3.46, 0.964, 18),
                    ('2023-2024', 'Black/African American', 420, 2.71, 0.892, 64),
                    ('2023-2024', 'Two or More Races', 250, 3.08, 0.931, 26),
                    ('2024-2025', 'Hispanic/Latino', 1690, 2.89, 0.921, 154),
                    ('2024-2025', 'White', 995, 3.22, 0.946, 66),
                    ('2024-2025', 'Asian', 555, 3.49, 0.967, 15),
                    ('2024-2025', 'Black/African American', 430, 2.76, 0.899, 59),
                    ('2024-2025', 'Two or More Races', 250, 3.12, 0.936, 23);

                INSERT INTO bronze_cde_accountability VALUES
                    ('2023-24', '19647330000001', 'Lincoln High School', 'RB', 'Black / African American', 28.4, 6.8, 2),
                    ('2023-24', '19647330000001', 'Lincoln High School', 'SS', 'Socioeconomically Disadvantaged', 24.1, 4.9, 3),
                    ('2023-24', '19647330000001', 'Lincoln High School', 'RH', 'Hispanic / Latino', 22.6, 4.2, 2),
                    ('2023-24', '19647330000001', 'Lincoln High School', 'SE', 'English Learners', 21.8, 3.7, 1),
                    ('2023-24', '19647330000001', 'Lincoln High School', 'TA', 'All Students', 18.5, 3.4, 4),
                    ('2023-24', '19647330000001', 'Lincoln High School', 'RW', 'White', 14.2, 2.8, 1),
                    ('2023-24', '19647330000001', 'Lincoln High School', 'RA', 'Asian', 8.6, 1.1, 0);
                "#,
            )?;
        }
        Ok(())
    }

    pub fn ingest_bronze_attendance(&self, input: &BronzeAttendanceInput) -> Result<()> {
        if self.warehouse_attached.load(Ordering::SeqCst) {
            return Err(anyhow!(
                "Cannot ingest synthetic Bronze rows while an external education warehouse is attached (DESK-3)."
            ));
        }
        let sqlite = SqliteConnection::open(&self.bronze_path)?;
        sqlite.execute(
            r#"
            INSERT OR REPLACE INTO bronze_attendance
            (student_id_hash, school_id, academic_year, days_enrolled, days_present, days_absent, unexcused_absences, attendance_rate)
            VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
            "#,
            params![
                input.student_id_hash,
                input.school_id,
                input.academic_year,
                input.days_enrolled,
                input.days_present,
                input.days_absent,
                input.unexcused_absences,
                input.attendance_rate,
            ],
        )?;
        self.arrow_cache.clear();
        self.sync_bronze_to_silver_and_gold()
    }

    fn update_school_name_in_duck(
        duck: &DuckConnection,
        schema: &str,
        table: &str,
        school_id: &str,
        override_name: &str,
    ) -> Result<()> {
        let has_cols: i64 = duck.query_row(
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_catalog = 'memory' AND table_schema = ? AND table_name = ? AND column_name IN ('school_id', 'school_name')",
            duckdb::params![schema, table],
            |r| r.get(0),
        )?;
        if has_cols == 2 {
            duck.execute(
                &format!("UPDATE {schema}.{table} SET school_name = ? WHERE school_id = ?"),
                duckdb::params![override_name, school_id],
            )?;
        }
        Ok(())
    }

    fn apply_persisted_school_overrides(&self) -> Result<()> {
        let sqlite = SqliteConnection::open(&self.bronze_path)?;
        let mut stmt = sqlite.prepare(
            "SELECT school_id, override_school_name FROM bronze_school_name_overrides",
        )?;
        let overrides: Vec<(String, String)> = stmt
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        if overrides.is_empty() {
            return Ok(());
        }
        let duck = self
            .duck_conn
            .lock()
            .map_err(|_| anyhow!("DuckDB mutex poisoned"))?;
        for (sid, name) in overrides {
            Self::update_school_name_in_duck(&duck, "main_core", "dim_schools", &sid, &name)?;
            Self::update_school_name_in_duck(
                &duck,
                "main_analytics",
                "school_summary",
                &sid,
                &name,
            )?;
        }
        Ok(())
    }

    pub fn set_school_name_override(&self, school_id: &str, override_school_name: &str) -> Result<()> {
        let sqlite = SqliteConnection::open(&self.bronze_path)?;
        sqlite.execute(
            r#"
            INSERT OR REPLACE INTO bronze_school_name_overrides (school_id, override_school_name, updated_at)
            VALUES (?1, ?2, CURRENT_TIMESTAMP)
            "#,
            params![school_id, override_school_name],
        )?;
        self.arrow_cache.clear();
        if self.warehouse_attached.load(Ordering::SeqCst) {
            // Apply school name override in-place on dim_schools & school_summary
            // without wiping the attached warehouse tables (DESK-3).
            let duck = self
                .duck_conn
                .lock()
                .map_err(|_| anyhow!("DuckDB mutex poisoned"))?;
            Self::update_school_name_in_duck(
                &duck,
                "main_core",
                "dim_schools",
                school_id,
                override_school_name,
            )?;
            Self::update_school_name_in_duck(
                &duck,
                "main_analytics",
                "school_summary",
                school_id,
                override_school_name,
            )?;
            return Ok(());
        }
        self.sync_bronze_to_silver_and_gold()
    }

    /// Synchronize Bronze SQLite ACID tables into DuckDB K-12 Silver (`main_core`) & Gold (`main_analytics`) tables
    /// inside a single transaction using DuckDB Appenders.
    pub fn sync_bronze_to_silver_and_gold(&self) -> Result<()> {
        let sqlite = SqliteConnection::open(&self.bronze_path)?;
        let duck = self
            .duck_conn
            .lock()
            .map_err(|_| anyhow!("DuckDB mutex poisoned"))?;

        duck.execute_batch(
            r#"
            BEGIN TRANSACTION;
            CREATE SCHEMA IF NOT EXISTS main_core;
            CREATE SCHEMA IF NOT EXISTS main_analytics;
            CREATE SCHEMA IF NOT EXISTS main_staging;

            CREATE OR REPLACE TABLE main_core.dim_schools (
                school_id VARCHAR,
                school_name VARCHAR,
                school_type VARCHAR
            );

            CREATE OR REPLACE TABLE main_core.dim_students (
                student_id_hash VARCHAR,
                academic_year VARCHAR,
                grade_level BIGINT,
                gender VARCHAR,
                ethnicity VARCHAR,
                primary_race VARCHAR,
                sed_status BOOLEAN,
                ell_status BOOLEAN,
                sped_status BOOLEAN,
                free_reduced_lunch_flag BOOLEAN,
                special_education_flag BOOLEAN
            );

            CREATE OR REPLACE TABLE main_core.fact_attendance (
                student_id_hash VARCHAR,
                school_id VARCHAR,
                academic_year VARCHAR,
                days_enrolled BIGINT,
                days_present BIGINT,
                days_absent BIGINT,
                unexcused_absences BIGINT,
                attendance_rate DOUBLE
            );

            CREATE OR REPLACE TABLE main_analytics.school_summary (
                school_id VARCHAR,
                academic_year VARCHAR,
                school_name VARCHAR,
                school_type VARCHAR,
                total_students BIGINT,
                student_count BIGINT,
                avg_gpa DOUBLE,
                avg_attendance_rate DOUBLE,
                total_incidents BIGINT,
                students_with_incidents BIGINT
            );

            CREATE OR REPLACE TABLE main_analytics.equity_by_race (
                academic_year VARCHAR,
                primary_race VARCHAR,
                student_count BIGINT,
                avg_gpa DOUBLE,
                avg_attendance_rate DOUBLE,
                incident_count BIGINT
            );

            CREATE OR REPLACE TABLE main_analytics.mart_cde_school_accountability (
                academic_year VARCHAR,
                cds_code VARCHAR,
                school_name VARCHAR,
                reporting_category VARCHAR,
                reporting_category_label VARCHAR,
                ca_chronic_absent_rate_pct DOUBLE,
                su_suspension_rate_pct DOUBLE,
                ex_total_expulsions BIGINT
            );
            "#,
        )?;

        let sync_res = (|| -> Result<()> {
            // 1. Sync dim_schools (applying any Bronze school_name overrides)
            {
                let mut stmt = sqlite.prepare(
                    r#"
                    SELECT s.school_id,
                           COALESCE(o.override_school_name, s.school_name) AS school_name,
                           s.school_type
                    FROM bronze_schools s
                    LEFT JOIN bronze_school_name_overrides o
                      ON s.school_id = o.school_id
                    "#,
                )?;
                let rows = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                    ))
                })?;
                let mut appender = duck.appender_to_db("dim_schools", "main_core")?;
                for row in rows {
                    let (id, name, stype) = row?;
                    appender.append_row(duckdb::params![id, name, stype])?;
                }
                appender.flush()?;
            }

            // 2. Sync dim_students
            {
                let mut stmt = sqlite.prepare(
                    r#"
                    SELECT student_id_hash, academic_year, grade_level, gender, ethnicity,
                           primary_race, sed_status, ell_status, sped_status
                    FROM bronze_students
                    "#,
                )?;
                let rows = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, i64>(2)?,
                        r.get::<_, String>(3)?,
                        r.get::<_, String>(4)?,
                        r.get::<_, String>(5)?,
                        r.get::<_, i64>(6)? != 0,
                        r.get::<_, i64>(7)? != 0,
                        r.get::<_, i64>(8)? != 0,
                    ))
                })?;
                let mut appender = duck.appender_to_db("dim_students", "main_core")?;
                for row in rows {
                    let (sid, yr, gr, gen, eth, race, sed, ell, sped) = row?;
                    appender.append_row(duckdb::params![
                        sid, yr, gr, gen, eth, race, sed, ell, sped, sed, sped
                    ])?;
                }
                appender.flush()?;
            }

            // 3. Sync fact_attendance
            {
                let mut stmt = sqlite.prepare(
                    r#"
                    SELECT student_id_hash, school_id, academic_year, days_enrolled,
                           days_present, days_absent, unexcused_absences, attendance_rate
                    FROM bronze_attendance
                    "#,
                )?;
                let rows = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, i64>(3)?,
                        r.get::<_, i64>(4)?,
                        r.get::<_, i64>(5)?,
                        r.get::<_, i64>(6)?,
                        r.get::<_, f64>(7)?,
                    ))
                })?;
                let mut appender = duck.appender_to_db("fact_attendance", "main_core")?;
                for row in rows {
                    let (sid, sch_id, yr, enr, pres, abs, unex, rate) = row?;
                    appender.append_row(duckdb::params![
                        sid, sch_id, yr, enr, pres, abs, unex, rate
                    ])?;
                }
                appender.flush()?;
            }

            // 4. Sync school_summary
            {
                let mut stmt = sqlite.prepare(
                    r#"
                    SELECT ss.school_id,
                           ss.academic_year,
                           COALESCE(o.override_school_name, ss.school_name) AS school_name,
                           ss.school_type,
                           ss.total_students,
                           ss.avg_gpa,
                           ss.avg_attendance_rate,
                           ss.total_incidents,
                           ss.students_with_incidents
                    FROM bronze_school_summary ss
                    LEFT JOIN bronze_school_name_overrides o
                      ON ss.school_id = o.school_id
                    "#,
                )?;
                let rows = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?,
                        r.get::<_, i64>(4)?,
                        r.get::<_, f64>(5)?,
                        r.get::<_, f64>(6)?,
                        r.get::<_, i64>(7)?,
                        r.get::<_, i64>(8)?,
                    ))
                })?;
                let mut appender = duck.appender_to_db("school_summary", "main_analytics")?;
                for row in rows {
                    let (id, yr, name, stype, tot, gpa, att, inc, st_inc) = row?;
                    appender.append_row(duckdb::params![
                        id, yr, name, stype, tot, tot, gpa, att, inc, st_inc
                    ])?;
                }
                appender.flush()?;
            }

            // 5. Sync equity_by_race
            {
                let mut stmt = sqlite.prepare(
                    r#"
                    SELECT academic_year, primary_race, student_count, avg_gpa, avg_attendance_rate, incident_count
                    FROM bronze_equity_by_race
                    "#,
                )?;
                let rows = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, i64>(2)?,
                        r.get::<_, f64>(3)?,
                        r.get::<_, f64>(4)?,
                        r.get::<_, i64>(5)?,
                    ))
                })?;
                let mut appender = duck.appender_to_db("equity_by_race", "main_analytics")?;
                for row in rows {
                    let (yr, race, cnt, gpa, att, inc) = row?;
                    appender.append_row(duckdb::params![yr, race, cnt, gpa, att, inc])?;
                }
                appender.flush()?;
            }

            // 6. Sync mart_cde_school_accountability
            {
                let mut stmt = sqlite.prepare(
                    r#"
                    SELECT academic_year, cds_code, school_name, reporting_category,
                           reporting_category_label, ca_chronic_absent_rate_pct, su_suspension_rate_pct, ex_total_expulsions
                    FROM bronze_cde_accountability
                    "#,
                )?;
                let rows = stmt.query_map([], |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?,
                        r.get::<_, String>(4)?,
                        r.get::<_, f64>(5)?,
                        r.get::<_, f64>(6)?,
                        r.get::<_, i64>(7)?,
                    ))
                })?;
                let mut appender =
                    duck.appender_to_db("mart_cde_school_accountability", "main_analytics")?;
                for row in rows {
                    let (yr, cds, sname, rc, rcl, ca, su, exp) = row?;
                    appender.append_row(duckdb::params![yr, cds, sname, rc, rcl, ca, su, exp])?;
                }
                appender.flush()?;
            }

            Ok(())
        })();

        match sync_res {
            Ok(()) => {
                duck.execute_batch("COMMIT;")?;
                Ok(())
            }
            Err(err) => {
                let _ = duck.execute_batch("ROLLBACK;");
                Err(err)
            }
        }
    }

    /// Copy the K-12 Education warehouse (`analytics.duckdb`) to a mode-0600 temporary snapshot,
    /// materialize its allowed `main_core` and `main_analytics` base tables into the in-memory
    /// DuckDB session (stripping any PII columns and ensuring contract aliases), then immediately
    /// `DETACH` and delete the snapshot file so zero external catalogs or file locks remain.
    pub fn attach_education_warehouse(&self, edu_path: &Path) -> Result<()> {
        let snapshot_path = std::env::temp_dir().join(format!(
            "lfed_edu_snapshot_{}.duckdb",
            Uuid::new_v4().simple()
        ));
        if let Ok(mut guard) = self.edu_snapshot_path.lock() {
            *guard = Some(snapshot_path.clone());
        }
        copy_file_restricted_0600(edu_path, &snapshot_path)?;
        let src_wal = PathBuf::from(format!("{}.wal", edu_path.display()));
        let dst_wal = PathBuf::from(format!("{}.wal", snapshot_path.display()));
        if src_wal.exists() {
            if let Err(err) = copy_file_restricted_0600(&src_wal, &dst_wal) {
                let is_not_found = err
                    .downcast_ref::<std::io::Error>()
                    .map(|ioe| ioe.kind() == std::io::ErrorKind::NotFound)
                    .unwrap_or(false);
                if !is_not_found {
                    return Err(err);
                }
            }
        }

        let duck = self
            .duck_conn
            .lock()
            .map_err(|_| anyhow!("DuckDB mutex poisoned"))?;
        let escaped = snapshot_path.to_string_lossy().replace('\'', "''");

        let import_res = (|| -> Result<()> {
            duck.execute_batch(&format!(
                "ATTACH IF NOT EXISTS '{escaped}' AS edu_wh (READ_ONLY);"
            ))?;

            let mut stmt = duck.prepare(
                r#"
                SELECT table_schema, table_name
                FROM information_schema.tables
                WHERE table_catalog = 'edu_wh'
                  AND table_type = 'BASE TABLE'
                  AND table_schema IN ('main_core', 'main_analytics')
                  AND table_name != 'analytics_for_hex'
                  AND table_name NOT LIKE '_dlt%'
                  AND lower(table_name) NOT LIKE '%pii_lookup%'
                "#,
            )?;
            let pairs: Vec<(String, String)> = stmt
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .filter_map(|r| r.ok())
                .collect();

            const BLOCKED_COLS: &[&str] = &[
                "first_name",
                "last_name",
                "date_of_birth",
                "student_id",
                "student_id_raw",
                "student_key",
                "ssn",
                "email",
                "phone",
                "address",
            ];

            for (schema, table) in pairs {
                let quoted_schema = format!("\"{}\"", schema.replace('"', "\"\""));
                let quoted_table = format!("\"{}\"", table.replace('"', "\"\""));

                // Skip empty warehouse tables when an in-memory seed table already exists
                let row_cnt: i64 = duck.query_row(
                    &format!("SELECT COUNT(*) FROM \"edu_wh\".{quoted_schema}.{quoted_table}"),
                    [],
                    |r| r.get(0),
                )?;
                let existing_mem: i64 = duck.query_row(
                    "SELECT COUNT(*) FROM information_schema.tables WHERE table_catalog = 'memory' AND table_schema = ? AND table_name = ?",
                    duckdb::params![schema, table],
                    |r| r.get(0),
                )?;
                if row_cnt == 0 && existing_mem > 0 {
                    continue;
                }

                let mut col_stmt = duck.prepare(
                    r#"
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_catalog = 'edu_wh'
                      AND table_schema = ?
                      AND table_name = ?
                    ORDER BY ordinal_position
                    "#,
                )?;
                let cols: Vec<String> = col_stmt
                    .query_map(duckdb::params![schema, table], |r| r.get::<_, String>(0))?
                    .filter_map(|r| r.ok())
                    .filter(|c| {
                        let cl = c.to_lowercase();
                        !BLOCKED_COLS.contains(&cl.as_str()) && !cl.ends_with("_raw")
                    })
                    .collect();
                if cols.is_empty() {
                    continue;
                }

                let lower_cols: HashSet<String> = cols.iter().map(|c| c.to_lowercase()).collect();
                let mut select_exprs: Vec<String> = cols
                    .iter()
                    .map(|c| format!("\"{}\"", c.replace('"', "\"\"")))
                    .collect();

                if table == "school_summary" {
                    if !lower_cols.contains("academic_year") {
                        select_exprs.push("'2024-2025' AS \"academic_year\"".to_string());
                    }
                    if !lower_cols.contains("school_name") && lower_cols.contains("school_id") {
                        select_exprs.push(
                            "('SCHOOL_' || CAST(\"school_id\" AS VARCHAR)) AS \"school_name\""
                                .to_string(),
                        );
                    }
                    if !lower_cols.contains("total_students") && lower_cols.contains("student_count")
                    {
                        select_exprs.push("\"student_count\" AS \"total_students\"".to_string());
                    }
                    if !lower_cols.contains("student_count") && lower_cols.contains("total_students")
                    {
                        select_exprs.push("\"total_students\" AS \"student_count\"".to_string());
                    }
                } else if table == "equity_by_race" {
                    if !lower_cols.contains("academic_year") {
                        select_exprs.push("'2024-2025' AS \"academic_year\"".to_string());
                    }
                    if !lower_cols.contains("incident_count") {
                        select_exprs.push("CAST(0 AS BIGINT) AS \"incident_count\"".to_string());
                    }
                } else if table == "dim_students" {
                    if !lower_cols.contains("sed_status")
                        && lower_cols.contains("free_reduced_lunch_flag")
                    {
                        select_exprs
                            .push("\"free_reduced_lunch_flag\" AS \"sed_status\"".to_string());
                    }
                    if !lower_cols.contains("sped_status")
                        && lower_cols.contains("special_education_flag")
                    {
                        select_exprs
                            .push("\"special_education_flag\" AS \"sped_status\"".to_string());
                    }
                }

                let mat_sql = format!(
                    "CREATE OR REPLACE TABLE {quoted_schema}.{quoted_table} AS SELECT {} FROM \"edu_wh\".{quoted_schema}.{quoted_table}",
                    select_exprs.join(", ")
                );
                duck.execute(&mat_sql, [])?;
            }
            Ok(())
        })();

        let _ = duck.execute("DETACH IF EXISTS \"edu_wh\"", []);
        let _ = std::fs::remove_file(&snapshot_path);
        let _ = std::fs::remove_file(&dst_wal);
        if let Ok(mut guard) = self.edu_snapshot_path.lock() {
            *guard = None;
        }

        import_res
    }

    /// Populate `sample_values` on low-cardinality categorical/year columns in `catalog`
    /// directly from the live in-memory DuckDB tables so Hop 1 prompts stay grounded in
    /// real warehouse values (years, CDE reporting category codes, race labels, etc.).
    pub fn enrich_schema_catalog(&self, catalog: &mut crate::schema_pruner::SchemaCatalog) {
        const GROUNDED_COLUMNS: &[&str] = &[
            "academic_year",
            "school_year",
            "reporting_category",
            "reporting_category_label",
            "primary_race",
            "race_ethnicity",
            "aggregate_level",
            "incident_type",
            "severity",
            "risk_level",
        ];

        let Ok(duck) = self.duck_conn.lock() else {
            return;
        };

        for (table_key, cols) in catalog.iter_mut() {
            let Some((schema, table)) = table_key.split_once('.') else {
                continue;
            };
            let q_schema = format!("\"{}\"", schema.replace('"', "\"\""));
            let q_table = format!("\"{}\"", table.replace('"', "\"\""));

            for col in cols.iter_mut() {
                if !GROUNDED_COLUMNS.contains(&col.name.as_str()) {
                    continue;
                }
                let q_col = format!("\"{}\"", col.name.replace('"', "\"\""));
                let sql = format!(
                    "SELECT DISTINCT CAST({q_col} AS VARCHAR) FROM {q_schema}.{q_table} WHERE {q_col} IS NOT NULL ORDER BY 1 LIMIT 8"
                );
                if let Ok(mut stmt) = duck.prepare(&sql) {
                    if let Ok(rows) = stmt.query_map([], |r| r.get::<_, String>(0)) {
                        let vals: Vec<String> = rows.filter_map(|r| r.ok()).collect();
                        if !vals.is_empty() {
                            col.sample_values = vals;
                        }
                    }
                }
            }
        }
    }
}

fn copy_file_restricted_0600(src: &Path, dst: &Path) -> Result<()> {
    let mut reader = std::fs::File::open(src)?;
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let mut writer = opts.open(dst)?;
    if let Err(err) = std::io::copy(&mut reader, &mut writer) {
        drop(writer);
        let _ = std::fs::remove_file(dst);
        return Err(err.into());
    }
    Ok(())
}

struct CompiledSqlValidators {
    forbidden_tokens: Vec<(&'static str, Regex)>,
    forbidden_functions: Vec<(&'static str, Regex)>,
    forbidden_pii_re: Regex,
}

fn normalize_sql_for_static_checks(sql: &str) -> String {
    let bytes = sql.as_bytes();
    let n = bytes.len();
    let mut out = String::with_capacity(n);
    let mut i = 0;

    while i < n {
        // 1. Single-line comment `-- ... \n`
        if bytes[i] == b'-' && i + 1 < n && bytes[i + 1] == b'-' {
            i += 2;
            while i < n && bytes[i] != b'\n' {
                i += 1;
            }
            out.push(' ');
            continue;
        }
        // 2. Nested block comment `/* ... */`
        if bytes[i] == b'/' && i + 1 < n && bytes[i + 1] == b'*' {
            i += 2;
            let mut depth = 1usize;
            while i < n && depth > 0 {
                if bytes[i] == b'/' && i + 1 < n && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && i + 1 < n && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            out.push(' ');
            continue;
        }
        // 3. Single-quoted string literal `'...'`
        if bytes[i] == b'\'' {
            i += 1;
            while i < n {
                if bytes[i] == b'\'' {
                    if i + 1 < n && bytes[i + 1] == b'\'' {
                        i += 2;
                        continue;
                    }
                    i += 1;
                    break;
                }
                i += 1;
            }
            out.push_str("''");
            continue;
        }
        // 4. Dollar-quoted string literal `$$...$$` or `$tag$...$tag$`
        if bytes[i] == b'$' {
            let mut j = i + 1;
            if j < n && (bytes[j] == b'$' || bytes[j].is_ascii_alphabetic() || bytes[j] == b'_') {
                while j < n && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
                    j += 1;
                }
                if j < n && bytes[j] == b'$' {
                    let tag = &sql[i..=j];
                    if let Some(rel_end) = sql[j + 1..].find(tag) {
                        i = j + 1 + rel_end + tag.len();
                    } else {
                        i = n;
                    }
                    out.push_str("''");
                    continue;
                }
            }
        }
        // 5. Double-quoted identifier `"..."` -> unquoted identifier text
        if bytes[i] == b'"' {
            i += 1;
            while i < n {
                if bytes[i] == b'"' {
                    if i + 1 < n && bytes[i + 1] == b'"' {
                        out.push('"');
                        i += 2;
                        continue;
                    }
                    i += 1;
                    break;
                }
                let ch = sql[i..].chars().next().unwrap_or(' ');
                out.push(ch);
                i += ch.len_utf8();
            }
            continue;
        }

        let ch = sql[i..].chars().next().unwrap_or(' ');
        out.push(ch);
        i += ch.len_utf8();
    }

    out.to_lowercase()
}

fn sql_validators() -> &'static CompiledSqlValidators {
    static VALIDATORS: OnceLock<CompiledSqlValidators> = OnceLock::new();
    VALIDATORS.get_or_init(|| {
        let forbidden_tokens = FORBIDDEN_TOKENS
            .iter()
            .map(|&token| {
                let pat = format!(r"\b{}\b", regex::escape(token));
                (token, Regex::new(&pat).expect("valid token regex"))
            })
            .collect();
        let forbidden_functions = FORBIDDEN_FUNCTIONS
            .iter()
            .map(|&func| {
                let pat = format!(r"\b{}\s*\(", regex::escape(func));
                (func, Regex::new(&pat).expect("valid function regex"))
            })
            .collect();
        let forbidden_pii_re = Regex::new(
            r"(?i)\b(?:edu_wh|main_privacy_sensitive|main_staging|aeries_stage1|main_features|cde_raw|stg_cde__schools|analytics_for_hex|first_name|last_name|date_of_birth|student_id_raw|student_key|ssn|email|phone|address)\b|\bstg_aeries__\w*|\braw_\w+\b|\w+_raw\b|\bpriv_\w*|\b\w*pii_lookup\w*|\b_dlt\w*|\b(?:duckdb|pragma|sqlite|postgres|mysql)_\w+\s*\(",
        )
        .expect("valid pii regex");
        CompiledSqlValidators {
            forbidden_tokens,
            forbidden_functions,
            forbidden_pii_re,
        }
    })
}

const ALLOWED_EXPOSED_SCHEMAS: &[&str] = &[
    "core",
    "main_core",
    "analytics",
    "main_analytics",
    "cde",
    "main_cde",
];

pub fn extract_sql_from_input(raw_input: &str) -> String {
    let trimmed = raw_input.trim();
    if trimmed.starts_with('{') && trimmed.ends_with('}') {
        if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
            if let Some(sql) = val
                .get("arguments")
                .and_then(|a| a.get("sql"))
                .and_then(|s| s.as_str())
            {
                return sql.trim().trim_end_matches(';').trim().to_string();
            }
            if let Some(sql) = val.get("sql").and_then(|s| s.as_str()) {
                return sql.trim().trim_end_matches(';').trim().to_string();
            }
        }
    }
    trimmed.trim_end_matches(';').trim().to_string()
}

pub fn validate_read_only_sql(sql: &str) -> Result<(), DuckDBExecutionError> {
    let cleaned = sql.trim();
    if cleaned.is_empty() {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: "Empty SQL query — nothing to execute.".to_string(),
        });
    }

    let validators = sql_validators();
    let lower = normalize_sql_for_static_checks(cleaned);
    if lower.trim_end().trim_end_matches(';').contains(';') {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: "Only a single SELECT statement is allowed.".to_string(),
        });
    }

    for (token, re) in &validators.forbidden_tokens {
        if re.is_match(&lower) {
            return Err(DuckDBExecutionError {
                status: "error".to_string(),
                error_type: "ValidationError".to_string(),
                message: format!(
                    "Forbidden operation detected: '{token}'. Only SELECT queries are allowed."
                ),
            });
        }
    }

    if !lower.contains("select") {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: "Only SELECT queries are allowed. No SELECT found.".to_string(),
        });
    }

    for (func, re) in &validators.forbidden_functions {
        if re.is_match(&lower) {
            return Err(DuckDBExecutionError {
                status: "error".to_string(),
                error_type: "ValidationError".to_string(),
                message: format!(
                    "Forbidden file-reading function detected: '{func}'. Only warehouse tables are allowed."
                ),
            });
        }
    }

    if let Some(m) = validators.forbidden_pii_re.find(&lower) {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: format!(
                "Forbidden PII or restricted schema/table '{}' is not allowed.",
                m.as_str()
            ),
        });
    }

    // Wildcard SELECT * against `dim_students` is enforced accurately at the
    // DuckDB AST level (per SELECT_NODE in `walk_duckdb_ast_node`), so FilterBar
    // CTE wrappers `WITH _base AS (SELECT grade_level FROM dim_students) SELECT * FROM _base`
    // work cleanly while `SELECT * FROM dim_students` is still rejected (DESK-4).
    validate_sql_ast_via_duckdb(cleaned)?;

    Ok(())
}

/// Serialize one DuckDB SQL string into DuckDB's parsed JSON AST via an isolated
/// in-memory connection (never touches user tables or external files).
pub fn parse_sql_ast_json(sql: &str) -> Result<Value, DuckDBExecutionError> {
    static PARSER_DB: OnceLock<Mutex<DuckConnection>> = OnceLock::new();
    let mutex = PARSER_DB.get_or_init(|| {
        Mutex::new(DuckConnection::open_in_memory().expect("in-memory AST parser DuckDB"))
    });
    let conn = mutex.lock().map_err(|_| DuckDBExecutionError {
        status: "error".to_string(),
        error_type: "ValidationError".to_string(),
        message: "SQL AST validator unavailable (fail-closed).".to_string(),
    })?;
    let raw_json = conn
        .query_row("SELECT json_serialize_sql(?)", [sql], |r| {
            r.get::<_, String>(0)
        })
        .map_err(|e| DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: format!("SQL AST serialization failed: {e}"),
        })?;
    serde_json::from_str(&raw_json).map_err(|e| DuckDBExecutionError {
        status: "error".to_string(),
        error_type: "ValidationError".to_string(),
        message: format!("SQL AST parse error: {e}"),
    })
}

fn validate_sql_ast_via_duckdb(sql: &str) -> Result<(), DuckDBExecutionError> {
    let ast = parse_sql_ast_json(sql)?;
    // Allow genuine DuckDB syntax errors (`error_type == "parser"`) to surface
    // naturally with DuckDB's Parser feedback during self-healing, while failing
    // closed on any non-serializable construct (`error_type == "not implemented"`
    // such as PIVOT/UNPIVOT).
    if ast.get("error").and_then(|v| v.as_bool()) == Some(true) {
        let err_type = ast
            .get("error_type")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_lowercase();
        if err_type == "parser" {
            return Ok(());
        }
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: "Unsupported SQL construct in read-only warehouse query.".to_string(),
        });
    }
    let Some(stmts) = ast.get("statements").and_then(|v| v.as_array()) else {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: "Unable to parse SQL statement list.".to_string(),
        });
    };
    if stmts.len() != 1 {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: "Only a single SELECT statement is allowed.".to_string(),
        });
    }
    let Some(node) = stmts[0].get("node") else {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: "Only read-only SELECT statements are allowed.".to_string(),
        });
    };
    let root_type = node.get("type").and_then(|t| t.as_str()).unwrap_or("");
    if !matches!(root_type, "SELECT_NODE" | "SET_OPERATION_NODE" | "CTE_NODE") {
        return Err(DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ValidationError".to_string(),
            message: format!("Disallowed statement node '{root_type}'. Only SELECT queries are allowed."),
        });
    }
    let mut initial_ctes = HashSet::new();
    initial_ctes.insert("_safe".to_string());
    initial_ctes.insert("_base".to_string());
    initial_ctes.insert("_desc".to_string());
    walk_duckdb_ast_node(node, &initial_ctes)?;
    Ok(())
}

const PROTECTED_DIM_STUDENT_COLS: &[&str] = &[
    "first_name",
    "last_name",
    "date_of_birth",
    "student_id",
    "student_id_raw",
    "student_key",
    "ssn",
    "email",
    "phone",
    "address",
];

fn reject_protected_star_or_whole_row(
    val: &Value,
    protected: &HashSet<String>,
    inside_count: bool,
) -> Result<(), DuckDBExecutionError> {
    match val {
        Value::Array(arr) => {
            for item in arr {
                reject_protected_star_or_whole_row(item, protected, inside_count)?;
            }
        }
        Value::Object(map) => {
            let etype = map.get("type").and_then(|v| v.as_str()).unwrap_or("");
            if etype == "SELECT_NODE" {
                return Ok(());
            }
            let is_star =
                etype == "STAR" || map.get("class").and_then(|v| v.as_str()) == Some("STAR");
            if is_star && !inside_count {
                let rel = map
                    .get("relation_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                if rel.is_empty() || protected.contains(&rel) {
                    return Err(DuckDBExecutionError {
                        status: "error".to_string(),
                        error_type: "ValidationError".to_string(),
                        message:
                            "Wildcard SELECT * against protected table 'dim_students' is not allowed."
                                .to_string(),
                    });
                }
            }
            if etype == "COLUMN_REF" {
                if let Some(cols) = map.get("column_names").and_then(|v| v.as_array()) {
                    let col_names: Vec<String> = cols
                        .iter()
                        .filter_map(|c| c.as_str().map(|s| s.to_lowercase()))
                        .collect();
                    if col_names.len() == 1 && protected.contains(&col_names[0]) {
                        return Err(DuckDBExecutionError {
                            status: "error".to_string(),
                            error_type: "ValidationError".to_string(),
                            message:
                                "Whole-row struct selection against protected table 'dim_students' is not allowed."
                                    .to_string(),
                        });
                    }
                    if let Some(last) = col_names.last() {
                        if PROTECTED_DIM_STUDENT_COLS.contains(&last.as_str())
                            && (col_names.len() == 1
                                || protected.contains(&col_names[col_names.len() - 2]))
                        {
                            return Err(DuckDBExecutionError {
                                status: "error".to_string(),
                                error_type: "ValidationError".to_string(),
                                message: format!(
                                    "Forbidden PII column '{last}' against protected table 'dim_students' is not allowed."
                                ),
                            });
                        }
                    }
                }
            }
            let fn_name = map
                .get("function_name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_lowercase();
            let child_in_count = inside_count || fn_name == "count" || fn_name == "count_star";
            for (k, v) in map {
                if k != "from_table" && k != "cte_map" {
                    reject_protected_star_or_whole_row(v, protected, child_in_count)?;
                }
            }
        }
        _ => {}
    }
    Ok(())
}

fn collect_protected_bindings(val: &Value, bindings: &mut HashSet<String>) {
    match val {
        Value::Object(map) => {
            if map.get("type").and_then(|t| t.as_str()) == Some("BASE_TABLE") {
                let tbl = map
                    .get("table_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                let alias = map
                    .get("alias")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                if tbl == "dim_students" {
                    bindings.insert(tbl);
                    if !alias.is_empty() {
                        bindings.insert(alias);
                    }
                }
            } else if map.get("type").and_then(|t| t.as_str()) != Some("SELECT_NODE") {
                for v in map.values() {
                    collect_protected_bindings(v, bindings);
                }
            }
        }
        Value::Array(arr) => {
            for item in arr {
                collect_protected_bindings(item, bindings);
            }
        }
        _ => {}
    }
}

fn walk_duckdb_ast_node(
    val: &Value,
    cte_scope: &HashSet<String>,
) -> Result<(), DuckDBExecutionError> {
    match val {
        Value::Array(arr) => {
            for item in arr {
                walk_duckdb_ast_node(item, cte_scope)?;
            }
        }
        Value::Object(map) => {
            let mut local_ctes = cte_scope.clone();
            if let Some(cte_entries) = map
                .get("cte_map")
                .and_then(|cm| cm.get("map"))
                .and_then(|m| m.as_array())
            {
                for entry in cte_entries {
                    if let Some(k) = entry.get("key").and_then(|v| v.as_str()) {
                        local_ctes.insert(k.to_lowercase());
                    }
                }
                for entry in cte_entries {
                    if let Some(v) = entry.get("value") {
                        walk_duckdb_ast_node(v, &local_ctes)?;
                    }
                }
            }

            let node_type = map.get("type").and_then(|t| t.as_str()).unwrap_or("");
            if matches!(node_type, "TABLE_FUNCTION" | "TABLE_FUNCTION_REF") {
                let fn_name = map
                    .get("function")
                    .and_then(|f| f.get("function_name"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                if !ALLOWED_TABLE_FUNCTIONS.contains(&fn_name.as_str()) {
                    return Err(DuckDBExecutionError {
                        status: "error".to_string(),
                        error_type: "ValidationError".to_string(),
                        message: format!(
                            "Table-valued function '{fn_name}' is not allowed in read-only warehouse queries."
                        ),
                    });
                }
            }

            if node_type == "FUNCTION" {
                let fn_name = map
                    .get("function_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                if FORBIDDEN_FUNCTIONS.contains(&fn_name.as_str())
                    || fn_name.starts_with("duckdb_")
                    || fn_name.starts_with("pragma_")
                    || fn_name.starts_with("read_")
                    || fn_name.starts_with("sqlite_")
                    || fn_name.starts_with("postgres_")
                    || fn_name.starts_with("mysql_")
                    || fn_name == "columns"
                {
                    return Err(DuckDBExecutionError {
                        status: "error".to_string(),
                        error_type: "ValidationError".to_string(),
                        message: format!(
                            "Forbidden function '{fn_name}' is not allowed in read-only warehouse queries."
                        ),
                    });
                }
            }

            if node_type == "BASE_TABLE" {
                let catalog = map
                    .get("catalog_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                let schema = map
                    .get("schema_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                let table = map
                    .get("table_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();

                if !catalog.is_empty() && catalog != "memory" && catalog != "temp" {
                    return Err(DuckDBExecutionError {
                        status: "error".to_string(),
                        error_type: "ValidationError".to_string(),
                        message: format!("Reference to catalog '{catalog}' is not allowed."),
                    });
                }
                if schema.is_empty() {
                    if !local_ctes.contains(&table) {
                        return Err(DuckDBExecutionError {
                            status: "error".to_string(),
                            error_type: "ValidationError".to_string(),
                            message: format!(
                                "Unqualified table '{table}' is outside the exposed schemas."
                            ),
                        });
                    }
                } else if !ALLOWED_EXPOSED_SCHEMAS.contains(&schema.as_str()) {
                    return Err(DuckDBExecutionError {
                        status: "error".to_string(),
                        error_type: "ValidationError".to_string(),
                        message: format!(
                            "Schema '{schema}' is outside the exposed schemas."
                        ),
                    });
                }
            }

            if map.get("type").and_then(|t| t.as_str()) == Some("SELECT_NODE") {
                let mut protected = HashSet::new();
                if let Some(ft) = map.get("from_table") {
                    collect_protected_bindings(ft, &mut protected);
                }
                if !protected.is_empty() {
                    for (k, v) in map {
                        if k != "from_table" && k != "cte_map" {
                            reject_protected_star_or_whole_row(v, &protected, false)?;
                        }
                    }
                }
            }

            for (k, v) in map {
                if k != "cte_map" {
                    walk_duckdb_ast_node(v, &local_ctes)?;
                }
            }
        }
        _ => {}
    }
    Ok(())
}

pub fn format_duckdb_error_message(raw_err: &str) -> DuckDBExecutionError {
    let trimmed = raw_err.trim();
    for (prefix, label) in [
        ("Binder Error:", "BinderError"),
        ("Catalog Error:", "CatalogError"),
        ("Parser Error:", "ParserError"),
        ("Conversion Error:", "ConversionError"),
    ] {
        if let Some(rest) = trimmed.strip_prefix(prefix) {
            return DuckDBExecutionError {
                status: "error".to_string(),
                error_type: label.to_string(),
                message: rest.trim().to_string(),
            };
        }
    }
    DuckDBExecutionError {
        status: "error".to_string(),
        error_type: "ExecutionError".to_string(),
        message: trimmed.to_string(),
    }
}

fn serialize_batches_to_ipc(batches: &[RecordBatch], schema: &arrow_schema::SchemaRef) -> Result<Vec<u8>> {
    let mut buf = Vec::new();
    {
        let mut writer = StreamWriter::try_new(&mut buf, schema)?;
        for batch in batches {
            writer.write(batch)?;
        }
        writer.finish()?;
    }
    Ok(buf)
}

fn format_cell_value(formatter: &ArrayFormatter<'_>, row_idx: usize, data_type: &str) -> Value {
    let s = formatter.value(row_idx).to_string();
    let upper = data_type.to_uppercase();
    if upper.contains("INT") {
        if let Ok(i) = s.parse::<i64>() {
            return json!(i);
        }
    } else if upper.contains("DOUBLE")
        || upper.contains("FLOAT")
        || upper.contains("DECIMAL")
        || upper.contains("NUMERIC")
        || upper.contains("REAL")
    {
        if let Ok(f) = s.parse::<f64>() {
            if f.is_finite() {
                return json!(f);
            }
        }
    } else if upper.contains("BOOL") {
        if let Ok(b) = s.parse::<bool>() {
            return json!(b);
        }
    }
    json!(s)
}

fn is_numeric_or_temporal(dtype: &str) -> bool {
    let upper = dtype.to_uppercase();
    [
        "INT", "DOUBLE", "FLOAT", "DECIMAL", "NUMERIC", "REAL", "DATE", "TIME",
    ]
    .iter()
    .any(|k| upper.contains(k))
}

impl MedallionEngine {
    pub fn execute_and_cache_arrow(
        &self,
        raw_input: &str,
        custom_query_id: Option<String>,
    ) -> std::result::Result<CachedQueryEntry, DuckDBExecutionError> {
        self.execute_and_cache_arrow_with_base(raw_input, custom_query_id, None)
    }

    fn execute_and_cache_arrow_with_base(
        &self,
        raw_input: &str,
        custom_query_id: Option<String>,
        override_base_sql: Option<String>,
    ) -> std::result::Result<CachedQueryEntry, DuckDBExecutionError> {
        let sql = extract_sql_from_input(raw_input);
        validate_read_only_sql(&sql)?;

        let duck = self.duck_conn.lock().map_err(|_| DuckDBExecutionError {
            status: "error".to_string(),
            error_type: "ExecutionError".to_string(),
            message: "DuckDB connection lock poisoned".to_string(),
        })?;

        // Describe logical types and trigger binder/catalog validation first
        let desc_sql = format!("DESCRIBE SELECT * FROM (\n{sql}\n) AS _desc");
        let mut col_types: HashMap<String, String> = HashMap::new();
        {
            let mut desc_stmt = duck
                .prepare(&desc_sql)
                .map_err(|e| format_duckdb_error_message(&e.to_string()))?;
            let desc_rows = desc_stmt
                .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))
                .map_err(|e| format_duckdb_error_message(&e.to_string()))?;
            for r in desc_rows.flatten() {
                col_types.insert(r.0, r.1);
            }
        }

        let query_id = match custom_query_id {
            Some(raw_id) => {
                let valid = !raw_id.is_empty()
                    && raw_id.len() <= 64
                    && raw_id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
                if !valid {
                    return Err(DuckDBExecutionError {
                        status: "error".to_string(),
                        error_type: "ValidationError".to_string(),
                        message: "Invalid custom query_id format.".to_string(),
                    });
                }
                raw_id
            }
            None => {
                let short = &Uuid::new_v4().simple().to_string()[..8];
                format!("q_{short}")
            }
        };

        let safe_sql = format!("SELECT * FROM (\n{sql}\n) AS _safe LIMIT {MAX_RESULT_ROWS}");
        let interrupt_handle = duck.interrupt_handle();
        let (done_tx, done_rx) = std::sync::mpsc::channel::<()>();
        let watchdog = std::thread::spawn(move || {
            if done_rx
                .recv_timeout(std::time::Duration::from_secs(15))
                .is_err()
            {
                interrupt_handle.interrupt();
            }
        });
        let exec_res = (|| -> std::result::Result<(arrow_schema::SchemaRef, Vec<RecordBatch>), DuckDBExecutionError> {
            let mut stmt = duck
                .prepare(&safe_sql)
                .map_err(|e| format_duckdb_error_message(&e.to_string()))?;
            let arrow_iter = stmt
                .query_arrow([])
                .map_err(|e| format_duckdb_error_message(&e.to_string()))?;
            let schema = arrow_iter.get_schema();
            let batches: Vec<RecordBatch> = arrow_iter.collect();
            Ok((schema, batches))
        })();
        let _ = done_tx.send(());
        let _ = watchdog.join();
        let (schema, batches) = exec_res?;

        let ipc_bytes = serialize_batches_to_ipc(&batches, &schema).map_err(|e| {
            DuckDBExecutionError {
                status: "error".to_string(),
                error_type: "SerializationError".to_string(),
                message: e.to_string(),
            }
        })?;

        let summary = build_result_summary(&query_id, &schema, &batches, &col_types);

        let entry = CachedQueryEntry {
            query_id,
            base_sql: override_base_sql.unwrap_or(sql),
            arrow_ipc_bytes: Arc::new(ipc_bytes),
            summary,
        };
        self.arrow_cache.insert(entry.clone());
        Ok(entry)
    }

    pub fn apply_query_filters(
        &self,
        query_id_or_sql: &str,
        filters: &[FilterSpec],
    ) -> std::result::Result<CachedQueryEntry, DuckDBExecutionError> {
        let base_sql = if let Some(existing) = self.arrow_cache.get(query_id_or_sql) {
            existing.base_sql
        } else {
            extract_sql_from_input(query_id_or_sql)
        };
        validate_read_only_sql(&base_sql)?;

        // Verify filter columns against base query schema
        let valid_cols: HashSet<String> = {
            let duck = self.duck_conn.lock().map_err(|_| DuckDBExecutionError {
                status: "error".to_string(),
                error_type: "ExecutionError".to_string(),
                message: "DuckDB mutex poisoned".to_string(),
            })?;
            let desc_sql = format!("DESCRIBE SELECT * FROM (\n{base_sql}\n) AS _desc");
            let mut stmt = duck
                .prepare(&desc_sql)
                .map_err(|e| format_duckdb_error_message(&e.to_string()))?;
            let rows = stmt
                .query_map([], |r| r.get::<_, String>(0))
                .map_err(|e| format_duckdb_error_message(&e.to_string()))?;
            rows.flatten().collect()
        };

        let mut where_clauses: Vec<String> = Vec::new();
        for f in filters {
            if !valid_cols.contains(&f.column) {
                return Err(DuckDBExecutionError {
                    status: "error".to_string(),
                    error_type: "ValidationError".to_string(),
                    message: format!("Invalid filter column '{}'.", f.column),
                });
            }
            let quoted_col = format!("\"{}\"", f.column.replace('"', "\"\""));
            match f.control_type.as_str() {
                "date_range" | "numeric_range" => {
                    if let Some(min_v) = &f.min {
                        where_clauses.push(format!("{quoted_col} >= {}", sql_literal(min_v)));
                    }
                    if let Some(max_v) = &f.max {
                        where_clauses.push(format!("{quoted_col} <= {}", sql_literal(max_v)));
                    }
                }
                "multi_select" => {
                    if let Some(vals) = &f.values {
                        if !vals.is_empty() {
                            let lits: Vec<String> = vals.iter().map(sql_literal).collect();
                            where_clauses.push(format!("{quoted_col} IN ({})", lits.join(", ")));
                        }
                    }
                }
                "single_select" => {
                    if let Some(val) = &f.value {
                        where_clauses.push(format!("{quoted_col} = {}", sql_literal(val)));
                    }
                }
                "search" => {
                    if let Some(q) = &f.query {
                        let trimmed = q.trim();
                        if !trimmed.is_empty() {
                            let escaped = trimmed
                                .replace('\\', "\\\\")
                                .replace('%', "\\%")
                                .replace('_', "\\_")
                                .replace('\'', "''");
                            where_clauses.push(format!(
                                "CAST({quoted_col} AS VARCHAR) ILIKE '%{escaped}%' ESCAPE '\\'"
                            ));
                        }
                    }
                }
                other => {
                    return Err(DuckDBExecutionError {
                        status: "error".to_string(),
                        error_type: "ValidationError".to_string(),
                        message: format!("Unsupported filter control_type: '{other}'"),
                    });
                }
            }
        }

        let where_sql = if where_clauses.is_empty() {
            String::new()
        } else {
            format!("WHERE {}", where_clauses.join(" AND "))
        };

        let wrapped_sql = format!(
            "WITH _base AS (\n{base_sql}\n)\nSELECT * FROM _base\n{where_sql}"
        );

        self.execute_and_cache_arrow_with_base(&wrapped_sql, None, Some(base_sql))
    }
}

fn sql_literal(val: &Value) -> String {
    match val {
        Value::Null => "NULL".to_string(),
        Value::Number(n) => n.to_string(),
        Value::Bool(b) => {
            if *b {
                "TRUE".to_string()
            } else {
                "FALSE".to_string()
            }
        }
        Value::String(s) => format!("'{}'", s.replace('\'', "''")),
        _ => format!("'{}'", val.to_string().replace('\'', "''")),
    }
}

fn extract_arrow_cell_native(
    arr: &dyn Array,
    row_idx: usize,
    fallback_fmt: Option<&ArrayFormatter<'_>>,
    dtype: &str,
) -> Value {
    if arr.is_null(row_idx) {
        return Value::Null;
    }
    if let Some(a) = arr.as_any().downcast_ref::<Int64Array>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<Int32Array>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<Int16Array>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<Int8Array>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<UInt64Array>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<UInt32Array>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<Float64Array>() {
        let f = a.value(row_idx);
        return if f.is_finite() { json!(f) } else { Value::Null };
    }
    if let Some(a) = arr.as_any().downcast_ref::<Float32Array>() {
        let f = a.value(row_idx) as f64;
        return if f.is_finite() { json!(f) } else { Value::Null };
    }
    if let Some(a) = arr.as_any().downcast_ref::<BooleanArray>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<StringArray>() {
        return json!(a.value(row_idx));
    }
    if let Some(a) = arr.as_any().downcast_ref::<LargeStringArray>() {
        return json!(a.value(row_idx));
    }
    if let Some(fmt) = fallback_fmt {
        return format_cell_value(fmt, row_idx, dtype);
    }
    Value::Null
}

fn summarize_arrow_column(
    col_idx: usize,
    dtype: &str,
    batches: &[RecordBatch],
) -> (usize, usize, Option<Value>, Option<Value>, Option<Vec<Value>>) {
    let mut null_count = 0usize;
    let is_num_temp = is_numeric_or_temporal(dtype);

    // Fast native path for Float64 / Int64 / String columns
    let all_f64 = batches
        .iter()
        .all(|b| b.column(col_idx).as_any().is::<Float64Array>());
    if all_f64 {
        let mut min_v: Option<f64> = None;
        let mut max_v: Option<f64> = None;
        let mut distinct: HashSet<u64> = HashSet::new();
        for b in batches {
            let a = b.column(col_idx).as_any().downcast_ref::<Float64Array>().unwrap();
            null_count += a.null_count();
            for i in 0..a.len() {
                if !a.is_null(i) {
                    let v = a.value(i);
                    if v.is_finite() {
                        distinct.insert(v.to_bits());
                        min_v = Some(min_v.map_or(v, |m| m.min(v)));
                        max_v = Some(max_v.map_or(v, |m| m.max(v)));
                    }
                }
            }
        }
        return (
            distinct.len(),
            null_count,
            min_v.map(|v| json!(v)),
            max_v.map(|v| json!(v)),
            None,
        );
    }

    let all_i64 = batches
        .iter()
        .all(|b| b.column(col_idx).as_any().is::<Int64Array>());
    if all_i64 {
        let mut min_v: Option<i64> = None;
        let mut max_v: Option<i64> = None;
        let mut distinct: HashSet<i64> = HashSet::new();
        for b in batches {
            let a = b.column(col_idx).as_any().downcast_ref::<Int64Array>().unwrap();
            null_count += a.null_count();
            for i in 0..a.len() {
                if !a.is_null(i) {
                    let v = a.value(i);
                    distinct.insert(v);
                    min_v = Some(min_v.map_or(v, |m| m.min(v)));
                    max_v = Some(max_v.map_or(v, |m| m.max(v)));
                }
            }
        }
        return (
            distinct.len(),
            null_count,
            min_v.map(|v| json!(v)),
            max_v.map(|v| json!(v)),
            None,
        );
    }

    let all_utf8 = batches
        .iter()
        .all(|b| b.column(col_idx).as_any().is::<StringArray>());
    if all_utf8 {
        let mut distinct: HashSet<String> = HashSet::new();
        let mut samples: Vec<Value> = Vec::new();
        let mut min_s: Option<String> = None;
        let mut max_s: Option<String> = None;
        for b in batches {
            let a = b.column(col_idx).as_any().downcast_ref::<StringArray>().unwrap();
            null_count += a.null_count();
            for i in 0..a.len() {
                if !a.is_null(i) {
                    let s = a.value(i);
                    if distinct.insert(s.to_string()) && samples.len() < 3 {
                        samples.push(json!(s));
                    }
                    if is_num_temp {
                        min_s = Some(match min_s {
                            Some(ref m) if m.as_str() <= s => m.clone(),
                            _ => s.to_string(),
                        });
                        max_s = Some(match max_s {
                            Some(ref m) if m.as_str() >= s => m.clone(),
                            _ => s.to_string(),
                        });
                    }
                }
            }
        }
        if is_num_temp && min_s.is_some() {
            return (
                distinct.len(),
                null_count,
                min_s.map(|s| json!(s)),
                max_s.map(|s| json!(s)),
                None,
            );
        }
        let sample_opt = if samples.is_empty() { None } else { Some(samples) };
        return (distinct.len(), null_count, None, None, sample_opt);
    }

    // Fallback for remaining Arrow types (Decimal, Date32, Boolean, Int32, etc.)
    let mut vals: Vec<Value> = Vec::new();
    let mut distinct: HashSet<String> = HashSet::new();
    let mut unique_ordered: Vec<Value> = Vec::new();
    for b in batches {
        let arr = b.column(col_idx);
        let fmt = ArrayFormatter::try_new(arr.as_ref(), &Default::default()).ok();
        for i in 0..arr.len() {
            if arr.is_null(i) {
                null_count += 1;
            } else {
                let v = extract_arrow_cell_native(arr.as_ref(), i, fmt.as_ref(), dtype);
                let key = match &v {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                };
                if distinct.insert(key) && unique_ordered.len() < 3 {
                    unique_ordered.push(v.clone());
                }
                if is_num_temp {
                    vals.push(v);
                }
            }
        }
    }
    if is_num_temp && !vals.is_empty() {
        let mut min_v = vals[0].clone();
        let mut max_v = vals[0].clone();
        for v in vals.iter().skip(1) {
            if compare_json_values(v, &min_v) == std::cmp::Ordering::Less {
                min_v = v.clone();
            }
            if compare_json_values(v, &max_v) == std::cmp::Ordering::Greater {
                max_v = v.clone();
            }
        }
        (distinct.len(), null_count, Some(min_v), Some(max_v), None)
    } else {
        let sample_opt = if unique_ordered.is_empty() {
            None
        } else {
            Some(unique_ordered)
        };
        (distinct.len(), null_count, None, None, sample_opt)
    }
}

fn build_result_summary(
    query_id: &str,
    schema: &arrow_schema::SchemaRef,
    batches: &[RecordBatch],
    logical_types: &HashMap<String, String>,
) -> DuckDBResultSummary {
    let row_count: usize = batches.iter().map(|b| b.num_rows()).sum();
    let num_cols = schema.fields().len();
    let mut sample_rows: Vec<Vec<Value>> = Vec::new();

    for batch in batches {
        if sample_rows.len() >= 3 {
            break;
        }
        let formatters: Vec<Option<ArrayFormatter<'_>>> = (0..num_cols)
            .map(|c_idx| {
                ArrayFormatter::try_new(batch.column(c_idx).as_ref(), &Default::default()).ok()
            })
            .collect();
        for r_idx in 0..batch.num_rows() {
            if sample_rows.len() >= 3 {
                break;
            }
            let mut row_vals = Vec::with_capacity(num_cols);
            for (c_idx, fmt_opt) in formatters.iter().enumerate().take(num_cols) {
                let col_arr = batch.column(c_idx);
                let field_name = schema.field(c_idx).name();
                let dtype = logical_types
                    .get(field_name)
                    .cloned()
                    .unwrap_or_else(|| format!("{:?}", schema.field(c_idx).data_type()));
                row_vals.push(extract_arrow_cell_native(
                    col_arr.as_ref(),
                    r_idx,
                    fmt_opt.as_ref(),
                    &dtype,
                ));
            }
            sample_rows.push(row_vals);
        }
    }

    let mut columns = Vec::with_capacity(num_cols);
    for (c_idx, field) in schema.fields().iter().enumerate() {
        let name = field.name().clone();
        let dtype = logical_types
            .get(&name)
            .cloned()
            .unwrap_or_else(|| format!("{:?}", field.data_type()).to_uppercase());
        let (distinct_count, null_count, min, max, sample_values) =
            summarize_arrow_column(c_idx, &dtype, batches);
        columns.push(ColumnSummary {
            name,
            data_type: dtype,
            distinct_count,
            null_count,
            min,
            max,
            sample_values,
        });
    }

    DuckDBResultSummary {
        status: "ok".to_string(),
        query_id: query_id.to_string(),
        row_count,
        columns,
        sample_rows,
    }
}

fn compare_json_values(a: &Value, b: &Value) -> std::cmp::Ordering {
    match (a.as_f64(), b.as_f64()) {
        (Some(fa), Some(fb)) => fa.partial_cmp(&fb).unwrap_or(std::cmp::Ordering::Equal),
        _ => a
            .as_str()
            .unwrap_or_default()
            .cmp(b.as_str().unwrap_or_default()),
    }
}
