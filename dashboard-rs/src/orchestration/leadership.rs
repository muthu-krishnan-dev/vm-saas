//! DB-backed leadership implementation for the coordinator worker.
//!
//! Reads the `execution_leases` table (scope=`controller`) to implement the
//! `Leadership` trait. Lease state is cached behind an `RwLock` and refreshed
//! asynchronously by the worker binary; the sync trait methods read from cache.

use std::sync::Arc;
use std::sync::RwLock;
use chrono::{DateTime, Utc};

use crate::orchestration::coordinator::Leadership;
use crate::db::Db;

pub struct LeaderState {
    pub is_leader: bool,
    pub generation: Option<i64>,
    pub expires_at: Option<DateTime<Utc>>,
}

impl Default for LeaderState {
    fn default() -> Self {
        Self { is_leader: false, generation: None, expires_at: None }
    }
}

/// Production leadership backed by the control-schema `execution_leases` table.
pub struct PgLeadership {
    pub db: Arc<Db>,
    pub scope: String,
    pub worker_id: String,
    pub state: RwLock<LeaderState>,
}

impl PgLeadership {
    pub fn new(db: Arc<Db>, scope: &str, worker_id: &str) -> Self {
        Self {
            db,
            scope: scope.to_string(),
            worker_id: worker_id.to_string(),
            state: RwLock::new(LeaderState::default()),
        }
    }

    /// Refresh the cached lease state from the DB. Call this periodically
    /// (e.g. every heartbeat interval) from the worker binary.
    pub async fn refresh(&self) -> Result<(), String> {
        let row = match self.db.leadership_lease(&self.scope).await? {
            Some(r) => r,
            None => {
                *self.state.write().unwrap() = LeaderState::default();
                return Ok(());
            }
        };
        let state_str: String = row.try_get("state").unwrap_or_default();
        let expires: Option<DateTime<Utc>> = row.try_get("expires_at").ok();
        let owner: Option<String> = row.try_get("owner").ok();
        let generation: Option<i64> = row.try_get("generation").ok();

        let is_leader = state_str == "active"
            && expires.map(|e| e > Utc::now()).unwrap_or(false)
            && owner.as_deref() == Some(&self.worker_id);

        *self.state.write().unwrap() = LeaderState {
            is_leader,
            generation,
            expires_at: expires,
        };
        Ok(())
    }

    /// Renew the lease for this worker. Returns true if the row was updated.
    pub async fn renew(&self, ttl_seconds: i64) -> Result<bool, String> {
        let client = self.db.control().await?;
        let now = Utc::now();
        let expires = now + chrono::Duration::seconds(ttl_seconds);
        let sql = format!(
            "UPDATE {}.execution_leases \
               SET renewed_at = $1, expires_at = $2 \
             WHERE scope = $3 AND lease_owner = $4 AND state = 'active'",
            self.db.control_schema
        );
        let n = client
            .execute(&sql, &[&now, &expires, &self.scope, &self.worker_id])
            .await
            .map_err(|e| format!("heartbeat failed: {e}"))?;
        Ok(n == 1)
    }
}

impl Leadership for PgLeadership {
    fn is_leader(&self) -> bool {
        self.state.read().unwrap().is_leader
    }

    fn fencing_generation(&self) -> Option<i64> {
        self.state.read().unwrap().generation
    }

    fn worker_id(&self) -> &str {
        &self.worker_id
    }

    fn heartbeat(&self) -> bool {
        // Sync facade: the worker binary calls `renew()` (async) in a background
        // task. Return true if we believe we are still the leader based on cache.
        self.state.read().unwrap().is_leader
    }
}
