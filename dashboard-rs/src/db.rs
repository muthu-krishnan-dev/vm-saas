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
    pub async fn control(&self) -> Result<Client, String> { Self::connect_one(&self.control_dsn, "control").await }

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
                    SELECT job_id, job_type, node_id, reason, status, priority, claimed_by, claim_expires_at, attempts, last_error, result, created_at, updated_at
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
            "SELECT job_id, job_type, node_id, reason, status, priority, claimed_by, claim_expires_at, attempts, last_error, result, created_at, updated_at FROM {}.recovery_jobs ORDER BY updated_at DESC LIMIT $1",
            self.control_schema
        );
        client.query(&sql, &[&limit]).await.map_err(db_err)
    }

    pub async fn applications(&self, limit: i64, offset: i64) -> Result<Vec<Row>, String> {
        let client = self.registry().await?;
        let sql = format!(
            "SELECT app_id, environment, name, description, app_type, image, spec, config_hash, secret_refs, desired_state, config_version, created_at, updated_at, deleted_at \
             FROM {}.applications WHERE deleted_at IS NULL ORDER BY updated_at DESC, app_id ASC LIMIT $1 OFFSET $2",
            self.registry_schema
        );
        client.query(&sql, &[&limit, &offset]).await.map_err(db_err)
    }

    pub async fn application_by_id(&self, app_id: &str) -> Result<Option<Row>, String> {
        let Ok(app_uuid) = uuid::Uuid::parse_str(app_id) else {
            return Ok(None);
        };
        let client = self.registry().await?;
        let sql = format!(
            "SELECT app_id, environment, name, description, app_type, image, spec, config_hash, secret_refs, desired_state, config_version, created_at, updated_at, deleted_at \
             FROM {}.applications WHERE app_id = $1 AND deleted_at IS NULL",
            self.registry_schema
        );
        client.query_opt(&sql, &[&app_uuid]).await.map_err(db_err)
    }

    pub async fn application_placements(&self, app_id: &str) -> Result<Vec<Row>, String> {
        let Ok(app_uuid) = uuid::Uuid::parse_str(app_id) else {
            return Ok(vec![]);
        };
        let client = self.registry().await?;
        let sql = format!(
            "SELECT placement_id, app_id, replica_index, node_id, placement_mode, storage_owner_node_id, portable, actual_state, created_at, updated_at \
             FROM {}.application_placements WHERE app_id = $1 ORDER BY replica_index",
            self.registry_schema
        );
        client.query(&sql, &[&app_uuid]).await.map_err(db_err)
    }

    pub async fn create_application(
        &self,
        app_id: &uuid::Uuid,
        environment: &str,
        name: &str,
        description: &str,
        app_type: &str,
        image: &str,
        spec: &serde_json::Value,
        config_hash: &str,
        secret_refs: &serde_json::Value,
        desired_state: &str,
    ) -> Result<Row, String> {
        let client = self.registry().await?;
        let sql = format!(
            "INSERT INTO {}.applications \
               (app_id, environment, name, description, app_type, image, spec, config_hash, secret_refs, desired_state) \
             VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9::jsonb, $10) \
             RETURNING app_id, environment, name, description, app_type, image, spec, config_hash, secret_refs, desired_state, config_version, created_at, updated_at, deleted_at",
            self.registry_schema
        );
        let row = client
            .query_one(
                &sql,
                &[
                    app_id,
                    &environment,
                    &name,
                    &description,
                    &app_type,
                    &image,
                    spec,
                    &config_hash,
                    secret_refs,
                    &desired_state,
                ],
            )
            .await
            .map_err(db_err)?;
        Ok(row)
    }

    pub async fn update_application(
        &self,
        app_id: &str,
        name: Option<&str>,
        description: Option<&str>,
        image: Option<&str>,
        spec: Option<&serde_json::Value>,
        config_hash: Option<&str>,
        secret_refs: Option<&serde_json::Value>,
        desired_state: Option<&str>,
    ) -> Result<Option<Row>, String> {
        let client = self.registry().await?;
        // Verify existence first and fetch current values for merge.
        let existing = self.application_by_id(app_id).await?;
        let Some(existing_row) = existing else { return Ok(None); };

        let app_type: String = existing_row.try_get::<_, String>("app_type").unwrap_or_default();
        let name: String = name.map(|s| s.to_string()).unwrap_or_else(|| existing_row.try_get::<_, String>("name").unwrap_or_default());
        let description: String = description.map(|s| s.to_string()).unwrap_or_else(|| existing_row.try_get::<_, String>("description").unwrap_or_default());
        let image: String = image.map(|s| s.to_string()).unwrap_or_else(|| existing_row.try_get::<_, String>("image").unwrap_or_default());
        let spec: serde_json::Value = spec.cloned().unwrap_or_else(|| existing_row.try_get::<_, serde_json::Value>("spec").unwrap_or_else(|_| serde_json::json!({})));
        let config_hash: String = config_hash.map(|s| s.to_string()).unwrap_or_else(|| existing_row.try_get::<_, String>("config_hash").unwrap_or_default());
        let secret_refs: serde_json::Value = secret_refs.cloned().unwrap_or_else(|| existing_row.try_get::<_, serde_json::Value>("secret_refs").unwrap_or_else(|_| serde_json::json!({})));
        let desired_state: String = desired_state.map(|s| s.to_string()).unwrap_or_else(|| existing_row.try_get::<_, String>("desired_state").unwrap_or_default());

        let sql = format!(
            "UPDATE {}.applications SET name = $1, description = $2, app_type = $3, image = $4, spec = $5::jsonb, config_hash = $6, secret_refs = $7::jsonb, desired_state = $8, updated_at = now() WHERE app_id = $9 AND deleted_at IS NULL RETURNING app_id, environment, name, description, app_type, image, spec, config_hash, secret_refs, desired_state, config_version, created_at, updated_at, deleted_at",
            self.registry_schema
        );
        let row = client.query_one(&sql, &[
            &name,
            &description,
            &app_type,
            &image,
            &spec,
            &config_hash,
            &secret_refs,
            &desired_state,
            &app_id,
        ]).await.map_err(db_err)?;
        Ok(Some(row))
    }

    pub async fn soft_delete_application(&self, app_id: uuid::Uuid) -> Result<bool, String> {
        let client = self.registry().await?;
        let sql = format!(
            "UPDATE {}.applications \
               SET deleted_at = now(), updated_at = now() \
             WHERE app_id = $1 AND deleted_at IS NULL",
            self.registry_schema
        );
        let n = client
            .execute(&sql, &[&app_id])
            .await
            .map_err(db_err)?;
        Ok(n == 1)
    }

    pub async fn deployment_operations(&self, app_id: Option<uuid::Uuid>, status: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT operation_id, app_id, replica_index, node_id, operation_type, status, priority, idempotency_key, config_hash, payload, leader_generation, claimed_by, claim_expires_at, attempts, requested_by, last_error, result, created_at, updated_at, started_at, finished_at \
             FROM {}.deployment_operations \
             WHERE ($1::uuid IS NULL OR app_id = $1::uuid) AND ($2::text IS NULL OR status = $2::text) \
             ORDER BY created_at DESC LIMIT $3",
            self.control_schema
        );
        client.query(&sql, &[&app_id, &status, &limit]).await.map_err(db_err)
    }

    pub async fn application_observations(&self, app_id: &str) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT observation_id, app_id, replica_index, node_id, actual_state, health_state, config_hash, image_digest, resource_usage, detail, observed_at, last_success_at, source \
             FROM {}.application_observations WHERE app_id = $1 ORDER BY observed_at DESC LIMIT 200",
            self.control_schema
        );
        client.query(&sql, &[&app_id]).await.map_err(db_err)
    }

    pub async fn application_observations_paged(
        &self, app_id: &str, limit: i64, offset: i64,
    ) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT observation_id, app_id, replica_index, node_id, actual_state, health_state, config_hash, image_digest, resource_usage, detail, observed_at, last_success_at, source \
             FROM {}.application_observations WHERE app_id = $1 ORDER BY observed_at DESC, observation_id DESC LIMIT $2 OFFSET $3",
            self.control_schema
        );
        client.query(&sql, &[&app_id, &limit, &offset]).await.map_err(db_err)
    }

    pub async fn latest_observations(&self, app_id: Option<&str>) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT DISTINCT ON (app_id, replica_index) observation_id, app_id, replica_index, node_id, actual_state, health_state, config_hash, image_digest, resource_usage, detail, observed_at, last_success_at, source \
             FROM {}.application_observations \
             WHERE ($1::text IS NULL OR app_id = $1) \
             ORDER BY app_id, replica_index, observed_at DESC, observation_id DESC",
            self.control_schema
        );
        client.query(&sql, &[&app_id]).await.map_err(db_err)
    }

    pub async fn recover_expired_claims(&self, now: chrono::DateTime<chrono::Utc>) -> Result<i64, String> {
        let client = self.control().await?;
        let sql = format!(
            "UPDATE {}.deployment_operations \
               SET status = 'PENDING', claimed_by = NULL, claim_expires_at = NULL, \
                   leader_generation = NULL, \
                   last_error = 'claim expired; returned to pending', updated_at = %s \
              WHERE status IN ('CLAIMED','RUNNING') AND claim_expires_at IS NOT NULL \
                AND claim_expires_at < %s",
            self.control_schema
        );
        let row = client
            .execute(&sql, &[&now, &now])
            .await
            .map_err(db_err)?;
        Ok(row as i64)
    }

    pub async fn claim_next(
        &self,
        worker_id: &str,
        leader_generation: i64,
        ttl_seconds: i32,
        now: chrono::DateTime<chrono::Utc>,
    ) -> Result<Option<Row>, String> {
        let expires = now + chrono::Duration::seconds(ttl_seconds as i64);
        let mut client = self.control().await?;
        let tx = client.transaction().await.map_err(db_err)?;
        tx.execute(
            &format!(
                "UPDATE {}.deployment_operations \
                   SET status = 'PENDING', claimed_by = NULL, claim_expires_at = NULL, \
                       leader_generation = NULL, \
                       last_error = 'claim expired; returned to pending', updated_at = now() \
                 WHERE status IN ('CLAIMED','RUNNING') AND claim_expires_at IS NOT NULL \
                   AND claim_expires_at < now()",
                self.control_schema
            ),
            &[],
        )
        .await
        .map_err(db_err)?;
        let picked = tx
            .query_opt(
                &format!(
                    "SELECT operation_id FROM {}.deployment_operations \
                     WHERE status = 'PENDING' \
                     ORDER BY priority ASC, created_at ASC, operation_id ASC \
                     FOR UPDATE SKIP LOCKED LIMIT 1",
                    self.control_schema
                ),
                &[],
            )
            .await
            .map_err(db_err)?;
        let Some(operation_id) = picked.and_then(|r| r.try_get::<_, uuid::Uuid>("operation_id").ok()) else {
            tx.rollback().await.map_err(db_err)?;
            return Ok(None);
        };
        let row = tx
            .query_one(
                &format!(
                    "UPDATE {}.deployment_operations \
                       SET status = 'CLAIMED', claimed_by = $1, claim_expires_at = $2, \
                           leader_generation = $3, attempts = attempts + 1, updated_at = now() \
                     WHERE operation_id = $4 AND status = 'PENDING' \
                     RETURNING operation_id, app_id, replica_index, node_id, operation_type, \
                               status, priority, idempotency_key, config_hash, payload, \
                               leader_generation, claimed_by, claim_expires_at, attempts, \
                               requested_by, last_error, result, created_at, updated_at, \
                               started_at, finished_at",
                    self.control_schema
                ),
                &[&worker_id, &expires, &leader_generation, &operation_id],
            )
            .await
            .map_err(db_err)?;
        tx.commit().await.map_err(db_err)?;
        Ok(Some(row))
    }

    pub async fn mark_running(
        &self,
        operation_id: &str,
        worker_id: &str,
        leader_generation: i64,
        now: chrono::DateTime<chrono::Utc>,
    ) -> Result<bool, String> {
        let client = self.control().await?;
        let sql = format!(
            "UPDATE {}.deployment_operations \
               SET status = 'RUNNING', started_at = %s, updated_at = %s \
             WHERE operation_id = $1 AND status = 'CLAIMED' \
               AND claimed_by = $2 AND leader_generation = $3",
            self.control_schema
        );
        let n = client
            .execute(&sql, &[&now, &now, &operation_id, &worker_id, &leader_generation])
            .await
            .map_err(db_err)?;
        Ok(n == 1)
    }

    pub async fn finish_operation(
        &self,
        operation_id: &str,
        worker_id: &str,
        leader_generation: i64,
        status: &str,
        result: Option<&serde_json::Value>,
        error: Option<&str>,
    ) -> Result<bool, String> {
        let client = self.control().await?;
        let now = chrono::Utc::now();
        let sql = format!(
            "UPDATE {}.deployment_operations \
               SET status = $1, finished_at = now(), updated_at = now(), \
                   result = $2::jsonb, last_error = $3 \
             WHERE operation_id = $4 AND status = 'RUNNING' \
               AND claimed_by = $5 AND leader_generation = $6",
            self.control_schema
        );
        let n = client
            .execute(
                &sql,
                &[
                    &status as &(dyn tokio_postgres::types::ToSql + Sync),
                    &result as &(dyn tokio_postgres::types::ToSql + Sync),
                    &error.map(|e| e.to_string()) as &(dyn tokio_postgres::types::ToSql + Sync),
                    &operation_id as &(dyn tokio_postgres::types::ToSql + Sync),
                    &worker_id as &(dyn tokio_postgres::types::ToSql + Sync),
                    &leader_generation as &(dyn tokio_postgres::types::ToSql + Sync),
                ],
            )
            .await
            .map_err(db_err)?;
        let _ = now;
        Ok(n == 1)
    }

    pub async fn record_reconciliation(
        &self,
        app_id: &str,
        replica_index: i32,
        difference_class: &str,
        severity: &str,
        decision: &str,
        dedupe_key: &str,
    ) -> Result<(Option<i64>, bool), String> {
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.reconciliation_decisions \
               (app_id, replica_index, difference_class, severity, decision, dedupe_key) \
             VALUES ($1, $2, $3, $4, $5, $6) \
             ON CONFLICT (dedupe_key) DO NOTHING \
             RETURNING decision_id",
            self.control_schema
        );
        let inserted = client
            .query_opt(
                &sql,
                &[
                    &app_id as &(dyn tokio_postgres::types::ToSql + Sync),
                    &replica_index as &(dyn tokio_postgres::types::ToSql + Sync),
                    &difference_class as &(dyn tokio_postgres::types::ToSql + Sync),
                    &severity as &(dyn tokio_postgres::types::ToSql + Sync),
                    &decision as &(dyn tokio_postgres::types::ToSql + Sync),
                    &dedupe_key as &(dyn tokio_postgres::types::ToSql + Sync),
                ],
            )
            .await
            .map_err(db_err)?;
        match inserted {
            Some(row) => {
                let decision_id: Option<i64> = row.try_get("decision_id").ok();
                Ok((decision_id, true))
            }
            None => {
                let row = client
                    .query_one(
                        &format!(
                            "SELECT decision_id FROM {}.reconciliation_decisions WHERE dedupe_key = $1",
                            self.control_schema
                        ),
                        &[&dedupe_key],
                    )
                    .await
                    .map_err(db_err)?;
                let decision_id: i64 = row.try_get("decision_id").unwrap_or(0);
                Ok((Some(decision_id), false))
            }
        }
    }

    pub async fn create_operation_if_absent(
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
    ) -> Result<Option<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.deployment_operations \
               (operation_id, app_id, replica_index, node_id, operation_type, \
                priority, idempotency_key, config_hash, payload, requested_by) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10) \
             ON CONFLICT (idempotency_key) DO NOTHING \
             RETURNING operation_id, app_id, replica_index, node_id, operation_type, \
                       status, priority, idempotency_key, config_hash, payload, \
                       leader_generation, claimed_by, claim_expires_at, attempts, \
                       requested_by, last_error, result, created_at, updated_at, \
                       started_at, finished_at",
            self.control_schema
        );
        let row = client
            .query_opt(
                &sql,
                &[
                    &uuid::Uuid::parse_str(operation_id).map_err(|e| format!("invalid operation_id: {e}"))?,
                    &uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?,
                    &replica_index,
                    &node_id,
                    &operation_type,
                    &priority,
                    &idempotency_key,
                    &config_hash,
                    &payload,
                    &requested_by,
                ],
            )
            .await
            .map_err(db_err)?;
        Ok(row)
    }

    pub async fn link_reconciliation_operation(&self, decision_id: i64, operation_id: &str) -> Result<bool, String> {
        let client = self.control().await?;
        let sql = format!(
            "UPDATE {}.reconciliation_decisions SET operation_id = $1 \
             WHERE decision_id = $2 AND operation_id IS NULL",
            self.control_schema
        );
        let n = client
            .execute(&sql, &[&operation_id, &decision_id])
            .await
            .map_err(db_err)?;
        Ok(n == 1)
    }

    pub async fn mark_reconciliation_resolved(&self, decision_id: i64) -> Result<bool, String> {
        let client = self.control().await?;
        let sql = format!(
            "UPDATE {}.reconciliation_decisions SET resolved_at = now() \
             WHERE decision_id = $1 AND resolved_at IS NULL",
            self.control_schema
        );
        let n = client
            .execute(&sql, &[&decision_id])
            .await
            .map_err(db_err)?;
        Ok(n == 1)
    }

    pub async fn insert_observation(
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
        observed_at: chrono::DateTime<chrono::Utc>,
        last_success_at: Option<&chrono::DateTime<chrono::Utc>>,
        source: &str,
    ) -> Result<i64, String> {
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.application_observations \
               (app_id, replica_index, node_id, actual_state, health_state, \
                config_hash, image_digest, resource_usage, detail, observed_at, last_success_at, source) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10, $11, $12) \
             RETURNING observation_id",
            self.control_schema
        );
        let row = client
            .query_one(
                &sql,
                &[
                    &uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?,
                    &replica_index,
                    &node_id,
                    &actual_state,
                    &health_state,
                    &config_hash,
                    &image_digest,
                    &resource_usage,
                    &detail,
                    &observed_at,
                    &last_success_at,
                    &source,
                ],
            )
            .await
            .map_err(db_err)?;
        let observation_id: i64 = row.try_get("observation_id").unwrap_or(0);
        Ok(observation_id)
    }

    pub async fn record_event(
        &self,
        app_id: &str,
        replica_index: Option<i32>,
        event: &str,
        detail: &serde_json::Value,
        actor: Option<&str>,
        leader_generation: Option<i64>,
    ) -> Result<i64, String> {
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.application_events \
               (app_id, replica_index, event, detail, actor, leader_generation) \
             VALUES ($1, $2, $3, $4::jsonb, $5, $6) \
             RETURNING event_id",
            self.control_schema
        );
        let row = client
            .query_one(
                &sql,
                &[
                    &uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?,
                    &replica_index,
                    &event,
                    &detail,
                    &actor,
                    &leader_generation,
                ],
            )
            .await
            .map_err(db_err)?;
        let event_id: i64 = row.try_get("event_id").unwrap_or(0);
        Ok(event_id)
    }

    pub async fn list_reconciliations(
        &self,
        app_id: Option<&str>,
        unresolved_only: bool,
        limit: i64,
    ) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT decision_id, app_id, replica_index, difference_class, severity, decision, \
                    dedupe_key, operation_id, resolved_at, created_at \
             FROM {}.reconciliation_decisions \
             WHERE ($1::text IS NULL OR app_id = $1) \
               AND ($2::bool IS NULL OR $2 = true) \
             ORDER BY created_at DESC LIMIT $3",
            self.control_schema
        );
        client
            .query(&sql, &[&app_id, &unresolved_only, &limit])
            .await
            .map_err(db_err)
    }

    pub async fn list_events(&self, app_id: Option<uuid::Uuid>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT event_id, app_id, replica_index, event, detail, actor, leader_generation, created_at \
             FROM {}.application_events \
             WHERE ($1::uuid IS NULL OR app_id = $1::uuid) \
             ORDER BY created_at DESC LIMIT $2",
            self.control_schema
        );
        client.query(&sql, &[&app_id, &limit]).await.map_err(db_err)
    }

    pub async fn get_application(&self, app_id: &str) -> Result<Option<Row>, String> {
        self.application_by_id(app_id).await
    }

    pub async fn list_placements(&self, app_id: &str) -> Result<Vec<Row>, String> {
        self.application_placements(app_id).await
    }

    pub async fn list_secret_refs(&self, app_id: &str) -> Result<Vec<Row>, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "SELECT secret_id, app_id, name, provider, ref, created_at, updated_at FROM {}.application_secret_refs WHERE app_id=$1 ORDER BY name",
            self.registry_schema
        );
        client.query(&sql, &[&app_uuid]).await.map_err(db_err)
    }

    pub async fn upsert_secret_ref(&self, app_id: &str, name: &str, provider: &str, reference: &str) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "INSERT INTO {}.application_secret_refs (secret_id, app_id, name, provider, ref) VALUES ($1,$2,$3,$4,$5) ON CONFLICT (app_id, name) DO UPDATE SET provider=EXCLUDED.provider, ref=EXCLUDED.ref, updated_at=now() RETURNING secret_id, app_id, name, provider, ref, created_at, updated_at",
            self.registry_schema
        );
        client.query_one(&sql, &[&uuid::Uuid::new_v4(), &app_uuid, &name, &provider, &reference]).await.map_err(db_err)
    }

    pub async fn delete_secret_ref(&self, app_id: &str, name: &str) -> Result<bool, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!("DELETE FROM {}.application_secret_refs WHERE app_id=$1 AND name=$2", self.registry_schema);
        let n = client.execute(&sql, &[&app_uuid, &name]).await.map_err(db_err)?;
        Ok(n > 0)
    }

    pub async fn list_app_git_sources(&self, app_id: &str) -> Result<Vec<Row>, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "SELECT source_id, app_id, provider, repo_url, branch, commit_sha, deploy_key_ref, webhook_secret_ref, auto_deploy, config, created_at, updated_at FROM {}.application_git_sources WHERE app_id=$1 ORDER BY created_at DESC",
            self.registry_schema
        );
        client.query(&sql, &[&app_uuid]).await.map_err(db_err)
    }

    pub async fn upsert_app_git_source(&self, app_id: &str, source_id: Option<&str>, provider: &str, repo_url: &str, branch: &str, auto_deploy: bool, commit_sha: Option<&str>, deploy_key_ref: Option<&str>, webhook_secret_ref: Option<&str>, config: &serde_json::Value) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let sid = match source_id { Some(v) => uuid::Uuid::parse_str(v).map_err(|e| format!("invalid source_id: {e}"))?, None => uuid::Uuid::new_v4() };
        let client = self.registry().await?;
        let sql = format!(
            "INSERT INTO {}.application_git_sources (source_id, app_id, provider, repo_url, branch, commit_sha, deploy_key_ref, webhook_secret_ref, auto_deploy, config) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb) ON CONFLICT (source_id) DO UPDATE SET repo_url=EXCLUDED.repo_url, branch=EXCLUDED.branch, provider=EXCLUDED.provider, commit_sha=EXCLUDED.commit_sha, deploy_key_ref=EXCLUDED.deploy_key_ref, webhook_secret_ref=EXCLUDED.webhook_secret_ref, auto_deploy=EXCLUDED.auto_deploy, config=EXCLUDED.config, updated_at=now() RETURNING source_id, app_id, provider, repo_url, branch, commit_sha, deploy_key_ref, webhook_secret_ref, auto_deploy, config, created_at, updated_at",
            self.registry_schema
        );
        client.query_one(&sql, &[&sid, &app_uuid, &provider, &repo_url, &branch, &commit_sha, &deploy_key_ref, &webhook_secret_ref, &auto_deploy, config]).await.map_err(db_err)
    }

    pub async fn list_webhook_deliveries(&self, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT delivery_id, provider, provider_delivery_id, app_id, repo_url, event_type, ref_name, commit_sha, signature_valid, accepted, status, attempts, payload, error, created_at, processed_at FROM {}.webhook_deliveries ORDER BY created_at DESC LIMIT $1",
            self.control_schema
        );
        client.query(&sql, &[&limit]).await.map_err(db_err)
    }

    pub async fn list_platform_audit(&self, app_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT audit_id, app_id, actor, action, resource_type, resource_id, detail, created_at FROM {}.deployment_audit WHERE ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY created_at DESC LIMIT $2",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &limit]).await.map_err(db_err)
    }

    pub async fn app_id_for_repo(&self, repo_url: &str) -> Result<Option<String>, String> {
        let client = self.registry().await?;
        let sql = format!(
            "SELECT app_id::text FROM {}.application_git_sources WHERE repo_url=$1 AND auto_deploy=true ORDER BY updated_at DESC LIMIT 1",
            self.registry_schema
        );
        Ok(client.query_opt(&sql, &[&repo_url]).await.map_err(db_err)?.and_then(|r| r.try_get::<_, String>("app_id").ok()))
    }

    pub async fn list_app_environments(&self, app_id: &str) -> Result<Vec<Row>, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "SELECT id, app_id, name, desired_state, config, created_at, updated_at FROM {}.application_environments WHERE app_id=$1 ORDER BY name",
            self.registry_schema
        );
        client.query(&sql, &[&app_uuid]).await.map_err(db_err)
    }

    pub async fn create_app_environment(&self, app_id: &str, name: &str, desired_state: &str, config: &serde_json::Value) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "INSERT INTO {}.application_environments (app_id,name,desired_state,config) VALUES ($1,$2,$3,$4::jsonb) \
             ON CONFLICT (app_id,name) DO UPDATE SET desired_state=EXCLUDED.desired_state, config=EXCLUDED.config, updated_at=now() \
             RETURNING id, app_id, name, desired_state, config, created_at, updated_at",
            self.registry_schema
        );
        client.query_one(&sql, &[&app_uuid, &name, &desired_state, config]).await.map_err(db_err)
    }

    pub async fn list_app_domains(&self, app_id: Option<&str>) -> Result<Vec<Row>, String> {
        let client = self.registry().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT domain_id, app_id, environment_name, hostname, path_prefix, target_port, tls_enabled, tls_enabled AS tls_mode, status, dns_record_id, last_error, config, true AS enabled, created_at, updated_at, \
             domain_type, cloudflare_zone_id, cloudflare_record_id, proxied, dns_status, verification_status, certificate_status, last_checked_at \
             FROM {}.application_domains WHERE deleted_at IS NULL AND ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY hostname",
            self.registry_schema
        );
        client.query(&sql, &[&app_uuid]).await.map_err(db_err)
    }

    pub async fn create_app_domain(&self, app_id: &str, environment_name: &str, hostname: &str, path_prefix: &str, target_port: i32, tls_mode: &str, domain_type: &str) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.registry().await?;
        let tls_enabled = !matches!(tls_mode, "disabled" | "off" | "false");
        let sql = format!(
            "INSERT INTO {}.application_domains (app_id, environment_name, hostname, path_prefix, target_port, tls_enabled, domain_type) \
             VALUES ($1,$2,$3,$4,$5,$6,$7) \
             ON CONFLICT (hostname, path_prefix) WHERE deleted_at IS NULL DO UPDATE SET app_id=EXCLUDED.app_id, environment_name=EXCLUDED.environment_name, target_port=EXCLUDED.target_port, tls_enabled=EXCLUDED.tls_enabled, domain_type=EXCLUDED.domain_type, updated_at=now() \
             RETURNING domain_id, app_id, environment_name, hostname, path_prefix, target_port, tls_enabled, tls_enabled AS tls_mode, status, dns_record_id, last_error, config, true AS enabled, created_at, updated_at, \
             domain_type, cloudflare_zone_id, cloudflare_record_id, proxied, dns_status, verification_status, certificate_status, last_checked_at",
            self.registry_schema
        );
        client.query_one(&sql, &[&app_uuid, &environment_name, &hostname, &path_prefix, &target_port, &tls_enabled, &domain_type]).await.map_err(db_err)
    }

    pub async fn get_platform_setting(&self, key: &str) -> Result<Option<String>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT value FROM {}.platform_settings WHERE key=$1",
            self.control_schema
        );
        let row = client.query_opt(&sql, &[&key]).await.map_err(db_err)?;
        Ok(row.map(|r| r.get::<_, String>("value")))
    }

    pub async fn set_platform_setting(&self, key: &str, value: &str) -> Result<(), String> {
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.platform_settings (key, value) VALUES ($1,$2) \
             ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
            self.control_schema
        );
        client.execute(&sql, &[&key, &value]).await.map_err(db_err)?;
        Ok(())
    }

    pub async fn delete_platform_setting(&self, key: &str) -> Result<(), String> {
        let client = self.control().await?;
        let sql = format!("DELETE FROM {}.platform_settings WHERE key=$1", self.control_schema);
        client.execute(&sql, &[&key]).await.map_err(db_err)?;
        Ok(())
    }

    pub async fn replace_cloudflare_zones(&self, zones: &[serde_json::Value]) -> Result<(), String> {
        let mut client = self.control().await?;
        let tx = client.transaction().await.map_err(db_err)?;
        let clear = format!("DELETE FROM {}.cloudflare_zones", self.control_schema);
        tx.execute(&clear, &[]).await.map_err(db_err)?;
        let insert = format!(
            "INSERT INTO {}.cloudflare_zones (zone_id, name, status) VALUES ($1,$2,$3) \
             ON CONFLICT (zone_id) DO UPDATE SET name=EXCLUDED.name, status=EXCLUDED.status",
            self.control_schema
        );
        for z in zones {
            let id = z.get("id").and_then(|v| v.as_str()).unwrap_or("");
            let name = z.get("name").and_then(|v| v.as_str()).unwrap_or("");
            let status = z.get("status").and_then(|v| v.as_str()).unwrap_or("");
            if id.is_empty() { continue; }
            tx.execute(&insert, &[&id, &name, &status]).await.map_err(db_err)?;
        }
        tx.commit().await.map_err(db_err)?;
        Ok(())
    }

    pub async fn list_cloudflare_zones(&self) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT zone_id, name, status, created_at FROM {}.cloudflare_zones ORDER BY name",
            self.control_schema
        );
        client.query(&sql, &[]).await.map_err(db_err)
    }

    pub async fn update_app_domain(
        &self,
        domain_id: &str,
        domain_type: &str,
        cloudflare_zone_id: Option<&str>,
        cloudflare_record_id: Option<&str>,
        proxied: bool,
        status: &str,
        dns_status: &str,
        verification_status: &str,
        certificate_status: &str,
        last_error: Option<&str>,
    ) -> Result<Row, String> {
        let uuid = uuid::Uuid::parse_str(domain_id).map_err(|e| format!("invalid domain_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "UPDATE {}.application_domains SET domain_type=$2, cloudflare_zone_id=$3, cloudflare_record_id=$4, \
             proxied=$5, status=$6, dns_status=$7, verification_status=$8, certificate_status=$9, \
             last_error=$10, last_checked_at=now(), updated_at=now() WHERE domain_id=$1 \
             RETURNING domain_id, app_id, environment_name, hostname, path_prefix, target_port, tls_enabled, \
             tls_enabled AS tls_mode, status, dns_record_id, last_error, config, true AS enabled, created_at, updated_at",
            self.registry_schema
        );
        client.query_one(&sql, &[&uuid, &domain_type, &cloudflare_zone_id, &cloudflare_record_id, &proxied, &status, &dns_status, &verification_status, &certificate_status, &last_error]).await.map_err(db_err)
    }

    pub async fn delete_app_domain(&self, domain_id: &str) -> Result<Option<String>, String> {
        let uuid = uuid::Uuid::parse_str(domain_id).map_err(|e| format!("invalid domain_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "UPDATE {}.application_domains SET deleted_at=now(), status='REMOVED', updated_at=now() \
             WHERE domain_id=$1 AND deleted_at IS NULL RETURNING hostname",
            self.registry_schema
        );
        let row = client.query_opt(&sql, &[&uuid]).await.map_err(db_err)?;
        Ok(row.map(|r| r.get::<_, String>("hostname")))
    }

    pub async fn get_app_domain(&self, domain_id: &str) -> Result<Option<Row>, String> {
        let uuid = uuid::Uuid::parse_str(domain_id).map_err(|e| format!("invalid domain_id: {e}"))?;
        let client = self.registry().await?;
        let sql = format!(
            "SELECT domain_id, app_id, environment_name, hostname, path_prefix, target_port, tls_enabled, \
             tls_enabled AS tls_mode, status, dns_record_id, last_error, config, true AS enabled, created_at, updated_at, \
             domain_type, cloudflare_zone_id, cloudflare_record_id, proxied, dns_status, verification_status, certificate_status \
             FROM {}.application_domains WHERE domain_id=$1 AND deleted_at IS NULL",
            self.registry_schema
        );
        Ok(client.query_opt(&sql, &[&uuid]).await.map_err(db_err)?)
    }

    pub async fn disable_ingress_route(&self, hostname: &str, path_prefix: &str) -> Result<(), String> {
        let client = self.control().await?;
        let sql = format!(
            "UPDATE {}.ingress_desired_routes SET enabled=false, updated_at=now() \
             WHERE hostname=$1 AND path_prefix=$2",
            self.control_schema
        );
        client.execute(&sql, &[&hostname, &path_prefix]).await.map_err(db_err)?;
        Ok(())
    }

    pub async fn list_ingress_routes(&self, app_id: Option<&str>) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT route_id, app_id, environment_name, hostname, path_prefix, target_host, target_port, target_node_id, tls_enabled, enabled, source, leader_generation, created_at, updated_at \
             FROM {}.ingress_desired_routes WHERE ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY hostname, path_prefix",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid]).await.map_err(db_err)
    }

    pub async fn upsert_ingress_route(&self, app_id: &str, environment_name: &str, hostname: &str, path_prefix: &str, target_host: Option<&str>, target_port: i32, target_node_id: Option<&str>, enabled: bool, source: &str) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.ingress_desired_routes (app_id, environment_name, hostname, path_prefix, target_host, target_port, target_node_id, enabled, source) \
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) \
             ON CONFLICT (hostname, path_prefix) DO UPDATE SET app_id=EXCLUDED.app_id, environment_name=EXCLUDED.environment_name, target_host=EXCLUDED.target_host, target_port=EXCLUDED.target_port, target_node_id=EXCLUDED.target_node_id, enabled=EXCLUDED.enabled, source=EXCLUDED.source, updated_at=now() \
             RETURNING route_id, app_id, environment_name, hostname, path_prefix, target_host, target_port, target_node_id, enabled, source, leader_generation, created_at, updated_at",
            self.control_schema
        );
        client.query_one(&sql, &[&app_uuid, &environment_name, &hostname, &path_prefix, &target_host, &target_port, &target_node_id, &enabled, &source]).await.map_err(db_err)
    }

    pub async fn create_deployment_request(&self, app_id: &str, environment_name: &str, source_type: &str, source_ref: Option<&str>, commit_sha: Option<&str>, image_ref: Option<&str>, requested_by: Option<&str>, idempotency_key: &str, payload: &serde_json::Value) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.deployment_requests (app_id, environment_name, source_type, source_ref, commit_sha, image_ref, requested_by, idempotency_key, payload) \
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb) \
             ON CONFLICT (idempotency_key) DO UPDATE SET updated_at=now() \
             RETURNING request_id, app_id, environment_name, source_type, source_ref, commit_sha, image_ref, status, requested_by, leader_generation, claimed_by, idempotency_key, payload, result, error, created_at, updated_at, started_at, finished_at",
            self.control_schema
        );
        client.query_one(&sql, &[&app_uuid, &environment_name, &source_type, &source_ref, &commit_sha, &image_ref, &requested_by, &idempotency_key, payload]).await.map_err(db_err)
    }

    pub async fn record_webhook_delivery(&self, provider: &str, provider_delivery_id: &str, app_id: Option<&str>, event_type: &str, ref_name: Option<&str>, commit_sha: Option<&str>, signature_valid: bool, accepted: bool, status: &str, payload: &serde_json::Value, error: Option<&str>, repo_url: Option<&str>) -> Result<(Row, bool), String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let row = client.query_opt(
            &format!(
                "INSERT INTO {}.webhook_deliveries (provider, provider_delivery_id, app_id, repo_url, event_type, ref_name, commit_sha, signature_valid, accepted, status, payload, error) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12) ON CONFLICT (provider, provider_delivery_id) DO NOTHING RETURNING delivery_id, provider, provider_delivery_id, app_id, repo_url, event_type, ref_name, commit_sha, signature_valid, accepted, status, attempts, payload, error, created_at, processed_at",
                self.control_schema
            ),
            &[&provider, &provider_delivery_id, &app_uuid, &repo_url, &event_type, &ref_name, &commit_sha, &signature_valid, &accepted, &status, payload, &error],
        ).await.map_err(db_err)?;
        if let Some(r) = row { return Ok((r, true)); }
        let existing = client.query_one(
            &format!("SELECT delivery_id, provider, provider_delivery_id, app_id, repo_url, event_type, ref_name, commit_sha, signature_valid, accepted, status, attempts, payload, error, created_at, processed_at FROM {}.webhook_deliveries WHERE provider=$1 AND provider_delivery_id=$2", self.control_schema),
            &[&provider, &provider_delivery_id],
        ).await.map_err(db_err)?;
        Ok((existing, false))
    }

    pub async fn list_deployment_requests(&self, app_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT request_id, app_id, environment_name, source_type, source_ref, commit_sha, image_ref, status, requested_by, leader_generation, claimed_by, idempotency_key, payload, result, error, created_at, updated_at, started_at, finished_at \
             FROM {}.deployment_requests WHERE ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY created_at DESC LIMIT $2",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &limit]).await.map_err(db_err)
    }

    pub async fn create_build_job_if_absent(&self, request_id: &str, app_id: &str, environment_name: &str, repo_url: &str, ref_val: Option<&str>, commit_sha: Option<&str>, payload: &serde_json::Value) -> Result<Row, String> {
        let request_uuid = uuid::Uuid::parse_str(request_id).map_err(|e| format!("invalid request_id: {e}"))?;
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.build_jobs (request_id, app_id, environment_name, repo_url, ref, commit_sha, payload) \
             VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb) \
             ON CONFLICT (request_id, commit_sha, ref) DO UPDATE SET updated_at=now() \
             RETURNING job_id, request_id, app_id, environment_name, source_id, repo_url, ref, commit_sha, image_ref, status, attempts, claimed_by, claim_expires_at, leader_generation, payload, result, error, log_ref, created_at, updated_at, started_at, finished_at",
            self.control_schema
        );
        client.query_one(&sql, &[&request_uuid, &app_uuid, &environment_name, &repo_url, &ref_val, &commit_sha, payload]).await.map_err(db_err)
    }

    pub async fn claim_next_build_job(&self, worker_id: &str, generation: i64, claim_ttl_seconds: i64) -> Result<Option<Row>, String> {
        let client = self.control().await?;
        let row = client.query_opt(
            &format!(
                "UPDATE {}.build_jobs SET status='CLAIMED', claimed_by=$1, claim_expires_at=now() + ($2::text::interval), updated_at=now(), leader_generation=$3 \
                 WHERE job_id = ( \
                     SELECT job_id FROM {}.build_jobs WHERE status='PENDING' ORDER BY created_at ASC LIMIT 1 FOR UPDATE SKIP LOCKED \
                 ) RETURNING job_id, request_id, app_id, environment_name, source_id, repo_url, ref, commit_sha, image_ref, status, attempts, claimed_by, claim_expires_at, leader_generation, payload, result, error, log_ref, created_at, updated_at, started_at, finished_at",
                self.control_schema, self.control_schema
            ),
            &[&worker_id, &format!("{} seconds", claim_ttl_seconds), &generation],
        ).await.map_err(db_err)?;
        Ok(row)
    }

    pub async fn mark_build_job_running(&self, job_id: &uuid::Uuid, generation: i64) -> Result<Row, String> {
        let client = self.control().await?;
        let row = client.query_one(
            &format!(
                "UPDATE {}.build_jobs SET status='BUILDING', started_at=now(), updated_at=now(), leader_generation=$2 \
                 WHERE job_id=$1 AND status='CLAIMED' AND (claim_expires_at IS NULL OR claim_expires_at > now()) \
                 RETURNING job_id, request_id, app_id, environment_name, source_id, repo_url, ref, commit_sha, image_ref, status, attempts, claimed_by, claim_expires_at, leader_generation, payload, result, error, log_ref, created_at, updated_at, started_at, finished_at",
                self.control_schema
            ),
            &[job_id, &generation],
        ).await.map_err(db_err)?;
        Ok(row)
    }

    pub async fn finish_build_job(&self, job_id: &uuid::Uuid, status: &str, image_ref: Option<&str>, result: &serde_json::Value, error: Option<&str>) -> Result<Row, String> {
        let client = self.control().await?;
        let row = client.query_one(
            &format!(
                "UPDATE {}.build_jobs SET status=$2, image_ref=COALESCE($3, image_ref), result=$4::jsonb, error=$5, updated_at=now(), finished_at=now() \
                 WHERE job_id=$1 \
                 RETURNING job_id, request_id, app_id, environment_name, source_id, repo_url, ref, commit_sha, image_ref, status, attempts, claimed_by, claim_expires_at, leader_generation, payload, result, error, log_ref, created_at, updated_at, started_at, finished_at",
                self.control_schema
            ),
            &[job_id, &status, &image_ref, result, &error],
        ).await.map_err(db_err)?;
        Ok(row)
    }

    pub async fn list_build_jobs(&self, app_id: Option<&str>, request_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let request_uuid = match request_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid request_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT job_id, request_id, app_id, environment_name, source_id, repo_url, ref, commit_sha, image_ref, status, attempts, claimed_by, claim_expires_at, leader_generation, payload, result, error, log_ref, created_at, updated_at, started_at, finished_at \
             FROM {}.build_jobs WHERE ($1::uuid IS NULL OR app_id=$1::uuid) AND ($2::uuid IS NULL OR request_id=$2::uuid) ORDER BY created_at DESC LIMIT $3",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &request_uuid, &limit]).await.map_err(db_err)
    }

    pub async fn create_backup_plan(&self, app_id: &str, environment_name: &str, name: &str, schedule_cron: Option<&str>, retention_days: i32, config: &serde_json::Value) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.backup_plans (app_id, environment_name, name, schedule_cron, retention_days, config) \
             VALUES ($1,$2,$3,$4,$5,$6::jsonb) \
             RETURNING plan_id, app_id, environment_name, name, schedule_cron, retention_days, enabled, config, leader_generation, created_at, updated_at",
            self.control_schema
        );
        client.query_one(&sql, &[&app_uuid, &environment_name, &name, &schedule_cron, &retention_days, config]).await.map_err(db_err)
    }

    pub async fn list_backup_plans(&self, app_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT plan_id, app_id, environment_name, name, schedule_cron, retention_days, enabled, config, leader_generation, created_at, updated_at \
             FROM {}.backup_plans WHERE ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY created_at DESC LIMIT $2",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &limit]).await.map_err(db_err)
    }

    pub async fn create_backup_run(&self, plan_id: &str, app_id: &str, environment_name: &str) -> Result<Row, String> {
        let plan_uuid = uuid::Uuid::parse_str(plan_id).map_err(|e| format!("invalid plan_id: {e}"))?;
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.backup_runs (plan_id, app_id, environment_name) VALUES ($1,$2,$3) \
             RETURNING run_id, plan_id, app_id, environment_name, status, artifact_uri, size_bytes, checksum, started_at, finished_at, error, created_at",
            self.control_schema
        );
        client.query_one(&sql, &[&plan_uuid, &app_uuid, &environment_name]).await.map_err(db_err)
    }

    pub async fn list_backup_runs(&self, app_id: Option<&str>, plan_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let plan_uuid = match plan_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid plan_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT run_id, plan_id, app_id, environment_name, status, artifact_uri, size_bytes, checksum, started_at, finished_at, error, created_at \
             FROM {}.backup_runs WHERE ($1::uuid IS NULL OR app_id=$1::uuid) AND ($2::uuid IS NULL OR plan_id=$2::uuid) ORDER BY created_at DESC LIMIT $3",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &plan_uuid, &limit]).await.map_err(db_err)
    }

    pub async fn finish_backup_run(&self, run_id: &uuid::Uuid, status: &str, artifact_uri: Option<&str>, size_bytes: Option<i64>, checksum: Option<&str>, error: Option<&str>) -> Result<Row, String> {
        let client = self.control().await?;
        let row = client.query_one(
            &format!(
                "UPDATE {}.backup_runs SET status=$2, artifact_uri=COALESCE($3, artifact_uri), size_bytes=COALESCE($4, size_bytes), checksum=COALESCE($5, checksum), error=$6, finished_at=now(), updated_at=now() \
                 WHERE run_id=$1 RETURNING run_id, plan_id, app_id, environment_name, status, artifact_uri, size_bytes, checksum, started_at, finished_at, error, created_at",
                self.control_schema
            ),
            &[run_id, &status, &artifact_uri, &size_bytes, &checksum, &error],
        ).await.map_err(db_err)?;
        Ok(row)
    }

    pub async fn set_retention_policy(&self, scope: &str, target_table: &str, days: i32, enabled: bool, updated_by: Option<&str>) -> Result<Row, String> {
        let client = self.control().await?;
        let row = client.query_one(
            &format!(
                "INSERT INTO {}.retention_policies (scope, target_table, days, enabled, updated_by) VALUES ($1,$2,$3,$4,$5) \
                 ON CONFLICT (scope, target_table) DO UPDATE SET days=EXCLUDED.days, enabled=EXCLUDED.enabled, updated_by=EXCLUDED.updated_by, updated_at=now() \
                 RETURNING policy_id, scope, target_table, days, enabled, updated_by, updated_at",
                self.control_schema
            ),
            &[&scope, &target_table, &days, &enabled, &updated_by],
        ).await.map_err(db_err)?;
        Ok(row)
    }

    pub async fn list_retention_policies(&self) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let sql = format!(
            "SELECT policy_id, scope, target_table, days, enabled, updated_by, updated_at FROM {}.retention_policies ORDER BY scope, target_table",
            self.control_schema
        );
        client.query(&sql, &[]).await.map_err(db_err)
    }

    pub async fn record_prune_run(&self, scope: &str, target_table: &str, deleted_rows: i64, status: &str, error: Option<&str>) -> Result<Row, String> {
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.prune_runs (scope, target_table, deleted_rows, status, error) VALUES ($1,$2,$3,$4,$5) \
             RETURNING prune_id, scope, target_table, started_at, finished_at, deleted_rows, status, error",
            self.control_schema
        );
        client.query_one(&sql, &[&scope, &target_table, &deleted_rows, &status, &error]).await.map_err(db_err)
    }

    pub async fn create_notification_channel(&self, app_id: Option<&str>, environment_name: &str, name: &str, provider: &str, config: &serde_json::Value) -> Result<Row, String> {
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.notification_channels (app_id, environment_name, name, provider, config) \
             VALUES ($1,$2,$3,$4,$5::jsonb) \
             RETURNING channel_id, app_id, environment_name, name, provider, config, enabled, created_at, updated_at",
            self.control_schema
        );
        client.query_one(&sql, &[&app_uuid, &environment_name, &name, &provider, config]).await.map_err(db_err)
    }

    pub async fn list_notification_channels(&self, app_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT channel_id, app_id, environment_name, name, provider, config, enabled, created_at, updated_at \
             FROM {}.notification_channels WHERE ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY created_at DESC LIMIT $2",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &limit]).await.map_err(db_err)
    }

    pub async fn create_notification_subscription(&self, app_id: &str, environment_name: &str, channel_id: &str, event_types: &serde_json::Value) -> Result<Row, String> {
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let channel_uuid = uuid::Uuid::parse_str(channel_id).map_err(|e| format!("invalid channel_id: {e}"))?;
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.notification_subscriptions (app_id, environment_name, channel_id, event_types) \
             VALUES ($1,$2,$3,$4::jsonb) \
             RETURNING subscription_id, app_id, environment_name, channel_id, event_types, enabled, created_at",
            self.control_schema
        );
        client.query_one(&sql, &[&app_uuid, &environment_name, &channel_uuid, event_types]).await.map_err(db_err)
    }

    pub async fn list_notification_subscriptions(&self, app_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT subscription_id, app_id, environment_name, channel_id, event_types, enabled, created_at \
             FROM {}.notification_subscriptions WHERE ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY created_at DESC LIMIT $2",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &limit]).await.map_err(db_err)
    }

    pub async fn record_notification_delivery(&self, subscription_id: &str, channel_id: &str, app_id: &str, environment_name: &str, event_type: &str, dedupe_key: &str) -> Result<Row, String> {
        let sub_uuid = uuid::Uuid::parse_str(subscription_id).map_err(|e| format!("invalid subscription_id: {e}"))?;
        let channel_uuid = uuid::Uuid::parse_str(channel_id).map_err(|e| format!("invalid channel_id: {e}"))?;
        let app_uuid = uuid::Uuid::parse_str(app_id).map_err(|e| format!("invalid app_id: {e}"))?;
        let client = self.control().await?;
        let sql = format!(
            "INSERT INTO {}.notification_deliveries (subscription_id, channel_id, app_id, environment_name, event_type, dedupe_key) \
             VALUES ($1,$2,$3,$4,$5,$6) \
             ON CONFLICT (dedupe_key) DO NOTHING \
             RETURNING delivery_id, subscription_id, channel_id, app_id, environment_name, event_type, dedupe_key, status, attempts, last_error, created_at, updated_at",
            self.control_schema
        );
        client.query_one(&sql, &[&sub_uuid, &channel_uuid, &app_uuid, &environment_name, &event_type, &dedupe_key]).await.map_err(db_err)
    }

    pub async fn list_notification_deliveries(&self, app_id: Option<&str>, limit: i64) -> Result<Vec<Row>, String> {
        let client = self.control().await?;
        let app_uuid = match app_id { Some(v) => Some(uuid::Uuid::parse_str(v).map_err(|e| format!("invalid app_id: {e}"))?), None => None };
        let sql = format!(
            "SELECT delivery_id, subscription_id, channel_id, app_id, environment_name, event_type, dedupe_key, status, attempts, last_error, created_at, updated_at \
             FROM {}.notification_deliveries WHERE ($1::uuid IS NULL OR app_id=$1::uuid) ORDER BY created_at DESC LIMIT $2",
            self.control_schema
        );
        client.query(&sql, &[&app_uuid, &limit]).await.map_err(db_err)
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
