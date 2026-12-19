//! Desired-vs-actual reconciliation engine with dedup (Phase G5).
//!
//! Compares each application's desired state against its latest observed
//! actual state, emits reconciliation decisions (deduped by ``dedupe_key``),
//! and creates deployment operations only when a decision is genuinely new.
//!
//! All external dependencies are constructor-injected as traits so the module
//! is unit-testable with fakes: no database, no network.

use std::collections::HashMap;
use chrono::{DateTime, Utc};
use uuid::Uuid;

use crate::orchestration::models::*;
use crate::orchestration::coordinator::utcnow;

// -- trait abstractions (implementable with fakes in tests) ----------------

#[async_trait::async_trait]
pub trait ReconStore: Send + Sync {
    async fn latest_observations(&self, app_id: Option<&str>) -> Result<HashMap<(String, i32), (String, Option<String>, DateTime<Utc>)>, String>;
    async fn record_reconciliation(
        &self,
        app_id: &str,
        replica_index: i32,
        difference_class: &str,
        severity: &str,
        decision: &str,
        dedupe_key: &str,
    ) -> Result<(Option<i64>, bool), String>;
    async fn create_operation_if_absent(
        &self,
        operation_id: &str,
        app_id: &str,
        replica_index: i32,
        node_id: Option<&str>,
        operation_type: &str,
        priority: i32,
        idempotency_key: &str,
        config_hash: &str,
        payload: &serde_json::Value,
        requested_by: Option<&str>,
    ) -> Result<Option<String>, String>;
    async fn link_reconciliation_operation(&self, decision_id: i64, operation_id: &str) -> Result<bool, String>;
}

#[async_trait::async_trait]
pub trait ReconRegistry: Send + Sync {
    async fn list_applications(&self) -> Result<Vec<Application>, String>;
    async fn get_application(&self, app_id: &str) -> Result<Option<Application>, String>;
    async fn list_placements(&self, app_id: &str) -> Result<Vec<Placement>, String>;
}

// -- reconciler ------------------------------------------------------------

pub struct Reconciler {
    pub store: std::sync::Arc<dyn ReconStore>,
    pub registry: std::sync::Arc<dyn ReconRegistry>,
    pub config: ReconcilerConfig,
}

impl Reconciler {
    pub fn new(
        store: std::sync::Arc<dyn ReconStore>,
        registry: std::sync::Arc<dyn ReconRegistry>,
        config: ReconcilerConfig,
    ) -> Self {
        Self { store, registry, config }
    }

    /// Reconcile every active application. Returns all decisions (new + existing).
    pub async fn reconcile_all(&self, leader_generation: Option<i64>, requested_by: Option<&str>) -> Vec<ReconciliationDecision> {
        let mut decisions: Vec<ReconciliationDecision> = Vec::new();
        let applications = match self.registry.list_applications().await {
            Ok(a) => a,
            Err(_) => return decisions,
        };
        let observations = match self.store.latest_observations(None).await {
            Ok(o) => o,
            Err(_) => return decisions,
        };
        for app in &applications {
            let placements = self.registry.list_placements(&app.app_id.to_string()).await.unwrap_or_default();
            decisions.extend(
                self._reconcile_application(app, &placements, &observations, leader_generation, requested_by)
                    .await,
            );
        }
        decisions
    }

    /// Reconcile a single application.
    pub async fn reconcile_app(&self, app_id: &str, leader_generation: Option<i64>, requested_by: Option<&str>) -> Vec<ReconciliationDecision> {
        let application = match self.registry.get_application(app_id).await {
            Ok(Some(app)) => app,
            _ => return Vec::new(),
        };
        let placements = self.registry.list_placements(app_id).await.unwrap_or_default();
        let observations = match self.store.latest_observations(Some(app_id)).await {
            Ok(o) => o,
            Err(_) => return Vec::new(),
        };
        self._reconcile_application(&application, &placements, &observations, leader_generation, requested_by)
            .await
    }

