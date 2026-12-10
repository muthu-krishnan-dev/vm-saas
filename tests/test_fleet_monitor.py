#!/usr/bin/env python3
"""Phase D Part 1 monitor tests. Fakes only: no real VMs, no live DB."""
import copy
import json
import os
import random
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fleet_monitor as fm

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
CFG = fm.MonitorConfig()


def node(node_id="n1", lifecycle="REGISTERED", enabled=True, maintenance=False,
         idle=True, local=False, deleted=None):
    return {
        "nodeId": node_id, "lifecycleState": lifecycle, "enabled": enabled,
        "maintenanceMode": maintenance, "deletedAt": deleted,
        "connection": {"ansibleConnection": "local" if local else "ssh",
                       "ansibleHost": "localhost" if local else "h.example",
                       "ansiblePort": 22, "ansibleUser": "u"},
        "metadata": {"availability": {"idle_pause_possible": idle}},
    }


class FakeProber:
    def __init__(self, category="ok", delay=0.0, tracker=None):
        self.category = category
        self.calls = 0
        self.delay = delay
        self.tracker = tracker

    def probe(self):
        self.calls += 1
        if self.tracker is not None:
            with self.tracker["lock"]:
                self.tracker["cur"] += 1
                self.tracker["max"] = max(self.tracker["max"], self.tracker["cur"])
            time.sleep(self.delay)
            with self.tracker["lock"]:
                self.tracker["cur"] -= 1
        return fm.ProbeResult(self.category, "fake")

    def collect_os_text(self):
        return "0.42 0.30 0.20 1/100 1234\nMem: 8192 2048 6144\n/dev/sda1 20G 5G 15G 25% /\n"

    def collect_runtime(self):
        return "ok", "docker server responding", "27.0.0"


class ClassificationTests(unittest.TestCase):
    def test_registry_sleeping_never_probed(self):
        prober = FakeProber()
        row = fm.evaluate_node(node(lifecycle="SLEEPING"), prober, provider_state=None,
                               prev=None, config=CFG, source="test", now=NOW)
        self.assertEqual(row["health_state"], "SLEEPING")
        self.assertEqual(prober.calls, 0)

    def test_provider_paused_never_probed(self):
        prober = FakeProber()
        row = fm.evaluate_node(node(), prober, provider_state="paused",
                               prev=None, config=CFG, source="test", now=NOW)
        self.assertEqual((row["health_state"], prober.calls), ("SLEEPING", 0))

    def test_unknown_provider_state_stays_unknown_until_probe(self):
        cls = fm.classify(node(), None, provider_state="something-new", consecutive_timeouts=0, config=CFG)
        self.assertEqual(cls.health, "UNKNOWN")
        cls2 = fm.classify(node(), fm.ProbeResult("ok"), provider_state=None, consecutive_timeouts=0, config=CFG)
        self.assertEqual(cls2.health, "AVAILABLE")

    def test_timeout_progression_idle_pause_becomes_sleeping_not_failed(self):
        probe = fm.ProbeResult("timeout", "t")
        c1 = fm.classify(node(), probe, provider_state=None, consecutive_timeouts=1, config=CFG)
        c3 = fm.classify(node(), probe, provider_state=None, consecutive_timeouts=3, config=CFG)
        self.assertEqual(c1.health, "SUSPECT")
        self.assertEqual(c3.health, "SLEEPING")
        self.assertFalse(c3.probe_allowed)

    def test_timeout_progression_no_idle_pause_becomes_unavailable(self):
        c3 = fm.classify(node(idle=False), fm.ProbeResult("timeout"), provider_state=None,
                         consecutive_timeouts=3, config=CFG)
        self.assertEqual(c3.health, "UNAVAILABLE")

    def test_auth_failure_is_suspect_never_sleeping(self):
        cls = fm.classify(node(), fm.ProbeResult("auth_failed"), provider_state=None,
                          consecutive_timeouts=9, config=CFG)
        self.assertEqual(cls.health, "SUSPECT")

    def test_maintenance_disabled_deregistered_excluded(self):
        for n, health in [(node(maintenance=True), "MAINTENANCE"),
                          (node(lifecycle="MAINTENANCE"), "MAINTENANCE"),
                          (node(lifecycle="DRAINING"), "MAINTENANCE"),
                          (node(enabled=False), "DISABLED"),
                          (node(lifecycle="DISABLED"), "DISABLED"),
                          (node(lifecycle="DEREGISTERED"), "DISABLED")]:
            prober = FakeProber()
            row = fm.evaluate_node(n, prober, provider_state=None, prev=None,
                                   config=CFG, source="test", now=NOW)
            self.assertEqual((row["health_state"], prober.calls), (health, 0), n)

    def test_local_node_not_applicable(self):
        prober = FakeProber()
        row = fm.evaluate_node(node(local=True), prober, provider_state=None, prev=None,
                               config=CFG, source="test", now=NOW)
        self.assertEqual((row["health_state"], row["ssh_state"], prober.calls), ("AVAILABLE", "not_applicable", 0))

    def test_busy_lifecycle_preserved_on_ok(self):
        row = fm.evaluate_node(node(lifecycle="BUSY"), FakeProber("ok"), provider_state=None,
                               prev=None, config=CFG, source="test", now=NOW)
        self.assertEqual(row["health_state"], "BUSY")


