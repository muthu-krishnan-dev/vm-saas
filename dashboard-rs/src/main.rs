//! Dashboard API server binary entry point.
//! Delegates to `fleet_dashboard::run_dashboard_server()`.

use fleet_dashboard::run_dashboard_server;

#[tokio::main]
async fn main() {
    run_dashboard_server().await;
}