    async fn _reconcile_application(
        &self,
        application: &Application,
        placements: &[Placement],
        observations: &HashMap<(String, i32), (String, Option<String>, DateTime<Utc>)>,
        leader_generation: Option<i64>,
        requested_by: Option<&str>,
    ) -> Vec<ReconciliationDecision> {
        let app_id = application.app_id.to_string();
        let desired_state = application.desired_state.clone();
        let replicas = application
            .spec
            .get("replicas")
            .and_then(|v| v.as_u64())
            .unwrap_or(1) as i32;
        let replicas = replicas.max(1).min(self.config.max_replicas_per_app);
        let config_hash = application.config_hash.clone();

        let mut decisions: Vec<ReconciliationDecision> = Vec::new();
        let mut placement_by_replica: HashMap<i32, &Placement> = HashMap::new();
        for p in placements {
            placement_by_replica.insert(p.replica_index, p);
        }

        // Desired REMOVED: every active placement should be removed.
        if desired_state == "REMOVED" {
            for (replica_index, placement) in &placement_by_replica {
                let actual_state = placement.actual_state.clone();
                if actual_state == "NOT_DEPLOYED" || actual_state == "REMOVED" {
                    continue;
                }
                let decision = self._emit_decision(
                    &app_id, *replica_index, DIFF_STATE_MISMATCH, SEVERITY_WARN,
                    DECISION_REMOVE, leader_generation, requested_by,
                    Some(&serde_json::json!({
                        "desired_state": desired_state,
                        "actual_state": actual_state,
                        "placementId": placement.placement_id,
                    })),
                ).await;
                decisions.push(decision.clone());
                self._maybe_create_operation(decision, application, *replica_index, Some(placement)).await;
            }
            return decisions;
        }

        // RUNNING / STOPPED: ensure each replica exists and matches desired.
        let expected_state = match desired_state.as_str() {
            "STOPPED" => "STOPPED",
            _ => "RUNNING",
        };
        for replica_index in 0..replicas {
            let placement = placement_by_replica.get(&replica_index);
            let obs_key = (app_id.clone(), replica_index);
            let observation = observations.get(&obs_key);

            let Some(placement) = placement else {
                // No placement -> deploy it.
                let decision = self._emit_decision(
                    &app_id, replica_index, DIFF_MISSING_PLACEMENT, SEVERITY_WARN,
                    DECISION_DEPLOY, leader_generation, requested_by,
                    Some(&serde_json::json!({
                        "desired_state": desired_state,
                        "actual_state": "NOT_DEPLOYED",
                        "replica_index": replica_index,
                    })),
                ).await;
                decisions.push(decision.clone());
                self._maybe_create_operation(decision, application, replica_index, None).await;
                continue;
            };

            let actual_state = placement.actual_state.clone();

            // Stale observation check.
            let stale = match observation {
                Some((_, _, observed_at)) => {
                    let age = (utcnow() - *observed_at).num_seconds();
                    age > self.config.stale_after_seconds
                }
                None => true,
            };
            if stale {
                let decision = self._emit_decision(
                    &app_id, replica_index, DIFF_STALE_OBSERVATION, SEVERITY_WARN,
                    DECISION_MONITOR, leader_generation, requested_by,
                    Some(&serde_json::json!({
                        "desired_state": desired_state,
                        "actual_state": actual_state,
                        "reason": if observation.is_some() { "observation stale" } else { "no observation recorded" },
                    })),
                ).await;
                decisions.push(decision);
                continue;
            }

            let (observed_actual, observed_config_hash, _) = observation.unwrap();
            if observed_actual != expected_state {
                let decision = self._emit_decision(
                    &app_id, replica_index, DIFF_STATE_MISMATCH, SEVERITY_WARN,
                    if expected_state == "RUNNING" { DECISION_DEPLOY } else { DECISION_STOP },
                    leader_generation, requested_by,
                    Some(&serde_json::json!({
                        "desired_state": desired_state,
                        "expected_actual": expected_state,
                        "observed_actual": observed_actual,
                        "placement_actual": actual_state,
                    })),
                ).await;
                decisions.push(decision.clone());
                self._maybe_create_operation(decision, application, replica_index, Some(placement)).await;
                continue;
            }

            // Config hash mismatch check.
            if !config_hash.is_empty() {
                if let Some(obs_hash) = observed_config_hash {
                    if *obs_hash != config_hash {
                        let decision = self._emit_decision(
                            &app_id, replica_index, DIFF_CONFIG_HASH_MISMATCH, SEVERITY_INFO,
                            DECISION_DEPLOY, leader_generation, requested_by,
                            Some(&serde_json::json!({
                                "desired_config_hash": config_hash,
                                "observed_config_hash": obs_hash,
                            })),
                        ).await;
                        decisions.push(decision.clone());
                        self._maybe_create_operation(decision, application, replica_index, Some(placement)).await;
                        continue;
                    }
                }
            }
            // No difference -> already converged.
        }
        decisions
    }