class CategorizeTests(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(fm.categorize_ssh(0, "", "", False).category, "ok")
        self.assertEqual(fm.categorize_ssh(255, "", "ssh: connect to host h port 22: Connection timed out", False).category, "timeout")
        self.assertEqual(fm.categorize_ssh(255, "", "", True).category, "timeout")
        self.assertEqual(fm.categorize_ssh(255, "", "Permission denied (publickey).", False).category, "auth_failed")
        self.assertEqual(fm.categorize_ssh(255, "", "Connection refused", False).category, "refused")
        self.assertEqual(fm.categorize_ssh(255, "", "Could not resolve hostname x", False).category, "dns_failed")
        self.assertEqual(fm.categorize_ssh(1, "", "boom", False).category, "failed")


class BackoffTests(unittest.TestCase):
    def test_backoff_grows_and_caps_with_jitter_bounds(self):
        rng = random.Random(42)
        delays = [fm.compute_delay(120, f, CFG, rng) for f in range(0, 8)]
        self.assertLess(delays[0], delays[2])
        self.assertLess(delays[3], delays[6])
        self.assertLessEqual(max(delays), CFG.backoff_cap * 1.2)
        self.assertGreaterEqual(min(delays), 1.0)

    def test_jitter_bounds(self):
        rng = random.Random(7)
        for _ in range(50):
            d = fm.compute_delay(100, 0, CFG, rng)
            self.assertTrue(80 <= d <= 120, d)


class ConcurrencyTests(unittest.TestCase):
    def test_bounded_concurrency(self):
        tracker = {"lock": threading.Lock(), "cur": 0, "max": 0}
        nodes = [node(f"n{i}") for i in range(8)]
        cfg = fm.MonitorConfig(max_workers=2)
        rows = fm.run_cycle(nodes, {}, cfg,
                            prober_factory=lambda n: FakeProber("ok", delay=0.05, tracker=tracker),
                            now=NOW)
        self.assertEqual(len(rows), 8)
        self.assertLessEqual(tracker["max"], 2)


class StaleDedupTests(unittest.TestCase):
    def test_stale_never_displayed_healthy(self):
        row = {"health_state": "AVAILABLE", "observed_at": NOW - timedelta(hours=2)}
        out = fm.with_staleness(row, NOW, CFG)
        self.assertTrue(out["stale"])
        self.assertEqual(out["displayHealth"], "UNKNOWN")
        fresh = fm.with_staleness({"health_state": "AVAILABLE", "observed_at": NOW}, NOW, CFG)
        self.assertFalse(fresh["stale"])
        self.assertEqual(fresh["displayHealth"], "AVAILABLE")

    def test_dedup_unchanged_recent_not_observed(self):
        prev = {"health_state": "AVAILABLE", "ssh_state": "ok", "runtime_state": "skipped",
                "failure_category": None, "observed_at": NOW - timedelta(seconds=60)}
        row = {"health_state": "AVAILABLE", "ssh_state": "ok", "runtime_state": "skipped", "failure_category": None}
        self.assertFalse(fm.should_observe(prev, row, NOW, CFG))
        changed = dict(row, health_state="SUSPECT")
        self.assertTrue(fm.should_observe(prev, changed, NOW, CFG))
        old = dict(prev, observed_at=NOW - timedelta(seconds=CFG.heartbeat_observation + 1))
        self.assertTrue(fm.should_observe(old, row, NOW, CFG))
        self.assertTrue(fm.should_observe(None, row, NOW, CFG))


class GuardAndTargetTests(unittest.TestCase):
    def test_standby_refused(self):
        old = os.environ.get("INFRA_MONITOR_ROLE")
        os.environ["INFRA_MONITOR_ROLE"] = "standby"
        try:
            with self.assertRaises(fm.MonitorError):
                fm.assert_active_controller(True)
        finally:
            if old is None:
                os.environ.pop("INFRA_MONITOR_ROLE", None)
            else:
                os.environ["INFRA_MONITOR_ROLE"] = old

    def test_active_flag_required(self):
        with self.assertRaises(fm.MonitorError):
            fm.assert_active_controller(False)
        fm.assert_active_controller(True)  # default env: ok

    def test_targets_exclude_deregistered(self):
        nodes = [node("a"), node("b", lifecycle="DEREGISTERED"), node("c", deleted="2026-01-01")]
        self.assertEqual([n["nodeId"] for n in fm.target_nodes(nodes)], ["a"])


class NoMutationTests(unittest.TestCase):
    def test_evaluate_does_not_mutate_node(self):
        n = node()
        before = copy.deepcopy(n)
        fm.evaluate_node(n, FakeProber("timeout"), provider_state=None, prev=None,
                         config=CFG, source="test", now=NOW)
        self.assertEqual(n, before)

    def test_os_and_runtime_only_after_ssh_ok(self):
        row = fm.evaluate_node(node(), FakeProber("ok"), provider_state=None, prev=None,
                               config=CFG, source="test", now=NOW, do_os=True, do_runtime=True)
        self.assertEqual(row["runtime_state"], "ok")
        self.assertEqual(row["metrics"]["memory_total_mb"], 8192)
        self.assertEqual(row["metrics"]["docker_server_version"], "27.0.0")
        bad = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=None,
                               config=CFG, source="test", now=NOW, do_os=True, do_runtime=True)
        self.assertEqual(bad["metrics"], {})


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.queries.append(str(sql)[:80])
        if self.conn.fail:
            raise RuntimeError("db write failed")


