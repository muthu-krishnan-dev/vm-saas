//! Leader-fenced claim-execute-recovery coordinator loop (Phase G4).
//!
//! Runs on the leader holder only. Each cycle:
//!  1. Confirm leadership (fenced by generation from leadership).
//!  2. Recover expired claims (stale CLAIMED/RUNNING -> PENDING).
//!  3. Claim the next PENDING deployment operation via FOR UPDATE SKIP LOCKED.
//!  4. Resolve the target node (from operation payload or scheduler).
//!  5. Mark the operation RUNNING (fenced on worker_id + generation).
//!  6. Execute via the injected executor.
//!  7. Finish the operation (SUCCEEDED/FAILED) and record an observation + event.
//!
//! All external dependencies are constructor-injected as traits so the module
//! is unit-testable with fakes: no database, no network, no Ansible.
//!
//! Production wiring: see `CoordinatorStoreImpl` (tokio-postgres backed) and
//! `CoordinatorLeadershipImpl` (lease-backed).

use std::time::{Duration, Instant};
use std::sync::Arc;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::orchestration::models::*;

pub fn utcnow() -> DateTime<Utc> {
    Utc::now()
}

pub type SchedulerFn = fn(&Application, i32, &[NodeRef], &SchedulerParams) -> SchedulingDecision;

// -- trait abstractions (implementable with fakes in tests) ----------------

#[async_trait::async_trait]
pub trait Store: Send + Sync {
    async fn recover_expired_claims(&self, now: DateTime<Utc>) -> Result<i64, String>;
    async fn claim_next(
        &self,
        worker_id: &str,
        leader_generation: i64,
        ttl_seconds: i32,
        now: DateTime<Utc>,
    ) -> Result<Option<Operation>, String>;
    async fn mark_running(
        &self,
        operation_id: &str,
        worker_id: &str,
        leader_generation: i64,
        now: DateTime<Utc>,
    ) -> Result<bool, String>;
    async fn finish_operation(
        &self,
        operation_id: &str,
        worker_id: &str,
        leader_generation: i64,
        status: &str,
        result: Option<&serde_json::Value>,
        error: Option<&str>,
    ) -> Result<bool, String>;
    async fn insert_observation(
        &self,
        app_id: &str,
        replica_index: i32,
        node_id: &str,
        actual_state: &str,
        health_state: &str,
        config_hash: Option<&str>,
        image_digest: Option<&str>,
        resource_usage: &serde_json::Value,
        detail: &serde_json::Value,
        observed_at: DateTime<Utc>,
        last_success_at: Option<&DateTime<Utc>>,
        source: &str,
    ) -> Result<i64, String>;
    async fn record_event(
        &self,
        app_id: &str,
        replica_index: Option<i32>,
        event: &str,
        detail: &serde_json::Value,
        actor: Option<&str>,
        leader_generation: Option<i64>,
    ) -> Result<i64, String>;
}

#[async_trait::async_trait]
pub trait Registry: Send + Sync {
    async fn get_application(&self, app_id: &str) -> Result<Option<Application>, String>;
    async fn list_placements(&self, app_id: &str) -> Result<Vec<Placement>, String>;
}

pub trait Leadership: Send + Sync {
    fn is_leader(&self) -> bool;
    fn fencing_generation(&self) -> Option<i64>;
    fn worker_id(&self) -> &str;
    fn heartbeat(&self) -> bool;
}

#[async_trait::async_trait]
pub trait Executor: Send + Sync {
    async fn execute(&self, operation: &Operation, application: &Application) -> Result<serde_json::Value, String>;
}

// -- nodes for scheduling --------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NodeRef {
    pub node_id: String,
    pub enabled: bool,
    pub scheduling_eligible: bool,
    pub labels: std::collections::HashMap<String, String>,
    pub resources: serde_json::Value,
}

#[derive(Debug, Default, Clone)]
pub struct SchedulerParams {
    pub health_by_node: std::collections::HashMap<String, serde_json::Value>,
    pub workload_specs: std::collections::HashMap<(String, i32), serde_json::Value>,
}

// -- coordinator -----------------------------------------------------------

pub struct Coordinator {
    pub leadership: Arc<dyn Leadership>,
    pub store: Arc<dyn Store>,
    pub registry: Arc<dyn Registry>,
    pub executor: Arc<dyn Executor>,
    pub config: CoordinatorConfig,
    _scheduler: SchedulerFn,
    _last_heartbeat: Option<Instant>,
}