    async fn _emit_decision(
        &self,
        app_id: &str,
        replica_index: i32,
        difference_class: &str,
        severity: &str,
        decision: &str,
        leader_generation: Option<i64>,
        requested_by: Option<&str>,
        detail: Option<&serde_json::Value>,
    ) -> ReconciliationDecision {
        let dedupe_key = format!("reconcile:{app_id}:{replica_index}:{difference_class}");
        let (decision_id, created) = {
            // If a live store is used, it returns the id; else we synthesize.
            match self
                .store
                .record_reconciliation(
                    app_id, replica_index, difference_class, severity, decision, &dedupe_key,
                )
                .await
            {
                Ok((id, created)) => (id, created),
                Err(_) => (None, false),
            }
        };
        ReconciliationDecision {
            decision_id,
            app_id: app_id.parse().unwrap_or_default(),
            replica_index,
            difference_class: difference_class.to_string(),
            severity: severity.to_string(),
            decision: decision.to_string(),
            dedupe_key,
            operation_id: None,
            resolved_at: None,
            created_at: utcnow(),
            created,
            leader_generation,
            requested_by: requested_by.map(|s| s.to_string()),
            detail: detail.cloned().unwrap_or_else(|| serde_json::json!({})),
        }
    }

    async fn _maybe_create_operation(
        &self,
        reconciliation: ReconciliationDecision,
        application: &Application,
        replica_index: i32,
        placement: Option<&Placement>,
    ) {
        if !reconciliation.created {
            return;
        }
        let op_type = match reconciliation.decision.as_str() {
            DECISION_DEPLOY => OP_DEPLOY,
            DECISION_STOP => OP_STOP,
            DECISION_REMOVE => OP_REMOVE,
            _ => return,
        };
        let app_id = application.app_id.to_string();
        let node_id = placement.map(|p| p.node_id.clone());
        let idempotency_key = format!(
            "reconcile-op:{app_id}:{replica_index}:{op_type}:{}",
            reconciliation.dedupe_key
        );
        let payload = serde_json::json!({
            "reconciliationId": reconciliation.decision_id,
            "differenceClass": reconciliation.difference_class,
            "severity": reconciliation.severity,
            "detail": reconciliation.detail,
        });
        let created = self
            .store
            .create_operation_if_absent(
                &Uuid::new_v4().to_string(),
                &app_id,
                replica_index,
                node_id.as_deref(),
                op_type,
                100,
                &idempotency_key,
                &application.config_hash,
                &payload,
                reconciliation.requested_by.as_deref(),
            )
            .await;
        if let Ok(Some(op_id)) = created {
            if let Some(id) = reconciliation.decision_id {
                let _ = self.store.link_reconciliation_operation(id, &op_id).await;
            }
        }
    }
}

// -- reconciliation constants ----------------------------------------------

use crate::orchestration::models::{
    DIFF_STATE_MISMATCH, DIFF_MISSING_PLACEMENT, DIFF_STALE_OBSERVATION, DIFF_CONFIG_HASH_MISMATCH,
    DECISION_DEPLOY, DECISION_STOP, DECISION_REMOVE, DECISION_MONITOR,
    OP_DEPLOY, OP_STOP, OP_REMOVE,
};

const SEVERITY_INFO: &str = "INFO";
const SEVERITY_WARN: &str = "WARN";
const SEVERITY_ERROR: &str = "ERROR";

