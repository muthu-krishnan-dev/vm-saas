//! Shared library crate for the Fleet Dashboard.
//!
//! Exposes all modules (`api`, `auth`, `config`, `db`, `models`, `orchestration`,
//! `util`) plus a `run_dashboard_server()` entry point used by both the API
//! server binary (`src/main.rs`) and the coordinator worker binary
//! (`src/bin/coordinator_worker.rs`).

pub mod api;
pub mod auth;
pub mod cloudflare;
pub mod config;
pub mod db;
pub mod models;
pub mod orchestration;
pub mod util;

use std::{net::SocketAddr, path::PathBuf, sync::Arc};

use axum::{
    extract::DefaultBodyLimit,
    http::{HeaderValue, Method, StatusCode},
    middleware,
    response::{IntoResponse, Json},
    routing::{get, post},
    Router,
};
use serde_json::json;
use tower_http::{services::{ServeDir, ServeFile}, set_header::SetResponseHeaderLayer};

#[derive(Clone)]
pub struct AppState {
    pub cfg: Arc<config::Config>,
    pub db: Arc<db::Db>,
    pub auth: Arc<auth::AuthState>,
}

pub async fn openapi_spec() -> impl IntoResponse {
    Json(json!({
        "openapi": "3.0.3",
        "info": {
            "title": "Fleet Dashboard API",
            "version": "0.1.0",
            "description": "Application deployment and management platform API"
        },
        "servers": [{"url": "/"}],
        "tags": [
            {"name": "platform", "description": "Application platform operations"},
            {"name": "builds", "description": "Git build jobs"},
            {"name": "backups", "description": "Backup and restore"},
            {"name": "retention", "description": "Log and metrics retention"},
            {"name": "notifications", "description": "Notification channels and deliveries"}
        ],
        "paths": {
            "/api/openapi.json": {"get": {"summary": "OpenAPI spec", "tags": ["platform"]}},
            "/api/healthz": {"get": {"summary": "Health check", "tags": ["platform"]}},
            "/api/auth/status": {"get": {"summary": "Auth status", "tags": ["platform"]}},
            "/api/v1/applications": {
                "get": {"summary": "List applications", "tags": ["platform"]},
                "post": {"summary": "Create application", "tags": ["platform"]}
            },
            "/api/v1/applications/{id}": {
                "get": {"summary": "Get application", "tags": ["platform"]},
                "delete": {"summary": "Delete application", "tags": ["platform"]}
            },
            "/api/v1/deployment-requests": {
                "get": {"summary": "List deployment requests", "tags": ["platform"]},
                "post": {"summary": "Create deployment request", "tags": ["platform"]}
            },
            "/api/v1/build-jobs": {"get": {"summary": "List build jobs", "tags": ["builds"]}},
            "/api/v1/build-jobs/{id}": {"get": {"summary": "Get build job", "tags": ["builds"]}},
            "/api/v1/backup-plans": {
                "get": {"summary": "List backup plans", "tags": ["backups"]},
                "post": {"summary": "Create backup plan", "tags": ["backups"]}
            },
            "/api/v1/backup-runs": {
                "get": {"summary": "List backup runs", "tags": ["backups"]},
                "post": {"summary": "Create backup run", "tags": ["backups"]}
            },
            "/api/v1/retention/policies": {
                "get": {"summary": "List retention policies", "tags": ["retention"]},
                "post": {"summary": "Set retention policy", "tags": ["retention"]}
            },
            "/api/v1/notification-channels": {
                "get": {"summary": "List notification channels", "tags": ["notifications"]},
                "post": {"summary": "Create notification channel", "tags": ["notifications"]}
            },
            "/api/v1/notification-subscriptions": {
                "get": {"summary": "List notification subscriptions", "tags": ["notifications"]},
                "post": {"summary": "Create notification subscription", "tags": ["notifications"]}
            },
            "/api/v1/notification-deliveries": {"get": {"summary": "List notification deliveries", "tags": ["notifications"]}},
            "/api/v1/domains": {
                "get": {"summary": "List domains", "tags": ["platform"]},
                "post": {"summary": "Create domain", "tags": ["platform"]}
            },
            "/api/v1/domains/generate": {"post": {"summary": "Generate subdomain", "tags": ["platform"]}},
            "/api/v1/domains/{id}": {"delete": {"summary": "Delete domain", "tags": ["platform"]}},
            "/api/v1/cloudflare/status": {"get": {"summary": "Cloudflare connection status", "tags": ["platform"]}},
            "/api/v1/cloudflare/connect": {"post": {"summary": "Connect Cloudflare", "tags": ["platform"]}, "delete": {"summary": "Disconnect Cloudflare", "tags": ["platform"]}},
            "/api/v1/cloudflare/zones": {"get": {"summary": "List Cloudflare zones", "tags": ["platform"]}},
            "/api/v1/cloudflare/platform-domain": {"post": {"summary": "Set platform domain", "tags": ["platform"]}},
            "/api/v1/cloudflare/default-zone": {"post": {"summary": "Set default zone", "tags": ["platform"]}},
            "/api/v1/cloudflare/dns-target": {"post": {"summary": "Set DNS tunnel target", "tags": ["platform"]}},
            "/api/v1/ingress/routes": {"get": {"summary": "List ingress routes", "tags": ["platform"]}},
            "/api/v1/platform/audit": {"get": {"summary": "List platform audit events", "tags": ["platform"]}},
            "/api/v1/events": {"get": {"summary": "List events", "tags": ["platform"]}},
            "/api/webhooks/github": {"post": {"summary": "GitHub webhook", "tags": ["platform"]}}
        }
    }))
}

