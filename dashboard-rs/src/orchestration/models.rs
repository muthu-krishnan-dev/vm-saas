//! Shared data models for the orchestration platform.

use serde::{Deserialize, Serialize};
use uuid::Uuid;
use chrono::{DateTime, Utc};

// -- operation type constants ---------------------------------------------

pub const OP_DEPLOY: &str = "DEPLOY";
pub const OP_STOP: &str = "STOP";
pub const OP_RESTART: &str = "RESTART";
pub const OP_REMOVE: &str = "REMOVE";

pub const STATUS_PENDING: &str = "PENDING";
pub const STATUS_CLAIMED: &str = "CLAIMED";
pub const STATUS_RUNNING: &str = "RUNNING";
pub const STATUS_SUCCEEDED: &str = "SUCCEEDED";
pub const STATUS_FAILED: &str = "FAILED";
pub const STATUS_CANCELLED: &str = "CANCELLED";

// -- difference classes (reconciler) --------------------------------------

pub const DIFF_STATE_MISMATCH: &str = "DESIRED_VS_ACTUAL_STATE_MISMATCH";
pub const DIFF_MISSING_PLACEMENT: &str = "MISSING_PLACEMENT";
pub const DIFF_STALE_OBSERVATION: &str = "STALE_OBSERVATION";
pub const DIFF_CONFIG_HASH_MISMATCH: &str = "CONFIG_HASH_MISMATCH";

// -- reconciliation decisions ---------------------------------------------

pub const DECISION_DEPLOY: &str = "DEPLOY";
pub const DECISION_STOP: &str = "STOP";
pub const DECISION_REMOVE: &str = "REMOVE";
pub const DECISION_NOOP: &str = "NOOP";
pub const DECISION_MONITOR: &str = "MONITOR";

// -- coordinator config ---------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CoordinatorConfig {
    pub poll_interval_seconds: f64,
    pub claim_ttl_seconds: i64,
    pub leader_heartbeat_interval_seconds: f64,
    pub max_attempts: u32,
    pub allow_wake: bool,
}

impl Default for CoordinatorConfig {
    fn default() -> Self {
        Self {
            poll_interval_seconds: 2.0,
            claim_ttl_seconds: 300,
            leader_heartbeat_interval_seconds: 15.0,
            max_attempts: 5,
            allow_wake: false,
        }
    }
}

// -- reconciler config ----------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReconcilerConfig {
    pub stale_after_seconds: i64,
    pub max_replicas_per_app: i32,
}

impl Default for ReconcilerConfig {
    fn default() -> Self {
        Self {
            stale_after_seconds: 900,
            max_replicas_per_app: 32,
        }
    }
}

// -- deployment operation (row from deployment_operations) ----------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Operation {
    pub operation_id: Uuid,
    pub app_id: Uuid,
    pub replica_index: i32,
    pub node_id: String,
    pub operation_type: String,
    pub status: String,
    pub priority: i32,
    pub idempotency_key: String,
    pub config_hash: String,
    pub payload: serde_json::Value,
    pub leader_generation: Option<i64>,
    pub claimed_by: Option<String>,
    pub claim_expires_at: Option<DateTime<Utc>>,
    pub attempts: i32,
    pub requested_by: Option<String>,
    pub last_error: Option<String>,
    pub result: Option<serde_json::Value>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    pub started_at: Option<DateTime<Utc>>,
    pub finished_at: Option<DateTime<Utc>>,
}

// -- scheduling decision --------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SchedulingDecision {
    pub decision_id: Uuid,
    pub app_id: Uuid,
    pub replica_index: i32,
    pub selected_node_id: Option<String>,
    pub selected: Option<serde_json::Value>,
    pub candidates: Vec<serde_json::Value>,
    pub alternatives: Vec<serde_json::Value>,
    pub score: f64,
    pub wake_required: bool,
    pub blocking_constraints: Vec<String>,
    pub explanation: String,
    pub requested_by: Option<String>,
    pub leader_generation: Option<i64>,
}

// -- reconciliation decision ----------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReconciliationDecision {
    pub decision_id: Option<i64>,
    pub app_id: Uuid,
    pub replica_index: i32,
    pub difference_class: String,
    pub severity: String,
    pub decision: String,
    pub dedupe_key: String,
    pub operation_id: Option<Uuid>,
    pub resolved_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
    pub created: bool,
    pub leader_generation: Option<i64>,
    pub requested_by: Option<String>,
    pub detail: serde_json::Value,
}

// -- application (row from applications) ----------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Application {
    pub app_id: Uuid,
    pub environment: String,
    pub name: String,
    pub description: String,
    pub app_type: String,
    pub image: String,
    pub spec: serde_json::Value,
    pub config_hash: String,
    pub secret_refs: serde_json::Value,
    pub desired_state: String,
    pub config_version: i64,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    pub deleted_at: Option<DateTime<Utc>>,
}

// -- placement (row from application_placements) --------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Placement {
    pub placement_id: Uuid,
    pub app_id: Uuid,
    pub replica_index: i32,
    pub node_id: String,
    pub placement_mode: String,
    pub storage_owner_node_id: Option<String>,
    pub portable: bool,
    pub actual_state: String,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

// -- observation (row from application_observations) ----------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Observation {
    pub observation_id: i64,
    pub app_id: Uuid,
    pub replica_index: i32,
    pub node_id: String,
    pub actual_state: String,
    pub health_state: String,
    pub config_hash: Option<String>,
    pub image_digest: Option<String>,
    pub resource_usage: serde_json::Value,
    pub detail: serde_json::Value,
    pub observed_at: DateTime<Utc>,
    pub last_success_at: Option<DateTime<Utc>>,
    pub source: String,
}
