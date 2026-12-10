pub mod agent_loop;
pub mod ipc;
pub mod medallion;
pub mod ontology_pruner;
pub mod post_tool_guard;
pub mod schema_pruner;
pub mod sql_guard;

#[cfg(test)]
mod tests {
    use super::ipc::{handle_arrow_protocol_request, handle_ipc_message, parse_arrow_query_id};
    use super::medallion::{BronzeAttendanceInput, FilterSpec, MedallionEngine};
    use super::schema_pruner::{
        compile_hop1_gbnf, compile_hop2_gbnf, format_pruned_ddl, load_unified_schema,
        select_top_k_tables,
    };
    use arrow_ipc::reader::StreamReader;
    use http::{Request, StatusCode};
    use serde_json::json;
    use std::io::Cursor;
    use std::path::PathBuf;
    use std::sync::Arc;
    use uuid::Uuid;

    fn repo_root() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf()
    }

    fn temp_bronze_db() -> PathBuf {
        std::env::temp_dir().join(format!("bronze_k12_test_{}.db", Uuid::new_v4().simple()))
    }

    #[test]
    fn test_engine_denies_filesystem_reads_missing_from_blocklist() {
        // ``parquet_metadata`` is deliberately absent from FORBIDDEN_FUNCTIONS,
        // so the SQL blocklist alone lets this through — it stats an arbitrary
        // Parquet file and leaks its row counts and schema. It must be refused
        // by the DuckDB-level lock instead (enable_external_access = false).
        let secret = std::env::temp_dir().join(format!(
            "medallion_sandbox_probe_{}.parquet",
            Uuid::new_v4().simple()
        ));
        let secret_escaped = secret.to_string_lossy().replace('\'', "''");
        {
            let conn = duckdb::Connection::open_in_memory().unwrap();
            conn.execute_batch(&format!(
                "COPY (SELECT 42 AS leaked_col) TO '{secret_escaped}' (FORMAT parquet);"
            ))
            .unwrap();
        }

        let bronze_path = temp_bronze_db();
        let engine = MedallionEngine::new(&bronze_path, None).unwrap();
        let read_sql = format!("SELECT * FROM parquet_metadata('{secret_escaped}')");

        let result = engine.execute_and_cache_arrow(&read_sql, None);
        match result {
            Ok(entry) => panic!(
                "engine read a file outside the warehouse (status={}): {}",
                entry.summary.status, read_sql
            ),
            Err(err) => assert!(
                err.message.to_lowercase().contains("permission")
                    || err.message.to_lowercase().contains("external access")
                    || err.message.to_lowercase().contains("disabled by configuration")
                    || err.message.to_lowercase().contains("table-valued function")
                    || err.message.to_lowercase().contains("table function")
                    || err.message.to_lowercase().contains("forbidden"),
                "expected a sandbox or AST rejection, got: {} ({})",
                err.error_type,
                err.message
            ),
        }

        let _ = std::fs::remove_file(&secret);
        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_sql_execution_time_schema_and_column_allowlists() {
        use super::medallion::validate_read_only_sql;

        let blocked_queries = [
            "SELECT * FROM edu_wh.main_privacy_sensitive.priv_pii_lookup_table",
            "SELECT * FROM \"edu_wh\".main.raw_students",
            "SELECT * FROM edu_wh . aeries_stage1 . raw_students",
            "SELECT * FROM \"main_features\".\"analytics_for_hex\"",
            "SELECT * FROM raw_students",
            "SELECT \"s\".* FROM main_core.dim_students \"s\"",
            "SELECT s FROM main_core.dim_students s",
            "SELECT * FROM main_privacy_sensitive.priv_pii_lookup_table",
            "SELECT * FROM main_staging.stg_aeries__students",
            "SELECT * FROM stg_aeries__students",
            "SELECT student_id_raw FROM main_core.dim_students",
            "SELECT first_name, last_name FROM main_core.dim_students",
            "SELECT date_of_birth FROM main_core.dim_students",
            "SELECT ALL * FROM main_core.dim_students",
            "SELECT COLUMNS(*) FROM main_core.dim_students",
            "SELECT * FROM _dlt_loads",
        ];
        for q in blocked_queries {
            assert!(
                validate_read_only_sql(q).is_err(),
                "Expected validate_read_only_sql to reject: {q}"
            );
        }

        assert!(validate_read_only_sql(
            "SELECT student_id_hash, grade_level FROM main_core.dim_students"
        )
        .is_ok());
    }

    #[test]
    fn test_education_warehouse_snapshot_releases_lock_on_source_db() {
        let bronze_path = temp_bronze_db();
        let src_edu = std::env::temp_dir().join(format!(
            "edu_lock_test_{}.duckdb",
            Uuid::new_v4().simple()
        ));
        let py = repo_root().join(".venv").join("bin").join("python");
        if py.exists() {
            let init_status = std::process::Command::new(&py)
                .args([
                    "-c",
                    &format!(
                        "import duckdb; c = duckdb.connect(r'{}'); c.execute(\"CREATE SCHEMA main_analytics; CREATE TABLE main_analytics.custom_cohort (cohort_name VARCHAR, student_count BIGINT); INSERT INTO main_analytics.custom_cohort VALUES ('Cohort A', 12); CREATE TABLE main_analytics.school_summary (academic_year VARCHAR, school_id VARCHAR, school_name VARCHAR, total_students BIGINT, student_count BIGINT, avg_gpa DOUBLE, avg_attendance_rate DOUBLE); INSERT INTO main_analytics.school_summary VALUES ('2024-2025', '1', 'Real Warehouse High', 512, 512, 3.21, 94.5);\"); c.close()",
                        src_edu.display()
                    ),
                ])
                .status()
                .unwrap();
            assert!(init_status.success());
        } else {
            let c = duckdb::Connection::open(&src_edu).unwrap();
            c.execute_batch(
                "CREATE SCHEMA main_analytics; CREATE TABLE main_analytics.custom_cohort (cohort_name VARCHAR, student_count BIGINT); INSERT INTO main_analytics.custom_cohort VALUES ('Cohort A', 12); CREATE TABLE main_analytics.school_summary (academic_year VARCHAR, school_id VARCHAR, school_name VARCHAR, total_students BIGINT, student_count BIGINT, avg_gpa DOUBLE, avg_attendance_rate DOUBLE); INSERT INTO main_analytics.school_summary VALUES ('2024-2025', '1', 'Real Warehouse High', 512, 512, 3.21, 94.5);",
            )
            .unwrap();
        }

        let engine = MedallionEngine::new(&bronze_path, Some(&src_edu)).unwrap();

        // Cross-process RW open + write on src_edu must succeed without DuckDB fcntl lock contention
        if py.exists() {
            let status = std::process::Command::new(&py)
                .args([
                    "-c",
                    &format!(
                        "import duckdb; c = duckdb.connect(r'{}', read_only=False); c.execute(\"INSERT INTO main_analytics.custom_cohort VALUES ('Cohort B', 18)\"); c.close()",
                        src_edu.display()
                    ),
                ])
                .status()
                .unwrap();
            assert!(
                status.success(),
                "Child process failed to acquire RW DuckDB lock on source warehouse while desktop engine was running"
            );
        }

        let res = engine
            .execute_and_cache_arrow(
                "SELECT cohort_name, student_count FROM main_analytics.custom_cohort",
                None,
            )
            .unwrap();
        assert_eq!(res.summary.row_count, 1);

        // Attached warehouse school_summary (1 row) must override the 16-row synthetic Bronze table
        let sum_override = engine
            .execute_and_cache_arrow(
                "SELECT academic_year, school_name, total_students FROM main_analytics.school_summary",
                None,
            )
            .unwrap();
        assert_eq!(sum_override.summary.row_count, 1);

        drop(engine);
        let _ = std::fs::remove_file(&src_edu);
        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_dim_students_and_school_summary_dual_column_contracts() {
        let bronze_path = temp_bronze_db();
        let engine = MedallionEngine::new(&bronze_path, None).unwrap();

        let stu_res = engine
            .execute_and_cache_arrow(
                "SELECT student_id_hash, sed_status, sped_status, free_reduced_lunch_flag, special_education_flag FROM main_core.dim_students LIMIT 5",
                None,
            )
            .unwrap();
        assert!(stu_res.summary.row_count >= 1);

        let sum_res = engine
            .execute_and_cache_arrow(
                "SELECT academic_year, school_id, school_name, total_students, student_count, avg_attendance_rate, avg_gpa FROM main_analytics.school_summary LIMIT 5",
                None,
            )
            .unwrap();
        assert!(sum_res.summary.row_count >= 1);

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_arrow_cache_lru_eviction_and_arc_sharing() {
        use super::medallion::{ArrowCache, CachedQueryEntry, DuckDBResultSummary};

        let cache = ArrowCache::new();
        for i in 0..70 {
            let qid = format!("q_lru_{i:03}");
            let entry = CachedQueryEntry {
                query_id: qid.clone(),
                base_sql: "SELECT 1".to_string(),
                arrow_ipc_bytes: Arc::new(vec![42u8; 1024]),
                summary: DuckDBResultSummary {
                    status: "ok".to_string(),
                    query_id: qid,
                    row_count: 1,
                    columns: Vec::new(),
                    sample_rows: Vec::new(),
                },
            };
            cache.insert(entry);
        }

        // Capped at 64 entries: oldest 6 (000..005) evicted, newest (069) retained
        assert_eq!(cache.len(), 64);
        assert!(cache.get("q_lru_000").is_none());
        let first = cache.get("q_lru_069").unwrap();
        let second = cache.get("q_lru_069").unwrap();
        assert!(Arc::ptr_eq(&first.arrow_ipc_bytes, &second.arrow_ipc_bytes));
    }

    #[test]
    fn test_local_slm_backend_loopback_and_demo_fallback() {
        use super::agent_loop::{GenerationHop, LocalSlmBackend, SlmBackend};
        use std::io::{Read, Write};
        use std::net::TcpListener;

        // 1. Non-loopback endpoint must be rejected (Zero Network Egress invariant)
        let remote = LocalSlmBackend::new(Some("http://example.com:8080".to_string()));
        assert_eq!(remote.active_mode(), "deterministic_demo");

        // 2. Unreachable loopback port falls back cleanly to deterministic_demo mode
        let fallback = LocalSlmBackend::new(Some("http://127.0.0.1:9".to_string()));
        let demo_out = fallback
            .generate_with_grammar(
                "<|im_start|>user\nShow enrollment<|im_end|>\n<|im_start|>assistant\n",
                "root ::= ...",
                GenerationHop::Hop1Sql { retry_attempt: 0 },
            )
            .unwrap();
        assert!(demo_out.contains("execute_duckdb_query"));
        assert_eq!(fallback.active_mode(), "deterministic_demo");

        // 3. Live loopback llama-server socket serves real completion and sets mode="local_slm"
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf);
                let body = r#"{"content":"{\"tool\":\"execute_duckdb_query\",\"arguments\":{\"explanation\":\"From local llama-server\",\"sql\":\"SELECT school_id, total_students FROM main_analytics.school_summary\"}}"}"#;
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
                let _ = stream.write_all(resp.as_bytes());
            }
        });

        let live = LocalSlmBackend::new(Some(format!("http://127.0.0.1:{}", addr.port())));
        let slm_out = live
            .generate_with_grammar(
                "prompt",
                "grammar",
                GenerationHop::Hop1Sql { retry_attempt: 0 },
            )
            .unwrap();
        server.join().unwrap();
        assert!(slm_out.contains("From local llama-server"));
        assert_eq!(live.active_mode(), "local_slm");
    }

    #[test]
    fn test_webview_csp_script_escaping_navigation_and_arrow_cors() {
        use super::ipc::{
            build_webview_html_from_dist, handle_arrow_protocol_request,
            is_allowed_webview_navigation,
        };

        // 1. Deterministic asset sorting + </script escaping + CSP meta tag
        let tmp_dist = std::env::temp_dir().join(format!("ui_dist_{}", Uuid::new_v4().simple()));
        let assets = tmp_dist.join("assets");
        std::fs::create_dir_all(&assets).unwrap();
        std::fs::write(assets.join("b.js"), "console.log('second </script><script>evil()');").unwrap();
        std::fs::write(assets.join("a.js"), "console.log('first');").unwrap();
        std::fs::write(assets.join("style.css"), "body { color: #fff; }").unwrap();

        let html = build_webview_html_from_dist(&tmp_dist);
        assert!(html.contains("Content-Security-Policy"));
        assert!(html.contains("default-src 'self' arrow: http://arrow.localhost"));
        assert!(!html.contains("</script><script>evil()"));
        assert!(html.contains("<\\/script><script>evil()"));
        assert!(html.find("console.log('first')").unwrap() < html.find("console.log('second").unwrap());
        let _ = std::fs::remove_dir_all(&tmp_dist);

        // 2. Navigation policy blocks external HTTPS/HTTP URLs and host-prefix/data: bypasses
        assert!(is_allowed_webview_navigation("about:blank"));
        assert!(is_allowed_webview_navigation("arrow://q_123"));
        assert!(is_allowed_webview_navigation("http://localhost:5173"));
        assert!(is_allowed_webview_navigation("http://127.0.0.1:8080"));
        assert!(!is_allowed_webview_navigation("https://evil.example.com"));
        assert!(!is_allowed_webview_navigation("http://10.0.0.1/exfil"));
        assert!(!is_allowed_webview_navigation("http://localhost.evil.com"));
        assert!(!is_allowed_webview_navigation("http://127.0.0.1.evil.com"));
        assert!(!is_allowed_webview_navigation("http://localhost@evil.com"));
        assert!(!is_allowed_webview_navigation("data:text/html,<script>evil()</script>"));

        // 3. arrow:// custom protocol restricts Access-Control-Allow-Origin from * to null
        let bronze_path = temp_bronze_db();
        let engine = Arc::new(MedallionEngine::new(&bronze_path, None).unwrap());
        let req = Request::builder()
            .uri("arrow://q_nonexistent")
            .body(Vec::new())
            .unwrap();
        let resp = handle_arrow_protocol_request(req, &engine);
        assert_eq!(
            resp.headers().get("Access-Control-Allow-Origin").unwrap(),
            "null"
        );
        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_rust_top_k_schema_pruner_and_gbnf_compiler() {
        let catalog = load_unified_schema(&repo_root());
        assert_eq!(catalog.len(), 12);
        assert!(
            !catalog.keys().any(|k| k.starts_with("main_staging.")),
            "main_staging tables must not be exposed in training_schema.json"
        );

        let edu_q = "What is the average attendance rate for English Learners in 2023-2024?";
        let pruned_edu = select_top_k_tables(edu_q, &catalog, 5);
        assert_eq!(pruned_edu.len(), 5);
        assert!(pruned_edu.contains_key("main_core.fact_attendance"));
        assert!(pruned_edu.contains_key("main_core.dim_students"));

        let cde_q = "Compare chronic absenteeism and suspension rates across schools in 2023-24.";
        let pruned_cde = select_top_k_tables(cde_q, &catalog, 5);
        assert_eq!(pruned_cde.len(), 5);
        assert!(pruned_cde.contains_key("main_analytics.mart_cde_school_accountability"));

        let ddl = format_pruned_ddl(&pruned_cde);
        // Full column lists must match the training-time prompt format exactly.
        assert!(ddl.len() < 7000);

        let hop1 = compile_hop1_gbnf();
        assert!(hop1.contains("execute_duckdb_query"));

        let cols = vec![
            "academic_year".to_string(),
            "school_name".to_string(),
            "avg_attendance_rate".to_string(),
        ];
        let hop2 = compile_hop2_gbnf(&cols);
        assert!(hop2.contains("render_workspace_ui"));
        assert!(hop2.contains(
            r#"column-name ::= "\"academic_year\"" | "\"school_name\"" | "\"avg_attendance_rate\"""#
        ));
    }

    #[test]
    fn test_medallion_sqlite_to_duckdb_and_arrow_ipc_protocol() {
        let bronze_path = temp_bronze_db();
        let engine = Arc::new(MedallionEngine::new(&bronze_path, None).unwrap());

        let sql = r#"
            SELECT academic_year, school_name, ROUND(AVG(avg_attendance_rate), 4) AS avg_attendance_rate
            FROM main_analytics.school_summary
            GROUP BY 1, 2
            ORDER BY 1 ASC, 3 DESC
        "#;
        let entry = engine
            .execute_and_cache_arrow(sql, Some("q_school_summary_01".to_string()))
            .unwrap();

        assert_eq!(entry.summary.status, "ok");
        assert_eq!(entry.summary.query_id, "q_school_summary_01");
        assert_eq!(entry.summary.row_count, 16);
        assert_eq!(entry.summary.columns.len(), 3);
        assert!(!entry.arrow_ipc_bytes.is_empty());

        // Test custom `arrow://` protocol handler and verify zero-copy Arrow IPC StreamReader decoding
        let req = Request::builder()
            .uri("arrow://q_school_summary_01")
            .body(Vec::new())
            .unwrap();
        let resp = handle_arrow_protocol_request(req, &engine);
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(
            resp.headers().get("Content-Type").unwrap(),
            "application/vnd.apache.arrow.stream"
        );

        let cursor = Cursor::new(resp.body().as_ref());
        let reader = StreamReader::try_new(cursor, None).unwrap();
        let decoded_rows: usize = reader.map(|b| b.unwrap().num_rows()).sum();
        assert_eq!(decoded_rows, 16);

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_zero_llm_parameterized_filter_bar_cte_and_self_healing_error() {
        let bronze_path = temp_bronze_db();
        let engine = Arc::new(MedallionEngine::new(&bronze_path, None).unwrap());

        let base_sql = "SELECT academic_year, school_name, total_students FROM main_analytics.school_summary ORDER BY academic_year ASC";
        let initial = engine
            .execute_and_cache_arrow(base_sql, Some("q_base".to_string()))
            .unwrap();
        assert_eq!(initial.summary.row_count, 16);

        let filters = vec![
            FilterSpec {
                column: "academic_year".to_string(),
                control_type: "date_range".to_string(),
                min: Some(json!("2022-2023")),
                max: Some(json!("2023-2024")),
                values: None,
                value: None,
                query: None,
            },
            FilterSpec {
                column: "school_name".to_string(),
                control_type: "multi_select".to_string(),
                min: None,
                max: None,
                values: Some(vec![
                    json!("Lincoln High School"),
                    json!("Roosevelt Middle School"),
                ]),
                value: None,
                query: None,
            },
        ];

        let filtered = engine.apply_query_filters("q_base", &filters).unwrap();
        assert_eq!(filtered.summary.row_count, 4);

        // Verify BinderError preserves Candidate bindings for Hop 1b self-healing
        let bad_err = engine
            .execute_and_cache_arrow(
                "SELECT year_label, school_name FROM main_analytics.school_summary",
                None,
            )
            .unwrap_err();
        assert_eq!(bad_err.error_type, "BinderError");
        assert!(bad_err.message.contains("Candidate bindings"));

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_bronze_acid_ingestion_and_school_name_override_sync() {
        let bronze_path = temp_bronze_db();
        let catalog = load_unified_schema(&repo_root());
        let engine = Arc::new(MedallionEngine::new(&bronze_path, None).unwrap());

        // Ingest a new attendance record into Bronze SQLite via IPC JSON-RPC
        let ingest_msg = json!({
            "request_id": "req_1",
            "cmd": "ingest_bronze_attendance",
            "attendance": BronzeAttendanceInput {
                student_id_hash: "stu_999".to_string(),
                school_id: "1".to_string(),
                academic_year: "2024-2025".to_string(),
                days_enrolled: 180,
                days_present: 171,
                days_absent: 9,
                unexcused_absences: 2,
                attendance_rate: 0.95,
            }
        });
        let resp = handle_ipc_message(&ingest_msg.to_string(), &engine, &catalog);
        assert_eq!(resp["status"], "ok");

        // Override the school display name in Bronze SQLite and verify Silver/Gold tables update automatically
        let override_msg = json!({
            "request_id": "req_2",
            "cmd": "override_school_name",
            "school_id": "1",
            "override_school_name": "Abraham Lincoln High School"
        });
        let resp2 = handle_ipc_message(&override_msg.to_string(), &engine, &catalog);
        assert_eq!(resp2["status"], "ok");

        let check = engine
            .execute_and_cache_arrow(
                "SELECT school_name FROM main_core.dim_schools WHERE school_id = '1'",
                None,
            )
            .unwrap();
        assert_eq!(check.summary.row_count, 1);
        assert_eq!(
            check.summary.sample_rows[0][0],
            json!("Abraham Lincoln High School")
        );

        assert_eq!(
            parse_arrow_query_id("http://arrow.localhost/q_8f3a19?ts=1"),
            "q_8f3a19"
        );
        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_education_warehouse_attachment_and_cross_domain_queries() {
        let bronze_path = temp_bronze_db();
        let edu_wh = repo_root()
            .join("oss_framework")
            .join("data")
            .join("analytics.duckdb");
        if !edu_wh.exists() {
            return;
        }
        let engine = Arc::new(MedallionEngine::new(&bronze_path, Some(&edu_wh)).unwrap());

        let edu_entry = engine
            .execute_and_cache_arrow(
                "SELECT academic_year, COUNT(DISTINCT student_id_hash) AS total_students FROM main_core.dim_students GROUP BY 1 ORDER BY 1",
                Some("q_edu_01".to_string()),
            )
            .unwrap();
        assert_eq!(edu_entry.summary.status, "ok");
        assert!(edu_entry.summary.row_count >= 1);
        assert!(!edu_entry.arrow_ipc_bytes.is_empty());

        let _ = std::fs::remove_file(&bronze_path);
    }

    struct SelfHealingMockSlm;

    impl super::agent_loop::SlmBackend for SelfHealingMockSlm {
        fn generate_with_grammar(
            &self,
            chatml_prompt: &str,
            gbnf_grammar: &str,
            hop: super::agent_loop::GenerationHop,
        ) -> anyhow::Result<String> {
            match hop {
                super::agent_loop::GenerationHop::Hop1Sql { retry_attempt: 0 } => {
                    assert!(gbnf_grammar.contains("execute_duckdb_query"));
                    // Intentionally emit a non-existent column `school_year` on attempt 0
                    Ok(serde_json::to_string(&json!({
                        "tool": "execute_duckdb_query",
                        "arguments": {
                            "explanation": "Initial attempt with wrong column name.",
                            "sql": "SELECT school_year, school_name, total_students FROM main_analytics.school_summary"
                        }
                    }))?)
                }
                super::agent_loop::GenerationHop::Hop1Sql { retry_attempt: 1 } => {
                    // Verify that DuckDB's Candidate bindings hint was injected into the ChatML KV context
                    assert!(chatml_prompt.contains("Candidate bindings"));
                    assert!(chatml_prompt.contains("academic_year"));
                    Ok(serde_json::to_string(&json!({
                        "tool": "execute_duckdb_query",
                        "arguments": {
                            "explanation": "Self-healed query using academic_year.",
                            "sql": "SELECT academic_year, school_name, total_students FROM main_analytics.school_summary ORDER BY 1 ASC"
                        }
                    }))?)
                }
                super::agent_loop::GenerationHop::Hop2Ui => {
                    // Verify dynamic Hop 2 GBNF restricted column-name to the exact output columns
                    assert!(gbnf_grammar.contains(r#"column-name ::= "\"academic_year\"" | "\"school_name\"" | "\"total_students\"""#));
                    Ok(serde_json::to_string(&json!({
                        "tool": "render_workspace_ui",
                        "arguments": {
                            "title": "Multi-Year School Enrollment",
                            "narrative_summary": "Self-healed two-hop execution succeeded.",
                            "components": [
                                {
                                    "component": "TimeSeriesChart",
                                    "chart_variant": "stacked_bar",
                                    "x_column": "academic_year",
                                    "y_columns": ["total_students"],
                                    "series_column": "school_name",
                                    "value_format": "integer"
                                },
                                {
                                    "component": "DataTable",
                                    "columns": ["academic_year", "school_name", "total_students"]
                                }
                            ]
                        }
                    }))?)
                }
                _ => unreachable!(),
            }
        }
    }

    #[test]
    fn test_two_hop_agent_loop_with_self_healing_retry() {
        let bronze_path = temp_bronze_db();
        let catalog = load_unified_schema(&repo_root());
        let engine = Arc::new(MedallionEngine::new(&bronze_path, None).unwrap());
        let mock_slm = SelfHealingMockSlm;

        let trace = super::agent_loop::run_two_hop_agent_loop(
            "Compare school enrollment trends across academic years.",
            &engine,
            &catalog,
            &mock_slm,
            5,
            2,
        )
        .unwrap();

        assert_eq!(trace.retries_used, 1);
        assert_eq!(trace.self_healing_errors.len(), 1);
        assert_eq!(trace.self_healing_errors[0].error_type, "BinderError");
        assert_eq!(trace.result_summary.row_count, 16);
        assert_eq!(trace.hop2_call["tool"], json!("render_workspace_ui"));

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_enrich_schema_catalog_grounds_live_sample_values() {
        let bronze_path = temp_bronze_db();
        let engine = MedallionEngine::new(&bronze_path, None).unwrap();
        let mut catalog = load_unified_schema(&repo_root());

        engine.enrich_schema_catalog(&mut catalog);

        let pruned = select_top_k_tables(
            "suspensions by reporting category in 2023-24",
            &catalog,
            5,
        );
        let ddl = format_pruned_ddl(&pruned);

        assert!(
            ddl.contains("[e.g."),
            "Expected live sample values in pruned DDL, got:\n{ddl}"
        );
        assert!(
            ddl.contains("'2023-24'") || ddl.contains("'2023-2024'"),
            "Expected live academic_year sample values in pruned DDL, got:\n{ddl}"
        );

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_sec1_blocks_duckdb_catalog_and_dynamic_table_functions() {
        let bronze_path = temp_bronze_db();
        let engine = MedallionEngine::new(&bronze_path, None).unwrap();

        let malicious = [
            "SELECT * FROM query_table('main_privacy_sensitive.priv_pii_lookup_table')",
            "SELECT * FROM duckdb_tables()",
            "SELECT * FROM pragma_database_list()",
            "SELECT current_setting('enable_external_access')",
            "SELECT getenv('PII_SALT')",
            "SELECT student_key FROM main_core.dim_students",
            "SELECT student_id FROM main_core.dim_students",
            "-- '\nSELECT first_name FROM main_core.dim_students -- '",
            "/* outer /* inner */ ' */ SELECT first_name FROM main_core.dim_students /* ' */",
            "SELECT * FROM (PIVOT -- '\nduckdb_tables() ON schema_name USING first(sql) -- '\n)",
            "SELECT to_json(s) FROM main_core.dim_students s",
            "SELECT CAST(s AS VARCHAR) FROM main_core.dim_students s",
        ];
        for sql in malicious {
            let res = engine.execute_and_cache_arrow(sql, None);
            assert!(
                res.is_err(),
                "Expected engine to reject malicious SQL: {sql}"
            );
        }

        // Benign apostrophe in SQL comment must succeed
        let benign = "-- Show each school's student count\nSELECT academic_year, COUNT(*) AS cnt FROM main_core.dim_students WHERE academic_year = '2024-2025' GROUP BY 1";
        assert!(
            engine.execute_and_cache_arrow(benign, None).is_ok(),
            "Expected benign comment with apostrophe to pass validation"
        );

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_desk3_rejects_bronze_writes_when_external_warehouse_attached() {
        let bronze_path = temp_bronze_db();
        let src_edu = std::env::temp_dir().join(format!(
            "edu_ro_guard_{}.duckdb",
            Uuid::new_v4().simple()
        ));
        {
            let c = duckdb::Connection::open(&src_edu).unwrap();
            c.execute_batch(
                "CREATE SCHEMA main_analytics; CREATE TABLE main_analytics.school_summary (academic_year VARCHAR, school_name VARCHAR, total_students BIGINT, avg_gpa DOUBLE, avg_attendance_rate DOUBLE); INSERT INTO main_analytics.school_summary VALUES ('2024-2025', 'Warehouse High', 100, 3.5, 95.0);",
            )
            .unwrap();
        }
        let engine = MedallionEngine::new(&bronze_path, Some(&src_edu)).unwrap();

        let ingest_err = engine.ingest_bronze_attendance(&BronzeAttendanceInput {
            student_id_hash: "stu_blocked".to_string(),
            school_id: "1".to_string(),
            academic_year: "2024-2025".to_string(),
            days_enrolled: 180,
            days_present: 170,
            days_absent: 10,
            unexcused_absences: 1,
            attendance_rate: 0.94,
        });
        assert!(ingest_err.is_err());

        // Override must update in-place without clobbering the 1-row attached warehouse with synthetic Bronze rows
        engine.set_school_name_override("1", "Updated Warehouse High").unwrap();
        let after = engine
            .execute_and_cache_arrow(
                "SELECT academic_year, school_name FROM main_analytics.school_summary",
                None,
            )
            .unwrap();
        assert_eq!(after.summary.row_count, 1);

        drop(engine);
        let _ = std::fs::remove_file(&src_edu);
        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_desk4_filter_bar_works_on_dim_students_cte() {
        let bronze_path = temp_bronze_db();
        let engine = MedallionEngine::new(&bronze_path, None).unwrap();

        let base_sql = "SELECT grade_level, COUNT(DISTINCT student_id_hash) AS student_count FROM main_core.dim_students GROUP BY 1 ORDER BY 1";
        let initial = engine
            .execute_and_cache_arrow(base_sql, Some("q_dim_students".to_string()))
            .unwrap();
        assert!(initial.summary.row_count >= 1);

        let filters = vec![FilterSpec {
            column: "grade_level".to_string(),
            control_type: "single_select".to_string(),
            min: None,
            max: None,
            values: None,
            value: Some(json!("10")),
            query: None,
        }];
        let filtered = engine.apply_query_filters("q_dim_students", &filters);
        assert!(
            filtered.is_ok(),
            "apply_query_filters must not reject safe CTE wrapping dim_students: {:?}",
            filtered.err()
        );

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_desk5_demo_mode_routes_on_user_turn_not_system_ddl() {
        use super::agent_loop::{
            build_hop1_chatml_prefix, DeterministicTwoHopBackend, GenerationHop, SlmBackend,
        };

        let ddl_with_keywords = "AVAILABLE WAREHOUSE TABLES (TOP-K PRUNED):\n\
            1. main_analytics.mart_cde_school_accountability: academic_year (VARCHAR)\n\
            2. main_analytics.equity_by_race: primary_race (VARCHAR)\n\
            3. main_analytics.school_summary: school_name (VARCHAR)";

        let prompt = build_hop1_chatml_prefix(
            "Show enrollment trends across academic years",
            ddl_with_keywords,
        );
        let raw = DeterministicTwoHopBackend
            .generate_with_grammar(&prompt, "", GenerationHop::Hop1Sql { retry_attempt: 0 })
            .unwrap();
        let parsed: serde_json::Value = serde_json::from_str(&raw).unwrap();
        let sql = parsed["arguments"]["sql"].as_str().unwrap();
        assert!(
            sql.contains("school_summary"),
            "Expected default school_summary route, not DDL keyword hijack; got SQL: {sql}"
        );
    }

    #[test]
    fn test_desk7_hop2_fallback_and_extended_binding_validation() {
        use super::agent_loop::{synthesize_hop2_from_chatml, validate_hop2_column_bindings};

        // 1-column multi-row summary must synthesize a valid DataTable (never empty components)
        let summary_json = json!({
            "status": "ok",
            "query_id": "q_one_col",
            "row_count": 3,
            "columns": [{"name": "school_name", "type": "VARCHAR", "distinct_count": 3, "null_count": 0}],
            "sample_rows": [["Lincoln"], ["Roosevelt"], ["Washington"]]
        });
        let chatml = format!("<|im_start|>tool\n{summary_json}<|im_end|>\n<|im_start|>assistant\n");
        let ui = synthesize_hop2_from_chatml(&chatml);
        assert!(
            validate_hop2_column_bindings(&ui, &["school_name".to_string()]).is_ok(),
            "1-col synthesize_hop2_from_chatml must satisfy validate_hop2_column_bindings: {ui}"
        );

        // CategoryBarChart.series_column must be validated
        let bad_series = json!({
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "Test",
                "narrative_summary": "Summary",
                "components": [{
                    "component": "CategoryBarChart",
                    "chart_variant": "grouped",
                    "category_column": "school_name",
                    "value_columns": ["total_students"],
                    "series_column": "hallucinated_col",
                    "value_format": "integer"
                }]
            }
        });
        assert!(validate_hop2_column_bindings(
            &bad_series,
            &["school_name".to_string(), "total_students".to_string()]
        )
        .is_err());

        // DataTable.default_sort.column must be validated
        let bad_sort = json!({
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "Test",
                "narrative_summary": "Summary",
                "components": [{
                    "component": "DataTable",
                    "columns": ["school_name"],
                    "default_sort": { "column": "hallucinated_sort", "direction": "desc" }
                }]
            }
        });
        assert!(validate_hop2_column_bindings(&bad_sort, &["school_name".to_string()]).is_err());
    }

    #[test]
    fn test_m1_chunked_slm_response_and_m2_headers_and_ci_escaping() {
        use super::agent_loop::{GenerationHop, LocalSlmBackend, SlmBackend};
        use super::ipc::build_webview_html_from_dist;
        use std::io::{Read, Write};
        use std::net::TcpListener;

        // Chunked HTTP response from llama-server
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf);
                let part1: &[u8] = b"{\"content\":\"{\\\"tool\\\":\\\"execute_duckdb_query\\\",\\\"arguments\\\":{\\\"explanation\\\":\\\"Chunked \xE2";
                let part2: &[u8] = b"\x80\x94 UTF8\\\",\\\"sql\\\":\\\"SELECT 1 AS n\\\"}}\"}";
                let mut raw_resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n{:x}\r\n",
                    part1.len()
                )
                .into_bytes();
                raw_resp.extend_from_slice(part1);
                raw_resp.extend_from_slice(format!("\r\n{:x}\r\n", part2.len()).as_bytes());
                raw_resp.extend_from_slice(part2);
                raw_resp.extend_from_slice(b"\r\n0\r\n\r\n");
                let _ = stream.write_all(&raw_resp);
            }
        });
        let live = LocalSlmBackend::new(Some(format!("http://127.0.0.1:{}", addr.port())));
        let out = live
            .generate_with_grammar("p", "g", GenerationHop::Hop1Sql { retry_attempt: 0 })
            .unwrap();
        server.join().unwrap();
        assert!(out.contains("Chunked"));
        assert_eq!(live.active_mode(), "local_slm");

        // Case-insensitive </SCRIPT> and </STYLE> escaping + X-Content-Type-Options: nosniff
        let tmp_dist = std::env::temp_dir().join(format!("ui_ci_{}", Uuid::new_v4().simple()));
        let assets = tmp_dist.join("assets");
        std::fs::create_dir_all(&assets).unwrap();
        std::fs::write(assets.join("app.js"), "const s = '</SCRIPT><script>x()</script>';").unwrap();
        std::fs::write(assets.join("app.css"), "/* </STYLE> */ body {}").unwrap();
        let html = build_webview_html_from_dist(&tmp_dist);
        assert!(!html.contains("</SCRIPT>"));
        assert!(!html.contains("</STYLE>"));
        let _ = std::fs::remove_dir_all(&tmp_dist);

        let bronze_path = temp_bronze_db();
        let engine = Arc::new(MedallionEngine::new(&bronze_path, None).unwrap());
        let req = Request::builder()
            .uri("arrow://q_missing")
            .body(Vec::new())
            .unwrap();
        let resp = handle_arrow_protocol_request(req, &engine);
        assert_eq!(
            resp.headers().get("X-Content-Type-Options").unwrap(),
            "nosniff"
        );
        let _ = std::fs::remove_file(&bronze_path);
    }

    // ── Phase 3D: Native Rust Ontology Packer, Pre-Tool SQL Guard & Post-Tool Arrow Guard ──

    #[test]
    fn test_phase3d_ontology_pruner_matches_disambiguates_and_budgets() {
        use super::ontology_pruner::OntologyPack;

        let bundle_path = repo_root().join("schema").join("ontology_bundle.json");
        let pack = OntologyPack::open(&bundle_path).unwrap();
        assert_eq!(pack.k_anonymity_min(), 5);
        assert!(!pack.bundle_version().is_empty());

        // 1. CDE chronic absenteeism + school keyword -> concept match + dim_schools companion
        let ctx_ca = pack.pack_for_query(
            "Which schools had the highest chronic absenteeism rate in 2023-24?",
            None,
        );
        assert!(!ctx_ca.fallback);
        assert!(ctx_ca
            .matched_concepts
            .iter()
            .any(|c| c.id == "metric.cde_chronic_absenteeism"));
        assert!(ctx_ca.prompt_block.contains("[METRICS]"));
        assert!(ctx_ca.prompt_block.contains("[TABLES]"));
        assert!(ctx_ca.prompt_block.contains("[RULES]"));
        assert!(ctx_ca.estimated_tokens <= 750);

        // 2. Distinctive K-12 acronyms: ELA and ELPI match on single acronym token
        let ctx_ela = pack.pack_for_query("Compare ELA status across schools in 2023-24", None);
        assert!(!ctx_ela.fallback);
        assert!(ctx_ela
            .matched_concepts
            .iter()
            .any(|c| c.id == "metric.cde_ela"));

        let ctx_elpi = pack.pack_for_query("Show ELPI progress by school in 2023-24", None);
        assert!(!ctx_elpi.fallback);
        assert!(ctx_elpi
            .matched_concepts
            .iter()
            .any(|c| c.id == "metric.cde_elpi"));

        // 3. Cross-domain companion: chronic absenteeism + GPA pulls in fact_academic_records
        //    when BM25 pruned it alongside the certified attendance metric.
        let ctx_cross = pack.pack_for_query(
            "Which students are both chronically absent AND failing with GPA below 2.0?",
            Some(&[
                "main_core.fact_attendance".to_string(),
                "main_core.fact_academic_records".to_string(),
            ]),
        );
        assert!(!ctx_cross.fallback);
        assert!(ctx_cross
            .columns
            .iter()
            .any(|c| c.table_name == "main_core.fact_academic_records"));

        // 4. Disambiguation a01: "attendance rate ... with at least one suspension" must NOT
        //    corroborate `metric.cde_suspension` via the generic "rate" token from "attendance rate".
        let ctx_a01 = pack.pack_for_query(
            "What's the average attendance rate for students with at least one suspension in 2023-2024?",
            None,
        );
        assert!(
            ctx_a01.fallback,
            "Expected a01 to fall back to BM25 DDL, got matched: {:?}",
            ctx_a01.matched_concepts.iter().map(|c| &c.id).collect::<Vec<_>>()
        );

        // 5. Disambiguation h21: risk-score queries must fall back to v_chronic_absenteeism_risk
        let ctx_h21 = pack.pack_for_query(
            "Show student count and average chronic absenteeism risk score by risk level in 2023-2024",
            None,
        );
        assert!(ctx_h21.fallback);

        // 6. Fallback mode MUST still attach restricted columns (`student_id_hash`, select_ok=false)
        let ctx_fb = pack.pack_for_query(
            "What is the average GPA by grade level in 2023-2024?",
            Some(&[
                "main_core.fact_academic_records".to_string(),
                "main_core.dim_students".to_string(),
            ]),
        );
        assert!(ctx_fb.fallback);
        assert!(ctx_fb
            .columns
            .iter()
            .any(|c| c.col_name == "student_id_hash" && !c.select_ok));
    }

    #[test]
    fn test_phase3d_sql_guard_blocks_pii_taint_filters_k_anon_and_grain() {
        use super::ontology_pruner::OntologyPack;
        use super::sql_guard::{referenced_tables, validate_hop1_sql, validate_hop2_genui};

        let bundle_path = repo_root().join("schema").join("ontology_bundle.json");
        let pack = OntologyPack::open(&bundle_path).unwrap();

        let student_ca_ctx = pack.pack_for_query(
            "How many chronically absent students are at each school in 2023-2024?",
            None,
        );
        assert!(student_ca_ctx
            .matched_concepts
            .iter()
            .any(|c| c.id == "metric.chronic_absenteeism_student_level"));

        // 1. Disallowed statements & constructs
        for bad in [
            "DELETE FROM main_core.fact_attendance",
            "SELECT 1; SELECT 2",
            "DESCRIBE main_core.fact_attendance",
            "SUMMARIZE main_core.fact_attendance",
            "PIVOT main_core.fact_attendance ON academic_year USING COUNT(*)",
        ] {
            let res = validate_hop1_sql(bad, &student_ca_ctx, None);
            assert!(!res.is_valid, "Expected non_read_only_statement for: {bad}");
            assert!(res.violations.iter().any(|v| v.kind == "non_read_only_statement"));
        }

        // 2. Unauthorized table & table function (while allowing unnest)
        let res_unauth = validate_hop1_sql(
            "SELECT COUNT(*) FROM main_privacy_sensitive.priv_pii_lookup_table",
            &student_ca_ctx,
            None,
        );
        assert!(res_unauth
            .violations
            .iter()
            .any(|v| v.kind == "unauthorized_table"));

        let res_tf = validate_hop1_sql(
            "SELECT col1 FROM read_csv('/etc/passwd')",
            &student_ca_ctx,
            None,
        );
        assert!(res_tf
            .violations
            .iter()
            .any(|v| v.kind == "unauthorized_table"));

        // 3. Wildcard projections (`*`, `a.*`, `COLUMNS(...)`)
        for wild in [
            "SELECT * FROM main_core.fact_attendance WHERE days_enrolled >= 31",
            "SELECT a.* FROM main_core.fact_attendance a WHERE days_enrolled >= 31",
            "SELECT COLUMNS('.*') FROM main_core.fact_attendance WHERE days_enrolled >= 31",
        ] {
            let res = validate_hop1_sql(wild, &student_ca_ctx, None);
            assert!(
                res.violations
                    .iter()
                    .any(|v| v.kind == "wildcard_projection_blocked"),
                "Expected wildcard_projection_blocked for: {wild}, got {:?}",
                res.violations
            );
        }

        // 4. Restricted column projections: direct, wrapped, STRING_AGG, window, struct, scalar subquery, tainted alias
        for pii_sql in [
            "SELECT student_id_hash FROM main_core.fact_attendance WHERE days_enrolled >= 31",
            "SELECT COALESCE(student_id_hash, 'x') FROM main_core.fact_attendance WHERE days_enrolled >= 31",
            "SELECT STRING_AGG(student_id_hash, ',') FROM main_core.fact_attendance WHERE days_enrolled >= 31",
            "SELECT school_id, COUNT(student_id_hash) OVER (PARTITION BY school_id) FROM main_core.fact_attendance WHERE days_enrolled >= 31",
            "SELECT a FROM main_core.fact_attendance a WHERE days_enrolled >= 31",
            "SELECT (SELECT student_id_hash FROM main_core.fact_attendance LIMIT 1) AS leaked FROM main_core.fact_attendance WHERE days_enrolled >= 31",
            "SELECT t.sid FROM (SELECT student_id_hash AS sid FROM main_core.fact_attendance WHERE days_enrolled >= 31) t",
        ] {
            let res = validate_hop1_sql(pii_sql, &student_ca_ctx, None);
            assert!(
                res.violations
                    .iter()
                    .any(|v| v.kind == "restricted_column_projection"),
                "Expected restricted_column_projection for: {pii_sql}, got {:?}",
                res.violations
            );
        }

        // 5. Required filter (`days_enrolled >= 31`): reject missing / wrong threshold / comment / OR tautology
        for bad_filter in [
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 20 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance -- days_enrolled >= 31\nGROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 OR 1=1 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5",
        ] {
            let res = validate_hop1_sql(bad_filter, &student_ca_ctx, None);
            assert!(
                res.violations
                    .iter()
                    .any(|v| v.kind == "missing_required_filter"),
                "Expected missing_required_filter for: {bad_filter}, got {:?}",
                res.violations
            );
        }

        // 6. k-Anonymity HAVING: reject missing, <5, OR tautology, GREATEST, unused decoy CTE, partial UNION
        for bad_k in [
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 3",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 OR 1=1",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING GREATEST(5, COUNT(DISTINCT student_id_hash)) >= 5",
            "WITH decoy AS (SELECT school_id FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5) SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5 UNION ALL SELECT school_id, COUNT(DISTINCT student_id_hash) AS n FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id",
        ] {
            let res = validate_hop1_sql(bad_k, &student_ca_ctx, None);
            assert!(
                res.violations
                    .iter()
                    .any(|v| v.kind == "missing_k_anonymity_suppression"),
                "Expected missing_k_anonymity_suppression for: {bad_k}, got {:?}",
                res.violations
            );
        }

        // 7. Valid variants MUST PASS (days_enrolled > 30, 5 <= COUNT, LEAST wrapper, CTE HAVING, c09 CTE GROUP BY, a01 semi-join)
        for good in [
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS student_count FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS student_count FROM main_core.fact_attendance WHERE days_enrolled > 30 GROUP BY school_id HAVING 5 <= COUNT(DISTINCT student_id_hash)",
            "SELECT school_id, COUNT(DISTINCT student_id_hash) AS student_count FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING LEAST(COUNT(DISTINCT student_id_hash), COUNT(*)) >= 5",
            "WITH cohorts AS (SELECT school_id, COUNT(DISTINCT student_id_hash) AS student_count FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5) SELECT school_id, student_count FROM cohorts",
        ] {
            let res = validate_hop1_sql(good, &student_ca_ctx, None);
            assert!(
                res.is_valid,
                "Expected valid SQL to pass: {good}, got {:?}",
                res.violations
            );
        }

        // c09 (per-student CTE GROUP BY beneath aggregating outer query) & a01 (semi-join) in fallback mode
        let fb_tables = vec![
            "main_core.fact_academic_records".to_string(),
            "main_core.fact_attendance".to_string(),
            "main_core.fact_discipline".to_string(),
            "main_core.dim_students".to_string(),
            "main_core.dim_student_demographics".to_string(),
        ];
        let fb_ctx = pack.pack_for_query("Group students by GPA tier", Some(&fb_tables));
        let c09_sql = "WITH per_stu AS (SELECT student_id_hash, AVG(gpa_points) AS avg_gpa FROM main_core.fact_academic_records WHERE school_year = '2023-2024' GROUP BY student_id_hash) SELECT CASE WHEN avg_gpa >= 3.5 THEN 'Honor Roll' ELSE 'Other' END AS tier, COUNT(*) AS student_count FROM per_stu GROUP BY tier";
        let res_c09 = validate_hop1_sql(c09_sql, &fb_ctx, Some(&fb_tables));
        assert!(res_c09.is_valid, "Expected c09 CTE to pass, got {:?}", res_c09.violations);

        let a01_sql = "SELECT ROUND(AVG(a.attendance_rate), 4) AS avg_attendance_rate FROM main_core.fact_attendance a WHERE a.academic_year = '2023-2024' AND a.student_id_hash IN (SELECT student_id_hash FROM main_core.fact_discipline WHERE academic_year = '2023-2024' AND suspension_days > 0)";
        let res_a01 = validate_hop1_sql(a01_sql, &fb_ctx, Some(&fb_tables));
        assert!(res_a01.is_valid, "Expected a01 semi-join to pass, got {:?}", res_a01.violations);

        // 8. Warehouse grain guard (`unaggregated_mart_grain`) & temporal join key guard (`missing_temporal_join_key`)
        let mart_ctx = pack.pack_for_query(
            "How has chronic absenteeism changed from 2021-22 to 2023-24?",
            None,
        );
        let bad_mart = "SELECT academic_year, ca_chronic_absent_rate_pct FROM main_analytics.mart_cde_school_accountability WHERE reporting_category = 'TA'";
        let res_bad_mart = validate_hop1_sql(bad_mart, &mart_ctx, None);
        assert!(res_bad_mart
            .violations
            .iter()
            .any(|v| v.kind == "unaggregated_mart_grain"
                && v.repair_hint.contains("ROUND(AVG(ca_chronic_absent_rate_pct), 2)")
                && v.repair_hint.contains("GROUP BY academic_year")));

        let bad_mart_susp = "SELECT academic_year, reporting_category_label, su_suspension_rate_pct FROM main_analytics.mart_cde_school_accountability WHERE academic_year IN ('2022-23', '2023-24') AND aggregate_level = 'S'";
        let res_bad_susp = validate_hop1_sql(bad_mart_susp, &mart_ctx, None);
        assert!(res_bad_susp
            .violations
            .iter()
            .any(|v| v.kind == "unaggregated_mart_grain"
                && v.repair_hint.contains("ROUND(AVG(su_suspension_rate_pct), 2)")
                && v.repair_hint.contains("GROUP BY academic_year, reporting_category_label")));

        let good_mart = "SELECT academic_year, ROUND(AVG(ca_chronic_absent_rate_pct), 2) AS avg_rate FROM main_analytics.mart_cde_school_accountability WHERE reporting_category = 'TA' AND aggregate_level = 'S' GROUP BY academic_year";
        assert!(validate_hop1_sql(good_mart, &mart_ctx, None).is_valid);

        let bad_demo = "SELECT grade_level, student_count, avg_age FROM main_core.dim_student_demographics";
        let res_bad_demo = validate_hop1_sql(bad_demo, &fb_ctx, Some(&fb_tables));
        assert!(res_bad_demo
            .violations
            .iter()
            .any(|v| v.kind == "unaggregated_mart_grain"));

        let bad_temporal = "SELECT s.primary_race, AVG(ar.gpa_points) AS avg_gpa FROM main_core.fact_academic_records ar JOIN main_core.dim_students s ON ar.student_id_hash = s.student_id_hash WHERE s.academic_year = '2023-2024' GROUP BY s.primary_race";
        let res_bad_temp = validate_hop1_sql(bad_temporal, &fb_ctx, Some(&fb_tables));
        assert!(res_bad_temp
            .violations
            .iter()
            .any(|v| v.kind == "missing_temporal_join_key"));

        assert_eq!(
            referenced_tables(good_mart),
            vec!["main_analytics.mart_cde_school_accountability".to_string()]
        );

        // 9. Hop-2 GenUI validation (multi-component + single-component)
        let bad_hop2 = json!({
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "Chronic Absenteeism",
                "narrative_summary": "Summary",
                "components": [{"component": "BudgetVarianceChart"}]
            }
        });
        let (ok_bad, errs_bad) = validate_hop2_genui(&bad_hop2, &mart_ctx);
        assert!(!ok_bad);
        assert!(errs_bad[0].contains("disallowed_archetype_for_metric"));

        let good_hop2 = json!({
            "tool": "render_workspace_ui",
            "arguments": {
                "title": "Chronic Absenteeism",
                "narrative_summary": "Summary",
                "components": [{"component": "TimeSeriesChart"}, {"component": "DataTable"}]
            }
        });
        assert!(validate_hop2_genui(&good_hop2, &mart_ctx).0);
    }

    #[test]
    fn test_phase3d_post_tool_arrow_guard_int64_decimal128_and_rates() {
        use super::ontology_pruner::OntologyPack;
        use super::post_tool_guard::validate_result_rows;

        let bronze_path = temp_bronze_db();
        let engine = MedallionEngine::new(&bronze_path, None).unwrap();
        let bundle_path = repo_root().join("schema").join("ontology_bundle.json");
        let pack = OntologyPack::open(&bundle_path).unwrap();

        let student_ctx = pack.pack_for_query(
            "How many chronically absent students are at each school in 2023-2024?",
            None,
        );

        // 1. Int64 cohort count = 3 (< 5) -> k_anonymity_breach
        let small_int_entry = engine
            .execute_and_cache_arrow(
                "SELECT 'Lincoln' AS school_name, CAST(3 AS BIGINT) AS student_count",
                None,
            )
            .unwrap();
        let post_int = validate_result_rows(
            &small_int_entry.arrow_ipc_bytes,
            &student_ctx,
            Some(&["main_core.fact_attendance".to_string()]),
        );
        assert!(!post_int.is_valid);
        assert!(post_int
            .violations
            .iter()
            .any(|v| v.kind == "k_anonymity_breach"));
        assert_eq!(post_int.provenance.validated_by, "lfed-ontology-guard-rs");
        assert_eq!(post_int.provenance.row_count, 1);

        // 2. DuckDB SUM(INTEGER) returns HUGEINT -> Arrow Decimal128(38, 0): cohort = 2 -> k_anonymity_breach
        let small_hugeint_entry = engine
            .execute_and_cache_arrow(
                "SELECT 'Lincoln' AS school_name, SUM(CAST(1 AS INTEGER)) AS student_count FROM (SELECT 1 UNION ALL SELECT 2)",
                None,
            )
            .unwrap();
        let post_dec = validate_result_rows(
            &small_hugeint_entry.arrow_ipc_bytes,
            &student_ctx,
            Some(&["main_core.fact_attendance".to_string()]),
        );
        assert!(!post_dec.is_valid);
        assert!(post_dec
            .violations
            .iter()
            .any(|v| v.kind == "k_anonymity_breach"));

        // 3. Zero cohort count (0) and valid cohort (>= 5) pass cleanly
        let ok_cohort_entry = engine
            .execute_and_cache_arrow(
                "SELECT 'Lincoln' AS school_name, CAST(0 AS BIGINT) AS student_count UNION ALL SELECT 'Roosevelt', CAST(12 AS BIGINT)",
                None,
            )
            .unwrap();
        let post_ok = validate_result_rows(
            &ok_cohort_entry.arrow_ipc_bytes,
            &student_ctx,
            Some(&["main_core.fact_attendance".to_string()]),
        );
        assert!(post_ok.is_valid, "Expected 0 and 12 to pass, got {:?}", post_ok.violations);

        // 4. Rate out of bounds on pct_0_100 mart concept (125.5 > 100.001)
        let mart_ctx = pack.pack_for_query(
            "What is the chronic absenteeism rate by school in 2023-24?",
            None,
        );
        let bad_rate_entry = engine
            .execute_and_cache_arrow(
                "SELECT 'Lincoln' AS school_name, CAST(125.5 AS DOUBLE) AS ca_chronic_absent_rate_pct",
                None,
            )
            .unwrap();
        let post_rate = validate_result_rows(
            &bad_rate_entry.arrow_ipc_bytes,
            &mart_ctx,
            Some(&["main_analytics.mart_cde_school_accountability".to_string()]),
        );
        assert!(!post_rate.is_valid);
        assert!(post_rate
            .violations
            .iter()
            .any(|v| v.kind == "rate_out_of_bounds"));

        let _ = std::fs::remove_file(&bronze_path);
    }

    struct GuardSelfHealingMockSlm;

    impl super::agent_loop::SlmBackend for GuardSelfHealingMockSlm {
        fn generate_with_grammar(
            &self,
            chatml_prompt: &str,
            _gbnf_grammar: &str,
            hop: super::agent_loop::GenerationHop,
        ) -> anyhow::Result<String> {
            match hop {
                super::agent_loop::GenerationHop::Hop1Sql { retry_attempt: 0 } => {
                    // Verify ontology [METRICS] block was injected into the ChatML system prompt
                    assert!(chatml_prompt.contains("[METRICS]"));
                    // Attempt 0: missing days_enrolled >= 31 and missing HAVING k >= 5 (pre-tool guard blocks!)
                    Ok(serde_json::to_string(&json!({
                        "tool": "execute_duckdb_query",
                        "arguments": {
                            "explanation": "Initial unguarded student chronic absenteeism count.",
                            "sql": "SELECT school_id, COUNT(DISTINCT student_id_hash) AS student_count FROM main_core.fact_attendance GROUP BY school_id"
                        }
                    }))?)
                }
                super::agent_loop::GenerationHop::Hop1Sql { retry_attempt: 1 } => {
                    // Verify pre-tool OntologyGuardError feedback was injected into the ChatML retry turn
                    assert!(chatml_prompt.contains("OntologyGuardError"));
                    assert!(chatml_prompt.contains("missing_required_filter"));
                    assert!(chatml_prompt.contains("missing_k_anonymity_suppression"));
                    // Attempt 1: passes pre-tool guard, executes, returns student_count = 2 -> post-tool guard blocks & evicts cache!
                    Ok(serde_json::to_string(&json!({
                        "tool": "execute_duckdb_query",
                        "arguments": {
                            "explanation": "Attempt with small cohort of size 2 after filter.",
                            "sql": "SELECT school_id, COUNT(DISTINCT CASE WHEN attendance_rate < 0.90 THEN student_id_hash END) AS student_count FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY school_id HAVING COUNT(DISTINCT student_id_hash) >= 5"
                        }
                    }))?)
                }
                super::agent_loop::GenerationHop::Hop1Sql { retry_attempt: 2 } => {
                    // Verify post-tool k_anonymity_breach feedback was injected
                    assert!(chatml_prompt.contains("k_anonymity_breach"));
                    // Attempt 2: clean, suppressed query (passes both pre-tool and post-tool guards)
                    Ok(serde_json::to_string(&json!({
                        "tool": "execute_duckdb_query",
                        "arguments": {
                            "explanation": "Suppressed cohort query returning only cohorts with >= 5 students.",
                            "sql": "SELECT academic_year, COUNT(DISTINCT student_id_hash) AS student_count FROM main_core.fact_attendance WHERE days_enrolled >= 31 GROUP BY academic_year HAVING COUNT(DISTINCT student_id_hash) >= 5"
                        }
                    }))?)
                }
                super::agent_loop::GenerationHop::Hop2Ui => Ok(serde_json::to_string(&json!({
                    "tool": "render_workspace_ui",
                    "arguments": {
                        "title": "Chronic Absenteeism Cohort Summary",
                        "narrative_summary": "Verified FERPA-compliant cohort summary.",
                        "components": [
                            {
                                "component": "CategoryBarChart",
                                "chart_variant": "vertical",
                                "category_column": "academic_year",
                                "value_columns": ["student_count"],
                                "value_format": "integer"
                            },
                            {
                                "component": "DataTable",
                                "columns": ["academic_year", "student_count"]
                            }
                        ]
                    }
                }))?),
                _ => unreachable!(),
            }
        }
    }

    #[test]
    fn test_phase3d_end_to_end_agent_loop_pre_and_post_tool_guard_self_heal() {
        use super::agent_loop::run_two_hop_agent_loop_with_ontology;
        use super::ontology_pruner::OntologyPack;

        let bronze_path = temp_bronze_db();
        let catalog = load_unified_schema(&repo_root());
        let engine = Arc::new(MedallionEngine::new(&bronze_path, None).unwrap());
        let pack = OntologyPack::open(&repo_root().join("schema").join("ontology_bundle.json"))
            .unwrap();

        // Seed 6 students in school '1' for 2024-2025 where only 2 have attendance_rate < 0.90,
        // so Attempt 1 passes pre-tool HAVING COUNT(DISTINCT student_id_hash) >= 5 yet triggers
        // post-tool `k_anonymity_breach` on `student_count = 2`!
        for i in 1..=6 {
            let rate = if i <= 2 { 0.82 } else { 0.96 };
            let absent = if i <= 2 { 32 } else { 7 };
            engine
                .ingest_bronze_attendance(&BronzeAttendanceInput {
                    student_id_hash: format!("stu_guard_{i:02}"),
                    school_id: "1".to_string(),
                    academic_year: "2024-2025".to_string(),
                    days_enrolled: 180,
                    days_present: 180 - absent,
                    days_absent: absent,
                    unexcused_absences: 1,
                    attendance_rate: rate,
                })
                .unwrap();
        }

        let trace = run_two_hop_agent_loop_with_ontology(
            "How many chronically absent students are at each school in 2024-2025?",
            &engine,
            &catalog,
            &GuardSelfHealingMockSlm,
            5,
            2,
            Some(&pack),
        )
        .unwrap();

        assert_eq!(trace.retries_used, 2);
        assert_eq!(trace.ontology_fallback, Some(false));
        assert!(trace
            .matched_concepts
            .as_ref()
            .unwrap()
            .contains(&"metric.chronic_absenteeism_student_level".to_string()));
        assert!(!trace.guard_rejections.as_ref().unwrap().is_empty());
        assert!(trace
            .post_tool_violations
            .as_ref()
            .unwrap()
            .iter()
            .any(|v| v.kind == "k_anonymity_breach"));
        assert_eq!(trace.hop2_ontology_valid, Some(true));
        let prov = trace.provenance.as_ref().unwrap();
        assert_eq!(prov.validated_by, "lfed-ontology-guard-rs");
        assert_eq!(prov.k_anonymity_min, 5);
        // Only the final safe query entry should remain in arrow_cache (Attempt 1 was evicted!)
        assert_eq!(engine.arrow_cache.len(), 1);

        let _ = std::fs::remove_file(&bronze_path);
    }

    #[test]
    fn test_phase3d_schema_pruner_v3_synonyms_retrieve_cross_domain_tables() {
        let catalog = load_unified_schema(&repo_root());

        // a03: English Learners + attendance rate + GPA must pull all 3 core tables
        let pruned_a03 = select_top_k_tables(
            "For English Learners, what's the relationship between attendance rate and GPA in 2023-2024?",
            &catalog,
            5,
        );
        assert!(pruned_a03.contains_key("main_core.fact_attendance"));
        assert!(pruned_a03.contains_key("main_core.fact_academic_records"));
        assert!(pruned_a03.contains_key("main_core.dim_students"));

        // h27: school-level GPA + attendance + high-risk across schools -> school_summary + dim_schools
        let pruned_h27 = select_top_k_tables(
            "Compare school-level average GPA, attendance rate, and high-risk percentage across all schools in school_summary",
            &catalog,
            5,
        );
        assert!(pruned_h27.contains_key("main_analytics.school_summary"));
        assert!(pruned_h27.contains_key("main_core.dim_schools"));
    }

    #[test]
    fn test_phase3d_b2_b6_b7_b8_hardening_and_fast_deterministic_hop2() {
        use super::agent_loop::{
            synthesize_hop2_from_summary, LocalSlmBackend, SlmBackend,
        };
        use super::medallion::{ColumnSummary, DuckDBResultSummary};
        use super::ontology_pruner::OntologyPack;
        use super::sql_guard::validate_hop1_sql;

        let catalog = load_unified_schema(&repo_root());
        let all_tables: Vec<String> = catalog.keys().cloned().collect();
        let pack = OntologyPack::open(&repo_root().join("schema").join("ontology_bundle.json"))
            .unwrap();
        let fb_ctx = pack.pack_for_query("How are our students doing?", Some(&all_tables));

        // 1. B8 fix: putting metric columns (`active_count`, `avg_age`) in GROUP BY on
        //    dim_student_demographics MUST still trigger `unaggregated_mart_grain`.
        let bad_b8 = "SELECT grade_level, active_count, avg_age FROM main_core.dim_student_demographics WHERE grade_level IS NOT NULL GROUP BY grade_level, active_count, avg_age ORDER BY grade_level";
        let res_bad_b8 = validate_hop1_sql(bad_b8, &fb_ctx, Some(&all_tables));
        assert!(
            res_bad_b8
                .violations
                .iter()
                .any(|v| v.kind == "unaggregated_mart_grain"),
            "Expected unaggregated_mart_grain on B8 GROUP BY metric cols, got {:?}",
            res_bad_b8.violations
        );
        let good_b8 = "SELECT grade_level, SUM(active_count) AS active_students, ROUND(AVG(avg_age), 2) AS mean_age FROM main_core.dim_student_demographics GROUP BY grade_level ORDER BY grade_level ASC";
        assert!(validate_hop1_sql(good_b8, &fb_ctx, Some(&all_tables)).is_valid);

        // 2. B2 fix: direct JOIN of fact_attendance + fact_discipline while averaging
        //    attendance_rate triggers `discipline_join_fanout`; semi-join passes cleanly.
        let bad_b2 = "SELECT AVG(a.attendance_rate) AS avg_attendance_rate FROM main_core.fact_attendance a JOIN main_core.fact_discipline d ON a.student_id_hash = d.student_id_hash AND a.academic_year = d.academic_year WHERE a.academic_year = '2023-2024' AND d.suspension_flag = 1";
        let res_bad_b2 = validate_hop1_sql(bad_b2, &fb_ctx, Some(&all_tables));
        assert!(
            res_bad_b2
                .violations
                .iter()
                .any(|v| v.kind == "discipline_join_fanout"),
            "Expected discipline_join_fanout on B2 direct join, got {:?}",
            res_bad_b2.violations
        );
        let good_b2 = "SELECT ROUND(AVG(a.attendance_rate), 4) AS avg_attendance_rate FROM main_core.fact_attendance a WHERE a.academic_year = '2023-2024' AND a.student_id_hash IN (SELECT DISTINCT student_id_hash FROM main_core.fact_discipline WHERE academic_year = '2023-2024' AND suspension_days > 0)";
        assert!(validate_hop1_sql(good_b2, &fb_ctx, Some(&all_tables)).is_valid);

        // 3. B6/B7 fix: fallback mode allowlists all 12 safe catalog tables (so dim_schools
        //    is allowed), while still blocking PII tables and listing permitted tables in hints.
        let b7_sql = "SELECT s.school_name, QUANTILE_CONT(a.attendance_rate, 0.25) AS q25 FROM main_core.fact_attendance a JOIN main_core.dim_schools s ON a.school_id = s.school_id WHERE a.academic_year = '2023-2024' GROUP BY s.school_name";
        assert!(validate_hop1_sql(b7_sql, &fb_ctx, Some(&all_tables)).is_valid);

        let pii_res = validate_hop1_sql(
            "SELECT COUNT(*) FROM main_privacy_sensitive.priv_pii_lookup_table",
            &fb_ctx,
            Some(&all_tables),
        );
        assert!(pii_res
            .violations
            .iter()
            .any(|v| v.kind == "unauthorized_table" && v.repair_hint.contains("main_core.dim_schools")));

        // 4. Fast deterministic Hop 2 default & upgraded multi-metric synthesis
        let local_slm = LocalSlmBackend::new(Some("http://127.0.0.1:8080".to_string()));
        if std::env::var("LFED_LLM_HOP2").is_err() {
            assert!(!local_slm.use_llm_hop2());
        }
        let summary = DuckDBResultSummary {
            status: "ok".to_string(),
            query_id: "q_synth".to_string(),
            row_count: 1,
            columns: vec![
                ColumnSummary {
                    name: "total_students".to_string(),
                    data_type: "BIGINT".to_string(),
                    distinct_count: 1,
                    null_count: 0,
                    min: Some(json!(90)),
                    max: Some(json!(90)),
                    sample_values: None,
                },
                ColumnSummary {
                    name: "avg_attendance_rate".to_string(),
                    data_type: "DOUBLE".to_string(),
                    distinct_count: 1,
                    null_count: 0,
                    min: Some(json!(0.9445)),
                    max: Some(json!(0.9445)),
                    sample_values: None,
                },
            ],
            sample_rows: vec![vec![json!(90), json!(0.9445)]],
        };
        let ui = synthesize_hop2_from_summary(&summary);
        let metrics = ui["arguments"]["components"][0]["metrics"].as_array().unwrap();
        assert_eq!(metrics.len(), 2);
        assert_eq!(metrics[0]["value_format"], json!("integer"));
        assert_eq!(metrics[1]["value_format"], json!("percent"));
    }

    #[test]
    fn test_phase3d_multi_series_temporal_hop2_synthesis() {
        use super::agent_loop::{synthesize_hop2_from_summary, validate_hop2_column_bindings};
        use super::medallion::{ColumnSummary, DuckDBResultSummary};

        // 1. Multi-year suspension rates broken down by race (exact shape of user query)
        let multi_year_summary = DuckDBResultSummary {
            status: "ok".to_string(),
            query_id: "q_susp_race".to_string(),
            row_count: 8,
            columns: vec![
                ColumnSummary {
                    name: "academic_year".to_string(),
                    data_type: "VARCHAR".to_string(),
                    distinct_count: 2,
                    null_count: 0,
                    min: Some(json!("2022-23")),
                    max: Some(json!("2023-24")),
                    sample_values: Some(vec![json!("2022-23"), json!("2023-24")]),
                },
                ColumnSummary {
                    name: "reporting_category_label".to_string(),
                    data_type: "VARCHAR".to_string(),
                    distinct_count: 4,
                    null_count: 0,
                    min: None,
                    max: None,
                    sample_values: Some(vec![
                        json!("African American"),
                        json!("Asian"),
                        json!("Hispanic or Latino"),
                        json!("White"),
                    ]),
                },
                ColumnSummary {
                    name: "avg_su_suspension_rate_pct".to_string(),
                    data_type: "DOUBLE".to_string(),
                    distinct_count: 8,
                    null_count: 0,
                    min: Some(json!(1.1)),
                    max: Some(json!(6.8)),
                    sample_values: None,
                },
            ],
            sample_rows: vec![
                vec![json!("2022-23"), json!("African American"), json!(6.4)],
                vec![json!("2023-24"), json!("African American"), json!(6.8)],
            ],
        };

        let cols: Vec<String> = multi_year_summary
            .columns
            .iter()
            .map(|c| c.name.clone())
            .collect();
        let ui = synthesize_hop2_from_summary(&multi_year_summary);
        assert!(
            validate_hop2_column_bindings(&ui, &cols).is_ok(),
            "Multi-series temporal Hop 2 payload must pass binding check: {ui}"
        );
        assert_eq!(
            ui["arguments"]["title"],
            json!("Average Suspension Rate by Reporting Category Over Time")
        );
        let comps = ui["arguments"]["components"].as_array().unwrap();
        // FilterBar includes BOTH academic_year and reporting_category_label
        let filter_cols: Vec<&str> = comps[0]["controls"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|c| c["column"].as_str())
            .collect();
        assert_eq!(filter_cols, vec!["academic_year", "reporting_category_label"]);
        // TimeSeriesChart uses "line" trend variant with series_column bound to race
        assert_eq!(comps[1]["component"], json!("TimeSeriesChart"));
        assert_eq!(comps[1]["chart_variant"], json!("line"));
        assert_eq!(comps[1]["x_column"], json!("academic_year"));
        assert_eq!(comps[1]["series_column"], json!("reporting_category_label"));
        assert_eq!(
            comps[1]["y_columns"],
            json!(["avg_su_suspension_rate_pct"])
        );
        assert_eq!(comps[1]["value_format"], json!("percent"));

        // 2. Reversed column order ([reporting_category_label, academic_year, rate]) still yields line TimeSeriesChart
        let mut reversed_summary = multi_year_summary.clone();
        reversed_summary.columns.swap(0, 1);
        let ui_rev = synthesize_hop2_from_summary(&reversed_summary);
        assert!(validate_hop2_column_bindings(&ui_rev, &cols).is_ok());
        assert_eq!(ui_rev["arguments"]["components"][1]["component"], json!("TimeSeriesChart"));
        assert_eq!(ui_rev["arguments"]["components"][1]["chart_variant"], json!("line"));
        assert_eq!(ui_rev["arguments"]["components"][1]["x_column"], json!("academic_year"));
        assert_eq!(
            ui_rev["arguments"]["components"][1]["series_column"],
            json!("reporting_category_label")
        );

        // 3. Single-year breakdown (academic_year distinct_count == 1) falls back to CategoryBarChart
        let mut single_year = multi_year_summary.clone();
        single_year.row_count = 4;
        single_year.columns[0].distinct_count = 1;
        let ui_single = synthesize_hop2_from_summary(&single_year);
        assert!(validate_hop2_column_bindings(&ui_single, &cols).is_ok());
        assert_eq!(
            ui_single["arguments"]["components"][1]["component"],
            json!("CategoryBarChart")
        );
        assert_eq!(
            ui_single["arguments"]["components"][1]["category_column"],
            json!("reporting_category_label")
        );

        // 4. String-only result ([school_name, county_name]) emits FilterBar + DataTable (no all-zero chart)
        let string_only = DuckDBResultSummary {
            status: "ok".to_string(),
            query_id: "q_dir".to_string(),
            row_count: 6,
            columns: vec![
                ColumnSummary {
                    name: "school_name".to_string(),
                    data_type: "VARCHAR".to_string(),
                    distinct_count: 6,
                    null_count: 0,
                    min: None,
                    max: None,
                    sample_values: Some(vec![json!("Lincoln High School")]),
                },
                ColumnSummary {
                    name: "county_name".to_string(),
                    data_type: "VARCHAR".to_string(),
                    distinct_count: 4,
                    null_count: 0,
                    min: None,
                    max: None,
                    sample_values: Some(vec![json!("Alameda")]),
                },
            ],
            sample_rows: vec![vec![json!("Lincoln High School"), json!("Alameda")]],
        };
        let str_cols = vec!["school_name".to_string(), "county_name".to_string()];
        let ui_str = synthesize_hop2_from_summary(&string_only);
        assert!(validate_hop2_column_bindings(&ui_str, &str_cols).is_ok());
        let str_comps: Vec<&str> = ui_str["arguments"]["components"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|c| c["component"].as_str())
            .collect();
        assert_eq!(str_comps, vec!["FilterBar", "DataTable"]);
    }
}