impl Coordinator {
    pub fn new(
        leadership: Arc<dyn Leadership>,
        store: Arc<dyn Store>,
        registry: Arc<dyn Registry>,
        executor: Arc<dyn Executor>,
        config: CoordinatorConfig,
    ) -> Self {
        Self {
            leadership,
            store,
            registry,
            executor,
            config,
            _scheduler: default_scheduler,
            _last_heartbeat: None,
        }
    }

    /// Execute one claim-execute-recovery cycle. Returns a summary dict.
    pub async fn run_once(&mut self) -> RunSummary {
        let mut summary = RunSummary::default();

        if !self.leadership.is_leader() {
            summary.skipped_not_leader = true;
            return summary;
        }
        let generation = match self.leadership.fencing_generation() {
            Some(g) => g,
            None => {
                summary.skipped_not_leader = true;
                return summary;
            }
        };
        let worker_id = self.leadership.worker_id().to_string();

        // Heartbeat when due.
        if self._heartbeat_due(self._last_heartbeat) {
            self._last_heartbeat = Some(Instant::now());
            if !self.leadership.heartbeat() {
                summary.skipped_not_leader = true;
                return summary;
            }
        }

        // Recover expired claims.
        if let Err(e) = self.store.recover_expired_claims(utcnow()).await {
            summary.error = Some(format!("recover_expired_claims: {e}"));
            return summary;
        }

        // Claim the next pending operation (FOR UPDATE SKIP LOCKED).
        let operation = match self
            .store
            .claim_next(&worker_id, generation, self.config.claim_ttl_seconds as i32, utcnow())
            .await
        {
            Ok(op) => op,
            Err(e) => {
                summary.error = Some(format!("claim_next: {e}"));
                return summary;
            }
        };
        let Some(operation) = operation else {
            summary.skipped_no_operation = true;
            return summary;
        };

        summary.claimed = Some(operation.clone());
        let app_id = operation.app_id.to_string();

        // Load the application.
        let application = match self.registry.get_application(&app_id).await {
            Ok(Some(app)) => app,
            Ok(None) => {
                self.finish(&operation, &worker_id, generation, "FAILED",
                    None, Some(format!("application not found: {app_id}"))).await;
                summary.executed = Some(OperationExecution::failed(&operation, "application not found"));
                summary.finished = summary.executed.clone();
                return summary;
            }
            Err(e) => {
                let err = format!("application lookup failed: {e}");
                self.finish(&operation, &worker_id, generation, "FAILED",
                    None, Some(err.clone())).await;
                summary.executed = Some(OperationExecution::failed(&operation, &err));
                summary.finished = summary.executed.clone();
                return summary;
            }
        };

        // Resolve target node.
        let node_id = match self._node_id_for(&operation, &application).await {
            Ok(n) => n,
            Err(e) => {
                self.finish(&operation, &worker_id, generation, "FAILED",
                    None, Some(format!("node resolution failed: {e}"))).await;
                summary.executed = Some(OperationExecution::failed(&operation, &format!("node resolution failed: {e}")));
                summary.finished = summary.executed.clone();
                return summary;
            }
        };

        // Mark RUNNING (fenced).
        let mut op = operation.clone();
        op.node_id = node_id.clone();
        match self.store.mark_running(&op.operation_id.to_string(), &worker_id, generation, utcnow()).await {
            Ok(true) => {}
            Ok(false) => {
                summary.skipped_no_operation = true;
                return summary;
            }
            Err(e) => {
                summary.error = Some(format!("mark_running: {e}"));
                return summary;
            }
        }

        summary.executed = Some(OperationExecution::running(&op, node_id.clone()));

        // Execute via the injected executor.
        match self.executor.execute(&op, &application).await {
            Ok(result) => {
                self.finish(&op, &worker_id, generation, "SUCCEEDED", Some(&result), None).await;
                summary.executed = Some(OperationExecution::succeeded(&op, node_id.clone(), result.clone()));
                summary.finished = summary.executed.clone();
                self._record_observation(&op, &application, &node_id, "SUCCEEDED", Some(&result), None).await;
            }
            Err(e) => {
                self.finish(&op, &worker_id, generation, "FAILED", None, Some(e.clone())).await;
                summary.executed = Some(OperationExecution::failed(&op, &e));
                summary.finished = summary.executed.clone();
                self._record_observation(&op, &application, &node_id, "FAILED", None, Some(&e)).await;
            }
        }
        summary
    }

