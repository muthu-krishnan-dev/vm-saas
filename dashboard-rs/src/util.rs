use chrono::{DateTime, Utc};
use std::collections::BTreeMap;

pub fn iso(dt: Option<DateTime<Utc>>) -> Option<String> {
    dt.map(|v| v.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
}

pub fn now() -> DateTime<Utc> { Utc::now() }

pub fn clamp_limit(raw: Option<String>, default: i64, max: i64) -> i64 {
    raw.and_then(|v| v.parse::<i64>().ok()).unwrap_or(default).clamp(1, max)
}
pub fn parse_offset(raw: Option<String>) -> i64 {
    raw.and_then(|v| v.parse::<i64>().ok()).unwrap_or(0).max(0)
}

pub fn json_object(value: Option<serde_json::Value>) -> serde_json::Map<String, serde_json::Value> {
    match value {
        Some(serde_json::Value::Object(m)) => m,
        _ => serde_json::Map::new(),
    }
}

pub fn json_array(value: Option<serde_json::Value>) -> Vec<serde_json::Value> {
    match value {
        Some(serde_json::Value::Array(v)) => v,
        _ => vec![],
    }
}

pub fn labels_to_map(pairs: Vec<(String,String)>) -> BTreeMap<String,String> {
    pairs.into_iter().collect()
}

pub fn normalize_ts_host(host: &str) -> Vec<String> {
    let h = host.trim().to_string();
    if h.is_empty() { return vec![]; }
    let mut out = vec![h.clone()];
    let no_prefix = h.strip_prefix("instabox-").unwrap_or(&h).to_string();
    if no_prefix != h { out.push(no_prefix); }
    out
}
