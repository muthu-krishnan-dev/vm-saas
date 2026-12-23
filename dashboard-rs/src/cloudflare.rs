use std::io::Write;
use std::process::{Command, Stdio};

use serde_json::{json, Value};

fn helper_path(name: &str) -> String {
    let mut roots: Vec<String> = Vec::new();
    if let Ok(dir) = std::env::var("DASHBOARD_ROOT") {
        roots.push(dir);
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent().and_then(|p| p.parent()).and_then(|p| p.parent()).and_then(|p| p.parent()) {
            roots.push(dir.to_string_lossy().to_string());
        }
    }
    roots.push(env!("CARGO_MANIFEST_DIR").to_string());
    roots.push("/data/home/fleetmon/dashboard/dashboard-rs".to_string());
    roots.push("/data/home/infra-management/dashboard-rs".to_string());
    for root in roots {
        let base = root.trim_end_matches('/');
        for candidate in [format!("{}/scripts/{}", base, name), format!("{}/../scripts/{}", base, name)] {
            if std::path::Path::new(&candidate).exists() {
                return candidate;
            }
        }
    }
    format!("/data/home/fleetmon/dashboard/scripts/{}", name)
}

fn run_helper(script: &str, action: &str, payload: &Value) -> Result<Value, String> {
    let mut child = Command::new("python3")
        .arg(script)
        .arg(action)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("failed to launch helper: {e}"))?;
    if let Some(mut stdin) = child.stdin.take() {
        let body = serde_json::to_string(payload).map_err(|e| format!("serialize: {e}"))?;
        stdin.write_all(body.as_bytes()).map_err(|e| format!("write stdin: {e}"))?;
    }
    let output = child.wait_with_output().map_err(|e| format!("helper wait: {e}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if stdout.is_empty() {
        return Err("cloudflare helper returned no output".to_string());
    }
    let value: Value = serde_json::from_str(&stdout)
        .map_err(|_| "cloudflare helper returned invalid JSON".to_string())?;
    if value.get("ok") == Some(&Value::Bool(false)) || !output.status.success() {
        let err = value.get("error").and_then(|v| v.as_str()).unwrap_or("cloudflare helper failed");
        return Err(err.to_string());
    }
    Ok(value)
}

fn run_platform(action: &str, payload: &Value) -> Result<Value, String> {
    run_helper(&helper_path("app_cloudflare.py"), action, payload)
}

fn run_cf(action: &str, payload: &Value) -> Result<Value, String> {
    run_helper(&helper_path("cloudflare_api.py"), action, payload)
}

pub fn connection_status() -> Result<Value, String> {
    run_platform("status", &json!({}))
}

pub fn connect(token: &str, account_info: Option<&Value>, default_zone_id: Option<&str>) -> Result<Value, String> {
    let verify = run_cf("verify", &json!({"token": token}))?;
    let account = verify.get("result").cloned().unwrap_or_else(|| verify.clone());
    let zones = run_cf("zones", &json!({"token": token}))?;
    let zones_list = zones.get("zones").cloned().unwrap_or_else(|| json!([]));
    let mut payload = json!({"token": token, "accountInfo": account});
    if let Some(z) = default_zone_id {
        payload["defaultZoneId"] = Value::String(z.to_string());
    } else if let Some(first) = zones_list.as_array().and_then(|a| a.first()) {
        if let Some(id) = first.get("id").and_then(|v| v.as_str()) {
            payload["defaultZoneId"] = Value::String(id.to_string());
        }
    }
    if let Some(info) = account_info {
        payload["accountInfo"] = info.clone();
    }
    let saved = run_platform("connect", &payload)?;
    Ok(json!({"status": saved, "zones": zones_list}))
}

pub fn list_zones() -> Result<Value, String> {
    let status = connection_status()?;
    if status.get("configured") != Some(&Value::Bool(true)) {
        return Err("Cloudflare is not connected".to_string());
    }
    run_platform("zones", &json!({}))
}

pub fn disconnect() -> Result<Value, String> {
    run_platform("disconnect", &json!({}))
}

pub fn set_platform_domain(domain: &str) -> Result<Value, String> {
    run_platform("platform-domain", &json!({"domain": domain}))
}

pub fn set_default_zone(zone_id: &str) -> Result<Value, String> {
    run_platform("default-zone", &json!({"zoneId": zone_id}))
}

pub fn set_dns_target(target: &str) -> Result<Value, String> {
    run_platform("dns-target", &json!({"target": target}))
}

pub fn ensure_record(zone_id: &str, hostname: &str, target: &str, proxied: bool) -> Result<Value, String> {
    run_platform("ensure-record", &json!({
        "zoneId": zone_id,
        "hostname": hostname,
        "target": target,
        "proxied": proxied,
    }))
}

pub fn delete_record(zone_id: &str, record_id: Option<&str>, hostname: Option<&str>) -> Result<Value, String> {
    run_platform("delete-record", &json!({
        "zoneId": zone_id,
        "recordId": record_id,
        "hostname": hostname,
    }))
}