// -- test fakes -----------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::sync::{Arc, Mutex};

    type Obs = (String, Option<String>, DateTime<Utc>);

    struct FakeReconStore {
        recon: Mutex<Vec<(String, i64, bool)>>, // (dedupe_key, decision_id, created)
        operations: Mutex<Vec<String>>,
        obs: Mutex<HashMap<(String, i32), Obs>>,
    }

    impl FakeReconStore {
        fn new() -> Self {
            Self {
                recon: Mutex::new(Vec::new()),
                operations: Mutex::new(Vec::new()),
                obs: Mutex::new(HashMap::new()),
            }
        }
        fn set_obs(&self, app_id: &str, replica: i32, state: &str, hash: Option<&str>, at: DateTime<Utc>) {
            self.obs.lock().unwrap().insert(
                (app_id.to_string(), replica),
                (state.to_string(), hash.map(|s| s.to_string()), at),
            );
        }
        fn ops(&self) -> Vec<String> { self.operations.lock().unwrap().clone() }
        fn recon_count(&self) -> usize { self.recon.lock().unwrap().len() }
    }

    #[async_trait::async_trait]
    impl ReconStore for FakeReconStore {
        async fn latest_observations(&self, _app_id: Option<&str>) -> Result<HashMap<(String, i32), Obs>, String> {
            Ok(self.obs.lock().unwrap().clone())
        }
        async fn record_reconciliation(
            &self, app_id: &str, replica: i32, diff: &str, _sev: &str, _dec: &str, dedupe: &str,
        ) -> Result<(Option<i64>, bool), String> {
            let key = format!("{app_id}:{replica}:{diff}");
            let mut recs = self.recon.lock().unwrap();
            if recs.iter().any(|(k, _, _)| k == &key) {
                return Ok((Some(0), false));
            }
            let id = recs.len() as i64 + 1;
            recs.push((key, id, true));
            Ok((Some(id), true))
        }
        async fn create_operation_if_absent(
            &self, _oid: &str, app_id: &str, replica: i32, _node: Option<&str>,
            op_type: &str, _p: i32, _idem: &str, _hash: &str, _payload: &serde_json::Value, _req: Option<&str>,
        ) -> Result<Option<String>, String> {
            self.operations.lock().unwrap().push(format!("{app_id}:r{replica}:{op_type}"));
            Ok(Some(Uuid::new_v4().to_string()))
        }
        async fn link_reconciliation_operation(&self, _id: i64, _op: &str) -> Result<bool, String> { Ok(true) }
    }

    struct FakeReconRegistry {
        apps: Vec<Application>,
        placements: HashMap<String, Vec<Placement>>,
    }

    impl FakeReconRegistry {
        fn new(apps: Vec<Application>, placements: HashMap<String, Vec<Placement>>) -> Self {
            Self { apps, placements }
        }
    }

    #[async_trait::async_trait]
    impl ReconRegistry for FakeReconRegistry {
        async fn list_applications(&self) -> Result<Vec<Application>, String> {
            Ok(self.apps.clone())
        }
        async fn get_application(&self, app_id: &str) -> Result<Option<Application>, String> {
            Ok(self.apps.iter().find(|a| a.app_id.to_string() == app_id).cloned())
        }
        async fn list_placements(&self, app_id: &str) -> Result<Vec<Placement>, String> {
            Ok(self.placements.get(app_id).cloned().unwrap_or_default())
        }
    }

    fn app(id: Uuid, desired: &str, replicas: i32, config_hash: &str) -> Application {
        Application {
            app_id: id, environment: "default".into(), name: "checkout-api".into(),
            description: String::new(), app_type: "SERVICE".into(),
            image: "img".into(),
            spec: serde_json::json!({"replicas": replicas}),
            config_hash: config_hash.into(), secret_refs: serde_json::json!({}),
            desired_state: desired.into(), config_version: 1,
            created_at: Utc::now(), updated_at: Utc::now(), deleted_at: None,
        }
    }

    fn placement(id: Uuid, app_id: Uuid, replica: i32, node: &str, actual: &str) -> Placement {
        Placement {
            placement_id: id, app_id, replica_index: replica, node_id: node.into(),
            placement_mode: "AUTOMATIC".into(), storage_owner_node_id: None, portable: false,
            actual_state: actual.into(), created_at: Utc::now(), updated_at: Utc::now(),
        }
    }

    #[tokio::test]
    async fn converged_no_decision() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        store.set_obs(&app_id.to_string(), 0, "RUNNING", Some("abc123"), Utc::now());
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "RUNNING", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "RUNNING")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());
        let decisions = reconciler.reconcile_all(None, None).await;
        assert!(decisions.is_empty());
        assert_eq!(store.recon_count(), 0);
    }

    #[tokio::test]
    async fn desired_running_actual_not_deployed_triggers_deploy() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        store.set_obs(&app_id.to_string(), 0, "NOT_DEPLOYED", Some("abc123"), Utc::now());
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "RUNNING", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "NOT_DEPLOYED")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());
        let decisions = reconciler.reconcile_all(None, None).await;
        assert_eq!(decisions.len(), 1);
        assert_eq!(decisions[0].difference_class, DIFF_STATE_MISMATCH);
        assert_eq!(decisions[0].decision, DECISION_DEPLOY);
        assert!(decisions[0].created);
        assert_eq!(store.ops(), vec![format!("{app_id}:r0:DEPLOY")]);
    }

    #[tokio::test]
    async fn desired_stopped_actual_running_triggers_stop() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        store.set_obs(&app_id.to_string(), 0, "RUNNING", Some("abc123"), Utc::now());
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "STOPPED", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "RUNNING")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());
        let decisions = reconciler.reconcile_all(None, None).await;
        assert_eq!(decisions.len(), 1);
        assert_eq!(decisions[0].decision, DECISION_STOP);
        assert!(store.ops().contains(&format!("{app_id}:r0:STOP")));
    }

    #[tokio::test]
    async fn desired_removed_actual_running_triggers_remove() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "REMOVED", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "RUNNING")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());
        let decisions = reconciler.reconcile_all(None, None).await;
        assert_eq!(decisions.len(), 1);
        assert_eq!(decisions[0].decision, DECISION_REMOVE);
        assert!(store.ops().contains(&format!("{app_id}:r0:REMOVE")));
    }

    #[tokio::test]
    async fn missing_placement_triggers_deploy() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "RUNNING", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());
        let decisions = reconciler.reconcile_all(None, None).await;
        assert_eq!(decisions.len(), 1);
        assert_eq!(decisions[0].difference_class, DIFF_MISSING_PLACEMENT);
        assert_eq!(decisions[0].decision, DECISION_DEPLOY);
        assert!(store.ops().contains(&format!("{app_id}:r0:DEPLOY")));
    }

    #[tokio::test]
    async fn stale_observation_triggers_monitor_no_op() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        store.set_obs(&app_id.to_string(), 0, "RUNNING", Some("abc123"), Utc::now() - chrono::Duration::hours(1));
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "RUNNING", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "RUNNING")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry,
            ReconcilerConfig { stale_after_seconds: 900, max_replicas_per_app: 32 });
        let decisions = reconciler.reconcile_all(None, None).await;
        assert_eq!(decisions.len(), 1);
        assert_eq!(decisions[0].difference_class, DIFF_STALE_OBSERVATION);
        assert_eq!(decisions[0].decision, DECISION_MONITOR);
        assert!(store.ops().is_empty());
    }

    #[tokio::test]
    async fn dedup_second_reconcile_not_created() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        store.set_obs(&app_id.to_string(), 0, "NOT_DEPLOYED", Some("abc123"), Utc::now());
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "RUNNING", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "NOT_DEPLOYED")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());

        let d1 = reconciler.reconcile_all(None, None).await;
        assert_eq!(d1.len(), 1);
        assert!(d1[0].created);
        assert_eq!(store.ops().len(), 1);

        let d2 = reconciler.reconcile_all(None, None).await;
        assert_eq!(d2.len(), 1);
        assert!(!d2[0].created);
        assert_eq!(store.ops().len(), 1);
    }

    #[tokio::test]
    async fn config_hash_mismatch_triggers_deploy() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        store.set_obs(&app_id.to_string(), 0, "RUNNING", Some("old-hash"), Utc::now());
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "RUNNING", 1, "new-hash")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "RUNNING")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());
        let decisions = reconciler.reconcile_all(None, None).await;
        assert_eq!(decisions.len(), 1);
        assert_eq!(decisions[0].difference_class, DIFF_CONFIG_HASH_MISMATCH);
        assert_eq!(decisions[0].decision, DECISION_DEPLOY);
    }

    #[tokio::test]
    async fn reconcile_single_app() {
        let store = Arc::new(FakeReconStore::new());
        let app_id = Uuid::new_v4();
        store.set_obs(&app_id.to_string(), 0, "NOT_DEPLOYED", Some("abc123"), Utc::now());
        let registry = Arc::new(FakeReconRegistry::new(
            vec![app(app_id, "RUNNING", 1, "abc123")],
            HashMap::from([(app_id.to_string(), vec![placement(Uuid::new_v4(), app_id, 0, "node-1", "NOT_DEPLOYED")])]),
        ));
        let reconciler = Reconciler::new(store.clone(), registry, ReconcilerConfig::default());
        let decisions = reconciler.reconcile_app(&app_id.to_string(), None, None).await;
        assert_eq!(decisions.len(), 1);
        assert_eq!(decisions[0].app_id, app_id);
    }
}