class FakeTransaction:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.conn.rolled_back = a[0] is not None
        return False


class FakeConn:
    def __init__(self, fail=False):
        self.fail = fail
        self.queries = []
        self.rolled_back = False

    def cursor(self, **kw):
        return FakeCursor(self)

    def transaction(self):
        return FakeTransaction(self)


def make_row(node_id="n1", health="AVAILABLE"):
    return {"node_id": node_id, "health_state": health, "provider_state": "unknown",
            "ssh_state": "ok", "runtime_state": "skipped", "lifecycle_state": "REGISTERED",
            "failure_category": None, "failure_detail": None, "source": "test",
            "consecutive_failures": 0, "consecutive_timeouts": 0, "metrics": {},
            "observed_at": NOW, "last_success_at": NOW}


class StoreTests(unittest.TestCase):
    def test_persist_batch_writes_only_monitoring_schema(self):
        conn = FakeConn()
        store = fm.MonitoringStore(conn, "infra_monitoring")
        out = store.persist_batch([make_row()], {}, CFG)
        self.assertEqual(out["observations"], 1)
        joined = " ".join(conn.queries)
        self.assertIn("infra_monitoring.node_health_latest", joined)
        self.assertNotIn("infra_registry", joined)
        self.assertNotIn("infra_control", joined)

    def test_store_enables_autocommit_on_dedicated_conn(self):
        conn = FakeConn()
        fm.MonitoringStore(conn, "infra_monitoring")
        self.assertTrue(conn.autocommit)

    def test_db_write_failure_propagates_and_rolls_back(self):
        conn = FakeConn(fail=True)
        store = fm.MonitoringStore(conn, "infra_monitoring")
        with self.assertRaises(RuntimeError):
            store.persist_batch([make_row()], {}, CFG)
        self.assertTrue(conn.rolled_back)


class ProviderStateTests(unittest.TestCase):
    def test_parses_ls_json_by_id_and_name(self):
        payload = json.dumps([{"id": "m1", "name": "box1", "state": "paused"},
                              {"id": "m2", "name": "box2", "state": "running"}])

        class P:
            returncode = 0
            stdout = payload
            stderr = ""

        out = fm.fetch_provider_states(runner=lambda *a, **k: P())
        self.assertEqual(out["m1"], "paused")
        self.assertEqual(out["box2"], "running")

    def test_provider_failure_is_empty_not_guessed(self):
        class P:
            returncode = 1
            stdout = ""
            stderr = "nope"

        self.assertEqual(fm.fetch_provider_states(runner=lambda *a, **k: P()), {})


if __name__ == "__main__":
    unittest.main()
