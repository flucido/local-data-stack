use anyhow::Result;
use local_data_stack_desktop::ipc::{
    build_webview_html_from_dist, handle_arrow_protocol_request, handle_ipc_message_with_ontology,
    is_allowed_webview_navigation,
};
use local_data_stack_desktop::medallion::MedallionEngine;
use local_data_stack_desktop::ontology_pruner::OntologyPack;
use local_data_stack_desktop::schema_pruner::load_unified_schema;
use std::env;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use tao::dpi::LogicalSize;
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder};
use tao::window::WindowBuilder;
use wry::WebViewBuilder;

enum UserEvent {
    IpcResponse(String),
}

fn resolve_repo_root() -> PathBuf {
    if let Ok(p) = env::var("LFED_REPO_ROOT") {
        return PathBuf::from(p);
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    manifest.parent().unwrap_or(&manifest).to_path_buf()
}

fn load_optional_ontology_pack(repo_root: &Path) -> Option<OntologyPack> {
    if let Ok(disabled) = env::var("LFED_DISABLE_ONTOLOGY") {
        let lower = disabled.trim().to_ascii_lowercase();
        if matches!(lower.as_str(), "1" | "true" | "yes") {
            return None;
        }
    }
    let bundle_path = env::var("LFED_ONTOLOGY_BUNDLE")
        .map(PathBuf::from)
        .unwrap_or_else(|_| repo_root.join("schema").join("ontology_bundle.json"));
    if !bundle_path.exists() {
        return None;
    }
    match OntologyPack::open(&bundle_path) {
        Ok(pack) => Some(pack),
        Err(err) => {
            eprintln!(
                "Warning: failed to load ontology bundle {}: {err:#}",
                bundle_path.display()
            );
            None
        }
    }
}

fn main() -> Result<()> {
    let args: Vec<String> = env::args().collect();
    let repo_root = resolve_repo_root();
    let bronze_path = repo_root.join("data").join("bronze_k12.db");
    let edu_warehouse = env::var("LFED_WAREHOUSE_DB")
        .map(PathBuf::from)
        .unwrap_or_else(|_| {
            repo_root
                .join("oss_framework")
                .join("data")
                .join("analytics.duckdb")
        });

    let mut catalog = load_unified_schema(&repo_root);
    let engine = Arc::new(MedallionEngine::new(
        &bronze_path,
        Some(edu_warehouse.as_path()),
    )?);
    engine.enrich_schema_catalog(&mut catalog);
    let catalog = Arc::new(catalog);
    let ontology_pack: Option<Arc<OntologyPack>> =
        load_optional_ontology_pack(&repo_root).map(Arc::new);

    if args.iter().any(|a| a == "--headless-self-test") {
        let entry = engine
            .execute_and_cache_arrow(
                "SELECT academic_year, school_name, total_students, avg_gpa, avg_attendance_rate FROM main_analytics.school_summary ORDER BY 1 ASC",
                Some("q_self_test".to_string()),
            )
            .map_err(|e| anyhow::anyhow!("{:?}", e))?;
        let ontology_status = match ontology_pack.as_deref() {
            Some(pack) => format!("{} (k>={})", pack.bundle_version(), pack.k_anonymity_min()),
            None => "disabled".to_string(),
        };
        println!(
            "Headless self-test OK: query_id={}, rows={}, arrow_ipc_bytes={}, schema_tables={}, ontology={}",
            entry.query_id,
            entry.summary.row_count,
            entry.arrow_ipc_bytes.len(),
            catalog.len(),
            ontology_status
        );
        return Ok(());
    }

    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let proxy = event_loop.create_proxy();

    let window = WindowBuilder::new()
        .with_title("District Student Analytics Workspace")
        .with_inner_size(LogicalSize::new(1360.0, 860.0))
        .build(&event_loop)?;

    let engine_for_arrow = Arc::clone(&engine);
    let engine_for_ipc = Arc::clone(&engine);
    let catalog_for_ipc = Arc::clone(&catalog);
    let ontology_for_ipc = ontology_pack.clone();

    let ui_dist_dir = repo_root.join("desktop").join("ui").join("dist");
    let html_content = build_webview_html_from_dist(&ui_dist_dir);

    let webview = WebViewBuilder::new()
        .with_custom_protocol("arrow".into(), move |_webview_id, request| {
            handle_arrow_protocol_request(request, &engine_for_arrow)
        })
        .with_navigation_handler(|uri| is_allowed_webview_navigation(&uri))
        .with_ipc_handler(move |req| {
            let body_bytes = req.body().as_bytes().to_vec();
            let engine = Arc::clone(&engine_for_ipc);
            let catalog = Arc::clone(&catalog_for_ipc);
            let ontology = ontology_for_ipc.clone();
            let proxy = proxy.clone();
            std::thread::spawn(move || {
                let body_str = String::from_utf8_lossy(&body_bytes);
                let resp_val = handle_ipc_message_with_ontology(
                    &body_str,
                    &engine,
                    &catalog,
                    ontology.as_deref(),
                );
                if let Ok(resp_json) = serde_json::to_string(&resp_val) {
                    let _ = proxy.send_event(UserEvent::IpcResponse(resp_json));
                }
            });
        })
        .with_initialization_script(
            r#"
            window.__ipcCallbacks = {};
            window.__onRustIpcResponse = function(payload) {
              if (payload && payload.request_id && window.__ipcCallbacks[payload.request_id]) {
                window.__ipcCallbacks[payload.request_id](payload);
                delete window.__ipcCallbacks[payload.request_id];
              }
              window.dispatchEvent(new CustomEvent('rust-ipc-message', { detail: payload }));
            };
            window.sendRustRpc = function(cmdObj) {
              const requestId = cmdObj.request_id || ('req_' + Math.random().toString(36).slice(2));
              const msg = Object.assign({}, cmdObj, { request_id: requestId });
              return new Promise((resolve, reject) => {
                if (!(window.ipc && window.ipc.postMessage)) {
                  reject(new Error('Desktop IPC bridge is not available.'));
                  return;
                }
                const timer = setTimeout(() => {
                  delete window.__ipcCallbacks[requestId];
                  reject(new Error('Desktop query timed out after 90 seconds.'));
                }, 90000);
                window.__ipcCallbacks[requestId] = function(payload) {
                  clearTimeout(timer);
                  resolve(payload);
                };
                window.ipc.postMessage(JSON.stringify(msg));
              });
            };
            "#,
        )
        .with_html(html_content)
        .build(&window)?;

    event_loop.run(move |event, _, control_flow| {
        *control_flow = ControlFlow::Wait;
        match event {
            Event::WindowEvent {
                event: WindowEvent::CloseRequested,
                ..
            } => *control_flow = ControlFlow::Exit,
            Event::UserEvent(UserEvent::IpcResponse(json_str)) => {
                let js =
                    format!("window.__onRustIpcResponse && window.__onRustIpcResponse({json_str});");
                let _ = webview.evaluate_script(&js);
            }
            _ => {}
        }
    });
}
