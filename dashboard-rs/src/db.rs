use std::{collections::HashMap, path::Path, process::Command};

use native_tls::TlsConnector;
use postgres_native_tls::MakeTlsConnector;
use serde_json::Value;
use tokio_postgres::{Client, Row};

use crate::{
    config::Config,
    models::{health_row, node_row, HealthRow, NodeRow},
};

pub struct Db {
    registry_dsn: String,
    monitoring_dsn: String,
    control_dsn: String,
    pub registry_schema: String,
    pub monitoring_schema: String,
    pub control_schema: String,
}

impl Db {
    pub async fn connect(cfg: &Config) -> Result<Self, String> {
        // Validate DSNs parse early.
        let _: tokio_postgres::Config = cfg.registry_url.parse().map_err(|e| format!("invalid registry db dsn: {e}"))?;
        let _: tokio_postgres::Config = cfg.monitoring_url.parse().map_err(|e| format!("invalid monitoring db dsn: {e}"))?;
        let _: tokio_postgres::Config = cfg.control_url.parse().map_err(|e| format!("invalid control db dsn: {e}"))?;
        Ok(Self {
            registry_dsn: cfg.registry_url.clone(),
            monitoring_dsn: cfg.monitoring_url.clone(),
            control_dsn: cfg.control_url.clone(),
            registry_schema: cfg.registry_schema.clone(),
            monitoring_schema: cfg.monitoring_schema.clone(),
            control_schema: cfg.control_schema.clone(),
        })
    }

    async fn connect_one(dsn: &str, name: &str) -> Result<Client, String> {
        let tls = TlsConnector::builder().build().map_err(|e| format!("{name} tls init failed: {e}"))?;
        let connector = MakeTlsConnector::new(tls);
        let (client, connection) = tokio_postgres::connect(dsn, connector).await.map_err(|e| {
            eprintln!("dashboard: {name} db connect error: {e:?}");
            format!("{name} db unavailable: {e}")
        })?;
        let name_owned = name.to_string();
        tokio::spawn(async move { if let Err(e) = connection.await { eprintln!("dashboard: {name_owned} db connection error: {e:?}"); } });
        Ok(client)
    }
    async fn registry(&self) -> Result<Client, String> { Self::connect_one(&self.registry_dsn, "registry").await }
    async fn monitoring(&self) -> Result<Client, String> { Self::connect_one(&self.monitoring_dsn, "monitoring").await }
    async fn control(&self) -> Result<Client, String> { Self::connect_one(&self.control_dsn, "control").await }

    pub async fn nodes(&self) -> Result<Vec<NodeRow>, String> {
        let client = self.registry().await?;
        let sql = format!(
            "SELECT node_id, display_name, NULL::text as role, desired_lifecycle_state::text as desired_state, lifecycle_state::text as actual_state, enabled, NULL::text as tailscale_name, NULL::text as public_host, NULL::int as ssh_port, NULL::text as os, NULL::text as arch, cpu_cores, memory_mb, COALESCE(root_disk_gb,0)::int as disk_gb, '[]'::jsonb as tags, metadata, created_at, updated_at, NULL::timestamptz as last_seen_at \
             FROM {}.infrastructure_nodes WHERE deleted_at IS NULL ORDER BY node_id",
            self.registry_schema
        );
        let rows = client.query(&sql, &[]).await.map_err(db_err)?;
        Ok(rows.into_iter().map(node_row).collect())
    }

    pub async fn node_by_id(&self, node_id: &str) -> Result<Option<NodeRow>, String> {
        let client = self.registry().await?;
        let sql = format!(
            "SELECT node_id, display_name, NULL::text as role, desired_lifecycle_state::text as desired_state, lifecycle_state::text as actual_state, enabled, NULL::text as tailscale_name, NULL::text as public_host, NULL::int as ssh_port, NULL::text as os, NULL::text as arch, cpu_cores, memory_mb, COALESCE(root_disk_gb,0)::int as disk_gb, '[]'::jsonb as tags, metadata, created_at, updated_at, NULL::timestamptz as last_seen_at \
             FROM {}.infrastructure_nodes WHERE node_id = $1 AND deleted_at IS NULL",
            self.registry_schema
        );
        let row = client.query_opt(&sql, &[&node_id]).await.map_err(db_err)?;
        Ok(row.map(node_row))
    }

    pub async fn latest_health(&self) -> Result<HashMap<String, HealthRow>, String> {
        let client = self.monitoring().await?;
        let sql = format!(
            "SELECT node_id, health_state, provider_state, ssh_state, runtime_state, lifecycle_state, failure_category, failure_detail, source, consecutive_failures, consecutive_timeouts, metrics, observed_at, last_success_at \
             FROM {}.node_health_latest",
            self.monitoring_schema
        );
        let rows = client.query(&sql, &[]).await.map_err(db_err)?;
        Ok(rows.into_iter().map(|r| { let row = health_row(r); (row.node_id.clone(), row) }).collect())
    }

