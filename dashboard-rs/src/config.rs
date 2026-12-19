use std::{env, fs, path::Path};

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
        };
        if !cfg.allow_no_auth && !cfg.login_enabled() && cfg.dashboard_token.is_none() {
            eprintln!("dashboard: no auth configured; refusing to start. Set DASHBOARD_USER + DASHBOARD_PASS_HASH (or legacy DASHBOARD_TOKEN), or pass --allow-no-auth for a loopback-only preview.");
            std::process::exit(2);
        }
        cfg
    }

    pub fn login_enabled(&self) -> bool {
        !self.dashboard_user.is_empty() && !self.dashboard_pass_hash.is_empty()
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
