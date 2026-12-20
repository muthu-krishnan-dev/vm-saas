//! Orchestration platform — distributed application orchestration in Rust.
//!
//! Provides:
//! - Fenced execution lease + controller leadership (port of Python `lease.py` / `leadership.py`)
//! - Deployment operation store (claim / finish / recover) backed by `infra_control`
//! - Claim-execute-recovery coordinator loop
//! - Desired-vs-actual reconciliation engine with dedup
//! - Ansible-backed deployment executor
//!
//! All modules are constructor-injected with trait abstractions so they are
//! unit-testable with fakes: no database, no network, no Ansible required.

pub mod models;
pub mod coordinator;
pub mod reconciler;
pub mod leadership;