    pub async fn observations(&self, node_id: &str, limit: i64) -> Result<Vec<HealthRow>, String> {
        let client = self.monitoring().await?;
        let sql = format!(
            "SELECT node_id, health_state, provider_state, ssh_state, runtime_state, ''::text as lifecycle_state, failure_category, failure_detail, source, 0::int as consecutive_failures, 0::int as consecutive_timeouts, metrics, observed_at, NULL::timestamptz as last_success_at \
             FROM {}.health_observations WHERE node_id = $1 ORDER BY observed_at DESC LIMIT $2",
            self.monitoring_schema
        );
        let rows = client.query(&sql, &[&node_id, &limit]).await.map_err(db_err)?;
        Ok(rows.into_iter().map(health_row).collect())
    }

    pub async fn observations_for_nodes(&self, node_id: Option<&str>, limit_per_node: i64) -> Result<Vec<HealthRow>, String> {
        let client = self.monitoring().await?;
        if let Some(node_id) = node_id {
            return self.observations(node_id, limit_per_node).await;
        }
        let sql = format!(
            "SELECT node_id, health_state, provider_state, ssh_state, runtime_state, ''::text as lifecycle_state, failure_category, failure_detail, source, 0::int as consecutive_failures, 0::int as consecutive_timeouts, metrics, observed_at, NULL::timestamptz as last_success_at \
             FROM (SELECT *, row_number() OVER (PARTITION BY node_id ORDER BY observed_at DESC) rn FROM {}.health_observations) t \
             WHERE rn <= $1 ORDER BY observed_at DESC",
            self.monitoring_schema
        );
        let rows = client.query(&sql, &[&limit_per_node]).await.map_err(db_err)?;
        Ok(rows.into_iter().map(health_row).collect())
    }

    pub async fn leadership_lease(&self, scope: &str) -> Result<Option<Row>, String> {
        let client = self.control().await?;
        let sql = format!("SELECT scope, job_id, runner_id, lease_owner AS owner, generation, acquired_at, renewed_at, expires_at, state, last_error FROM {}.execution_leases WHERE scope = $1", self.control_schema);
        client.query_opt(&sql, &[&scope]).await.map_err(db_err)
    }