    async fn _node_id_for(&self, operation: &Operation, application: &Application) -> Result<String, String> {
        if !operation.node_id.is_empty() {
            return Ok(operation.node_id.clone());
        }
        let placements = self.registry.list_placements(&application.app_id.to_string()).await?;
        let nodes: Vec<NodeRef> = placements
            .iter()
            .map(|p| NodeRef {
                node_id: p.node_id.clone(),
                enabled: true,
                scheduling_eligible: true,
                labels: Default::default(),
                resources: Default::default(),
            })
            .collect();
        if nodes.is_empty() {
            return Err(format!("no nodes available for {} replica {}",
                application.name, operation.replica_index));
        }
        let params = SchedulerParams::default();
        let decision = (self._scheduler)(
            application,
            operation.replica_index,
            &nodes,
            &params,
        );
        decision.selected_node_id.ok_or_else(|| {
            format!("no eligible node for {} replica {}: {}",
                application.name, operation.replica_index, decision.explanation)
        })
    }

    async fn finish(
        &self,
        operation: &Operation,
        worker_id: &str,
        generation: i64,
        status: &str,
        result: Option<&serde_json::Value>,
        error: Option<String>,
    ) {
        let _ = self
            .store
            .finish_operation(&operation.operation_id.to_string(), worker_id, generation, status, result, error.as_deref())
            .await;
    }

    async fn _record_observation(
        &self,
        operation: &Operation,
        _application: &Application,
        node_id: &str,
        status: &str,
        result: Option<&serde_json::Value>,
        error: Option<&str>,
    ) {
        let actual_state = if status == "SUCCEEDED" { "RUNNING" } else { "FAILED" };
        let _ = self
            .store
            .insert_observation(
                &operation.app_id.to_string(),
                operation.replica_index,
                node_id,
                actual_state,
                "UNKNOWN",
                Some(&operation.config_hash),
                None,
                &serde_json::json!({}),
                &serde_json::json!({
                    "operationId": operation.operation_id,
                    "operationType": operation.operation_type,
                    "status": status,
                    "containerName": result.and_then(|r| r.get("containerName")).and_then(|v| v.as_str()),
                    "changed": result.and_then(|r| r.get("changed")).and_then(|v| v.as_bool()),
                    "error": error,
                }),
                utcnow(),
                None,
                "coordinator",
            )
            .await;
        let worker_id = worker_id_of(self.leadership.as_ref());
        let _ = self
            .store
            .record_event(
                &operation.app_id.to_string(),
                Some(operation.replica_index),
                &format!("operation_{}", status.to_lowercase()),
                &serde_json::json!({
                    "operationId": operation.operation_id,
                    "nodeId": node_id,
                    "error": error,
                }),
                Some(worker_id.as_str()),
                self.leadership.fencing_generation(),
            )
            .await;
    }

    pub fn describe(&self) -> serde_json::Value {
        serde_json::json!({
            "worker_id": self.leadership.worker_id(),
            "is_leader": self.leadership.is_leader(),
            "generation": self.leadership.fencing_generation(),
            "poll_interval_seconds": self.config.poll_interval_seconds,
            "claim_ttl_seconds": self.config.claim_ttl_seconds,
        })
    }

    fn _heartbeat_due(&self, last: Option<Instant>) -> bool {
        match last {
            None => true,
            Some(t) => t.elapsed() >= Duration::from_secs_f64(self.config.leader_heartbeat_interval_seconds),
        }
    }
}

fn default_scheduler(
    app: &Application,
    replica_index: i32,
    nodes: &[NodeRef],
    _params: &SchedulerParams,
) -> SchedulingDecision {
    // Fallback: pick the first node (production wiring should inject a real scheduler).
    let selected = nodes.first().map(|n| n.node_id.clone());
    SchedulingDecision {
        decision_id: Uuid::new_v4(),
        app_id: app.app_id,
        replica_index,
        selected_node_id: selected.clone(),
        selected: None,
        candidates: Vec::new(),
        alternatives: Vec::new(),
        score: 0.0,
        wake_required: false,
        blocking_constraints: Vec::new(),
        explanation: if selected.is_some() { "default scheduler: first eligible node" } else { "no eligible node" }
            .to_string(),
        requested_by: None,
        leader_generation: None,
    }
}

