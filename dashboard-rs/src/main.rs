mod api;
mod auth;
mod config;
mod db;
mod models;
mod orchestration;
mod util;

use std::{net::SocketAddr, path::PathBuf, sync::Arc};

use axum::{
    extract::DefaultBodyLimit,
    http::{HeaderValue, Method, StatusCode},
    middleware,
    response::IntoResponse,
    routing::{get, post},
    Router,
};
use tower_http::{services::{ServeDir, ServeFile}, set_header::SetResponseHeaderLayer};

#[derive(Clone)]
pub struct AppState {
    pub cfg: Arc<config::Config>,
    pub db: Arc<db::Db>,
    pub auth: Arc<auth::AuthState>,
}

#[tokio::main]
async fn main() {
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
        .route("/api/v1/applications", get(api::applications))
        .route("/api/v1/applications/:id", get(api::application_by_id))
        .route("/api/v1/applications/:id/operations", get(api::application_operations))
        .route("/api/v1/applications/:id/observations", get(api::application_observations_api))
        .fallback(api::api_not_found)
        .route_layer(middleware::from_fn_with_state(state.clone(), auth::require_auth))
        .route_layer(middleware::from_fn(reject_writes));

    let static_dir = PathBuf::from(&cfg.static_dir);
    let index = static_dir.join("index.html");
    let app = Router::new()
        .merge(api)
        .fallback_service(ServeDir::new(&static_dir).fallback(ServeFile::new(index)))
        .layer(SetResponseHeaderLayer::if_not_present(
            axum::http::header::CACHE_CONTROL,
            HeaderValue::from_static("no-cache"),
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
        Method::GET | Method::POST | Method::HEAD | Method::OPTIONS => next.run(req).await,
        _ => (StatusCode::METHOD_NOT_ALLOWED, axum::Json(serde_json::json!({"error":"method not allowed (read-only API)"}))).into_response(),
    }
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
}