    pub async fn rotation_state(&self) -> Result<Option<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT state, current_controller, next_candidate, next_handover_at, leadership_generation, last_candidate, last_candidate_failed_at, min_interval_seconds, max_interval_seconds, wake_policy, updated_at FROM {}.rotation_state WHERE id = 1",
            self.control_schema
        );
        client.query_opt(&sql, &[]).await.map_err(db_err)
    }

    pub async fn rotation_history(&self, limit: i64, offset: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT id, occurred_at, from_controller, to_candidate, outcome, leadership_generation_before, leadership_generation_after, wake_attempted, detail FROM {}.rotation_handover_history ORDER BY occurred_at DESC LIMIT $1 OFFSET $2",
            self.control_schema
        );
        client.query(&sql, &[&limit, &offset]).await.map_err(db_err)
    }

    pub async fn control_snapshot(&self, history_limit: i64) -> Result<Value, String> {
        let client = self.control().await?;
        let sql = format!(
            "WITH lease AS (
                SELECT row_to_json(t) j FROM (
                    SELECT scope, job_id, runner_id, lease_owner AS owner, generation, acquired_at, renewed_at, expires_at, state, last_error
                    FROM {}.execution_leases WHERE scope = 'controller'
                ) t
            ), rot AS (
                SELECT row_to_json(t) j FROM (
                    SELECT state, current_controller, next_candidate, next_handover_at, leadership_generation, last_candidate, last_candidate_failed_at, min_interval_seconds, max_interval_seconds, wake_policy, updated_at
                    FROM {}.rotation_state WHERE id = 1
                ) t
            ), hist AS (
                SELECT COALESCE(json_agg(row_to_json(t) ORDER BY t.occurred_at DESC), '[]'::json) j FROM (
                    SELECT id, occurred_at, from_controller, to_candidate, outcome, leadership_generation_before, leadership_generation_after, wake_attempted, detail
                    FROM {}.rotation_handover_history ORDER BY occurred_at DESC LIMIT $1
                ) t
            )
            SELECT (SELECT j FROM lease) AS lease, (SELECT j FROM rot) AS rotation, (SELECT j FROM hist) AS history",
            self.control_schema, self.control_schema, self.control_schema
        );
        let row = client.query_one(&sql, &[&history_limit]).await.map_err(db_err)?;
        let lease: Value = row.try_get("lease").unwrap_or(Value::Null);
        let rotation: Value = row.try_get("rotation").unwrap_or(Value::Null);
        let history: Value = row.try_get("history").unwrap_or_else(|_| Value::Array(vec![]));
        Ok(serde_json::json!({"lease": lease, "rotation": rotation, "history": history}))
    }

    pub async fn recovery_snapshot(&self, limit: i64) -> Result<Value, String> {
        let client = self.control().await?;
        let sql = format!(
            "WITH counts AS (
                SELECT COALESCE(json_object_agg(status, count), '{{}}'::json) j FROM (
                    SELECT status, count(*)::bigint AS count FROM {}.recovery_jobs GROUP BY status
                ) s
            ), jobs AS (
                SELECT COALESCE(json_agg(row_to_json(t) ORDER BY t.updated_at DESC), '[]'::json) j FROM (
                    SELECT id, subject_kind, subject_id, failure_category, requested_action, status, controller_generation, claimed_by, claimed_at, attempt_count, next_retry_at, last_error, result, created_at, updated_at
                    FROM {}.recovery_jobs ORDER BY updated_at DESC LIMIT $1
                ) t
            )
            SELECT (SELECT j FROM counts) AS counts, (SELECT j FROM jobs) AS jobs",
            self.control_schema, self.control_schema
        );
        let row = client.query_one(&sql, &[&limit]).await.map_err(db_err)?;
        let counts: Value = row.try_get("counts").unwrap_or_else(|_| serde_json::json!({}));
        let jobs: Value = row.try_get("jobs").unwrap_or_else(|_| Value::Array(vec![]));
        Ok(serde_json::json!({"counts": counts, "jobs": jobs}))
    }

    pub async fn monitoring_events(&self, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.monitoring().await?;
        let sql = format!(
            "SELECT node_id, previous_health, new_health, failure_category, occurred_at FROM {}.health_state_events ORDER BY occurred_at DESC LIMIT $1",
            self.monitoring_schema
        );
        client.query(&sql, &[&limit]).await.map_err(db_err)
    }

    pub async fn recovery_counts(&self) -> Result<Value, String> {
        let client = self.control().await?;
        let sql = format!("SELECT status, count(*)::bigint AS count FROM {}.recovery_jobs GROUP BY status", self.control_schema);
        let rows = client.query(&sql, &[]).await.map_err(db_err)?;
        let mut counts = serde_json::Map::new();
        for r in rows {
            let status: String = r.try_get("status").unwrap_or_default();
            let count: i64 = r.try_get("count").unwrap_or(0);
            counts.insert(status, Value::Number(count.into()));
        }
        Ok(Value::Object(counts))
    }

    pub async fn recovery_jobs(&self, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT id, subject_kind, subject_id, failure_category, requested_action, status, controller_generation, claimed_by, claimed_at, attempt_count, next_retry_at, last_error, result, created_at, updated_at FROM {}.recovery_jobs ORDER BY updated_at DESC LIMIT $1",
            self.control_schema
        );
        client.query(&sql, &[&limit]).await.map_err(db_err)
    }
}

fn db_err<E: std::fmt::Debug + std::fmt::Display>(e: E) -> String {
    let msg = format!("db error: {e} | debug: {e:?}");
    eprintln!("dashboard: query {msg}");
    msg
}

#[derive(Clone, Debug)]
pub struct TsPeer {
    pub online: bool,
    pub ips: Vec<String>,
    pub last_seen: Option<String>,
}

pub fn local_tailscale_status() -> HashMap<String, TsPeer> {
    let candidates = ["/usr/bin/tailscale", "/usr/local/bin/tailscale", "tailscale"];
    let mut out: Option<std::process::Output> = None;
    for bin in candidates {
        if bin.contains('/') && !Path::new(bin).exists() { continue; }
        let result = Command::new(bin)
            .args(["status", "--json"])
            .env("TAILSCALE_SOCKET", "/run/tailscale/tailscaled.sock")
            .stdin(std::process::Stdio::null())
            .output();
        if let Ok(o) = result { if o.status.success() { out = Some(o); break; } }
    }
    let Some(out) = out else { return HashMap::new(); };
    let value: Value = match serde_json::from_slice(&out.stdout) { Ok(v) => v, Err(_) => return HashMap::new() };
    let mut peers = HashMap::new();
    let mut entries = Vec::new();
    if let Some(self_node) = value.get("Self") { entries.push(self_node.clone()); }
    if let Some(peer_obj) = value.get("Peer").and_then(|v| v.as_object()) {
        for p in peer_obj.values() { entries.push(p.clone()); }
    }
    for peer in entries {
        let host = peer.get("HostName").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();
        if host.is_empty() { continue; }
        let rec = TsPeer {
            online: peer.get("Online").and_then(|v| v.as_bool()).unwrap_or(false),
            ips: peer.get("TailscaleIPs").and_then(|v| v.as_array()).map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect()).unwrap_or_default(),
            last_seen: peer.get("LastSeen").and_then(|v| v.as_str()).map(|s| s.to_string()),
        };
        let no_prefix = host.strip_prefix("instabox-").unwrap_or(&host).to_string();
        peers.insert(host.clone(), rec.clone());
        peers.entry(no_prefix).or_insert(rec);
    }
    peers
}
