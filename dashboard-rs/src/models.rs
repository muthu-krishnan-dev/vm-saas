use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio_postgres::Row;

#[derive(Debug, Clone, Serialize)]
pub struct NodePublic {
    pub node_id: String,
    pub display_name: Option<String>,
    pub instabox_name: Option<String>,
    pub instabox_id: Option<String>,
    pub lifecycle_state: Option<String>,
    pub enabled: bool,
    pub scheduling_eligible: bool,
    pub maintenance_mode: bool,
    pub controller_eligible: bool,
    pub runtime: Option<String>,
    pub labels: Vec<String>,
    pub resources: Value,
}

#[derive(Debug, Clone)]
pub struct NodeRow {
    pub node_id: String,
    pub display_name: Option<String>,
    pub role: String,
    pub desired_state: Option<String>,
    pub actual_state: Option<String>,
    pub enabled: bool,
    pub tailscale_name: Option<String>,
    pub public_host: Option<String>,
    pub ssh_port: Option<i32>,
    pub os: Option<String>,
    pub arch: Option<String>,
    pub cpu_cores: Option<i32>,
    pub memory_mb: Option<i64>,
    pub disk_gb: Option<i64>,
    pub tags: Value,
    pub metadata: Value,
    pub created_at: Option<DateTime<Utc>>,
    pub updated_at: Option<DateTime<Utc>>,
    pub last_seen_at: Option<DateTime<Utc>>,
}

impl NodeRow {
    pub fn public(&self) -> NodePublic {
        let instabox_name = self.metadata.get("instabox_name").and_then(|v| v.as_str()).map(|s| s.to_string());
        let instabox_id = self.metadata.get("instabox_id").and_then(|v| v.as_str()).map(|s| s.to_string());
        let labels = self.tags.as_array().map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect()).unwrap_or_default();
        let lifecycle = self.actual_state.clone().or(self.desired_state.clone());
        NodePublic {
            node_id: self.node_id.clone(),
            display_name: self.display_name.clone(),
            instabox_name,
            instabox_id,
            lifecycle_state: lifecycle,
            enabled: self.enabled,
            scheduling_eligible: self.enabled,
            maintenance_mode: self.desired_state.as_deref() == Some("disabled"),
            controller_eligible: self.role == "controller",
            runtime: Some("docker".to_string()),
            labels,
            resources: serde_json::json!({
                "cpuCores": self.cpu_cores,
                "memoryMb": self.memory_mb,
                "diskGb": self.disk_gb,
            }),
        }
    }
}

pub fn node_row(r: Row) -> NodeRow {
    NodeRow {
        node_id: r.try_get("node_id").unwrap_or_default(),
        display_name: r.try_get("display_name").ok(),
        role: r.try_get::<_, String>("role").unwrap_or_else(|_| "worker".into()),
        desired_state: r.try_get("desired_state").ok(),
        actual_state: r.try_get("actual_state").ok(),
        enabled: r.try_get("enabled").unwrap_or(false),
        tailscale_name: r.try_get("tailscale_name").ok(),
        public_host: r.try_get("public_host").ok(),
        ssh_port: r.try_get("ssh_port").ok(),
        os: r.try_get("os").ok(),
        arch: r.try_get("arch").ok(),
        cpu_cores: r.try_get("cpu_cores").ok(),
        memory_mb: r.try_get("memory_mb").ok(),
        disk_gb: r.try_get("disk_gb").ok(),
        tags: r.try_get("tags").unwrap_or_else(|_| serde_json::json!([])),
        metadata: r.try_get("metadata").unwrap_or_else(|_| serde_json::json!({})),
        created_at: r.try_get("created_at").ok(),
        updated_at: r.try_get("updated_at").ok(),
        last_seen_at: r.try_get("last_seen_at").ok(),
    }
}

#[derive(Debug, Clone)]
pub struct HealthRow {
    pub node_id: String,
    pub health_state: Option<String>,
    pub provider_state: Option<String>,
    pub ssh_state: Option<String>,
    pub runtime_state: Option<String>,
    pub lifecycle_state: Option<String>,
    pub failure_category: Option<String>,
    pub failure_detail: Option<String>,
    pub source: Option<String>,
    pub consecutive_failures: i32,
    pub consecutive_timeouts: i32,
    pub metrics: Value,
    pub observed_at: Option<DateTime<Utc>>,
    pub last_success_at: Option<DateTime<Utc>>,
}

pub fn health_row(r: Row) -> HealthRow {
    HealthRow {
        node_id: r.try_get("node_id").unwrap_or_default(),
        health_state: r.try_get("health_state").ok(),
        provider_state: r.try_get("provider_state").ok(),
        ssh_state: r.try_get("ssh_state").ok(),
        runtime_state: r.try_get("runtime_state").ok(),
        lifecycle_state: r.try_get("lifecycle_state").ok(),
        failure_category: r.try_get("failure_category").ok(),
        failure_detail: r.try_get("failure_detail").ok(),
        source: r.try_get("source").ok(),
        consecutive_failures: r.try_get("consecutive_failures").unwrap_or(0),
        consecutive_timeouts: r.try_get("consecutive_timeouts").unwrap_or(0),
        metrics: r.try_get("metrics").unwrap_or_else(|_| serde_json::json!({})),
        observed_at: r.try_get("observed_at").ok(),
        last_success_at: r.try_get("last_success_at").ok(),
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct NodeView {
    #[serde(flatten)]
    pub base: NodePublic,
    pub role: String,
    pub health_state: Option<String>,
    pub provider_state: Option<String>,
    pub ssh_state: Option<String>,
    pub runtime_state: Option<String>,
    pub failure_category: Option<String>,
    pub failure_detail: Option<String>,
    pub consecutive_failures: Option<i32>,
    pub evidence: String,
    pub stale: bool,
    pub evidence_age_seconds: Option<i64>,
    pub observed_at: Option<String>,
    pub last_success_at: Option<String>,
    pub tailscale_ip: Option<String>,
    pub tailscale_online: Option<bool>,
    pub memory_used_pct: Option<f64>,
    pub load1: Option<f64>,
    pub root_use_pct: Option<f64>,
    pub docker_server_version: Option<String>,
    pub container_count: Option<i64>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct LoginRequest {
    pub username: Option<String>,
    pub password: Option<String>,
}
