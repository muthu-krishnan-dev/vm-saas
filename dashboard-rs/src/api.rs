use std::collections::{BTreeMap, HashMap};

use axum::{
    extract::{Extension, Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response, Json},
};
use chrono::{DateTime, Utc};
use serde_json::{json, Value};
use uuid::Uuid;

use crate::{auth, cloudflare, models::{LoginRequest, NodeRow, NodeView}, util::{clamp_limit, iso, now, parse_offset}, AppState};

const DOMAIN_FIELDS: &[(&str, &str)] = &[
    ("domain_id","domainId"),("app_id","appId"),("environment_name","environmentName"),
    ("hostname","hostname"),("path_prefix","pathPrefix"),("target_port","targetPort"),
    ("tls_enabled","tlsEnabled"),("tls_mode","tlsMode"),("status","status"),
    ("dns_record_id","dnsRecordId"),("last_error","lastError"),("config","config"),
    ("enabled","enabled"),("created_at","createdAt"),("updated_at","updatedAt"),
    ("domain_type","domainType"),("cloudflare_zone_id","cloudflareZoneId"),
    ("cloudflare_record_id","cloudflareRecordId"),("proxied","proxied"),
    ("dns_status","dnsStatus"),("verification_status","verificationStatus"),
    ("certificate_status","certificateStatus"),("last_checked_at","lastCheckedAt"),
];

pub async fn healthz() -> impl IntoResponse { Json(json!({"ok": true})) }

pub async fn api_not_found() -> impl IntoResponse {
    (StatusCode::NOT_FOUND, Json(json!({"error":"not found"})))
}

pub async fn auth_status(State(state): State<AppState>, headers: HeaderMap, uri: axum::http::Uri) -> Response {
    match auth::identity(&state, &headers, &uri) {
        Some(id) => Json(json!({"ok": true, "authenticated": true, "username": id.username, "role": id.role})).into_response(),
        None => (StatusCode::UNAUTHORIZED, Json(json!({"error":"unauthorized","authenticated": false}))).into_response(),
    }
}

pub async fn login(State(state): State<AppState>, headers: HeaderMap, Json(payload): Json<LoginRequest>) -> Response {
    let username = payload.username.unwrap_or_default();
    let password = payload.password.unwrap_or_default();
    if let Some(identity) = state.auth.authenticate(&username, &password) {
        let session_id = state.auth.create_session(&identity.username, &identity.role);
        let mut response = Json(json!({
            "ok": true,
            "username": identity.username,
            "role": identity.role,
            "token": state.auth.dashboard_token
        })).into_response();
        response.headers_mut().insert(axum::http::header::SET_COOKIE, auth::session_cookie_header(&headers, Some(&session_id)).parse().unwrap());
        return response;
    }
    (StatusCode::UNAUTHORIZED, Json(json!({"error":"invalid credentials"}))).into_response()
}

pub async fn logout(State(state): State<AppState>, headers: HeaderMap) -> Response {
    if let Some(raw) = headers.get(axum::http::header::COOKIE).and_then(|v| v.to_str().ok()) {
        for part in raw.split(';') {
            let mut it = part.trim().splitn(2, '=');
            let k = it.next().unwrap_or("").trim();
            let v = it.next().unwrap_or("").trim();
            if k == "fleet_dashboard_session" {
                state.auth.delete_session(v);
            }
        }
    }
    let mut response = Json(json!({"ok": true})).into_response();
    response.headers_mut().insert(axum::http::header::SET_COOKIE, auth::session_cookie_header(&headers, None).parse().unwrap());
    response
}

fn db_unavailable() -> Response {
    (StatusCode::SERVICE_UNAVAILABLE, Json(json!({"error":"database unavailable"}))).into_response()
}

fn require_role(identity: Option<&auth::Identity>, required: &str) -> Option<Response> {
    let Some(identity) = identity else {
        return Some((StatusCode::UNAUTHORIZED, Json(json!({"error":"unauthorized"}))).into_response());
    };
    let allowed = matches!((required, identity.role.as_str()),
        ("viewer", "viewer" | "operator" | "admin") |
        ("operator", "operator" | "admin") |
        ("admin", "admin"));
    if allowed { None } else {
        Some((StatusCode::FORBIDDEN, Json(json!({"error":"forbidden","requiredRole":required}))).into_response())
    }
}

fn actor_name(identity: &auth::Identity) -> &str {
    if identity.username.is_empty() { "system" } else { &identity.username }
}