// -- result types ----------------------------------------------------------

#[derive(Default, Clone)]
pub struct RunSummary {
    pub claimed: Option<Operation>,
    pub executed: Option<OperationExecution>,
    pub finished: Option<OperationExecution>,
    pub skipped_not_leader: bool,
    pub skipped_no_operation: bool,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct OperationExecution {
    pub operation_id: Uuid,
    pub app_id: Uuid,
    pub replica_index: i32,
    pub node_id: String,
    pub operation_type: String,
    pub status: String,
    pub error: Option<String>,
    pub result: Option<serde_json::Value>,
}

impl OperationExecution {
    fn running(op: &Operation, node_id: String) -> Self {
        Self {
            operation_id: op.operation_id,
            app_id: op.app_id,
            replica_index: op.replica_index,
            node_id,
            operation_type: op.operation_type.clone(),
            status: "RUNNING".to_string(),
            error: None,
            result: None,
        }
    }
    fn succeeded(op: &Operation, node_id: String, result: serde_json::Value) -> Self {
        Self {
            operation_id: op.operation_id,
            app_id: op.app_id,
            replica_index: op.replica_index,
            node_id,
            operation_type: op.operation_type.clone(),
            status: "SUCCEEDED".to_string(),
            error: None,
            result: Some(result),
        }
    }
    fn failed(op: &Operation, error: &str) -> Self {
        Self {
            operation_id: op.operation_id,
            app_id: op.app_id,
            replica_index: op.replica_index,
            node_id: op.node_id.clone(),
            operation_type: op.operation_type.clone(),
            status: "FAILED".to_string(),
            error: Some(error.to_string()),
            result: None,
        }
    }
}

fn worker_id_of(leadership: &dyn Leadership) -> String {
    leadership.worker_id().to_string()
}

// -- production store implementation (tokio-postgres) -----------------------

pub struct PgStore {
    pub cfg: Arc<crate::config::Config>,
    pub db: Arc<crate::db::Db>,
}

impl PgStore {
    pub fn new(db: Arc<crate::db::Db>) -> Self {
        Self { cfg: Arc::new(crate::config::Config::load()), db }
    }
}

#[async_trait::async_trait]
impl Store for PgStore {
    async fn recover_expired_claims(&self, now: DateTime<Utc>) -> Result<i64, String> {
        self.db.recover_expired_claims(now).await
    }
    async fn claim_next(
        &self,
        worker_id: &str,
        leader_generation: i64,
        ttl_seconds: i32,
        now: DateTime<Utc>,
    ) -> Result<Option<Operation>, String> {
        let row = self
            .db
            .claim_next(worker_id, leader_generation, ttl_seconds, now)
            .await?;
        Ok(row.map(row_to_operation))
    }
    async fn mark_running(
        &self,
        operation_id: &str,
        worker_id: &str,
        leader_generation: i64,
        now: DateTime<Utc>,
    ) -> Result<bool, String> {
        self.db.mark_running(operation_id, worker_id, leader_generation, now).await
    }
    async fn finish_operation(
        &self,
        operation_id: &str,
        worker_id: &str,
        leader_generation: i64,
        status: &str,
        result: Option<&serde_json::Value>,
        error: Option<&str>,
    ) -> Result<bool, String> {
        self.db.finish_operation(operation_id, worker_id, leader_generation, status, result, error).await
    }
    async fn insert_observation(
        &self,
        app_id: &str,
        replica_index: i32,
        node_id: &str,
        actual_state: &str,
        health_state: &str,
        config_hash: Option<&str>,
        image_digest: Option<&str>,
        resource_usage: &serde_json::Value,
        detail: &serde_json::Value,
        observed_at: DateTime<Utc>,
        last_success_at: Option<&DateTime<Utc>>,
        source: &str,
    ) -> Result<i64, String> {
        self.db
            .insert_observation(app_id, replica_index, node_id, actual_state, health_state,
                config_hash, image_digest, resource_usage, detail, observed_at, last_success_at, source)
            .await
    }
    async fn record_event(
        &self,
        app_id: &str,
        replica_index: Option<i32>,
        event: &str,
        detail: &serde_json::Value,
        actor: Option<&str>,
        leader_generation: Option<i64>,
    ) -> Result<i64, String> {
        self.db.record_event(app_id, replica_index, event, detail, actor, leader_generation).await
    }
}

pub struct PgRegistry {
    pub db: Arc<crate::db::Db>,
}

impl PgRegistry {
    pub fn new(db: Arc<crate::db::Db>) -> Self {
        Self { db }
    }
}

#[async_trait::async_trait]
impl Registry for PgRegistry {
    async fn get_application(&self, app_id: &str) -> Result<Option<Application>, String> {
        let row = self.db.application_by_id(app_id).await?;
        Ok(row.map(row_to_application))
    }
    async fn list_placements(&self, app_id: &str) -> Result<Vec<Placement>, String> {
        let rows = self.db.application_placements(app_id).await?;
        Ok(rows.into_iter().map(row_to_placement).collect())
    }
}

fn row_to_operation(row: tokio_postgres::Row) -> Operation {
    Operation {
        operation_id: row.try_get("operation_id").unwrap_or_else(|_| Uuid::nil()),
        app_id: row.try_get("app_id").unwrap_or_else(|_| Uuid::nil()),
        replica_index: row.try_get("replica_index").unwrap_or(0),
        node_id: row.try_get("node_id").unwrap_or_default(),
        operation_type: row.try_get("operation_type").unwrap_or_default(),
        status: row.try_get("status").unwrap_or_default(),
        priority: row.try_get("priority").unwrap_or(0),
        idempotency_key: row.try_get("idempotency_key").unwrap_or_default(),
        config_hash: row.try_get("config_hash").unwrap_or_default(),
        payload: row.try_get::<_, serde_json::Value>("payload").unwrap_or_else(|_| serde_json::json!({})),
        leader_generation: row.try_get::<_, Option<i64>>("leader_generation").ok().flatten(),
        claimed_by: row.try_get::<_, Option<String>>("claimed_by").ok().flatten(),
        claim_expires_at: row.try_get::<_, Option<DateTime<Utc>>>("claim_expires_at").ok().flatten(),
        attempts: row.try_get("attempts").unwrap_or(0),
        requested_by: row.try_get::<_, Option<String>>("requested_by").ok().flatten(),
        last_error: row.try_get::<_, Option<String>>("last_error").ok().flatten(),
        result: row.try_get::<_, Option<serde_json::Value>>("result").ok().flatten(),
        created_at: row.try_get::<_, DateTime<Utc>>("created_at").unwrap_or_else(|_| Utc::now()),
        updated_at: row.try_get::<_, DateTime<Utc>>("updated_at").unwrap_or_else(|_| Utc::now()),
        started_at: row.try_get::<_, Option<DateTime<Utc>>>("started_at").ok().flatten(),
        finished_at: row.try_get::<_, Option<DateTime<Utc>>>("finished_at").ok().flatten(),
    }
}

fn row_to_application(row: tokio_postgres::Row) -> Application {
    Application {
        app_id: row.try_get("app_id").unwrap_or_else(|_| Uuid::nil()),
        environment: row.try_get::<_, String>("environment").unwrap_or_default(),
        name: row.try_get::<_, String>("name").unwrap_or_default(),
        description: row.try_get::<_, String>("description").unwrap_or_default(),
        app_type: row.try_get::<_, String>("app_type").unwrap_or_default(),
        image: row.try_get::<_, String>("image").unwrap_or_default(),
        spec: row.try_get::<_, serde_json::Value>("spec").unwrap_or_else(|_| serde_json::json!({})),
        config_hash: row.try_get::<_, String>("config_hash").unwrap_or_default(),
        secret_refs: row.try_get::<_, serde_json::Value>("secret_refs").unwrap_or_else(|_| serde_json::json!({})),
        desired_state: row.try_get::<_, String>("desired_state").unwrap_or_default(),
        config_version: row.try_get::<_, i64>("config_version").unwrap_or(0),
        created_at: row.try_get::<_, DateTime<Utc>>("created_at").unwrap_or_else(|_| Utc::now()),
        updated_at: row.try_get::<_, DateTime<Utc>>("updated_at").unwrap_or_else(|_| Utc::now()),
        deleted_at: row.try_get::<_, Option<DateTime<Utc>>>("deleted_at").ok().flatten(),
    }
}

fn row_to_placement(row: tokio_postgres::Row) -> Placement {
    Placement {
        placement_id: row.try_get("placement_id").unwrap_or_else(|_| Uuid::nil()),
        app_id: row.try_get("app_id").unwrap_or_else(|_| Uuid::nil()),
        replica_index: row.try_get("replica_index").unwrap_or(0),
        node_id: row.try_get::<_, String>("node_id").unwrap_or_default(),
        placement_mode: row.try_get::<_, String>("placement_mode").unwrap_or_default(),
        storage_owner_node_id: row.try_get::<_, Option<String>>("storage_owner_node_id").ok().flatten(),
        portable: row.try_get("portable").unwrap_or(false),
        actual_state: row.try_get::<_, String>("actual_state").unwrap_or_default(),
        created_at: row.try_get::<_, DateTime<Utc>>("created_at").unwrap_or_else(|_| Utc::now()),
        updated_at: row.try_get::<_, DateTime<Utc>>("updated_at").unwrap_or_else(|_| Utc::now()),
    }
}

// -- Ansible-backed executor ---------------------------------------------

pub struct AnsibleExecutor {
    pub playbook: String,
    pub inventory: Option<String>,
    pub ansible_playbook: String,
    pub timeout_seconds: i64,
}

#[async_trait::async_trait]
#[async_trait::async_trait]
impl Executor for AnsibleExecutor {
    async fn execute(&self, operation: &Operation, application: &Application) -> Result<serde_json::Value, String> {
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

pub fn container_name(app_id: &str, replica_index: i32) -> String {
    format!("infra-{}-r{}", app_id.to_lowercase(), replica_index)
}

// -- test fakes -----------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    struct FakeLeadership {
        is_leader: bool,
        generation: Option<i64>,
        worker_id: String,
        heartbeat_ok: bool,
        lost: bool,
    }

