use std::{env, fs, path::Path};

#[derive(Clone, Debug)]
pub struct Account {
    pub username: String,
    pub pass_hash: String,
    pub role: String,
}

#[derive(Clone, Debug)]
pub struct TokenAccount {
    pub token: String,
    pub role: String,
}

#[derive(Clone, Debug)]
pub struct Config {
    pub host: String,
    pub port: u16,
    pub static_dir: String,
    pub dashboard_user: String,
    pub dashboard_pass_hash: String,
    pub dashboard_token: Option<String>,
    pub allow_no_auth: bool,
    pub registry_url: String,
    pub monitoring_url: String,
    pub control_url: String,
    pub registry_schema: String,
    pub monitoring_schema: String,
    pub control_schema: String,
    pub stale_after_seconds: i64,
    pub accounts: Vec<Account>,
    pub token_accounts: Vec<TokenAccount>,
}

impl Config {
    pub fn load() -> Self {
        load_env_files();
        let allow_no_auth = env::args().any(|a| a == "--allow-no-auth");
        let host = arg_value("--host").unwrap_or_else(|| "127.0.0.1".into());
        let port = arg_value("--port")
            .and_then(|v| v.parse().ok())
            .unwrap_or(8099);
        let static_dir = arg_value("--static-dir")
            .or_else(|| env::var("DASHBOARD_STATIC_DIR").ok())
            .unwrap_or_else(|| default_static_dir());
        let dashboard_user = env::var("DASHBOARD_USER").unwrap_or_else(|_| "admin".into());
        let dashboard_pass_hash = env::var("DASHBOARD_PASS_HASH").unwrap_or_default();
        let dashboard_token = env::var("DASHBOARD_TOKEN").ok().filter(|v| !v.is_empty());
        let registry_url = db_url("NEON_REGISTRY_DATABASE_URL");
        let monitoring_url = db_url("NEON_MONITORING_DATABASE_URL");
        let control_url = db_url("NEON_LEASE_DATABASE_URL");
        let mut accounts = parse_accounts(&env::var("DASHBOARD_ACCOUNTS").unwrap_or_default());
        if accounts.is_empty() && !dashboard_user.is_empty() && !dashboard_pass_hash.is_empty() {
            accounts.push(Account { username: dashboard_user.clone(), pass_hash: dashboard_pass_hash.clone(), role: "admin".into() });
        }
        let mut token_accounts = parse_token_accounts(&env::var("DASHBOARD_TOKENS").unwrap_or_default());
        if token_accounts.is_empty() {
            if let Some(tok) = dashboard_token.clone() {
                token_accounts.push(TokenAccount { token: tok, role: "admin".into() });
            }
        }
        let cfg = Self {
            host,
            port,
            static_dir,
            dashboard_user,
            dashboard_pass_hash,
            dashboard_token,
            allow_no_auth,
            registry_url,
            monitoring_url,
            control_url,
            registry_schema: env::var("INFRA_REGISTRY_SCHEMA").unwrap_or_else(|_| "infra_registry".into()),
            monitoring_schema: env::var("INFRA_MONITORING_SCHEMA").unwrap_or_else(|_| "infra_monitoring".into()),
            control_schema: "infra_control".into(),
            stale_after_seconds: 900,
            accounts,
            token_accounts,
        };
        if !cfg.allow_no_auth && !cfg.login_enabled() && cfg.dashboard_token.is_none() {
            eprintln!("dashboard: no auth configured; refusing to start. Set DASHBOARD_USER + DASHBOARD_PASS_HASH (or legacy DASHBOARD_TOKEN), or pass --allow-no-auth for a loopback-only preview.");
            std::process::exit(2);
        }
        cfg
    }

    pub fn login_enabled(&self) -> bool {
        !self.accounts.is_empty()
    }
}

fn default_static_dir() -> String {
    let next = "dashboard-next/out";
    let legacy = "dashboard/dist";
    if Path::new(next).join("index.html").exists() { next.into() } else { legacy.into() }
}

fn arg_value(flag: &str) -> Option<String> {
    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        if arg == flag { return args.next(); }
        if let Some(v) = arg.strip_prefix(&(flag.to_owned() + "=")) { return Some(v.to_owned()); }
    }
    None
}

fn db_url(var: &str) -> String {
    env::var(var).unwrap_or_default()
}

fn parse_accounts(raw: &str) -> Vec<Account> {
    let mut out = Vec::new();
    for item in raw.split(';').flat_map(|v| v.split('\n')) {
        let item = item.trim();
        if item.is_empty() { continue; }
        let parts: Vec<&str> = item.rsplitn(2, ':').collect();
        if parts.len() != 2 { continue; }
        let role = parts[0].trim().to_ascii_lowercase();
        let left = parts[1];
        if let Some((username, pass_hash)) = left.split_once(':') {
            let role = match role.as_str() { "admin"|"operator"|"viewer" => role, _ => continue };
            out.push(Account { username: username.trim().to_string(), pass_hash: pass_hash.trim().to_string(), role });
        }
    }
    out
}

fn parse_token_accounts(raw: &str) -> Vec<TokenAccount> {
    let mut out = Vec::new();
    for item in raw.split(',').flat_map(|v| v.split(';')).flat_map(|v| v.split('\n')) {
        let item = item.trim();
        if item.is_empty() { continue; }
        if let Some((token, role)) = item.rsplit_once(':') {
            let role = role.trim().to_ascii_lowercase();
            let role = match role.as_str() { "admin"|"operator"|"viewer" => role, _ => continue };
            let token = token.trim().to_string();
            if !token.is_empty() { out.push(TokenAccount { token, role }); }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_account_roles() {
        let accounts = parse_accounts("admin:$2b$hash:admin;ops:abcdef:operator;viewer:012345:viewer;bad:hash:root");
        assert_eq!(accounts.len(), 3);
        assert_eq!(accounts[0].username, "admin");
        assert_eq!(accounts[0].role, "admin");
        assert_eq!(accounts[1].role, "operator");
        assert_eq!(accounts[2].role, "viewer");
    }

    #[test]
    fn parses_token_roles() {
        let tokens = parse_token_accounts("token-admin:admin,token-viewer:viewer;token-bad:root");
        assert_eq!(tokens.len(), 2);
        assert_eq!(tokens[0].role, "admin");
        assert_eq!(tokens[1].role, "viewer");
    }
}

fn load_env_files() {
    for name in ["secrets/neon-registry.env", "secrets/neon-monitoring.env", "secrets/neon-lease.env", "secrets/dashboard.env"] {
        let path = Path::new(name);
        if !path.exists() { continue; }
        if let Ok(text) = fs::read_to_string(path) {
            for raw in text.lines() {
                let line = raw.trim();
                if line.is_empty() || line.starts_with('#') || !line.contains('=') { continue; }
                let (k, v) = line.split_once('=').unwrap();
                let mut key = k.trim().to_string();
                if key.starts_with("export ") { key = key["export ".len()..].trim().to_string(); }
                let mut value = v.trim().to_string();
                if (value.starts_with('"') && value.ends_with('"')) || (value.starts_with('\'') && value.ends_with('\'')) {
                    value = value[1..value.len()-1].to_string();
                }
                if env::var(&key).is_err() { env::set_var(&key, value); }
            }
        }
    }
}
