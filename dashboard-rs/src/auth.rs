use std::{collections::HashMap, sync::{Arc, Mutex}, time::{Duration, Instant}};

use axum::{
    extract::State,
    http::{header, HeaderMap, Request, StatusCode},
    middleware::Next,
    response::{IntoResponse, Response},
    Json,
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use rand::RngCore;
use serde_json::json;
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

use crate::{config::Config, AppState};

const SESSION_COOKIE: &str = "fleet_dashboard_session";
const SESSION_TTL: Duration = Duration::from_secs(8 * 3600);

#[derive(Clone)]
pub struct AuthState {
    pub login_enabled: bool,
    pub dashboard_user: String,
    pub dashboard_pass_hash: String,
    pub dashboard_token: Option<String>,
    pub allow_no_auth: bool,
    sessions: Arc<Mutex<HashMap<String, Session>>>,
}

#[derive(Clone)]
struct Session {
    username: String,
    expires: Instant,
}

impl AuthState {
    pub fn new(cfg: &Config) -> Self {
        Self {
            login_enabled: cfg.login_enabled(),
            dashboard_user: cfg.dashboard_user.clone(),
            dashboard_pass_hash: cfg.dashboard_pass_hash.clone(),
            dashboard_token: cfg.dashboard_token.clone(),
            allow_no_auth: cfg.allow_no_auth,
            sessions: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    pub fn create_session(&self, username: &str) -> String {
        let mut bytes = [0u8; 32];
        rand::thread_rng().fill_bytes(&mut bytes);
        let id = URL_SAFE_NO_PAD.encode(bytes);
        self.sessions.lock().unwrap().insert(id.clone(), Session {
            username: username.to_string(),
            expires: Instant::now() + SESSION_TTL,
        });
        id
    }

    pub fn get_session_user(&self, id: &str) -> Option<String> {
        let mut sessions = self.sessions.lock().unwrap();
        let Some(sess) = sessions.get_mut(id) else { return None; };
        if Instant::now() > sess.expires {
            sessions.remove(id);
            return None;
        }
        sess.expires = Instant::now() + SESSION_TTL;
        Some(sess.username.clone())
    }

    pub fn delete_session(&self, id: &str) {
        self.sessions.lock().unwrap().remove(id);
    }

    pub fn verify_password(&self, password: &str) -> bool {
        let stored = self.dashboard_pass_hash.trim();
        if stored.is_empty() { return false; }
        if stored.starts_with("$2") {
            return bcrypt::verify(password.as_bytes(), stored).unwrap_or(false);
        }
        if stored.len() == 64 && stored.chars().all(|c| c.is_ascii_hexdigit()) {
            let digest = hex::encode(Sha256::digest(password.as_bytes()));
            return constant_eq(digest.as_bytes(), stored.to_ascii_lowercase().as_bytes());
        }
        false
    }

    pub fn username_matches(&self, username: &str) -> bool {
        constant_eq(self.dashboard_user.as_bytes(), username.as_bytes())
    }

    pub fn token_matches(&self, presented: &str) -> bool {
        self.dashboard_token.as_ref().map(|t| constant_eq(t.as_bytes(), presented.as_bytes())).unwrap_or(false)
    }
}

fn constant_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() { return false; }
    a.ct_eq(b).into()
}

pub fn session_cookie_header(req_headers: &HeaderMap, value: Option<&str>) -> String {
    let forwarded = req_headers.get("x-forwarded-proto").and_then(|v| v.to_str().ok()).unwrap_or("")
        .split(',').next().unwrap_or("").trim().to_ascii_lowercase();
    let forwarded_ssl = req_headers.get("x-forwarded-ssl").and_then(|v| v.to_str().ok()).unwrap_or("").to_ascii_lowercase();
    let secure = if forwarded == "https" || forwarded_ssl == "on" { "; Secure" } else { "" };
    match value {
        Some(id) => format!("{SESSION_COOKIE}={id}; HttpOnly{secure}; SameSite=Lax; Path=/; Max-Age=28800"),
        None => format!("{SESSION_COOKIE}=; HttpOnly{secure}; SameSite=Lax; Path=/; Max-Age=0"),
    }
}

fn parse_cookie(headers: &HeaderMap, name: &str) -> Option<String> {
    let raw = headers.get(header::COOKIE)?.to_str().ok()?;
    for part in raw.split(';') {
        let mut it = part.trim().splitn(2, '=');
        let k = it.next()?.trim();
        let v = it.next().unwrap_or("").trim();
        if k == name { return Some(v.to_string()); }
    }
    None
}

fn bearer_or_header_token(headers: &HeaderMap, uri: &axum::http::Uri) -> Option<String> {
    if let Some(v) = headers.get("x-dashboard-token").and_then(|v| v.to_str().ok()) {
        if !v.is_empty() { return Some(v.to_string()); }
    }
    if let Some(v) = headers.get(header::AUTHORIZATION).and_then(|v| v.to_str().ok()) {
        let lower = v.to_ascii_lowercase();
        if lower.starts_with("bearer ") { return Some(v[7..].trim().to_string()); }
    }
    let q = uri.query().unwrap_or("");
    for pair in q.split('&') {
        let mut it = pair.splitn(2, '=');
        if it.next() == Some("token") {
            let val = it.next().unwrap_or("");
            return Some(percent_encoding::percent_decode_str(val).decode_utf8_lossy().to_string());
        }
    }
    None
}

pub fn is_authorized(state: &AppState, headers: &HeaderMap, uri: &axum::http::Uri) -> bool {
    if state.auth.allow_no_auth && !state.auth.login_enabled && state.auth.dashboard_token.is_none() {
        return true;
    }
    if let Some(id) = parse_cookie(headers, SESSION_COOKIE) {
        if state.auth.get_session_user(&id).is_some() { return true; }
    }
    if let Some(token) = bearer_or_header_token(headers, uri) {
        if !token.is_empty() && state.auth.token_matches(&token) { return true; }
    }
    false
}

pub async fn require_auth(State(state): State<AppState>, req: Request<axum::body::Body>, next: Next) -> Response {
    let path = req.uri().path().to_string();
    if path == "/api/healthz" { return next.run(req).await; }
    if path == "/api/login" || path == "/api/logout" {
        return next.run(req).await;
    }
    if !path.starts_with("/api/") {
        return next.run(req).await;
    }
    if !is_authorized(&state, req.headers(), req.uri()) {
        return (StatusCode::UNAUTHORIZED, Json(json!({"error":"unauthorized"}))).into_response();
    }
    next.run(req).await
}