    impl FakeLeadership {
        fn new() -> Self {
            Self { is_leader: true, generation: Some(1), worker_id: "runner-a".to_string(), heartbeat_ok: true, lost: false }
        }
    }

    impl Leadership for FakeLeadership {
        fn is_leader(&self) -> bool { self.is_leader && !self.lost }
        fn fencing_generation(&self) -> Option<i64> {
            if self.is_leader && !self.lost { self.generation } else { None }
        }
        fn worker_id(&self) -> &str { &self.worker_id }
        fn heartbeat(&self) -> bool { self.heartbeat_ok }
    }

    struct FakeStore {
        claimed: std::sync::Mutex<Vec<Operation>>,
        finished: std::sync::Mutex<Vec<(String, String, i64, String)>>,
        next_operation: std::sync::Mutex<Option<Operation>>,
        observations: std::sync::Mutex<Vec<String>>,
        events: std::sync::Mutex<Vec<String>>,
        claim_reject: std::sync::atomic::AtomicBool,
        mark_running_ok: std::sync::atomic::AtomicBool,
    }

    impl FakeStore {
        fn new() -> Self {
            Self {
                claimed: Mutex::new(Vec::new()),
                finished: Mutex::new(Vec::new()),
                next_operation: Mutex::new(None),
                observations: Mutex::new(Vec::new()),
                events: Mutex::new(Vec::new()),
                claim_reject: std::sync::atomic::AtomicBool::new(false),
                mark_running_ok: std::sync::atomic::AtomicBool::new(true),
            }
        }
        fn set_next_operation(&self, op: Operation) { *self.next_operation.lock().unwrap() = Some(op); }
        fn set_claim_reject(&self, v: bool) { self.claim_reject.store(v, std::sync::atomic::Ordering::SeqCst); }
        fn set_mark_running_ok(&self, v: bool) { self.mark_running_ok.store(v, std::sync::atomic::Ordering::SeqCst); }
    }

