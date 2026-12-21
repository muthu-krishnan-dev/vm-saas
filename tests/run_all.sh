#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
./tests/test_structure.sh
python3 tests/test_inventory.py
python3 tests/test_add_ssh_host.py
python3 tests/test_infra_registry.py
python3 tests/test_infra_inventory.py
python3 tests/test_remove_ssh_host.py
python3 tests/test_infra_sync_defaults.py
python3 tests/test_fleet_monitor.py
python3 tests/test_recovery.py
python3 tests/test_recovery_executor.py
python3 tests/test_leadership.py
python3 tests/test_activity_agent.py
python3 tests/test_activity_keeper.py
python3 tests/test_rotation.py
python3 tests/test_rotation_driver.py
python3 tests/test_dashboard.py
python3 tests/test_app_platform.py
python3 tests/test_app_platform_webhook.py
python3 tests/test_app_ingress.py
python3 tests/test_app_dns_reconcile.py
python3 tests/test_app_platform_service.py
(cd dashboard-rs && cargo test 2>&1)
if [ "${INFRA_REGISTRY_INTEGRATION_TEST:-}" = "1" ]; then
  python3 tests/test_infra_registry_integration.py
  python3 tests/test_app_platform_db_integration.py
else
  echo "SKIP integration: set INFRA_REGISTRY_INTEGRATION_TEST=1 (requires disposable DB/schema)"
fi
if [ "${INFRA_RECOVERY_E2E_TEST:-}" = "1" ]; then
  python3 tests/test_recovery_e2e_integration.py
  python3 tests/test_recovery_executor_e2e_integration.py
else
  echo "SKIP recovery-e2e: set INFRA_RECOVERY_E2E_TEST=1 (requires disposable DB/schema)"
fi
if [ "${INFRA_LEADERSHIP_INTEGRATION_TEST:-}" = "1" ]; then
  python3 tests/test_leadership_integration.py
else
  echo "SKIP leadership-integration: set INFRA_LEADERSHIP_INTEGRATION_TEST=1 (requires disposable localhost DB)"
fi
if [ "${INFRA_WAKE_INTEGRATION_TEST:-}" = "1" ]; then
  python3 tests/test_wake_integration.py
else
  echo "SKIP wake-integration: set INFRA_WAKE_INTEGRATION_TEST=1 (requires disposable localhost DB)"
fi
if [ "${INFRA_ROTATION_INTEGRATION_TEST:-}" = "1" ]; then
  python3 tests/test_rotation_integration.py
else
  echo "SKIP rotation-integration: set INFRA_ROTATION_INTEGRATION_TEST=1 (requires disposable localhost DB)"
fi
./tests/test_inventory_graph.sh
./tests/test_syntax.sh
./tests/test_runner_selection.sh
if [ -f secrets/neon-lease.env ]; then
  set -a
  . secrets/neon-lease.env
  set +a
fi
python3 tests/test_lease.py
./scripts/job_lock.sh ci-test status >/dev/null
echo "PASS all tests"