pub async fn run_dashboard_server() {
    let cfg = config::Config::load();
    let addr: SocketAddr = format!("{}:{}", cfg.host, cfg.port)
        .parse()
        .expect("invalid bind address");
    let db = Arc::new(db::Db::connect(&cfg).await.expect("database init failed"));
    let state = AppState {
        auth: Arc::new(auth::AuthState::new(&cfg)),
        cfg: Arc::new(cfg.clone()),
        db,
    };

    let api = Router::new()
        .route("/api/openapi.json", get(openapi_spec))
        .route("/api/healthz", get(api::healthz))
        .route("/api/auth/status", get(api::auth_status))
        .route("/api/login", post(api::login))
        .route("/api/logout", post(api::logout))
        .route("/api/overview", get(api::overview))
        .route("/api/nodes", get(api::nodes))
        .route("/api/leadership", get(api::leadership))
        .route("/api/rotation", get(api::rotation))
        .route("/api/monitoring", get(api::monitoring))
        .route("/api/recovery", get(api::recovery))
        .route("/api/nodes/:id/observations", get(api::node_observations))
        .route("/api/v1/applications", get(api::applications).post(api::create_application))
        .route("/api/v1/applications/update", post(api::update_application))
        .route("/api/v1/applications/:id", get(api::application_by_id).delete(api::delete_application))
        .route("/api/v1/applications/:id/operations", get(api::application_operations))
        .route("/api/v1/applications/:id/observations", get(api::application_observations_api))
        .route("/api/v1/applications/:id/logs", get(api::container_logs))
        .route("/api/v1/applications/:id/reconciliations", get(api::application_reconciliations))
        .route("/api/v1/applications/:id/events", get(api::application_events))
        .route("/api/v1/applications/:id/environments", get(api::list_app_environments).post(api::create_app_environment))
        .route("/api/v1/applications/:id/git-sources", get(api::list_app_git_sources).post(api::upsert_app_git_source))
        .route("/api/v1/applications/:id/secret-refs", get(api::list_app_secret_refs).post(api::upsert_app_secret_ref))
        .route("/api/v1/applications/:id/secret-refs/:name", axum::routing::delete(api::delete_app_secret_ref))
        .route("/api/v1/deployments", get(api::deployments))
        .route("/api/v1/deployment-requests", get(api::list_deployment_requests).post(api::create_deployment_request))
        .route("/api/v1/build-jobs", get(api::list_build_jobs))
        .route("/api/v1/build-jobs/:id", get(api::get_build_job))
        .route("/api/v1/backup-plans", get(api::list_backup_plans).post(api::create_backup_plan))
        .route("/api/v1/backup-runs", get(api::list_backup_runs).post(api::create_backup_run))
        .route("/api/v1/retention/policies", get(api::list_retention_policies).post(api::set_retention_policy))
        .route("/api/v1/notification-channels", get(api::list_notification_channels).post(api::create_notification_channel))
        .route("/api/v1/notification-subscriptions", get(api::list_notification_subscriptions).post(api::create_notification_subscription))
        .route("/api/v1/notification-deliveries", get(api::list_notification_deliveries))
        .route("/api/v1/domains", get(api::list_app_domains).post(api::create_app_domain))
        .route("/api/v1/domains/generate", post(api::generate_app_domain))
        .route("/api/v1/domains/:id", axum::routing::delete(api::delete_app_domain))
        .route("/api/v1/cloudflare/status", get(api::cloudflare_status))
        .route("/api/v1/cloudflare/connect", post(api::cloudflare_connect).delete(api::cloudflare_disconnect))
        .route("/api/v1/cloudflare/zones", get(api::cloudflare_zones))
        .route("/api/v1/cloudflare/platform-domain", post(api::cloudflare_platform_domain))
        .route("/api/v1/cloudflare/default-zone", post(api::cloudflare_default_zone))
        .route("/api/v1/cloudflare/dns-target", post(api::cloudflare_dns_target))
        .route("/api/v1/ingress/routes", get(api::list_ingress_routes))
        .route("/api/v1/webhook-deliveries", get(api::list_webhook_deliveries))
        .route("/api/v1/platform/audit", get(api::list_platform_audit))
        .route("/api/v1/events", get(api::events))
        .route("/api/v1/applications/:id/deploy", post(api::deploy_application))
        .route("/api/v1/applications/:id/stop", post(api::stop_application))
        .route("/api/v1/applications/:id/restart", post(api::restart_application))
        .route("/api/v1/applications/:id/update", post(api::update_application_deploy))
        .fallback(api::api_not_found)
        .route_layer(middleware::from_fn_with_state(state.clone(), auth::require_auth))
        .route_layer(middleware::from_fn(reject_writes));

    let public_api = Router::new()
        .route("/api/webhooks/github", post(api::github_webhook));

    let static_dir = PathBuf::from(&cfg.static_dir);
    let index = static_dir.join("index.html");
    let static_dir_for_route = static_dir.clone();
    let app = Router::new()
        .merge(api)
        .merge(public_api)
        .route("/_next/static/*path", axum::routing::any({
            let static_dir = static_dir_for_route;
            move |axum::extract::Path(path): axum::extract::Path<String>| async move {
                let file = static_dir.join("_next/static").join(&path);
                if file.exists() {
                    let mime = if path.ends_with(".js") {
                        "application/javascript"
                    } else if path.ends_with(".css") {
                        "text/css"
                    } else {
                        "application/octet-stream"
                    };
                    (
                        axum::http::StatusCode::OK,
                        [
                            (axum::http::header::CONTENT_TYPE, mime),
                    (
                        axum::http::header::CACHE_CONTROL,
                        "public, max-age=31536000, immutable",
                    ),
                        ],
                        axum::body::Body::from(std::fs::read(&file).unwrap_or_default()),
                    ).into_response()
                } else {
                    (
                        axum::http::StatusCode::NOT_FOUND,
                        [
                            (axum::http::header::CACHE_CONTROL, "no-store"),
                        ],
                        "Not Found",
                    ).into_response()
                }
            }
        }))
        .fallback_service(ServeDir::new(&static_dir).fallback(ServeFile::new(index)))
        .layer(SetResponseHeaderLayer::if_not_present(
            axum::http::header::CACHE_CONTROL,
            HeaderValue::from_static("no-store, max-age=0"),
        ))
        .layer(DefaultBodyLimit::max(16 * 1024))
        .with_state(state);

    eprintln!(
        "dashboard: listening on http://{}/ (read-only; token={}; login={}; static={})",
        addr,
        if cfg.dashboard_token.is_some() { "on" } else { "off" },
        if cfg.login_enabled() { "on" } else { "off" },
        cfg.static_dir
    );
    let listener = tokio::net::TcpListener::bind(addr).await.expect("bind failed");
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .expect("server failed");
}

async fn reject_writes(req: axum::http::Request<axum::body::Body>, next: middleware::Next) -> impl IntoResponse {
    match *req.method() {
        Method::GET | Method::POST | Method::PATCH | Method::DELETE | Method::HEAD | Method::OPTIONS => next.run(req).await,
        _ => (StatusCode::METHOD_NOT_ALLOWED, axum::Json(serde_json::json!({"error":"method not allowed (read-only API)"}))).into_response(),
    }
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
}