    #[async_trait::async_trait]
    impl Store for FakeStore {
        async fn recover_expired_claims(&self, _now: DateTime<Utc>) -> Result<i64, String> { Ok(0) }
        async fn claim_next(&self, _w: &str, _g: i64, _t: i32, _n: DateTime<Utc>) -> Result<Option<Operation>, String> {
            if self.claim_reject.load(std::sync::atomic::Ordering::SeqCst) { return Ok(None); }
            Ok(self.next_operation.lock().unwrap().take())
        }
        async fn mark_running(&self, _op: &str, _w: &str, _g: i64, _n: DateTime<Utc>) -> Result<bool, String> {
            Ok(self.mark_running_ok.load(std::sync::atomic::Ordering::SeqCst))
        }
        async fn finish_operation(&self, op: &str, _w: &str, _g: i64, status: &str, _r: Option<&serde_json::Value>, e: Option<&str>) -> Result<bool, String> {
            self.finished.lock().unwrap().push((op.to_string(), status.to_string(), 0, e.unwrap_or("").to_string()));
            Ok(true)
        }
        async fn insert_observation(&self, app_id: &str, _r: i32, _n: &str, state: &str, _h: &str, _c: Option<&str>, _d: Option<&str>, _u: &serde_json::Value, _d2: &serde_json::Value, _t: DateTime<Utc>, _l: Option<&DateTime<Utc>>, _s: &str) -> Result<i64, String> {
            self.observations.lock().unwrap().push(format!("{}:{}", app_id, state));
            Ok(1)
        }
        async fn record_event(&self, app_id: &str, _r: Option<i32>, event: &str, _d: &serde_json::Value, _a: Option<&str>, _g: Option<i64>) -> Result<i64, String> {
            self.events.lock().unwrap().push(format!("{}:{}", app_id, event));
            Ok(1)
        }
    }

