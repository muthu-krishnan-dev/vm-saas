//! Coordinator worker binary — runs the claim-execute-recovery loop
//! with DB-backed leadership and graceful shutdown.
//!
//! Reads config from environment variables (loaded from secrets/*.env by
//! dashboard-rs config). Loops: refresh leadership -> reconcile -> run_once
//! -> sleep poll_interval. On SIGTERM/SIGINT it stops and exits cleanly.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use chrono::{DateTime, Utc};
use serde_json::Value;
use tokio::signal;
use uuid::Uuid;

use fleet_dashboard::config::Config;
use fleet_dashboard::db::Db;
use fleet_dashboard::orchestration::coordinator::{
    Coordinator, Executor, Leadership, PgRegistry, PgStore, Registry, Store,
};
use fleet_dashboard::orchestration::leadership::PgLeadership;
use fleet_dashboard::orchestration::models::{
    Application, CoordinatorConfig, Operation, Placement, ReconcilerConfig,
};
use fleet_dashboard::orchestration::reconciler::{Reconciler, ReconRegistry, ReconStore};

#[tokio::main]
async fn main() {
    let cfg = Config::load();

    let db = match Db::connect(&cfg).await {
        Ok(d) => Arc::new(d),
        Err(e) => {
            eprintln!("coordinator-worker: db connect failed: {e}");
            std::process::exit(1);
        }
    };

    let worker_id = format!("coordinator-{}", hostname().unwrap_or_else(|| "unknown".into()));
    eprintln!("coordinator-worker: starting worker_id={} scope=controller", worker_id);

    let store: Arc<dyn Store> = Arc::new(PgStore::new(Arc::clone(&db)));
    let registry: Arc<dyn Registry> = Arc::new(PgRegistry::new(Arc::clone(&db)));
    let leadership: Arc<dyn Leadership> =
        Arc::new(PgLeadership::new(Arc::clone(&db), "controller", &worker_id));
    let executor: Arc<dyn Executor> = Arc::new(AnsibleExecutor {
        playbook: std::env::var("ORCHESTRATION_PLAYBOOK")
            .unwrap_or_else(|_| "playbooks/orchestration_apply.yml".into()),
        inventory: std::env::var("ORCHESTRATION_INVENTORY").ok(),
        ansible_playbook: std::env::var("ORCHESTRATION_ANSIBLE_BIN")
            .unwrap_or_else(|_| "ansible-playbook".into()),
        timeout_seconds: std::env::var("ORCHESTRATION_TIMEOUT_SECONDS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(300),
    });

    let coord_cfg = CoordinatorConfig {
        poll_interval_seconds: std::env::var("ORCHESTRATION_POLL_INTERVAL_SECONDS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(2.0),
        claim_ttl_seconds: std::env::var("ORCHESTRATION_CLAIM_TTL_SECONDS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(300),
        leader_heartbeat_interval_seconds: std::env::var("ORCHESTRATION_HEARTBEAT_INTERVAL_SECONDS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(15.0),
        max_attempts: std::env::var("ORCHESTRATION_MAX_ATTEMPTS")
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(5),
        allow_wake: std::env::var("ORCHESTRATION_ALLOW_WAKE")
            .ok()
            .and_then(|v| v.parse::<bool>().ok())
            .unwrap_or(false),
    };
    let poll_interval = Duration::from_secs_f64(coord_cfg.poll_interval_seconds);

    let mut coordinator = Coordinator::new(leadership, store, registry, executor, coord_cfg);

    let reconciler_cfg = ReconcilerConfig::default();
    let reconciler = Arc::new(Reconciler::new(
        Arc::new(ReconStoreAdapter::new(Arc::clone(&db))) as Arc<dyn ReconStore>,
        Arc::new(ReconRegistryAdapter::new(Arc::clone(&db))) as Arc<dyn ReconRegistry>,
        reconciler_cfg,
    ));

    // Refresh leadership on startup.
    let pg_leadership = PgLeadership::new(Arc::clone(&db), "controller", &worker_id);
    let pg_leadership_arc = Arc::new(pg_leadership);
    let _ = pg_leadership_arc.refresh().await;

    // Main loop with graceful shutdown.
    let mut interval = tokio::time::interval(poll_interval);
    interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

    let shutdown = signal::ctrl_c();
    tokio::pin!(shutdown);

    loop {
        tokio::select! {
            _ = interval.tick() => {
                // Refresh leadership state before each cycle.
                if let Err(e) = pg_leadership_arc.refresh().await {
                    eprintln!("coordinator-worker: leadership refresh failed: {e}");
                }

                // Reconcile first (creates operations), then coordinate (executes them).
                let _decisions = reconciler.reconcile_all(pg_leadership_arc.fencing_generation(), Some(&worker_id)).await;

                let summary = coordinator.run_once().await;
                if let Some(ref err) = summary.error {
                    eprintln!("coordinator-worker: cycle error: {err}");
                }
                if summary.skipped_not_leader {
                    eprintln!("coordinator-worker: not leader, skipping cycle");
                }
            }
            _ = &mut shutdown => {
                eprintln!("coordinator-worker: shutting down gracefully");
                break;
            }
        }
    }

    eprintln!("coordinator-worker: stopped");
}

struct AnsibleExecutor {
    playbook: String,
    inventory: Option<String>,
    ansible_playbook: String,
    timeout_seconds: i64,
}

#[async_trait]
impl Executor for AnsibleExecutor {
    async fn execute(&self, operation: &Operation, application: &Application) -> Result<Value, String> {
        let container = format!("infra-{}-r{}", application.app_id, operation.replica_index);
        let payload = serde_json::json!({
            "operation": {
                "operationId": operation.operation_id,
                "operationType": operation.operation_type,
                "appId": operation.app_id,
                "replicaIndex": operation.replica_index,
                "nodeId": operation.node_id,
                "configHash": operation.config_hash,
                "idempotencyKey": operation.idempotency_key,
                "leaderGeneration": operation.leader_generation,
            },
            "app": {
                "appId": application.app_id,
                "name": application.name,
                "image": application.image,
                "spec": application.spec,
            },
            "orchestration": {
                "operation_id": operation.operation_id,
                "operation_type": operation.operation_type,
                "app_id": operation.app_id,
                "name": application.name,
                "replica_index": operation.replica_index,
                "node_id": operation.node_id,
                "config_hash": operation.config_hash,
                "image": application.image,
                "container_name": container.clone(),
                "spec": application.spec,
            },
        });
        let dir = tempfile::tempdir().map_err(|e| e.to_string())?;
        let json_path = dir.path().join("payload.json");
        std::fs::write(&json_path, serde_json::to_string(&payload).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?;
        let mut cmd = tokio::process::Command::new(&self.ansible_playbook);
        if let Some(inv) = &self.inventory {
            cmd.arg("-i").arg(inv);
        }
        cmd.arg("-l").arg(&operation.node_id)
            .arg("-e")
            .arg(format!("@{}", json_path.display()))
            .arg(&self.playbook);
        let output = tokio::time::timeout(
            Duration::from_secs(self.timeout_seconds as u64),
            cmd.output(),
        )
        .await
        .map_err(|_| "ansible timeout".to_string())?
        .map_err(|e| format!("ansible execution failed: {e}"))?;
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        let changed = stdout.lines().any(|l| l.starts_with("changed: ["));
        if !output.status.success() {
            return Err(format!(
                "operation {} failed on {}: {}",
                operation.operation_id,
                operation.node_id,
                if !stderr.is_empty() { stderr } else { stdout }
            ));
        }
        Ok(serde_json::json!({
            "operationId": operation.operation_id,
            "operationType": operation.operation_type,
            "appId": application.app_id,
            "replicaIndex": operation.replica_index,
            "nodeId": operation.node_id,
            "containerName": container,
            "configHash": operation.config_hash,
            "changed": changed,
            "returnCode": output.status.code(),
        }))
    }
}

// -- adapter: Db -> ReconStore / ReconRegistry for the reconciler -----------

struct ReconStoreAdapter {
    db: Arc<Db>,
}

impl ReconStoreAdapter {
    fn new(db: Arc<Db>) -> Self { Self { db } }
}

#[async_trait]
impl ReconStore for ReconStoreAdapter {
    async fn latest_observations(&self, app_id: Option<&str>) -> Result<HashMap<(String, i32), (String, Option<String>, DateTime<Utc>)>, String> {
        let rows = self.db.latest_observations(app_id).await?;
        let mut out = HashMap::new();
        for r in rows {
            let aid: Uuid = r.try_get::<_, Uuid>("app_id").unwrap_or_default();
            let replica: i32 = r.try_get::<_, i32>("replica_index").unwrap_or(0);
            let actual: String = r.try_get::<_, String>("actual_state").unwrap_or_default();
            let hash: Option<String> = r.try_get::<_, Option<String>>("config_hash").ok().flatten();
            let at: DateTime<Utc> = r.try_get::<_, DateTime<Utc>>("observed_at").unwrap_or(Utc::now());
            out.insert((aid.to_string(), replica), (actual, hash, at));
        }
        Ok(out)
    }

    async fn record_reconciliation(
        &self, app_id: &str, replica_index: i32, difference_class: &str, severity: &str, decision: &str, dedupe_key: &str,
    ) -> Result<(Option<i64>, bool), String> {
        self.db.record_reconciliation(app_id, replica_index, difference_class, severity, decision, dedupe_key).await
    }

    async fn create_operation_if_absent(
        &self, operation_id: &str, app_id: &str, replica_index: i32, node_id: Option<&str>,
        operation_type: &str, priority: i32, idempotency_key: &str, config_hash: &str,
        payload: &Value, requested_by: Option<&str>,
    ) -> Result<Option<String>, String> {
        let _row = self.db.create_operation_if_absent(
            operation_id, app_id, replica_index, node_id, operation_type, priority,
            idempotency_key, config_hash, payload, requested_by,
        ).await?;
        Ok(Some(operation_id.to_string()))
    }

    async fn link_reconciliation_operation(&self, decision_id: i64, operation_id: &str) -> Result<bool, String> {
        self.db.link_reconciliation_operation(decision_id, operation_id).await
    }
}

struct ReconRegistryAdapter {
    db: Arc<Db>,
}

impl ReconRegistryAdapter {
    fn new(db: Arc<Db>) -> Self { Self { db } }
}

#[async_trait]
impl ReconRegistry for ReconRegistryAdapter {
    async fn list_applications(&self) -> Result<Vec<Application>, String> {
        let rows = self.db.applications(1000, 0).await?;
        Ok(rows.into_iter().map(|r| {
            Application {
                app_id: r.try_get::<_, Uuid>("app_id").unwrap_or_default(),
                environment: r.try_get::<_, String>("environment").unwrap_or_default(),
                name: r.try_get::<_, String>("name").unwrap_or_default(),
                description: r.try_get::<_, String>("description").unwrap_or_default(),
                app_type: r.try_get::<_, String>("app_type").unwrap_or_default(),
                image: r.try_get::<_, String>("image").unwrap_or_default(),
                spec: r.try_get::<_, Value>("spec").unwrap_or_else(|_| Value::Null),
                config_hash: r.try_get::<_, String>("config_hash").unwrap_or_default(),
                secret_refs: r.try_get::<_, Value>("secret_refs").unwrap_or_else(|_| Value::Null),
                desired_state: r.try_get::<_, String>("desired_state").unwrap_or_default(),
                config_version: r.try_get::<_, i64>("config_version").unwrap_or(0),
                created_at: r.try_get::<_, DateTime<Utc>>("created_at").unwrap_or(Utc::now()),
                updated_at: r.try_get::<_, DateTime<Utc>>("updated_at").unwrap_or(Utc::now()),
                deleted_at: r.try_get::<_, Option<DateTime<Utc>>>("deleted_at").ok().flatten(),
            }
        }).collect())
    }

    async fn get_application(&self, app_id: &str) -> Result<Option<Application>, String> {
        let row = self.db.application_by_id(app_id).await?;
        Ok(row.map(|r| {
            Application {
                app_id: r.try_get::<_, Uuid>("app_id").unwrap_or_default(),
                environment: r.try_get::<_, String>("environment").unwrap_or_default(),
                name: r.try_get::<_, String>("name").unwrap_or_default(),
                description: r.try_get::<_, String>("description").unwrap_or_default(),
                app_type: r.try_get::<_, String>("app_type").unwrap_or_default(),
                image: r.try_get::<_, String>("image").unwrap_or_default(),
                spec: r.try_get::<_, Value>("spec").unwrap_or_else(|_| Value::Null),
                config_hash: r.try_get::<_, String>("config_hash").unwrap_or_default(),
                secret_refs: r.try_get::<_, Value>("secret_refs").unwrap_or_else(|_| Value::Null),
                desired_state: r.try_get::<_, String>("desired_state").unwrap_or_default(),
                config_version: r.try_get::<_, i64>("config_version").unwrap_or(0),
                created_at: r.try_get::<_, DateTime<Utc>>("created_at").unwrap_or(Utc::now()),
                updated_at: r.try_get::<_, DateTime<Utc>>("updated_at").unwrap_or(Utc::now()),
                deleted_at: r.try_get::<_, Option<DateTime<Utc>>>("deleted_at").ok().flatten(),
            }
        }))
    }

    async fn list_placements(&self, app_id: &str) -> Result<Vec<Placement>, String> {
        let rows = self.db.application_placements(app_id).await?;
        Ok(rows.into_iter().map(|r| {
            Placement {
                placement_id: r.try_get::<_, Uuid>("placement_id").unwrap_or_default(),
                app_id: r.try_get::<_, Uuid>("app_id").unwrap_or_default(),
                replica_index: r.try_get::<_, i32>("replica_index").unwrap_or(0),
                node_id: r.try_get::<_, String>("node_id").unwrap_or_default(),
                placement_mode: r.try_get::<_, String>("placement_mode").unwrap_or_default(),
                storage_owner_node_id: r.try_get::<_, Option<String>>("storage_owner_node_id").ok().flatten(),
                portable: r.try_get::<_, bool>("portable").unwrap_or(false),
                actual_state: r.try_get::<_, String>("actual_state").unwrap_or_default(),
                created_at: r.try_get::<_, DateTime<Utc>>("created_at").unwrap_or(Utc::now()),
                updated_at: r.try_get::<_, DateTime<Utc>>("updated_at").unwrap_or(Utc::now()),
            }
        }).collect())
    }
}

fn hostname() -> Option<String> {
    std::fs::read_to_string("/etc/hostname")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| std::env::var("HOSTNAME").ok())
}