pub async fn overview(State(state): State<AppState>) -> Response {
    let (views_res, ctrl_res) = tokio::join!(build_node_views(&state), state.db.control_snapshot(0));
    match views_res {
        Ok((views, leadership, _, _)) => {
            let rotation_json = ctrl_res.ok().and_then(|v| v.get("rotation").cloned()).unwrap_or(Value::Null);
            Json(build_overview_json(&views, leadership, &rotation_json)).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

pub async fn nodes(State(state): State<AppState>) -> Response {
    match build_node_views(&state).await {
        Ok((views, leadership, _, nodes)) => {
            let leader_node_id = holder_to_node_id(leadership.get("holder").and_then(|v| v.as_str()), &nodes);
            Json(json!({
                "generated_at": iso(Some(now())),
                "stale_after_seconds": state.cfg.stale_after_seconds,
                "leader_node_id": leader_node_id,
                "nodes": views,
            })).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

pub async fn leadership(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match build_leadership_payload(&state, limit).await {
        Ok(v) => Json(v).into_response(),
        Err(_) => db_unavailable(),
    }
}

pub async fn rotation(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    let offset = parse_offset(q.get("offset").cloned());
    let (state_res, history_res) = tokio::join!(
        state.db.rotation_state(),
        state.db.rotation_history(limit + 1, offset)
    );
    let state_row = match state_res { Ok(v) => v, Err(_) => return db_unavailable() };
    let history_rows = match history_res { Ok(v) => v, Err(_) => return db_unavailable() };
    let mut history: Vec<Value> = history_rows.iter().map(public_history_row).collect();
    let has_more = (history.len() as i64) > limit;
    history.truncate(limit as usize);
    Json(json!({
        "generated_at": iso(Some(now())),
        "state": rotation_summary(state_row.as_ref()),
        "history": history,
        "has_more": has_more,
    })).into_response()
}

pub async fn recovery(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    let (counts_res, jobs_res) = tokio::join!(
        state.db.recovery_counts(),
        state.db.recovery_jobs(limit)
    );
    let counts = match counts_res { Ok(v) => v, Err(_) => return db_unavailable() };
    let jobs = match jobs_res { Ok(v) => v, Err(_) => return db_unavailable() };
    let jobs_json: Vec<Value> = jobs.into_iter().map(|j| json!({
        "job_id": j.try_get::<_, uuid::Uuid>("job_id").ok().map(|v| v.to_string()),
        "node_id": j.try_get::<_, String>("node_id").ok(),
        "job_type": j.try_get::<_, String>("job_type").ok(),
        "status": j.try_get::<_, String>("status").ok(),
        "priority": j.try_get::<_, i32>("priority").ok(),
        "reason": j.try_get::<_, String>("reason").ok(),
        "attempts": j.try_get::<_, i32>("attempts").ok(),
        "claimed_by": j.try_get::<_, String>("claimed_by").ok(),
        "last_error": j.try_get::<_, Option<String>>("last_error").ok().flatten(),
        "created_at": iso(j.try_get::<_, DateTime<Utc>>("created_at").ok()),
        "updated_at": iso(j.try_get::<_, DateTime<Utc>>("updated_at").ok()),
        "started_at": iso(j.try_get::<_, DateTime<Utc>>("started_at").ok()),
        "finished_at": iso(j.try_get::<_, DateTime<Utc>>("finished_at").ok()),
    })).collect();
    let n = |k: &str| counts.get(k).and_then(|v| v.as_i64()).unwrap_or(0);
    Json(json!({
        "generated_at": iso(Some(now())),
        "counts": {
            "PENDING": n("PENDING"),
            "CLAIMED": n("CLAIMED"),
            "RUNNING": n("RUNNING"),
            "SUCCEEDED": n("SUCCEEDED"),
            "FAILED": n("FAILED"),
            "CANCELLED": n("CANCELLED"),
        },
        "jobs": jobs_json,
        "read_only": true,
    })).into_response()
}

pub async fn monitoring(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    let node_filter = q.get("node_id").cloned().filter(|s| !s.is_empty());
    // 2 DB round-trips max: (registry+monitoring latest in parallel) + one observations query
    let (views_res, obs_res, events_res) = tokio::join!(
        build_node_views(&state),
        state.db.observations_for_nodes(node_filter.as_deref(), 200),
        state.db.monitoring_events(limit)
    );
    let (views, _, _, _) = match views_res { Ok(v) => v, Err(_) => return db_unavailable() };
    let obs_rows = match obs_res { Ok(v) => v, Err(_) => return db_unavailable() };
    let mut by_node: BTreeMap<String, Vec<crate::models::HealthRow>> = BTreeMap::new();
    for o in obs_rows { by_node.entry(o.node_id.clone()).or_default().push(o); }
    let node_ids: Vec<String> = if let Some(n) = node_filter { vec![n] } else { views.iter().map(|v| v.base.node_id.clone()).collect() };
    let mut recent: Vec<Value> = Vec::new();
    let mut gaps: BTreeMap<String, Value> = BTreeMap::new();
    let mut series: BTreeMap<String, Value> = BTreeMap::new();
    for node_id in &node_ids {
        let obs = by_node.get(node_id).cloned().unwrap_or_default();
        series.insert(node_id.clone(), metric_series(&obs));
        gaps.insert(node_id.clone(), json!(detect_gaps(&obs, 7200, 10)));
        for o in &obs {
            recent.push(json!({
                "node_id": node_id,
                "health_state": o.health_state,
                "ssh_state": o.ssh_state,
                "runtime_state": o.runtime_state,
                "failure_category": o.failure_category,
                "observed_at": iso(o.observed_at),
                "metrics": public_metrics(&o.metrics),
            }));
        }
    }
    recent.sort_by(|a,b| b.get("observed_at").and_then(|v|v.as_str()).cmp(&a.get("observed_at").and_then(|v|v.as_str())));
    recent.truncate(limit as usize);
    let failures: Vec<Value> = views.iter().filter(|v| {
        matches!(v.health_state.as_deref(), Some("UNAVAILABLE"|"SUSPECT"|"UNKNOWN"|"WAKE_PENDING"|"RESUMING")) || v.consecutive_failures.unwrap_or(0) > 0
    }).map(|v| json!({
        "node_id": v.base.node_id, "health_state": v.health_state, "failure_category": v.failure_category,
        "failure_detail": v.failure_detail, "ssh_state": v.ssh_state, "consecutive_failures": v.consecutive_failures,
        "observed_at": v.observed_at, "stale": v.stale,
    })).collect();
    let events = match events_res { Ok(v) => v, Err(_) => return db_unavailable() };
    let events_json: Vec<Value> = events.into_iter().map(|e| json!({
        "node_id": e.try_get::<_, String>("node_id").ok(),
        "previous_health": e.try_get::<_, Option<String>>("previous_health").ok().flatten(),
        "new_health": e.try_get::<_, Option<String>>("new_health").ok().flatten(),
        "failure_category": e.try_get::<_, Option<String>>("failure_category").ok().flatten(),
        "occurred_at": iso(e.try_get::<_, DateTime<Utc>>("occurred_at").ok()),
    })).collect();
    Json(json!({
        "generated_at": iso(Some(now())),
        "observations": recent,
        "failures": failures,
        "events": events_json,
        "metrics_series": series,
        "monitoring_gaps": gaps,
        "notes": "CPU/memory trends are plotted only from metric keys actually stored in observations; no-probe cycles store guest_evidence only.",
    })).into_response()
}

pub async fn node_observations(State(state): State<AppState>, Path(id): Path<String>, Query(q): Query<HashMap<String,String>>) -> Response {
    if id.is_empty() || id.contains('/') { return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response(); }
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    let obs = match state.db.observations(&id, limit).await { Ok(v) => v, Err(_) => return db_unavailable() };
    let observations: Vec<Value> = obs.iter().map(|o| json!({
        "health_state": o.health_state,
        "ssh_state": o.ssh_state,
        "runtime_state": o.runtime_state,
        "failure_category": o.failure_category,
        "observed_at": iso(o.observed_at),
        "metrics": public_metrics(&o.metrics),
    })).collect();
    Json(json!({
        "node_id": id,
        "observations": observations,
        "metrics_series": metric_series(&obs),
        "monitoring_gaps": detect_gaps(&obs, 7200, 10),
    })).into_response()
}

fn redact_application_spec(spec: &Value) -> Value {
    match spec {
        Value::Object(map) => {
            let mut out = serde_json::Map::new();
            for (k, v) in map {
                if k == "environment" || k == "secretRefs" {
                    continue;
                }
                out.insert(k.clone(), v.clone());
            }
            if let Some(env_keys) = spec.get("environment").and_then(|v| v.as_object()) {
                out.insert("environmentKeys".to_string(), Value::Array(env_keys.keys().map(|k| Value::String(k.clone())).collect()));
            }
            if let Some(secret_keys) = spec.get("secretRefs").and_then(|v| v.as_object()) {
                out.insert("secretRefKeys".to_string(), Value::Array(secret_keys.keys().map(|k| Value::String(k.clone())).collect()));
            }
            Value::Object(out)
        }
        _ => json!({}),
    }
}

pub async fn applications(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    let offset = parse_offset(q.get("offset").cloned());
    match state.db.applications(limit, offset).await {
        Ok(rows) => {
            let items: Vec<Value> = rows.into_iter().map(|r| {
                let spec: Value = r.try_get::<_, Value>("spec").unwrap_or_else(|_| json!({}));
                let desired_state: String = r.try_get::<_, String>("desired_state").unwrap_or_default();
                json!({
                    "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "environment": r.try_get::<_, String>("environment").unwrap_or_default(),
                    "name": r.try_get::<_, String>("name").unwrap_or_default(),
                    "description": r.try_get::<_, String>("description").unwrap_or_default(),
                    "appType": r.try_get::<_, String>("app_type").unwrap_or_default(),
                    "image": r.try_get::<_, String>("image").unwrap_or_default(),
                    "spec": redact_application_spec(&spec),
                    "desiredState": desired_state,
                    "configVersion": r.try_get::<_, i64>("config_version").unwrap_or(0),
                    "createdAt": iso(r.try_get::<_, DateTime<Utc>>("created_at").ok()),
                    "updatedAt": iso(r.try_get::<_, DateTime<Utc>>("updated_at").ok()),
                    "deletedAt": iso(r.try_get::<_, Option<DateTime<Utc>>>("deleted_at").ok().flatten()),
                })
            }).collect();
            Json(json!({"generated_at": iso(Some(now())), "applications": items, "count": items.len()})).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

pub async fn application_by_id(State(state): State<AppState>, Path(id): Path<String>) -> Response {
    if id.is_empty() || id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    match state.db.application_by_id(&id).await {
        Ok(Some(row)) => {
            let spec: Value = row.try_get::<_, Value>("spec").unwrap_or_else(|_| json!({}));
            let placements = match state.db.application_placements(&id).await {
                Ok(rows) => {
                    rows.into_iter().map(|r| {
                        json!({
                            "placementId": r.try_get::<_, uuid::Uuid>("placement_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                            "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                            "replicaIndex": r.try_get::<_, i32>("replica_index").unwrap_or(0),
                            "nodeId": r.try_get::<_, String>("node_id").unwrap_or_default(),
                            "placementMode": r.try_get::<_, String>("placement_mode").unwrap_or_default(),
                            "actualState": r.try_get::<_, String>("actual_state").unwrap_or_default(),
                            "createdAt": iso(r.try_get::<_, DateTime<Utc>>("created_at").ok()),
                            "updatedAt": iso(r.try_get::<_, DateTime<Utc>>("updated_at").ok()),
                        })
                    }).collect::<Vec<_>>()
                }
                Err(_) => Vec::new(),
            };
            Json(json!({
                "appId": row.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                "environment": row.try_get::<_, String>("environment").unwrap_or_default(),
                "name": row.try_get::<_, String>("name").unwrap_or_default(),
                "description": row.try_get::<_, String>("description").unwrap_or_default(),
                "appType": row.try_get::<_, String>("app_type").unwrap_or_default(),
                "image": row.try_get::<_, String>("image").unwrap_or_default(),
                "spec": redact_application_spec(&spec),
                "desiredState": row.try_get::<_, String>("desired_state").unwrap_or_default(),
                "configVersion": row.try_get::<_, i64>("config_version").unwrap_or(0),
                "createdAt": iso(row.try_get::<_, DateTime<Utc>>("created_at").ok()),
                "updatedAt": iso(row.try_get::<_, DateTime<Utc>>("updated_at").ok()),
                "deletedAt": iso(row.try_get::<_, Option<DateTime<Utc>>>("deleted_at").ok().flatten()),
                "placements": placements,
            })).into_response()
        }
        Ok(None) => (StatusCode::NOT_FOUND, Json(json!({"error":"application not found"}))).into_response(),
        Err(_) => db_unavailable(),
    }
}

pub async fn application_operations(State(state): State<AppState>, Path(id): Path<String>, Query(q): Query<HashMap<String,String>>) -> Response {
    if id.is_empty() || id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    let Ok(app_id) = uuid::Uuid::parse_str(&id) else {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"invalid application id"}))).into_response();
    };
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.deployment_operations(Some(app_id), None, limit).await {
        Ok(rows) => {
            let items: Vec<Value> = rows.into_iter().map(|r| {
                let payload: Value = r.try_get::<_, Value>("payload").unwrap_or_else(|_| json!({}));
                json!({
                    "operationId": r.try_get::<_, uuid::Uuid>("operation_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "replicaIndex": r.try_get::<_, i32>("replica_index").unwrap_or(0),
                    "nodeId": r.try_get::<_, String>("node_id").unwrap_or_default(),
                    "operationType": r.try_get::<_, String>("operation_type").unwrap_or_default(),
                    "status": r.try_get::<_, String>("status").unwrap_or_default(),
                    "priority": r.try_get::<_, i32>("priority").unwrap_or(0),
                    "idempotencyKey": r.try_get::<_, String>("idempotency_key").unwrap_or_default(),
                    "configHash": r.try_get::<_, String>("config_hash").unwrap_or_default(),
                    "payload": payload,
                    "claimedBy": r.try_get::<_, Option<String>>("claimed_by").ok().flatten(),
                    "claimExpiresAt": iso(r.try_get::<_, Option<DateTime<Utc>>>("claim_expires_at").ok().flatten()),
                    "attempts": r.try_get::<_, i32>("attempts").unwrap_or(0),
                    "requestedBy": r.try_get::<_, Option<String>>("requested_by").ok().flatten(),
                    "lastError": r.try_get::<_, Option<String>>("last_error").ok().flatten(),
                    "result": r.try_get::<_, Option<Value>>("result").ok().flatten().unwrap_or(Value::Null),
                    "createdAt": iso(r.try_get::<_, DateTime<Utc>>("created_at").ok()),
                    "updatedAt": iso(r.try_get::<_, DateTime<Utc>>("updated_at").ok()),
                    "startedAt": iso(r.try_get::<_, Option<DateTime<Utc>>>("started_at").ok().flatten()),
                    "finishedAt": iso(r.try_get::<_, Option<DateTime<Utc>>>("finished_at").ok().flatten()),
                })
            }).collect();
            Json(json!({"generated_at": iso(Some(now())), "operations": items, "count": items.len()})).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

pub async fn application_observations_api(State(state): State<AppState>, Path(id): Path<String>, Query(q): Query<HashMap<String,String>>) -> Response {
    if id.is_empty() || id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    let offset = parse_offset(q.get("offset").cloned());
    match state.db.application_observations_paged(&id, limit, offset).await {
        Ok(rows) => {
            let items: Vec<Value> = rows.into_iter().map(|r| {
                let resource_usage: Value = r.try_get::<_, Value>("resource_usage").unwrap_or_else(|_| json!({}));
                let detail: Value = r.try_get::<_, Value>("detail").unwrap_or_else(|_| json!({}));
                json!({
                    "observationId": r.try_get::<_, i64>("observation_id").ok(),
                    "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "replicaIndex": r.try_get::<_, i32>("replica_index").unwrap_or(0),
                    "nodeId": r.try_get::<_, String>("node_id").unwrap_or_default(),
                    "actualState": r.try_get::<_, String>("actual_state").unwrap_or_default(),
                    "healthState": r.try_get::<_, String>("health_state").unwrap_or_default(),
                    "configHash": r.try_get::<_, Option<String>>("config_hash").ok().flatten(),
                    "imageDigest": r.try_get::<_, Option<String>>("image_digest").ok().flatten(),
                    "resourceUsage": resource_usage,
                    "detail": detail,
                    "observedAt": iso(r.try_get::<_, DateTime<Utc>>("observed_at").ok()),
                    "lastSuccessAt": iso(r.try_get::<_, Option<DateTime<Utc>>>("last_success_at").ok().flatten()),
                    "source": r.try_get::<_, String>("source").unwrap_or_default(),
                })
            }).collect();
            Json(json!({"generated_at": iso(Some(now())), "observations": items, "count": items.len()})).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

pub async fn container_logs(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(q): Query<HashMap<String,String>>,
) -> Response {
    if id.is_empty() || id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    let replica: u32 = q.get("replica").and_then(|v| v.parse().ok()).unwrap_or(0);
    let tail: u64 = q.get("tail").and_then(|v| v.parse().ok()).unwrap_or(100);

    let app_row = match state.db.application_by_id(&id).await {
        Ok(Some(r)) => r,
        Ok(None) => return (StatusCode::NOT_FOUND, Json(json!({"error":"application not found"}))).into_response(),
        Err(_) => return db_unavailable(),
    };
    let app_uuid: uuid::Uuid = match app_row.try_get::<_, uuid::Uuid>("app_id") {
        Ok(u) => u,
        Err(_) => return (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error":"invalid application id"}))).into_response(),
    };

    let placements = match state.db.application_placements(&id).await {
        Ok(rows) => rows,
        Err(_) => return db_unavailable(),
    };
    let placement = placements.iter().find(|r| {
        r.try_get::<_, i32>("replica_index").unwrap_or(0) == replica as i32
    });
    let Some(placement_row) = placement else {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"no placement for replica"}))).into_response();
    };
    let node_id: String = match placement_row.try_get::<_, String>("node_id") {
        Ok(n) => n,
        Err(_) => return (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error":"invalid node id"}))).into_response(),
    };

    let node_row = match state.db.node_by_id(&node_id).await {
        Ok(Some(r)) => r,
        Ok(None) => return (StatusCode::NOT_FOUND, Json(json!({"error":"node not found"}))).into_response(),
        Err(_) => return db_unavailable(),
    };
    let ssh_host = node_row.tailscale_name.as_deref()
        .or(node_row.public_host.as_deref())
        .unwrap_or(&node_id);
    let ssh_user = "root";
    let ssh_key = std::env::var("INFRA_SSH_KEY").unwrap_or_else(|_| "./secrets/ssh/automation_ed25519".to_string());
    let container_name = format!("infra-{}-r{}", app_uuid.to_string().to_lowercase(), replica);

    let output = std::process::Command::new("ssh")
        .args([
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-i", &ssh_key,
            "-l", ssh_user,
            ssh_host,
            &format!("docker logs --tail {} {}", tail, container_name),
        ])
        .output();

    match output {
        Ok(out) => {
            let stdout = String::from_utf8_lossy(&out.stdout).to_string();
            let stderr = String::from_utf8_lossy(&out.stderr).to_string();
            if out.status.success() {
                Json(json!({
                    "appId": id,
                    "replicaIndex": replica,
                    "nodeId": node_id,
                    "containerName": container_name,
                    "logs": stdout,
                    "error": if stderr.is_empty() { None } else { Some(stderr) },
                })).into_response()
            } else {
                Json(json!({
                    "appId": id,
                    "replicaIndex": replica,
                    "nodeId": node_id,
                    "containerName": container_name,
                    "logs": stdout,
                    "error": Some(if !stderr.is_empty() { stderr } else { format!("ssh exit code {}", out.status.code().unwrap_or(-1)) }),
                })).into_response()
            }
        }
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error": format!("ssh failed: {e}")}))).into_response(),
    }
}

pub async fn application_reconciliations(State(state): State<AppState>, Path(id): Path<String>, Query(q): Query<HashMap<String,String>>) -> Response {
    if id.is_empty() || id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_reconciliations(Some(&id), false, limit).await {
        Ok(rows) => {
            let items: Vec<Value> = rows.into_iter().map(|r| {
                json!({
                    "decisionId": r.try_get::<_, i64>("decision_id").ok(),
                    "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "replicaIndex": r.try_get::<_, i32>("replica_index").unwrap_or(0),
                    "differenceClass": r.try_get::<_, String>("difference_class").unwrap_or_default(),
                    "severity": r.try_get::<_, String>("severity").unwrap_or_default(),
                    "decision": r.try_get::<_, String>("decision").unwrap_or_default(),
                    "dedupeKey": r.try_get::<_, String>("dedupe_key").unwrap_or_default(),
                    "operationId": r.try_get::<_, Option<uuid::Uuid>>("operation_id").ok().flatten().map(|v| v.to_string()),
                    "resolvedAt": iso(r.try_get::<_, Option<DateTime<Utc>>>("resolved_at").ok().flatten()),
                    "createdAt": iso(r.try_get::<_, DateTime<Utc>>("created_at").ok()),
                })
            }).collect();
            Json(json!({"generated_at": iso(Some(now())), "reconciliations": items, "count": items.len()})).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

pub async fn application_events(State(state): State<AppState>, Path(id): Path<String>, Query(q): Query<HashMap<String,String>>) -> Response {
    if id.is_empty() || id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    let Ok(app_id) = uuid::Uuid::parse_str(&id) else {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"invalid application id"}))).into_response();
    };
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_events(Some(app_id), limit).await {
        Ok(rows) => {
            let items: Vec<Value> = rows.into_iter().map(|r| {
                json!({
                    "eventId": r.try_get::<_, i64>("event_id").ok(),
                    "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "replicaIndex": r.try_get::<_, Option<i32>>("replica_index").ok().flatten(),
                    "event": r.try_get::<_, String>("event").unwrap_or_default(),
                    "detail": r.try_get::<_, Value>("detail").unwrap_or_else(|_| json!({})),
                    "actor": r.try_get::<_, Option<String>>("actor").ok().flatten(),
                    "leaderGeneration": r.try_get::<_, Option<i64>>("leader_generation").ok().flatten(),
                    "createdAt": iso(r.try_get::<_, DateTime<Utc>>("created_at").ok()),
                })
            }).collect();
            Json(json!({"generated_at": iso(Some(now())), "events": items, "count": items.len()})).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

// ── Cluster-wide read API (Phase H9) ─────────────────────────────────────

pub async fn deployments(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 500);
    let status = q.get("status").map(|s| s.as_str());
    match state.db.deployment_operations(None, status, limit).await {
        Ok(rows) => {
            let items: Vec<Value> = rows.into_iter().map(|r| {
                let payload: Value = r.try_get::<_, Value>("payload").unwrap_or_else(|_| json!({}));
                json!({
                    "operationId": r.try_get::<_, uuid::Uuid>("operation_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "replicaIndex": r.try_get::<_, i32>("replica_index").unwrap_or(0),
                    "nodeId": r.try_get::<_, String>("node_id").unwrap_or_default(),
                    "operationType": r.try_get::<_, String>("operation_type").unwrap_or_default(),
                    "status": r.try_get::<_, String>("status").unwrap_or_default(),
                    "priority": r.try_get::<_, i32>("priority").unwrap_or(0),
                    "configHash": r.try_get::<_, String>("config_hash").unwrap_or_default(),
                    "payload": payload,
                    "claimedBy": r.try_get::<_, Option<String>>("claimed_by").ok().flatten(),
                    "attempts": r.try_get::<_, i32>("attempts").unwrap_or(0),
                    "lastError": r.try_get::<_, Option<String>>("last_error").ok().flatten(),
                    "createdAt": iso(r.try_get::<_, DateTime<Utc>>("created_at").ok()),
                    "updatedAt": iso(r.try_get::<_, DateTime<Utc>>("updated_at").ok()),
                    "finishedAt": iso(r.try_get::<_, Option<DateTime<Utc>>>("finished_at").ok().flatten()),
                })
            }).collect();
            Json(json!({"generated_at": iso(Some(now())), "deployments": items, "count": items.len()})).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

pub async fn events(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 500);
    match state.db.list_events(None, limit).await {
        Ok(rows) => {
            let items: Vec<Value> = rows.into_iter().map(|r| {
                json!({
                    "eventId": r.try_get::<_, i64>("event_id").ok(),
                    "appId": r.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default(),
                    "replicaIndex": r.try_get::<_, Option<i32>>("replica_index").ok().flatten(),
                    "event": r.try_get::<_, String>("event").unwrap_or_default(),
                    "detail": r.try_get::<_, Value>("detail").unwrap_or_else(|_| json!({})),
                    "actor": r.try_get::<_, Option<String>>("actor").ok().flatten(),
                    "createdAt": iso(r.try_get::<_, DateTime<Utc>>("created_at").ok()),
                })
            }).collect();
            Json(json!({"generated_at": iso(Some(now())), "events": items, "count": items.len()})).into_response()
        }
        Err(_) => db_unavailable(),
    }
}

// ── Application write API (Phase H) ─────────────────────────────────────

fn validate_app_name(name: &str) -> Result<(), String> {
    if name.is_empty() || name.len() < 2 || name.len() > 128 {
        return Err("application name must be between 2 and 128 characters".to_string());
    }
    if !name.chars().all(|c| c.is_alphanumeric() || c == '-' || c == '_') {
        return Err("application name may only contain alphanumeric characters, hyphens and underscores".to_string());
    }
    Ok(())
}

fn validate_app_image(image: &str) -> Result<(), String> {
    if image.is_empty() || image.len() > 512 {
        return Err("image must be between 1 and 512 characters".to_string());
    }
    Ok(())
}

fn redact_spec_for_response(spec: &Value) -> Value {
    match spec {
        Value::Object(map) => {
            let mut out = serde_json::Map::new();
            for (k, v) in map {
                if k == "environment" || k == "secretRefs" {
                    continue;
                }
                out.insert(k.clone(), v.clone());
            }
            if let Some(env_keys) = spec.get("environment").and_then(|v| v.as_object()) {
                out.insert("environmentKeys".to_string(), Value::Array(env_keys.keys().map(|k| Value::String(k.clone())).collect()));
            }
            if let Some(secret_keys) = spec.get("secretRefs").and_then(|v| v.as_object()) {
                out.insert("secretRefKeys".to_string(), Value::Array(secret_keys.keys().map(|k| Value::String(k.clone())).collect()));
            }
            Value::Object(out)
        }
        _ => json!({}),
    }
}

pub async fn create_application(
    State(state): State<AppState>,
    Extension(identity): Extension<auth::Identity>,
    axum::extract::Json(payload): axum::extract::Json<serde_json::Value>,
) -> Response {
    let actor = actor_name(&identity);
    let name = payload.get("name").and_then(|v| v.as_str()).unwrap_or("");
    let description = payload.get("description").and_then(|v| v.as_str()).unwrap_or("");
    let environment = payload.get("environment").and_then(|v| v.as_str()).unwrap_or("default");
    let app_type = payload.get("appType").and_then(|v| v.as_str()).unwrap_or("SERVICE");
    let image = payload.get("image").and_then(|v| v.as_str()).unwrap_or("");
    let spec = payload.get("spec").cloned().unwrap_or_else(|| json!({}));
    let config_hash = payload.get("configHash").and_then(|v| v.as_str()).unwrap_or("");
    let secret_refs = payload.get("secretRefs").cloned().unwrap_or_else(|| json!({}));
    let desired_state = payload.get("desiredState").and_then(|v| v.as_str()).unwrap_or("RUNNING");

    if let Err(e) = validate_app_name(name) {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response();
    }
    if let Err(e) = validate_app_image(image) {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response();
    }

    let app_id = Uuid::new_v4();
    let config_hash = if config_hash.is_empty() {
        use sha2::{Digest, Sha256};
        let canonical = serde_json::to_string(&json!({"image": image, "spec": spec})).unwrap_or_default();
        format!("{:x}", Sha256::digest(canonical.as_bytes()))
    } else {
        config_hash.to_string()
    };

    match state.db.create_application(
        &app_id,
        environment,
        name,
        description,
        app_type,
        image,
        &spec,
        &config_hash,
        &secret_refs,
        desired_state,
    ).await {
        Ok(row) => {
            let app_id_str = row.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default();
            let _ = state.db.record_event(
                &app_id_str,
                None,
                "application_registered",
                &json!({"name": name, "image": image}),
                Some(actor),
                None,
            ).await;
            Json(json!({
                "appId": app_id_str,
                "environment": row.try_get::<_, String>("environment").unwrap_or_default(),
                "name": row.try_get::<_, String>("name").unwrap_or_default(),
                "description": row.try_get::<_, String>("description").unwrap_or_default(),
                "appType": row.try_get::<_, String>("app_type").unwrap_or_default(),
                "image": row.try_get::<_, String>("image").unwrap_or_default(),
                "spec": redact_spec_for_response(&spec),
                "desiredState": row.try_get::<_, String>("desired_state").unwrap_or_default(),
                "configVersion": row.try_get::<_, i64>("config_version").unwrap_or(0),
                "createdAt": iso(row.try_get::<_, DateTime<Utc>>("created_at").ok()),
                "updatedAt": iso(row.try_get::<_, DateTime<Utc>>("updated_at").ok()),
            })).into_response()
        }
        Err(e) => {
            if e.contains("unique") || e.contains("duplicate") {
                (StatusCode::CONFLICT, Json(json!({"error":"application with this name already exists in environment"}))).into_response()
            } else {
                (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error":"failed to create application"}))).into_response()
            }
        }
    }
}

pub async fn update_application(
    State(state): State<AppState>,
    Extension(identity): Extension<auth::Identity>,
    axum::extract::Json(payload): axum::extract::Json<serde_json::Value>,
) -> Response {
    let actor = actor_name(&identity);
    let id = payload.get("id").and_then(|v| v.as_str()).unwrap_or("");
    if id.is_empty() || id.contains('/') {
        return (StatusCode::BAD_REQUEST, Json(json!({"error":"application id required in body"}))).into_response();
    }
    let name = payload.get("name").and_then(|v| v.as_str());
    let description = payload.get("description").and_then(|v| v.as_str());
    let image = payload.get("image").and_then(|v| v.as_str());
    let spec = payload.get("spec").cloned();
    let config_hash = payload.get("configHash").and_then(|v| v.as_str());
    let secret_refs = payload.get("secretRefs").cloned();
    let desired_state = payload.get("desiredState").and_then(|v| v.as_str());

    if let Some(n) = name {
        if let Err(e) = validate_app_name(n) {
            return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response();
        }
    }
    if let Some(i) = image {
        if let Err(e) = validate_app_image(i) {
            return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response();
        }
    }

    match state.db.update_application(
        &id,
        name,
        description,
        image,
        spec.as_ref(),
        config_hash,
        secret_refs.as_ref(),
        desired_state,
    ).await {
        Ok(Some(row)) => {
            let app_id_str = row.try_get::<_, uuid::Uuid>("app_id").ok().map(|v| v.to_string()).unwrap_or_default();
            let spec: Value = row.try_get::<_, Value>("spec").unwrap_or_else(|_| json!({}));
            let _ = state.db.record_event(
                &app_id_str,
                None,
                "application_updated",
                &json!({"fields": ["name", "description", "image", "spec", "desiredState"]}),
                Some(actor),
                None,
            ).await;
            Json(json!({
                "appId": app_id_str,
                "environment": row.try_get::<_, String>("environment").unwrap_or_default(),
                "name": row.try_get::<_, String>("name").unwrap_or_default(),
                "description": row.try_get::<_, String>("description").unwrap_or_default(),
                "appType": row.try_get::<_, String>("app_type").unwrap_or_default(),
                "image": row.try_get::<_, String>("image").unwrap_or_default(),
                "spec": redact_spec_for_response(&spec),
                "desiredState": row.try_get::<_, String>("desired_state").unwrap_or_default(),
                "configVersion": row.try_get::<_, i64>("config_version").unwrap_or(0),
                "createdAt": iso(row.try_get::<_, DateTime<Utc>>("created_at").ok()),
                "updatedAt": iso(row.try_get::<_, DateTime<Utc>>("updated_at").ok()),
            })).into_response()
        }
        Ok(None) => (StatusCode::NOT_FOUND, Json(json!({"error":"application not found"}))).into_response(),
        Err(_) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error":"failed to update application"}))).into_response(),
    }
}

pub async fn delete_application(
    State(state): State<AppState>,
    Extension(identity): Extension<auth::Identity>,
    Path(id): Path<String>,
) -> Response {
    let actor = actor_name(&identity);
    if id.is_empty() || id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    let Ok(app_id) = uuid::Uuid::parse_str(&id) else {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"invalid application id"}))).into_response();
    };
    match state.db.soft_delete_application(app_id).await {
        Ok(true) => {
            let _ = state.db.record_event(
                &id,
                None,
                "application_removed",
                &json!({"action": "soft_delete"}),
                Some(actor),
                None,
            ).await;
            Json(json!({"ok": true, "message": "application marked for removal"})).into_response()
        }
        Ok(false) => (StatusCode::NOT_FOUND, Json(json!({"error":"application not found"}))).into_response(),
        Err(_) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error":"failed to delete application"}))).into_response(),
    }
}

async fn create_deployment_control_operation(
    state: &AppState,
    app_id: &str,
    operation_type: &str,
    requested_by: Option<&str>,
) -> Response {
    if app_id.is_empty() || app_id.contains('/') {
        return (StatusCode::NOT_FOUND, Json(json!({"error":"not found"}))).into_response();
    }
    // Verify the application exists.
    match state.db.application_by_id(app_id).await {
        Ok(Some(_)) => {}
        Ok(None) => return (StatusCode::NOT_FOUND, Json(json!({"error":"application not found"}))).into_response(),
        Err(_) => return db_unavailable(),
    }

    let operation_id = Uuid::new_v4();
    let idempotency_key = format!("app-ctrl:{}:{}:{}", app_id, operation_type, operation_id);
    // Fetch app for config_hash.
    let row = match state.db.application_by_id(app_id).await {
        Ok(Some(r)) => r,
        Ok(None) => return (StatusCode::NOT_FOUND, Json(json!({"error":"application not found"}))).into_response(),
        Err(_) => return db_unavailable(),
    };
    let config_hash: String = row.try_get::<_, String>("config_hash").unwrap_or_default();
    let app_uuid: uuid::Uuid = row.try_get::<_, uuid::Uuid>("app_id").unwrap_or_default();
    let payload = json!({
        "operationId": operation_id,
        "operationType": operation_type,
        "appId": app_id,
        "requestedBy": requested_by,
    });

    match state.db.create_operation_if_absent(
        &operation_id.to_string(),
        &app_uuid.to_string(),
        0,
        None as Option<&str>,
        operation_type,
        100,
        &idempotency_key,
        &config_hash,
        &payload,
        requested_by,
    ).await {
        Ok(Some(_)) => {
            let _ = state.db.record_event(
                app_id,
                None,
                &format!("deployment_{}", operation_type.to_lowercase()),
                &json!({"operationType": operation_type}),
                requested_by,
                None,
            ).await;
            Json(json!({
                "operationId": operation_id,
                "appId": app_id,
                "operationType": operation_type,
                "status": "PENDING",
                "idempotencyKey": idempotency_key,
            })).into_response()
        }
        Ok(None) => {
            (StatusCode::CONFLICT, Json(json!({"error":"a deployment operation is already in progress for this application"}))).into_response()
        }
        Err(_) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"error":"failed to create deployment operation"}))).into_response(),
    }
}

pub async fn deploy_application(
    State(state): State<AppState>,
    Extension(identity): Extension<auth::Identity>,
    Path(id): Path<String>,
) -> Response {
    create_deployment_control_operation(&state, &id, "DEPLOY", Some(actor_name(&identity))).await
}

pub async fn stop_application(
    State(state): State<AppState>,
    Extension(identity): Extension<auth::Identity>,
    Path(id): Path<String>,
) -> Response {
    create_deployment_control_operation(&state, &id, "STOP", Some(actor_name(&identity))).await
}

pub async fn restart_application(
    State(state): State<AppState>,
    Extension(identity): Extension<auth::Identity>,
    Path(id): Path<String>,
) -> Response {
    create_deployment_control_operation(&state, &id, "RESTART", Some(actor_name(&identity))).await
}

pub async fn update_application_deploy(
    State(state): State<AppState>,
    Extension(identity): Extension<auth::Identity>,
    Path(id): Path<String>,
) -> Response {
    create_deployment_control_operation(&state, &id, "DEPLOY", Some(actor_name(&identity))).await
}

async fn build_node_views(state: &AppState) -> Result<(Vec<NodeView>, Value, Option<Value>, Vec<NodeRow>), String> {
    let (nodes_res, latest_res, lease_res) = tokio::join!(
        state.db.nodes(),
        state.db.latest_health(),
        state.db.leadership_lease("controller"),
    );
    let nodes = nodes_res?;
    let latest = latest_res?;
    let lease = lease_res.ok().flatten();
    let peers = crate::db::local_tailscale_status();
    let leadership = leadership_json(lease.as_ref());
    let leader_node_id = holder_to_node_id(leadership.get("holder").and_then(|v| v.as_str()), &nodes);

    let mut views = Vec::new();
    for n in &nodes {
        let base = n.public();
        let row = latest.get(&base.node_id);
        let (stale, age) = freshness(row, now(), 900);
        let peer = peers.get(&n.node_id)
            .or_else(|| n.tailscale_name.as_ref().and_then(|d| peers.get(d)))
            .or_else(|| n.display_name.as_ref().and_then(|d| peers.get(d)))
            .or_else(|| n.display_name.as_ref().and_then(|d| peers.get(d.strip_prefix("instabox-").unwrap_or(d))));
        let metrics = row.map(|r| r.metrics.clone()).unwrap_or_else(|| json!({}));
        let mem_pct = metrics.get("memory_used_pct").and_then(|v| v.as_f64()).or_else(|| {
            let t = metrics.get("memory_total_mb").and_then(|v| v.as_f64());
            let u = metrics.get("memory_used_mb").and_then(|v| v.as_f64());
            match (t,u) { (Some(t), Some(u)) if t>0.0 => Some(((100.0*u/t)*100.0).round()/100.0), _ => None }
        });
        let root_pct = metrics.get("root_use_pct").and_then(|v| {
            if let Some(n) = v.as_f64() { Some(n) }
            else { v.as_str().and_then(|s| s.trim_end_matches('%').parse::<f64>().ok()) }
        });
        let role = if leader_node_id.as_deref() == Some(&base.node_id) && leadership.get("leader_active").and_then(|v| v.as_bool()).unwrap_or(false) {
            "controller".to_string()
        } else { "standby".to_string() };
        views.push(NodeView {
            role,
            health_state: row.and_then(|r| r.health_state.clone()),
            provider_state: row.and_then(|r| r.provider_state.clone()),
            ssh_state: row.and_then(|r| r.ssh_state.clone()),
            runtime_state: row.and_then(|r| r.runtime_state.clone()),
            failure_category: row.and_then(|r| r.failure_category.clone()),
            failure_detail: row.and_then(|r| r.failure_detail.clone()),
            consecutive_failures: row.map(|r| r.consecutive_failures),
            evidence: evidence_kind(row),
            stale,
            evidence_age_seconds: age,
            observed_at: iso(row.and_then(|r| r.observed_at)),
            last_success_at: iso(row.and_then(|r| r.last_success_at)),
            tailscale_ip: peer.and_then(|p| p.ips.first().cloned()),
            tailscale_online: peer.map(|p| p.online),
            memory_used_pct: mem_pct,
            load1: metrics.get("load1").and_then(|v| v.as_f64()),
            root_use_pct: root_pct,
            docker_server_version: metrics.get("docker_server_version").and_then(|v| v.as_str()).map(|s| s.to_string()),
            container_count: metrics.get("container_count").and_then(|v| v.as_i64()),
            base,
        });
    }
    Ok((views, leadership, None, nodes.clone()))
}

fn build_overview_json(views: &[NodeView], leadership: Value, rotation: &Value) -> Value {
    let counts = summarize(views);
    let leader_node = views.iter().find(|v| v.role == "controller").map(|v| v.base.node_id.clone());
    let observed: Vec<String> = views.iter().filter_map(|v| v.observed_at.clone()).collect();
    let last_successful_cycle_at = observed.iter().max().cloned();
    let ready = views.iter().filter(|v| !v.stale).count();
    json!({
        "generated_at": iso(Some(now())),
        "counts": counts,
        "leader": {
            "holder": leadership.get("holder"),
            "node_id": leader_node,
            "active": leadership.get("leader_active").and_then(|v| v.as_bool()).unwrap_or(false),
            "generation": leadership.get("generation"),
            "expires_at": leadership.get("expires_at"),
            "lease_renewed_at": leadership.get("lease_renewed_at"),
        },
        "rotation": rotation_summary_json(rotation),
        "last_successful_cycle_at": last_successful_cycle_at,
        "fresh_nodes": ready,
    })
}

fn rotation_summary_json(v: &Value) -> Value {
    if v.is_null() { return json!({"state": null}); }
    json!({
        "state": v.get("state"),
        "current_controller": v.get("current_controller"),
        "next_candidate": v.get("next_candidate"),
        "next_handover_at": v.get("next_handover_at"),
        "leadership_generation": v.get("leadership_generation"),
        "last_candidate": v.get("last_candidate"),
        "last_candidate_failed_at": v.get("last_candidate_failed_at"),
        "min_interval_seconds": v.get("min_interval_seconds"),
        "max_interval_seconds": v.get("max_interval_seconds"),
        "wake_policy": v.get("wake_policy"),
        "updated_at": v.get("updated_at"),
    })
}

async fn build_leadership_payload(state: &AppState, history_limit: i64) -> Result<Value, String> {
    let (nodes_res, ctrl_res) = tokio::join!(state.db.nodes(), state.db.control_snapshot(history_limit));
    let nodes = nodes_res?;
    let ctrl = ctrl_res?;
    let lease_v = ctrl.get("lease").cloned().unwrap_or(Value::Null);
    let rotation_v = ctrl.get("rotation").cloned().unwrap_or(Value::Null);
    let history_v = ctrl.get("history").cloned().unwrap_or_else(|| json!([]));
    let history_rows: Vec<Value> = history_v.as_array().cloned().unwrap_or_default();
    let leadership = leadership_json_from_value(&lease_v);
    let leader_node_id = holder_to_node_id(leadership.get("holder").and_then(|v| v.as_str()), &nodes);
    let history: Vec<Value> = history_rows.iter().map(public_history_row_json).collect();
    let acquired_at = lease_v.get("acquired_at").and_then(|v| v.as_str()).map(|s| s.to_string());
    let renewed_at = lease_v.get("renewed_at").and_then(|v| v.as_str()).map(|s| s.to_string());
    let effective_state = lease_v.get("state").and_then(|v| v.as_str()).map(|s| s.to_string());
    let active = leadership.get("leader_active").and_then(|v| v.as_bool()).unwrap_or(false);
    let timeline = leadership_timeline_json(&history_rows, leader_node_id.as_deref().filter(|_| active), acquired_at.clone());
    Ok(json!({
        "generated_at": iso(Some(now())),
        "leader": {
            "holder": leadership.get("holder"),
            "node_id": leader_node_id,
            "active": active,
            "generation": leadership.get("generation"),
            "expires_at": leadership.get("expires_at"),
            "acquired_at": acquired_at,
            "renewed_at": renewed_at,
            "effective_state": effective_state,
        },
        "rotation": rotation_summary_json(&rotation_v),
        "history": history,
        "timeline": timeline,
    }))
}

fn leadership_json_from_value(v: &Value) -> Value {
    if v.is_null() { return json!({"leader_active": false, "holder": null, "generation": null, "expires_at": null, "lease_renewed_at": null, "lease": null}); }
    let state = v.get("state").and_then(|x| x.as_str()).unwrap_or("");
    let expires_at = v.get("expires_at").and_then(|x| x.as_str());
    let renewed_at = v.get("renewed_at").and_then(|x| x.as_str());
    let acquired_at = v.get("acquired_at").and_then(|x| x.as_str());
    let holder = v.get("owner").and_then(|x| x.as_str()).map(|s| s.to_string());
    let generation = v.get("generation").and_then(|x| x.as_i64());
    let active = state == "active" && expires_at.and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok()).map(|dt| dt.with_timezone(&Utc) > now()).unwrap_or(false);
    json!({
        "leader_active": active,
        "holder": if active { holder.clone() } else { None::<String> },
        "generation": if active { generation } else { None },
        "expires_at": if active { expires_at } else { None },
        "lease_renewed_at": renewed_at,
        "lease": {
            "acquired_at": acquired_at,
            "renewed_at": renewed_at,
            "expires_at": expires_at,
            "effective_state": if active { "active" } else { "expired" },
            "owner": holder,
            "generation": generation,
        }
    })
}

fn public_history_row_json(r: &Value) -> Value {
    let detail = r.get("detail").cloned().unwrap_or_else(|| json!({}));
    let actual = detail.get("actual_controller").and_then(|v| v.as_str()).map(|s| s.to_string());
    let new_holder = detail.get("new_holder").and_then(|v| v.as_str()).map(|s| s.to_string());
    json!({
        "id": r.get("id"),
        "occurred_at": r.get("occurred_at"),
        "from_controller": r.get("from_controller"),
        "to_candidate": r.get("to_candidate"),
        "actual_controller": actual,
        "new_holder": new_holder,
        "outcome": r.get("outcome"),
        "generation_before": r.get("leadership_generation_before"),
        "generation_after": r.get("leadership_generation_after"),
        "wake_attempted": r.get("wake_attempted").and_then(|v| v.as_bool()).unwrap_or(false),
    })
}

fn leadership_timeline_json(history_rows: &[Value], current_node_id: Option<&str>, current_since: Option<String>) -> Vec<Value> {
    let mut succeeded: Vec<&Value> = history_rows.iter().filter(|r| r.get("outcome").and_then(|v| v.as_str()) == Some("succeeded")).collect();
    succeeded.reverse();
    let mut segments: Vec<Value> = Vec::new();
    for idx in 0..succeeded.len() {
        let entry = succeeded[idx];
        let detail = entry.get("detail").cloned().unwrap_or_else(|| json!({}));
        let node_id = detail.get("actual_controller").and_then(|v| v.as_str()).map(|s| s.to_string())
            .or_else(|| entry.get("to_candidate").and_then(|v| v.as_str()).map(|s| s.to_string()));
        let end = if idx + 1 < succeeded.len() { succeeded[idx+1].get("occurred_at").cloned() } else { None };
        segments.push(json!({
            "node_id": node_id,
            "start": entry.get("occurred_at"),
            "end": end,
            "generation_after": entry.get("leadership_generation_after"),
            "current": false,
        }));
    }
    if let Some(cur) = current_node_id {
        let start = current_since;
        let last_matches = segments.last().and_then(|s| s.get("node_id")).and_then(|v| v.as_str()) == Some(cur);
        if last_matches {
            if let Some(last) = segments.last_mut() { last["end"] = Value::Null; last["current"] = Value::Bool(true); }
        } else {
            segments.push(json!({"node_id": cur, "start": start, "end": null, "generation_after": null, "current": true}));
        }
    } else if let Some(last) = segments.last_mut() {
        last["current"] = Value::Bool(false);
    }
    segments
}

fn leadership_json(row: Option<&tokio_postgres::Row>) -> Value {
    let Some(r) = row else { return json!({"leader_active": false, "holder": null, "generation": null, "expires_at": null, "lease_renewed_at": null, "lease": null}); };
    let state: String = r.try_get("state").unwrap_or_default();
    let expires_at: Option<DateTime<Utc>> = r.try_get("expires_at").ok();
    let renewed_at: Option<DateTime<Utc>> = r.try_get("renewed_at").ok();
    let acquired_at: Option<DateTime<Utc>> = r.try_get("acquired_at").ok();
    let holder: Option<String> = r.try_get("owner").ok();
    let generation: Option<i64> = r.try_get("generation").ok();
    let active = state == "active" && expires_at.map(|e| e > now()).unwrap_or(false);
    json!({
        "leader_active": active,
        "holder": if active { holder.clone() } else { None::<String> },
        "generation": if active { generation } else { None },
        "expires_at": if active { iso(expires_at) } else { None },
        "lease_renewed_at": iso(renewed_at),
        "lease": {
            "acquired_at": iso(acquired_at),
            "renewed_at": iso(renewed_at),
            "expires_at": iso(expires_at),
            "effective_state": if active { "active" } else { "expired" },
            "owner": holder,
            "generation": generation,
        }
    })
}

fn holder_to_node_id(holder: Option<&str>, nodes: &[NodeRow]) -> Option<String> {
    let holder = holder?.trim();
    if holder.is_empty() { return None; }
    let names = [holder.to_string(), holder.strip_prefix("instabox-").unwrap_or(holder).to_string()];
    for node in nodes {
        let mut candidates: Vec<String> = Vec::new();
        if let Some(v) = node.metadata.get("instabox_name").and_then(|v| v.as_str()) { candidates.push(v.to_string()); }
        if let Some(v) = node.metadata.get("instabox_id").and_then(|v| v.as_str()) { candidates.push(v.to_string()); }
        candidates.push(node.node_id.clone());
        if let Some(v) = &node.display_name { candidates.push(v.clone()); }
        let mut expanded = candidates.clone();
        for c in &candidates { expanded.push(c.strip_prefix("instabox-").unwrap_or(c).to_string()); }
        if names.iter().any(|n| expanded.iter().any(|c| c == n)) { return Some(node.node_id.clone()); }
    }
    None
}

fn freshness(row: Option<&crate::models::HealthRow>, now: DateTime<Utc>, stale_after: i64) -> (bool, Option<i64>) {
    let Some(r) = row else { return (false, None); };
    let Some(observed) = r.observed_at else { return (false, None); };
    let age = (now - observed).num_seconds();
    (age <= stale_after, Some(age))
}

fn evidence_kind(row: Option<&crate::models::HealthRow>) -> String {
    let Some(r) = row else { return "none".into(); };
    match r.ssh_state.as_deref() {
        Some("ok") => "verified-ssh".into(),
        Some("not_applicable") => "local".into(),
        Some("skipped") => "inferred-tailscale".into(),
        Some(other) => format!("probe-{other}"),
        None => "probe-unknown".into(),
    }
}

fn bucket(health: Option<&str>) -> &'static str {
    match health {
        Some("AVAILABLE") | Some("BUSY") => "available",
        Some("UNAVAILABLE") | Some("SUSPECT") => "unavailable",
        Some("DISABLED") | Some("MAINTENANCE") => "disabled",
        _ => "sleeping_unknown",
    }
}

fn summarize(views: &[NodeView]) -> Value {
    let mut available=0i64; let mut unavailable=0i64; let mut sleeping_unknown=0i64; let mut disabled=0i64; let mut stale=0i64;
    let mut awake_verified=0i64; let mut awake_inferred=0i64;
    for v in views {
        match bucket(v.health_state.as_deref()) { "available" => available+=1, "unavailable" => unavailable+=1, "disabled" => disabled+=1, _ => sleeping_unknown+=1 }
        if v.stale { stale += 1; }
        else if bucket(v.health_state.as_deref()) == "available" {
            if v.evidence == "verified-ssh" || v.evidence == "local" { awake_verified += 1; } else { awake_inferred += 1; }
        }
    }
    json!({
        "total": views.len(),
        "available": available,
        "unavailable": unavailable,
        "sleeping_unknown": sleeping_unknown,
        "disabled": disabled,
        "stale": stale,
        "awake_verified": awake_verified,
        "awake_inferred": awake_inferred,
        "awake_total_fresh": awake_verified + awake_inferred,
    })
}

fn metric_series(obs: &[crate::models::HealthRow]) -> Value {
    let mut mem: Vec<Value> = Vec::new();
    let mut load: Vec<Value> = Vec::new();
    let mut root: Vec<Value> = Vec::new();
    for o in obs.iter().rev() {
        let t = iso(o.observed_at);
        let m = o.metrics.as_object();
        if let Some(m) = m {
            let total = m.get("memory_total_mb").and_then(|v| v.as_f64());
            let used = m.get("memory_used_mb").and_then(|v| v.as_f64());
            if let (Some(total), Some(used)) = (total, used) {
                if total > 0.0 { mem.push(json!({"t": t, "v": ((100.0*used/total)*100.0).round()/100.0})); }
            }
            if let Some(v) = m.get("load1").and_then(|v| v.as_f64()) { load.push(json!({"t": t, "v": v})); }
            if let Some(v) = m.get("root_use_pct") {
                let n = v.as_f64().or_else(|| v.as_str().and_then(|s| s.trim_end_matches('%').parse::<f64>().ok()));
                if let Some(n) = n { root.push(json!({"t": t, "v": n})); }
            }
        }
    }
    for v in [&mut mem, &mut load, &mut root] { if v.len() > 200 { let start = v.len()-200; *v = v[start..].to_vec(); } }
    json!({"memory_used_pct": mem, "load1": load, "root_use_pct": root})
}

fn detect_gaps(obs: &[crate::models::HealthRow], threshold_seconds: i64, limit: usize) -> Vec<Value> {
    let mut points: Vec<DateTime<Utc>> = obs.iter().filter_map(|o| o.observed_at).collect();
    points.sort();
    let mut gaps = Vec::new();
    for pair in points.windows(2) {
        let seconds = (pair[1]-pair[0]).num_seconds();
        if seconds > threshold_seconds {
            gaps.push(json!({"start": iso(Some(pair[0])), "end": iso(Some(pair[1])), "gap_seconds": seconds}));
        }
    }
    if gaps.len() > limit { gaps = gaps[gaps.len()-limit..].to_vec(); }
    gaps
}

fn public_metrics(metrics: &Value) -> Value {
    let Some(m) = metrics.as_object() else { return json!({}); };
    let keep = ["load1","memory_total_mb","memory_used_mb","root_use_pct","root_fs","docker_server_version","runtime_detail","guest_evidence","container_count","wake_outcome"];
    let mut out = serde_json::Map::new();
    for k in keep { if let Some(v) = m.get(k) { out.insert(k.to_string(), v.clone()); } }
    Value::Object(out)
}

fn rotation_summary(row: Option<&tokio_postgres::Row>) -> Value {
    let Some(r) = row else { return json!({"state": null}); };
    json!({
        "state": r.try_get::<_, String>("state").ok(),
        "current_controller": r.try_get::<_, Option<String>>("current_controller").ok().flatten(),
        "next_candidate": r.try_get::<_, Option<String>>("next_candidate").ok().flatten(),
        "next_handover_at": iso(r.try_get::<_, DateTime<Utc>>("next_handover_at").ok()),
        "leadership_generation": r.try_get::<_, Option<i64>>("leadership_generation").ok().flatten(),
        "last_candidate": r.try_get::<_, Option<String>>("last_candidate").ok().flatten(),
        "last_candidate_failed_at": iso(r.try_get::<_, DateTime<Utc>>("last_candidate_failed_at").ok()),
        "min_interval_seconds": r.try_get::<_, Option<i32>>("min_interval_seconds").ok().flatten(),
        "max_interval_seconds": r.try_get::<_, Option<i32>>("max_interval_seconds").ok().flatten(),
        "wake_policy": r.try_get::<_, Option<String>>("wake_policy").ok().flatten(),
        "updated_at": iso(r.try_get::<_, DateTime<Utc>>("updated_at").ok()),
    })
}

fn public_history_row(r: &tokio_postgres::Row) -> Value {
    let detail: Value = r.try_get("detail").unwrap_or_else(|_| json!({}));
    let actual = detail.get("actual_controller").and_then(|v| v.as_str()).map(|s| s.to_string());
    let new_holder = detail.get("new_holder").and_then(|v| v.as_str()).map(|s| s.to_string());
    json!({
        "id": r.try_get::<_, i64>("id").ok(),
        "occurred_at": iso(r.try_get::<_, DateTime<Utc>>("occurred_at").ok()),
        "from_controller": r.try_get::<_, Option<String>>("from_controller").ok().flatten(),
        "to_candidate": r.try_get::<_, Option<String>>("to_candidate").ok().flatten(),
        "actual_controller": actual,
        "new_holder": new_holder,
        "outcome": r.try_get::<_, String>("outcome").ok(),
        "generation_before": r.try_get::<_, Option<i64>>("leadership_generation_before").ok().flatten(),
        "generation_after": r.try_get::<_, Option<i64>>("leadership_generation_after").ok().flatten(),
        "wake_attempted": r.try_get::<_, bool>("wake_attempted").unwrap_or(false),
    })
}

fn leadership_timeline(history_rows: &[tokio_postgres::Row], current_node_id: Option<&str>, current_since: Option<String>, _now: DateTime<Utc>) -> Vec<Value> {
    let mut succeeded: Vec<&tokio_postgres::Row> = history_rows.iter().filter(|r| r.try_get::<_, String>("outcome").ok().as_deref() == Some("succeeded")).collect();
    succeeded.reverse(); // oldest -> newest
    let mut segments: Vec<Value> = Vec::new();
    for idx in 0..succeeded.len() {
        let entry = succeeded[idx];
        let detail: Value = entry.try_get("detail").unwrap_or_else(|_| json!({}));
        let node_id = detail.get("actual_controller").and_then(|v| v.as_str()).map(|s| s.to_string())
            .or_else(|| entry.try_get::<_, Option<String>>("to_candidate").ok().flatten());
        let end = if idx + 1 < succeeded.len() { iso(succeeded[idx+1].try_get::<_, DateTime<Utc>>("occurred_at").ok()) } else { None };
        segments.push(json!({
            "node_id": node_id,
            "start": iso(entry.try_get::<_, DateTime<Utc>>("occurred_at").ok()),
            "end": end,
            "generation_after": entry.try_get::<_, Option<i64>>("leadership_generation_after").ok().flatten(),
            "current": false,
        }));
    }
    if let Some(cur) = current_node_id {
        let start = current_since;
        let last_matches = segments.last().and_then(|s| s.get("node_id")).and_then(|v| v.as_str()) == Some(cur);
        if last_matches {
            if let Some(last) = segments.last_mut() { last["end"] = Value::Null; last["current"] = Value::Bool(true); }
        } else {
            segments.push(json!({"node_id": cur, "start": start, "end": null, "generation_after": null, "current": true}));
        }
    } else if let Some(last) = segments.last_mut() {
        last["current"] = Value::Bool(false);
    }
    segments
}

fn row_json(row: &tokio_postgres::Row, cols: &[(&str,&str)]) -> serde_json::Value {
    let mut m = serde_json::Map::new();
    for (col, key) in cols {
        if let Ok(v) = row.try_get::<_, uuid::Uuid>(*col) { m.insert((*key).to_string(), serde_json::Value::String(v.to_string())); continue; }
        if let Ok(v) = row.try_get::<_, String>(*col) { m.insert((*key).to_string(), serde_json::Value::String(v)); continue; }
        if let Ok(v) = row.try_get::<_, i32>(*col) { m.insert((*key).to_string(), json!(v)); continue; }
        if let Ok(v) = row.try_get::<_, i64>(*col) { m.insert((*key).to_string(), json!(v)); continue; }
        if let Ok(v) = row.try_get::<_, bool>(*col) { m.insert((*key).to_string(), json!(v)); continue; }
        if let Ok(v) = row.try_get::<_, serde_json::Value>(*col) { m.insert((*key).to_string(), v); continue; }
        if let Ok(v) = row.try_get::<_, DateTime<Utc>>(*col) { m.insert((*key).to_string(), serde_json::Value::String(v.to_rfc3339())); continue; }
        if let Ok(v) = row.try_get::<_, Option<bool>>(*col) { m.insert((*key).to_string(), v.map(|x| json!(x)).unwrap_or(serde_json::Value::Null)); continue; }
        if let Ok(v) = row.try_get::<_, Option<i32>>(*col) { m.insert((*key).to_string(), v.map(|x| json!(x)).unwrap_or(serde_json::Value::Null)); continue; }
        if let Ok(v) = row.try_get::<_, Option<i64>>(*col) { m.insert((*key).to_string(), v.map(|x| json!(x)).unwrap_or(serde_json::Value::Null)); continue; }
        if let Ok(v) = row.try_get::<_, Option<String>>(*col) { m.insert((*key).to_string(), v.map(serde_json::Value::String).unwrap_or(serde_json::Value::Null)); continue; }
        if let Ok(v) = row.try_get::<_, Option<uuid::Uuid>>(*col) { m.insert((*key).to_string(), v.map(|x| serde_json::Value::String(x.to_string())).unwrap_or(serde_json::Value::Null)); continue; }
        if let Ok(v) = row.try_get::<_, Option<serde_json::Value>>(*col) { m.insert((*key).to_string(), v.unwrap_or(serde_json::Value::Null)); continue; }
        m.insert((*key).to_string(), serde_json::Value::Null);
    }
    serde_json::Value::Object(m)
}

pub async fn list_app_secret_refs(State(state): State<AppState>, Path(id): Path<String>) -> Response {
    match state.db.list_secret_refs(&id).await {
        Ok(rows) => Json(json!({"secrets": rows.iter().map(|r| row_json(r, &[("secret_id","secretId"),("app_id","appId"),("name","name"),("provider","provider"),("ref","ref"),("created_at","createdAt"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn upsert_app_secret_ref(State(state): State<AppState>, Extension(identity): Extension<crate::auth::Identity>, Path(id): Path<String>, Json(payload): Json<serde_json::Value>) -> Response {
    if let Some(r) = require_role(Some(&identity), "admin") { return r; }
    let name = payload.get("name").and_then(|v| v.as_str()).unwrap_or("").trim();
    let provider = payload.get("provider").and_then(|v| v.as_str()).unwrap_or("env");
    let reference = payload.get("ref").and_then(|v| v.as_str()).unwrap_or("").trim();
    if name.is_empty() || reference.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"name and ref required"}))).into_response(); }
    if !matches!(provider, "env" | "vault" | "file" | "neon" | "sealed") { return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid provider"}))).into_response(); }
    if name.len() > 128 || reference.len() > 512 { return (StatusCode::BAD_REQUEST, Json(json!({"error":"name/ref too long"}))).into_response(); }
    match state.db.upsert_secret_ref(&id, name, provider, reference).await {
        Ok(row) => {
            let _ = state.db.record_event(&id, None, "secret_ref_saved", &json!({"name": name, "provider": provider}), Some(actor_name(&identity)), None).await;
            Json(row_json(&row, &[("secret_id","secretId"),("app_id","appId"),("name","name"),("provider","provider"),("ref","ref"),("created_at","createdAt"),("updated_at","updatedAt")])).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn delete_app_secret_ref(State(state): State<AppState>, Extension(identity): Extension<crate::auth::Identity>, Path((id, name)): Path<(String, String)>) -> Response {
    if let Some(r) = require_role(Some(&identity), "admin") { return r; }
    match state.db.delete_secret_ref(&id, &name).await {
        Ok(true) => {
            let _ = state.db.record_event(&id, None, "secret_ref_deleted", &json!({"name": name}), Some(actor_name(&identity)), None).await;
            Json(json!({"ok": true})).into_response()
        }
        Ok(false) => (StatusCode::NOT_FOUND, Json(json!({"error":"secret ref not found"}))).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_app_git_sources(State(state): State<AppState>, Path(id): Path<String>) -> Response {
    match state.db.list_app_git_sources(&id).await {
        Ok(rows) => Json(json!({"sources": rows.iter().map(|r| row_json(r, &[("source_id","sourceId"),("app_id","appId"),("provider","provider"),("repo_url","repoUrl"),("branch","branch"),("commit_sha","commitSha"),("deploy_key_ref","deployKeyRef"),("webhook_secret_ref","webhookSecretRef"),("auto_deploy","autoDeploy"),("config","config"),("created_at","createdAt"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn upsert_app_git_source(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Path(id): Path<String>, Json(payload): Json<serde_json::Value>) -> Response {
    let actor = actor_name(&identity);
    let provider = payload.get("provider").and_then(|v| v.as_str()).unwrap_or("github");
    if !matches!(provider, "github" | "git" | "docker_image" | "compose") {
        return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid provider"}))).into_response();
    }
    let repo_url = payload.get("repoUrl").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();
    if repo_url.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"repoUrl required"}))).into_response(); }
    let branch = payload.get("branch").and_then(|v| v.as_str()).unwrap_or("main");
    let auto_deploy = payload.get("autoDeploy").and_then(|v| v.as_bool()).unwrap_or(false);
    let commit_sha = payload.get("commitSha").and_then(|v| v.as_str());
    let deploy_key_ref = payload.get("deployKeyRef").and_then(|v| v.as_str());
    let webhook_secret_ref = payload.get("webhookSecretRef").and_then(|v| v.as_str());
    let source_id = payload.get("sourceId").and_then(|v| v.as_str());
    let config = payload.get("config").cloned().unwrap_or_else(|| json!({}));
    match state.db.upsert_app_git_source(&id, source_id, provider, &repo_url, branch, auto_deploy, commit_sha, deploy_key_ref, webhook_secret_ref, &config).await {
        Ok(row) => {
            let _ = state.db.record_event(&id, None, "git_source_saved", &json!({"provider": provider, "repoUrl": repo_url}), Some(actor), None).await;
            Json(row_json(&row, &[("source_id","sourceId"),("app_id","appId"),("provider","provider"),("repo_url","repoUrl"),("branch","branch"),("commit_sha","commitSha"),("deploy_key_ref","deployKeyRef"),("webhook_secret_ref","webhookSecretRef"),("auto_deploy","autoDeploy"),("config","config"),("created_at","createdAt"),("updated_at","updatedAt")])).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_webhook_deliveries(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_webhook_deliveries(limit).await {
        Ok(rows) => Json(json!({"deliveries": rows.iter().map(|r| row_json(r, &[("delivery_id","deliveryId"),("provider","provider"),("provider_delivery_id","providerDeliveryId"),("app_id","appId"),("repo_url","repoUrl"),("event_type","eventType"),("ref_name","refName"),("commit_sha","commitSha"),("signature_valid","signatureValid"),("accepted","accepted"),("status","status"),("attempts","attempts"),("payload","payload"),("error","error"),("created_at","createdAt"),("processed_at","processedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_platform_audit(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let app_id = q.get("appId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_platform_audit(app_id, limit).await {
        Ok(rows) => Json(json!({"events": rows.iter().map(|r| row_json(r, &[("audit_id","auditId"),("app_id","appId"),("actor","actor"),("action","action"),("resource_type","resourceType"),("resource_id","resourceId"),("detail","detail"),("created_at","createdAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_app_environments(State(state): State<AppState>, Path(id): Path<String>) -> Response {
    match state.db.list_app_environments(&id).await {
        Ok(rows) => Json(json!({"environments": rows.iter().map(|r| row_json(r, &[("id","id"),("app_id","appId"),("name","name"),("desired_state","desiredState"),("config","config"),("created_at","createdAt"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn create_app_environment(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Path(id): Path<String>, Json(payload): Json<serde_json::Value>) -> Response {
    let actor = actor_name(&identity);
    let name = payload.get("name").and_then(|v| v.as_str()).unwrap_or("");
    if name.is_empty() || name.len() > 63 { return (StatusCode::BAD_REQUEST, Json(json!({"error":"name required (1-63 chars)"}))).into_response(); }
    let desired_state = payload.get("desiredState").and_then(|v| v.as_str()).unwrap_or("RUNNING");
    let config = payload.get("config").cloned().unwrap_or_else(|| json!({}));
    match state.db.create_app_environment(&id, name, desired_state, &config).await {
        Ok(row) => {
            let _ = state.db.record_event(&id, None, "environment_saved", &json!({"name": name, "desiredState": desired_state}), Some(actor), None).await;
            Json(row_json(&row, &[("id","id"),("app_id","appId"),("name","name"),("desired_state","desiredState"),("config","config"),("created_at","createdAt"),("updated_at","updatedAt")])).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_app_domains(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let app_id = q.get("appId").map(|s| s.as_str());
    match state.db.list_app_domains(app_id).await {
        Ok(rows) => Json(json!({"domains": rows.iter().map(|r| row_json(r, DOMAIN_FIELDS)).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

fn valid_hostname(h: &str) -> bool {
    if h.is_empty() || h.len() > 253 || h.ends_with('.') { return false; }
    if !h.chars().all(|c| c.is_ascii_alphanumeric() || c=='.' || c=='-') { return false; }
    h.split('.').all(|label| !label.is_empty() && label.len() <= 63 && !label.starts_with('-') && !label.ends_with('-'))
}

pub async fn create_app_domain(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let actor = actor_name(&identity);
    let app_id = payload.get("appId").and_then(|v| v.as_str()).unwrap_or("");
    let env = payload.get("environmentName").and_then(|v| v.as_str()).unwrap_or("default");
    let hostname = payload.get("hostname").and_then(|v| v.as_str()).unwrap_or("").trim().to_lowercase().trim_end_matches('.').to_string();
    let path_prefix = payload.get("pathPrefix").and_then(|v| v.as_str()).unwrap_or("/");
    let target_port = payload.get("targetPort").and_then(|v| v.as_i64()).unwrap_or(80) as i32;
    let tls_mode = payload.get("tlsMode").and_then(|v| v.as_str()).unwrap_or("managed");
    let domain_type = payload.get("domainType").and_then(|v| v.as_str()).unwrap_or("custom");
    let zone_id = payload.get("cloudflareZoneId").and_then(|v| v.as_str()).map(|s| s.trim()).filter(|s| !s.is_empty());
    let proxied = payload.get("proxied").and_then(|v| v.as_bool()).unwrap_or(true);
    if app_id.is_empty() || hostname.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"appId and hostname required"}))).into_response(); }
    if !valid_hostname(&hostname) { return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid hostname"}))).into_response(); }
    if domain_type != "custom" && domain_type != "generated" { return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid domainType"}))).into_response(); }
    let row = match state.db.create_app_domain(app_id, env, &hostname, path_prefix, target_port, tls_mode, domain_type).await {
        Ok(r) => r,
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    };
    let domain_id = row.get::<_, Uuid>("domain_id").to_string();
    let _ = state.db.upsert_ingress_route(app_id, env, &hostname, path_prefix, None, target_port, None, true, "api").await;

    let cf_status = cloudflare::connection_status();
    let (status, dns_status, verification_status, certificate_status, record_id, used_zone, last_error) = match cf_status {
        Ok(info) if info.get("configured") == Some(&Value::Bool(true)) => {
            let zid = zone_id.map(|s| s.to_string()).or_else(|| info.get("defaultZoneId").and_then(|v| v.as_str()).map(|s| s.to_string()));
            let target = std::env::var("APP_DNS_TARGET")
                .ok().filter(|s| !s.trim().is_empty())
                .or_else(|| info.get("dnsTarget").and_then(|v| v.as_str()).map(|s| s.to_string()))
                .unwrap_or_default();
            match (zid.clone(), target) {
                (Some(z), t) if !t.trim().is_empty() => {
                    match cloudflare::ensure_record(&z, &hostname, t.trim(), proxied) {
                        Ok(res) => {
                            let rec = res.get("recordId").and_then(|v| v.as_str()).map(|s| s.to_string());
                            ("ACTIVE".to_string(), "created".to_string(), "pending".to_string(),
                             if proxied { "managed".to_string() } else { "none".to_string() }, rec, Some(z), None)
                        }
                        Err(e) => ("ERROR".to_string(), "failed".to_string(), "failed".to_string(),
                             "none".to_string(), None, Some(z), Some(e)),
                    }
                }
                _ => ("PENDING".to_string(), "pending".to_string(), "pending".to_string(),
                      "pending".to_string(), None, None, Some("Cloudflare zone or tunnel target not configured".to_string())),
            }
        }
        _ => ("PENDING".to_string(), "pending".to_string(), "pending".to_string(),
              "pending".to_string(), None, None, Some("Cloudflare not connected".to_string())),
    };
    let updated = state.db.update_app_domain(
        &domain_id, domain_type, used_zone.as_deref(), record_id.as_deref(), proxied,
        &status, &dns_status, &verification_status, &certificate_status, last_error.as_deref(),
    ).await.unwrap_or(row);
    let _ = state.db.record_event(app_id, None, "domain_saved", &json!({"hostname": hostname, "environmentName": env, "domainType": domain_type}), Some(actor), None).await;
    Json(row_json(&updated, DOMAIN_FIELDS)).into_response()
}

pub async fn delete_app_domain(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Path(domain_id): Path<String>, Json(payload): Json<serde_json::Value>) -> Response {
    let actor = actor_name(&identity);
    let confirm = payload.get("confirmDeleteDns").and_then(|v| v.as_bool()).unwrap_or(false);
    let row = match state.db.get_app_domain(&domain_id).await {
        Ok(Some(r)) => r,
        Ok(None) => return (StatusCode::NOT_FOUND, Json(json!({"error":"domain not found"}))).into_response(),
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    };
    let hostname = row.get::<_, String>("hostname");
    let path_prefix = row.get::<_, String>("path_prefix");
    let app_id = row.get::<_, Uuid>("app_id").to_string();
    let zone_id: Option<String> = row.try_get("cloudflare_zone_id").ok().flatten();
    let record_id: Option<String> = row.try_get("cloudflare_record_id").ok().flatten();
    let mut dns_error: Option<String> = None;
    if confirm {
        if let Ok(info) = cloudflare::connection_status() {
            if info.get("configured") == Some(&Value::Bool(true)) {
                let zid = zone_id.or_else(|| info.get("defaultZoneId").and_then(|v| v.as_str()).map(|s| s.to_string()));
                if let Some(z) = zid {
                    if let Err(e) = cloudflare::delete_record(&z, record_id.as_deref(), Some(&hostname)) {
                        dns_error = Some(e);
                    }
                }
            }
        }
    }
    let _ = state.db.disable_ingress_route(&hostname, &path_prefix).await;
    if let Err(e) = state.db.delete_app_domain(&domain_id).await {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response();
    }
    let _ = state.db.record_event(&app_id, None, "domain_deleted", &json!({"hostname": hostname, "dnsDeleted": confirm && dns_error.is_none()}), Some(actor), None).await;
    Json(json!({"ok": true, "hostname": hostname, "dnsError": dns_error})).into_response()
}

pub async fn generate_app_domain(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let app_id = payload.get("appId").and_then(|v| v.as_str()).unwrap_or("");
    let app_name = payload.get("appName").and_then(|v| v.as_str()).unwrap_or("");
    let env = payload.get("environmentName").and_then(|v| v.as_str()).unwrap_or("default");
    let target_port = payload.get("targetPort").and_then(|v| v.as_i64()).unwrap_or(80) as i32;
    let platform_domain = match state.db.get_platform_setting("cloudflare.platform_domain").await {
        Ok(Some(d)) if !d.trim().is_empty() => d.trim().to_lowercase(),
        _ => return (StatusCode::BAD_REQUEST, Json(json!({"error":"platformDomain not configured"}))).into_response(),
    };
    let slug: String = app_name.chars().map(|c| if c.is_ascii_alphanumeric() { c.to_ascii_lowercase() } else { '-' }).collect();
    let slug = slug.trim_matches('-').to_string();
    if slug.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid appName"}))).into_response(); }
    let hostname = format!("{}.{}", slug, platform_domain);
    let body = json!({
        "appId": app_id, "environmentName": env, "hostname": hostname,
        "targetPort": target_port, "domainType": "generated", "proxied": true,
        "tlsMode": "managed",
    });
    create_app_domain(State(state.clone()), Extension(identity), Json(body)).await
}

pub async fn cloudflare_status(State(state): State<AppState>) -> Response {
    let _ = &state;
    match cloudflare::connection_status() {
        Ok(v) => Json(v).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn cloudflare_connect(State(state): State<AppState>, Json(payload): Json<serde_json::Value>) -> Response {
    let token = payload.get("token").and_then(|v| v.as_str()).unwrap_or("").trim();
    if token.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"token required"}))).into_response(); }
    let default_zone = payload.get("cloudflareZoneId").and_then(|v| v.as_str());
    let platform_domain = payload.get("platformDomain").and_then(|v| v.as_str());
    match cloudflare::connect(token, None, default_zone) {
        Ok(result) => {
            if let Some(zones) = result.get("zones") {
                let _ = state.db.replace_cloudflare_zones(zones.as_array().cloned().unwrap_or_default().as_slice()).await;
            }
            if let Some(d) = platform_domain {
                let d = d.trim().to_lowercase().trim_end_matches('.').to_string();
                if !d.is_empty() {
                    let _ = state.db.set_platform_setting("cloudflare.platform_domain", &d).await;
                }
            }
            if let Some(z) = default_zone {
                let _ = state.db.set_platform_setting("cloudflare.default_zone_id", z).await;
            }
            Json(result).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn cloudflare_zones(State(state): State<AppState>) -> Response {
    match cloudflare::list_zones() {
        Ok(result) => {
            if let Some(zones) = result.get("zones") {
                let _ = state.db.replace_cloudflare_zones(zones.as_array().cloned().unwrap_or_default().as_slice()).await;
            }
            Json(result).into_response()
        }
        Err(e) => {
            // fall back to cached zones in control DB
            match state.db.list_cloudflare_zones().await {
                Ok(rows) if !rows.is_empty() => Json(json!({"zones": rows.iter().map(|r| json!({
                    "id": r.get::<_, String>("zone_id"), "name": r.get::<_, String>("name"),
                    "status": r.try_get::<_, Option<String>>("status").ok().flatten(),
                })).collect::<Vec<_>>(), "cached": true})).into_response(),
                _ => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
            }
        }
    }
}

pub async fn cloudflare_disconnect(State(state): State<AppState>) -> Response {
    match cloudflare::disconnect() {
        Ok(v) => {
            let _ = state.db.delete_platform_setting("cloudflare.api_token.enc").await;
            Json(v).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn cloudflare_platform_domain(State(state): State<AppState>, Json(payload): Json<serde_json::Value>) -> Response {
    let domain = payload.get("platformDomain").and_then(|v| v.as_str()).unwrap_or("").trim().to_lowercase().trim_end_matches('.').to_string();
    if domain.is_empty() || !valid_hostname(&domain) || domain.matches('.').count() < 1 {
        return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid platformDomain"}))).into_response();
    }
    match cloudflare::set_platform_domain(&domain) {
        Ok(v) => {
            let _ = state.db.set_platform_setting("cloudflare.platform_domain", &domain).await;
            Json(v).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn cloudflare_dns_target(State(state): State<AppState>, Json(payload): Json<serde_json::Value>) -> Response {
    let target = payload.get("target").and_then(|v| v.as_str()).unwrap_or("").trim().to_lowercase().trim_end_matches('.').to_string();
    if target.is_empty() || !valid_hostname(&target) {
        return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid target"}))).into_response();
    }
    match cloudflare::set_dns_target(&target) {
        Ok(v) => {
            let _ = state.db.set_platform_setting("cloudflare.dns_target", &target).await;
            Json(v).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn cloudflare_default_zone(State(state): State<AppState>, Json(payload): Json<serde_json::Value>) -> Response {
    let zone_id = payload.get("cloudflareZoneId").and_then(|v| v.as_str()).unwrap_or("").trim();
    if zone_id.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"cloudflareZoneId required"}))).into_response(); }
    match cloudflare::set_default_zone(zone_id) {
        Ok(v) => {
            let _ = state.db.set_platform_setting("cloudflare.default_zone_id", zone_id).await;
            Json(v).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_ingress_routes(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    match state.db.list_ingress_routes(q.get("appId").map(|s| s.as_str())).await {
        Ok(rows) => Json(json!({"routes": rows.iter().map(|r| row_json(r, &[("route_id","routeId"),("app_id","appId"),("environment_name","environmentName"),("hostname","hostname"),("path_prefix","pathPrefix"),("target_host","targetHost"),("target_port","targetPort"),("target_node_id","targetNodeId"),("tls_enabled","tlsEnabled"),("enabled","enabled"),("source","source"),("leader_generation","leaderGeneration"),("created_at","createdAt"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(_) => db_unavailable(),
    }
}

pub async fn create_deployment_request(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let actor = actor_name(&identity);
    let app_id = payload.get("appId").and_then(|v| v.as_str()).unwrap_or("");
    let env = payload.get("environmentName").and_then(|v| v.as_str()).unwrap_or("default");
    let source_type = payload.get("sourceType").and_then(|v| v.as_str()).unwrap_or("manual");
    let source_ref = payload.get("sourceRef").and_then(|v| v.as_str());
    let commit_sha = payload.get("commitSha").and_then(|v| v.as_str());
    let image_ref = payload.get("imageRef").and_then(|v| v.as_str());
    let requested_by = payload.get("requestedBy").and_then(|v| v.as_str()).or(Some(actor));
    let mut payload_body = payload.get("payload").cloned().unwrap_or_else(|| json!({})).as_object().cloned().unwrap_or_default();
    if let Some(image) = image_ref {
        payload_body.insert("image".to_string(), json!(image));
        payload_body.insert("imageRef".to_string(), json!(image));
    }
    let payload_body = serde_json::Value::Object(payload_body);
    if app_id.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"appId required"}))).into_response(); }
    let idempotency_key = payload.get("idempotencyKey").and_then(|v| v.as_str()).map(|s| s.to_string()).unwrap_or_else(|| format!("manual:{}:{}:{}", app_id, env, uuid::Uuid::new_v4()));
    match state.db.create_deployment_request(app_id, env, source_type, source_ref, commit_sha, image_ref, requested_by, &idempotency_key, &payload_body).await {
        Ok(row) => {
            let _ = state.db.record_event(app_id, None, "deployment_requested", &json!({"sourceType": source_type, "imageRef": image_ref}), Some(actor), None).await;
            (StatusCode::ACCEPTED, Json(row_json(&row, &[("request_id","requestId"),("app_id","appId"),("environment_name","environmentName"),("source_type","sourceType"),("source_ref","sourceRef"),("commit_sha","commitSha"),("image_ref","imageRef"),("status","status"),("requested_by","requestedBy"),("leader_generation","leaderGeneration"),("claimed_by","claimedBy"),("idempotency_key","idempotencyKey"),("payload","payload"),("result","result"),("error","error"),("created_at","createdAt"),("updated_at","updatedAt"),("started_at","startedAt"),("finished_at","finishedAt")]))).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_deployment_requests(State(state): State<AppState>, Query(q): Query<HashMap<String,String>>) -> Response {
    let app_id = q.get("appId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_deployment_requests(app_id, limit).await {
        Ok(rows) => Json(json!({"requests": rows.iter().map(|r| row_json(r, &[("request_id","requestId"),("app_id","appId"),("environment_name","environmentName"),("source_type","sourceType"),("source_ref","sourceRef"),("commit_sha","commitSha"),("image_ref","imageRef"),("status","status"),("requested_by","requestedBy"),("leader_generation","leaderGeneration"),("claimed_by","claimedBy"),("idempotency_key","idempotencyKey"),("payload","payload"),("result","result"),("error","error"),("created_at","createdAt"),("updated_at","updatedAt"),("started_at","startedAt"),("finished_at","finishedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_build_jobs(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Query(q): Query<HashMap<String,String>>) -> Response {
    let _ = actor_name(&identity);
    let app_id = q.get("appId").map(|s| s.as_str());
    let request_id = q.get("requestId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_build_jobs(app_id, request_id, limit).await {
        Ok(rows) => Json(json!({"buildJobs": rows.iter().map(|r| row_json(r, &[("job_id","jobId"),("request_id","requestId"),("app_id","appId"),("environment_name","environmentName"),("source_id","sourceId"),("repo_url","repoUrl"),("ref","ref"),("commit_sha","commitSha"),("image_ref","imageRef"),("status","status"),("attempts","attempts"),("claimed_by","claimedBy"),("leader_generation","leaderGeneration"),("payload","payload"),("result","result"),("error","error"),("log_ref","logRef"),("created_at","createdAt"),("updated_at","updatedAt"),("started_at","startedAt"),("finished_at","finishedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn get_build_job(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Path(job_id): Path<String>) -> Response {
    let _ = actor_name(&identity);
    let uuid = match uuid::Uuid::parse_str(&job_id) {
        Ok(u) => u,
        Err(_) => return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid job id"}))).into_response(),
    };
    match state.db.list_build_jobs(None, None, 1).await {
        Ok(rows) => {
            let found = rows.iter().find(|r| r.get::<_, uuid::Uuid>("job_id") == uuid);
            match found {
                Some(r) => Json(row_json(r, &[("job_id","jobId"),("request_id","requestId"),("app_id","appId"),("environment_name","environmentName"),("source_id","sourceId"),("repo_url","repoUrl"),("ref","ref"),("commit_sha","commitSha"),("image_ref","imageRef"),("status","status"),("attempts","attempts"),("claimed_by","claimedBy"),("leader_generation","leaderGeneration"),("payload","payload"),("result","result"),("error","error"),("log_ref","logRef"),("created_at","createdAt"),("updated_at","updatedAt"),("started_at","startedAt"),("finished_at","finishedAt")])).into_response(),
                None => (StatusCode::NOT_FOUND, Json(json!({"error":"build job not found"}))).into_response(),
            }
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_backup_plans(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Query(q): Query<HashMap<String,String>>) -> Response {
    let _ = actor_name(&identity);
    let app_id = q.get("appId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_backup_plans(app_id, limit).await {
        Ok(rows) => Json(json!({"backupPlans": rows.iter().map(|r| row_json(r, &[("plan_id","planId"),("app_id","appId"),("environment_name","environmentName"),("name","name"),("schedule_cron","scheduleCron"),("retention_days","retentionDays"),("enabled","enabled"),("config","config"),("leader_generation","leaderGeneration"),("created_at","createdAt"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn create_backup_plan(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let _ = actor_name(&identity);
    let app_id = payload.get("appId").and_then(|v| v.as_str()).unwrap_or("");
    let env = payload.get("environmentName").and_then(|v| v.as_str()).unwrap_or("default");
    let name = payload.get("name").and_then(|v| v.as_str()).unwrap_or("");
    let schedule_cron = payload.get("scheduleCron").and_then(|v| v.as_str());
    let retention_days = payload.get("retentionDays").and_then(|v| v.as_i64()).unwrap_or(7) as i32;
    let config = payload.get("config").cloned().unwrap_or_else(|| json!({}));
    if app_id.is_empty() || name.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"appId and name required"}))).into_response(); }
    match state.db.create_backup_plan(app_id, env, name, schedule_cron, retention_days, &config).await {
        Ok(row) => (StatusCode::CREATED, Json(row_json(&row, &[("plan_id","planId"),("app_id","appId"),("environment_name","environmentName"),("name","name"),("schedule_cron","scheduleCron"),("retention_days","retentionDays"),("enabled","enabled"),("config","config"),("leader_generation","leaderGeneration"),("created_at","createdAt"),("updated_at","updatedAt")]))).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_backup_runs(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Query(q): Query<HashMap<String,String>>) -> Response {
    let _ = actor_name(&identity);
    let app_id = q.get("appId").map(|s| s.as_str());
    let plan_id = q.get("planId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_backup_runs(app_id, plan_id, limit).await {
        Ok(rows) => Json(json!({"backupRuns": rows.iter().map(|r| row_json(r, &[("run_id","runId"),("plan_id","planId"),("app_id","appId"),("environment_name","environmentName"),("status","status"),("artifact_uri","artifactUri"),("size_bytes","sizeBytes"),("checksum","checksum"),("started_at","startedAt"),("finished_at","finishedAt"),("error","error"),("created_at","createdAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn create_backup_run(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let _ = actor_name(&identity);
    let plan_id = payload.get("planId").and_then(|v| v.as_str()).unwrap_or("");
    let app_id = payload.get("appId").and_then(|v| v.as_str()).unwrap_or("");
    let env = payload.get("environmentName").and_then(|v| v.as_str()).unwrap_or("default");
    if plan_id.is_empty() || app_id.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"planId and appId required"}))).into_response(); }
    match state.db.create_backup_run(plan_id, app_id, env).await {
        Ok(row) => (StatusCode::CREATED, Json(row_json(&row, &[("run_id","runId"),("plan_id","planId"),("app_id","appId"),("environment_name","environmentName"),("status","status"),("artifact_uri","artifactUri"),("size_bytes","sizeBytes"),("checksum","checksum"),("started_at","startedAt"),("finished_at","finishedAt"),("error","error"),("created_at","createdAt")]))).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_retention_policies(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>) -> Response {
    let _ = actor_name(&identity);
    match state.db.list_retention_policies().await {
        Ok(rows) => Json(json!({"policies": rows.iter().map(|r| row_json(r, &[("policy_id","policyId"),("scope","scope"),("target_table","targetTable"),("days","days"),("enabled","enabled"),("updated_by","updatedBy"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn set_retention_policy(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let _ = actor_name(&identity);
    let scope = payload.get("scope").and_then(|v| v.as_str()).unwrap_or("");
    let target_table = payload.get("targetTable").and_then(|v| v.as_str()).unwrap_or("");
    let days = payload.get("days").and_then(|v| v.as_i64()).unwrap_or(30) as i32;
    let enabled = payload.get("enabled").and_then(|v| v.as_bool()).unwrap_or(true);
    let updated_by = payload.get("updatedBy").and_then(|v| v.as_str());
    if scope.is_empty() || target_table.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"scope and targetTable required"}))).into_response(); }
    match state.db.set_retention_policy(scope, target_table, days, enabled, updated_by).await {
        Ok(row) => Json(row_json(&row, &[("policy_id","policyId"),("scope","scope"),("target_table","targetTable"),("days","days"),("enabled","enabled"),("updated_by","updatedBy"),("updated_at","updatedAt")])).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_notification_channels(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Query(q): Query<HashMap<String,String>>) -> Response {
    let _ = actor_name(&identity);
    let app_id = q.get("appId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_notification_channels(app_id, limit).await {
        Ok(rows) => Json(json!({"channels": rows.iter().map(|r| row_json(r, &[("channel_id","channelId"),("app_id","appId"),("environment_name","environmentName"),("name","name"),("provider","provider"),("config","config"),("enabled","enabled"),("created_at","createdAt"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn create_notification_channel(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let _ = actor_name(&identity);
    let app_id = payload.get("appId").and_then(|v| v.as_str());
    let env = payload.get("environmentName").and_then(|v| v.as_str()).unwrap_or("default");
    let name = payload.get("name").and_then(|v| v.as_str()).unwrap_or("");
    let provider = payload.get("provider").and_then(|v| v.as_str()).unwrap_or("");
    let config = payload.get("config").cloned().unwrap_or_else(|| json!({}));
    if name.is_empty() || provider.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"name and provider required"}))).into_response(); }
    match state.db.create_notification_channel(app_id, env, name, provider, &config).await {
        Ok(row) => (StatusCode::CREATED, Json(row_json(&row, &[("channel_id","channelId"),("app_id","appId"),("environment_name","environmentName"),("name","name"),("provider","provider"),("config","config"),("enabled","enabled"),("created_at","createdAt"),("updated_at","updatedAt")]))).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_notification_subscriptions(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Query(q): Query<HashMap<String,String>>) -> Response {
    let _ = actor_name(&identity);
    let app_id = q.get("appId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_notification_subscriptions(app_id, limit).await {
        Ok(rows) => Json(json!({"subscriptions": rows.iter().map(|r| row_json(r, &[("subscription_id","subscriptionId"),("app_id","appId"),("environment_name","environmentName"),("channel_id","channelId"),("event_types","eventTypes"),("enabled","enabled"),("created_at","createdAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn create_notification_subscription(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Json(payload): Json<serde_json::Value>) -> Response {
    let _ = actor_name(&identity);
    let app_id = payload.get("appId").and_then(|v| v.as_str()).unwrap_or("");
    let env = payload.get("environmentName").and_then(|v| v.as_str()).unwrap_or("default");
    let channel_id = payload.get("channelId").and_then(|v| v.as_str()).unwrap_or("");
    let event_types = payload.get("eventTypes").cloned().unwrap_or_else(|| json!([]));
    if app_id.is_empty() || channel_id.is_empty() { return (StatusCode::BAD_REQUEST, Json(json!({"error":"appId and channelId required"}))).into_response(); }
    match state.db.create_notification_subscription(app_id, env, channel_id, &event_types).await {
        Ok(row) => (StatusCode::CREATED, Json(row_json(&row, &[("subscription_id","subscriptionId"),("app_id","appId"),("environment_name","environmentName"),("channel_id","channelId"),("event_types","eventTypes"),("enabled","enabled"),("created_at","createdAt")]))).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn list_notification_deliveries(State(state): State<AppState>, Extension(identity): Extension<auth::Identity>, Query(q): Query<HashMap<String,String>>) -> Response {
    let _ = actor_name(&identity);
    let app_id = q.get("appId").map(|s| s.as_str());
    let limit = clamp_limit(q.get("limit").cloned(), 50, 200);
    match state.db.list_notification_deliveries(app_id, limit).await {
        Ok(rows) => Json(json!({"deliveries": rows.iter().map(|r| row_json(r, &[("delivery_id","deliveryId"),("subscription_id","subscriptionId"),("channel_id","channelId"),("app_id","appId"),("environment_name","environmentName"),("event_type","eventType"),("dedupe_key","dedupeKey"),("status","status"),("attempts","attempts"),("last_error","lastError"),("created_at","createdAt"),("updated_at","updatedAt")])).collect::<Vec<_>>()})).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    }
}

pub async fn github_webhook(State(state): State<AppState>, headers: HeaderMap, body: axum::body::Bytes) -> Response {
    use hmac::{Hmac, Mac};
    use sha2::Sha256;
    let delivery = headers.get("x-github-delivery").and_then(|v| v.to_str().ok()).unwrap_or("").to_string();
    let event_type = headers.get("x-github-event").and_then(|v| v.to_str().ok()).unwrap_or("").to_string();
    let sig = headers.get("x-hub-signature-256").and_then(|v| v.to_str().ok()).unwrap_or("");
    let payload: Value = match serde_json::from_slice(&body) { Ok(v) => v, Err(_) => return (StatusCode::BAD_REQUEST, Json(json!({"error":"invalid json"}))).into_response() };
    let repo_url = payload.get("repository").and_then(|v| v.get("clone_url").and_then(|u| u.as_str()).or_else(|| v.get("html_url").and_then(|u| u.as_str()))).unwrap_or("").to_string();
    let ref_name = payload.get("ref").and_then(|v| v.as_str()).map(|s| s.to_string());
    let commit_sha = payload.get("after").and_then(|v| v.as_str()).or_else(|| payload.get("head_commit").and_then(|v| v.get("id").and_then(|x| x.as_str()))).map(|s| s.to_string());
    // Resolve app by git source repo_url from registry, when configured.
    let mut app_id: Option<String> = None;
    if !repo_url.is_empty() {
        match state.db.app_id_for_repo(&repo_url).await { Ok(Some(id)) => app_id = Some(id), _ => {} }
    }
    let secret = app_id.as_ref().and_then(|id| std::env::var(format!("GITHUB_WEBHOOK_SECRET_{}", id.replace('-', "_").to_uppercase())).ok()).or_else(|| std::env::var("GITHUB_WEBHOOK_SECRET").ok()).unwrap_or_default();
    let mut valid = false;
    if !secret.is_empty() && sig.starts_with("sha256=") {
        if let Ok(mut mac) = Hmac::<Sha256>::new_from_slice(secret.as_bytes()) {
            mac.update(&body);
            let expected = format!("sha256={}", hex::encode(mac.finalize().into_bytes()));
            valid = bool::from(subtle::ConstantTimeEq::ct_eq(expected.as_bytes(), sig.as_bytes()));
        }
    }
    let accepted = valid && !delivery.is_empty() && event_type == "push" && app_id.is_some();
    let status = if !valid { "REJECTED" } else if accepted { "ACCEPTED" } else { "RECEIVED" };
    let (_, created) = match state.db.record_webhook_delivery("github", &delivery, app_id.as_deref(), &event_type, ref_name.as_deref(), commit_sha.as_deref(), valid, accepted, status, &payload, if valid { None } else { Some("invalid or missing signature") }, if repo_url.is_empty() { None } else { Some(&repo_url) }).await {
        Ok(v) => v,
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({"error": e}))).into_response(),
    };
    if accepted && created {
        let aid = app_id.unwrap_or_default();
        let idem = format!("github:{}:{}:{}", aid, ref_name.clone().unwrap_or_default(), commit_sha.clone().unwrap_or_default());
        let _ = state.db.create_deployment_request(&aid, "default", "github_push", ref_name.as_deref(), commit_sha.as_deref(), None, Some("github-webhook"), &idem, &payload).await;
    }
    (if valid { StatusCode::OK } else { StatusCode::UNAUTHORIZED }, Json(json!({"ok": valid, "accepted": accepted, "duplicate": !created}))).into_response()
}