    struct FakeRegistry {
        application: Option<Application>,
    }

    impl FakeRegistry {
        fn new(app: Application) -> Self { Self { application: Some(app) } }
    }

    #[async_trait::async_trait]
    impl Registry for FakeRegistry {
        async fn get_application(&self, _app_id: &str) -> Result<Option<Application>, String> {
            Ok(self.application.clone())
        }
        async fn list_placements(&self, _app_id: &str) -> Result<Vec<Placement>, String> {
            Ok(vec![])
        }
    }

    struct FakeExecutor {
        fail: bool,
    }

    impl FakeExecutor {
        fn new() -> Self { Self { fail: false } }
        fn failing() -> Self { Self { fail: true } }
    }

    #[async_trait::async_trait]
    impl Executor for FakeExecutor {
        async fn execute(&self, _op: &Operation, _app: &Application) -> Result<serde_json::Value, String> {
            if self.fail {
                return Err("ansible timeout".to_string());
            }
            Ok(serde_json::json!({"containerName": "infra-app-1-r0", "changed": true}))
        }
    }

    fn app(id: Uuid, replicas: i32) -> Application {
        Application {
            app_id: id, environment: "default".into(), name: "checkout-api".into(),
            description: String::new(), app_type: "SERVICE".into(),
            image: "registry.example.com/team/checkout:1.4.2".into(),
            spec: serde_json::json!({"replicas": replicas}),
            config_hash: "abc123".into(), secret_refs: serde_json::json!({}),
            desired_state: "RUNNING".into(), config_version: 1,
            created_at: Utc::now(), updated_at: Utc::now(), deleted_at: None,
        }
    }

    fn operation(id: Uuid, app_id: Uuid, replica: i32, node: &str, op_type: &str) -> Operation {
        Operation {
            operation_id: id, app_id, replica_index: replica, node_id: node.into(),
            operation_type: op_type.into(), status: STATUS_CLAIMED.into(), priority: 100,
            idempotency_key: format!("idem-{}", id), config_hash: "abc123".into(),
            payload: serde_json::json!({}), leader_generation: Some(1),
            claimed_by: Some("runner-a".into()), claim_expires_at: None, attempts: 1,
            requested_by: Some("reconciler".into()), last_error: None, result: None,
            created_at: Utc::now(), updated_at: Utc::now(), started_at: None, finished_at: None,
        }
    }

