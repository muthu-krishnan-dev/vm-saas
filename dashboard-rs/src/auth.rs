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

#[derive(Clone, Debug)]
pub struct Identity {
    pub username: String,
    pub role: String,
}

#[derive(Clone)]
pub struct AuthState {
    pub login_enabled: bool,
    pub dashboard_user: String,
    pub dashboard_pass_hash: String,
    pub dashboard_token: Option<String>,
    pub allow_no_auth: bool,
    accounts: Vec<crate::config::Account>,
    token_accounts: Vec<crate::config::TokenAccount>,
    sessions: Arc<Mutex<HashMap<String, Session>>>,
}

#[derive(Clone)]
struct Session {
    username: String,
    role: String,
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
            accounts: cfg.accounts.clone(),
            token_accounts: cfg.token_accounts.clone(),
            sessions: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    pub fn create_session(&self, username: &str, role: &str) -> String {
        let mut bytes = [0u8; 32];
        rand::thread_rng().fill_bytes(&mut bytes);
        let id = URL_SAFE_NO_PAD.encode(bytes);
        self.sessions.lock().unwrap().insert(id.clone(), Session {
            username: username.to_string(),
            role: role.to_string(),
            expires: Instant::now() + SESSION_TTL,
        });
        id
    }

    pub fn get_session_identity(&self, id: &str) -> Option<Identity> {
        let mut sessions = self.sessions.lock().unwrap();
        let Some(sess) = sessions.get_mut(id) else { return None; };
        if Instant::now() > sess.expires {
            sessions.remove(id);
            return None;
        }
        sess.expires = Instant::now() + SESSION_TTL;
        Some(Identity { username: sess.username.clone(), role: sess.role.clone() })
    }

    pub fn delete_session(&self, id: &str) {
        self.sessions.lock().unwrap().remove(id);
    }

    pub fn verify_password(&self, password: &str) -> bool {
        verify_password_hash(password, self.dashboard_pass_hash.trim())
    }

    pub fn authenticate(&self, username: &str, password: &str) -> Option<Identity> {
        for account in &self.accounts {
            if constant_eq(account.username.as_bytes(), username.as_bytes()) && verify_password_hash(password, account.pass_hash.trim()) {
                return Some(Identity { username: account.username.clone(), role: account.role.clone() });
            }
        }
        None
    }

    pub fn username_matches(&self, username: &str) -> bool {
        self.accounts.iter().any(|a| constant_eq(a.username.as_bytes(), username.as_bytes()))
    }

    pub fn token_identity(&self, presented: &str) -> Option<Identity> {
        for token in &self.token_accounts {
            if constant_eq(token.token.as_bytes(), presented.as_bytes()) {
                return Some(Identity { username: "token".to_string(), role: token.role.clone() });
            }
        }
        None
    }

    pub fn token_matches(&self, presented: &str) -> bool {
        self.token_identity(presented).is_some()
    }
}

fn verify_password_hash(password: &str, stored: &str) -> bool {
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

pub fn identity(state: &AppState, headers: &HeaderMap, uri: &axum::http::Uri) -> Option<Identity> {
    if state.auth.allow_no_auth && !state.auth.login_enabled && state.auth.token_accounts.is_empty() {
        return Some(Identity { username: "local".into(), role: "admin".into() });
    }
    if let Some(id) = parse_cookie(headers, SESSION_COOKIE) {
        if let Some(identity) = state.auth.get_session_identity(&id) { return Some(identity); }
    }
    if let Some(token) = bearer_or_header_token(headers, uri) {
        if !token.is_empty() {
            if let Some(identity) = state.auth.token_identity(&token) { return Some(identity); }
        }
    }
    None
}

pub fn is_authorized(state: &AppState, headers: &HeaderMap, uri: &axum::http::Uri) -> bool {
    identity(state, headers, uri).is_some()
}

fn required_role(method: &axum::http::Method, path: &str) -> Option<&'static str> {
    if !path.starts_with("/api/") { return None; }
    if matches!(path, "/api/healthz" | "/api/login" | "/api/logout" | "/api/auth/status" | "/api/webhooks/github" | "/api/openapi.json") {
        return None;
    }
    if method == axum::http::Method::GET || method == axum::http::Method::HEAD || method == axum::http::Method::OPTIONS {
        return Some("viewer");
    }
    if path.contains("/secret-refs")
        || path.starts_with("/api/v1/retention/policies")
        || path.starts_with("/api/v1/notifications/channels")
        || (path.starts_with("/api/v1/backups/") && path.ends_with("/restore"))
        || (method == axum::http::Method::DELETE && path.starts_with("/api/v1/applications/") && path.split('/').count() == 5)
    {
        return Some("admin");
    }
    Some("operator")
}

fn role_allows(role: &str, required: &str) -> bool {
    matches!((required, role), ("viewer", "viewer"|"operator"|"admin") | ("operator", "operator"|"admin") | ("admin", "admin"))
}

pub async fn require_auth(State(state): State<AppState>, mut req: Request<axum::body::Body>, next: Next) -> Response {
    let path = req.uri().path().to_string();
    let method = req.method().clone();
    let Some(required) = required_role(&method, &path) else {
        return next.run(req).await;
    };
    let Some(identity) = identity(&state, req.headers(), req.uri()) else {
        return (StatusCode::UNAUTHORIZED, Json(json!({"error":"unauthorized"}))).into_response();
    };
    if !role_allows(&identity.role, required) {
        return (StatusCode::FORBIDDEN, Json(json!({"error":"forbidden","requiredRole": required}))).into_response();
    }
    req.extensions_mut().insert(identity);
    next.run(req).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn role_allows_hierarchy() {
        assert!(role_allows("viewer", "viewer"));
        assert!(!role_allows("viewer", "operator"));
        assert!(!role_allows("viewer", "admin"));
        assert!(role_allows("operator", "operator"));
        assert!(!role_allows("operator", "admin"));
        assert!(role_allows("admin", "admin"));
    }

    #[test]
    fn required_roles() {
        assert_eq!(required_role(&axum::http::Method::GET, "/api/nodes"), Some("viewer"));
        assert_eq!(required_role(&axum::http::Method::POST, "/api/v1/deployment-requests"), Some("operator"));
        assert_eq!(required_role(&axum::http::Method::POST, "/api/login"), None);
        assert_eq!(required_role(&axum::http::Method::POST, "/api/v1/applications/1/secret-refs"), Some("admin"));
        assert_eq!(required_role(&axum::http::Method::DELETE, "/api/v1/applications/1"), Some("admin"));
        assert_eq!(required_role(&axum::http::Method::PATCH, "/api/v1/retention/policies/1"), Some("admin"));
        assert_eq!(required_role(&axum::http::Method::POST, "/api/v1/backups/1/restore"), Some("admin"));
        assert_eq!(required_role(&axum::http::Method::POST, "/api/v1/backups"), Some("operator"));
    }
}