    #[tokio::test]
    async fn successful_cycle() {
        let leadership = FakeLeadership::new();
        let store = Arc::new(FakeStore::new());
        let app_id = Uuid::new_v4();
        store.set_next_operation(operation(Uuid::new_v4(), app_id, 0, "node-1", "DEPLOY"));
        let registry = FakeRegistry::new(app(app_id, 1));
        let executor = FakeExecutor::new();

        let mut coordinator = Coordinator::new(
            Arc::new(leadership),
            store.clone(),
            Arc::new(registry),
            Arc::new(executor),
            CoordinatorConfig::default(),
        );
        let summary = coordinator.run_once().await;

        assert!(!summary.skipped_not_leader);
        assert!(!summary.skipped_no_operation);
        assert!(summary.claimed.is_some());
        assert!(summary.finished.is_some());
        let finished = summary.finished.as_ref().unwrap();
        assert_eq!(finished.status, "SUCCEEDED");
        assert_eq!(store.finished.lock().unwrap().len(), 1);
        assert_eq!(store.observations.lock().unwrap().len(), 1);
        assert_eq!(store.events.lock().unwrap().len(), 1);
        assert_eq!(store.events.lock().unwrap()[0], format!("{}:operation_succeeded", app_id));
    }

    #[tokio::test]
    async fn not_leader_skips() {
        let leadership = FakeLeadership { is_leader: false, generation: None, worker_id: "runner-a".into(), heartbeat_ok: true, lost: false };
        let store = Arc::new(FakeStore::new());
        let registry = FakeRegistry::new(app(Uuid::new_v4(), 1));
        let mut coordinator = Coordinator::new(
            Arc::new(leadership), store.clone(), Arc::new(registry),
            Arc::new(FakeExecutor::new()), CoordinatorConfig::default(),
        );
        let summary = coordinator.run_once().await;
        assert!(summary.skipped_not_leader);
        assert!(store.claimed.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn no_operation_skips() {
        let leadership = FakeLeadership::new();
        let store = Arc::new(FakeStore::new());
        let registry = FakeRegistry::new(app(Uuid::new_v4(), 1));
        let mut coordinator = Coordinator::new(
            Arc::new(leadership), store.clone(), Arc::new(registry),
            Arc::new(FakeExecutor::new()), CoordinatorConfig::default(),
        );
        let summary = coordinator.run_once().await;
        assert!(summary.skipped_no_operation);
        assert!(summary.finished.is_none());
    }

    #[tokio::test]
    async fn executor_failure_finishes_failed() {
        let leadership = FakeLeadership::new();
        let store = Arc::new(FakeStore::new());
        let app_id = Uuid::new_v4();
        store.set_next_operation(operation(Uuid::new_v4(), app_id, 0, "node-1", "DEPLOY"));
        let registry = FakeRegistry::new(app(app_id, 1));
        let mut coordinator = Coordinator::new(
            Arc::new(leadership), store.clone(), Arc::new(registry),
            Arc::new(FakeExecutor::failing()), CoordinatorConfig::default(),
        );
        let summary = coordinator.run_once().await;
        assert_eq!(summary.executed.as_ref().unwrap().status, "FAILED");
        assert_eq!(summary.finished.as_ref().unwrap().status, "FAILED");
        let finished = store.finished.lock().unwrap();
        assert_eq!(finished[0].1, "FAILED");
        assert!(finished[0].3.contains("ansible timeout"));
    }

    #[tokio::test]
    async fn describe_works() {
        let leadership = FakeLeadership::new();
        let store = Arc::new(FakeStore::new());
        let registry = FakeRegistry::new(app(Uuid::new_v4(), 1));
        let coordinator = Coordinator::new(
            Arc::new(leadership), store.clone(), Arc::new(registry),
            Arc::new(FakeExecutor::new()), CoordinatorConfig::default(),
        );
        let d = coordinator.describe();
        assert_eq!(d["worker_id"], "runner-a");
        assert_eq!(d["is_leader"], true);
        assert_eq!(d["generation"], 1);
    }

    #[tokio::test]
    async fn mark_running_false_skips() {
        let leadership = FakeLeadership::new();
        let store = Arc::new(FakeStore::new());
        store.set_mark_running_ok(false);
        let app_id = Uuid::new_v4();
        store.set_next_operation(operation(Uuid::new_v4(), app_id, 0, "node-1", "DEPLOY"));
        let registry = FakeRegistry::new(app(app_id, 1));
        let mut coordinator = Coordinator::new(
            Arc::new(leadership), store.clone(), Arc::new(registry),
            Arc::new(FakeExecutor::new()), CoordinatorConfig::default(),
        );
        let summary = coordinator.run_once().await;
        assert!(summary.skipped_no_operation);
        assert!(summary.finished.is_none());
    }
}

