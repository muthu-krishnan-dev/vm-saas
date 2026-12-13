#!/usr/bin/env python3
"""Phase D Part 1 monitor tests. Fakes only: no real VMs, no live DB."""
import copy
import json
import os
import random
import sys
import tempfile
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
        # Wake enabled (default): threshold opens a wake episode instead of
        # terminal probable-sleeping; probing continues under the bound.
        self.assertEqual(c3.health, "AUTO_PAUSED")
        self.assertTrue(c3.probe_allowed)
        # Wake disabled: legacy probable-sleeping behaviour preserved.
        no_wake = fm.MonitorConfig(wake_enabled=False)
        c3nw = fm.classify(node(), probe, provider_state=None, consecutive_timeouts=3, config=no_wake)
        self.assertEqual(c3nw.health, "SLEEPING")
        self.assertFalse(c3nw.probe_allowed)

    def test_timeout_progression_no_idle_pause_becomes_unavailable(self):
        # Genuine unavailability requires independent evidence: guest offline
        # (e.g. passive Tailscale) + repeated timeouts + no idle-pause possible.
        c3 = fm.classify(node(idle=False), fm.ProbeResult("timeout"), provider_state=None,
                         consecutive_timeouts=3, config=CFG, guest_evidence="offline")
        self.assertEqual(c3.health, "UNAVAILABLE")
        # Same timeouts with NO independent evidence stay SUSPECT (unproven).
        c_unknown = fm.classify(node(idle=False), fm.ProbeResult("timeout"), provider_state=None,
                                consecutive_timeouts=3, config=CFG)
        self.assertEqual(c_unknown.health, "SUSPECT")
        self.assertIn("no independent", c_unknown.detail)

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


class ScheduleDelayTests(unittest.TestCase):
    def row(self, **kw):
        base = {"health_state": "AVAILABLE", "ssh_state": "ok",
                "consecutive_failures": 0, "metrics": {}}
        base.update(kw)
        return base

    def test_wake_health_uses_resume_window(self):
        rng = random.Random(1)
        for health in ("AUTO_PAUSED", "WAKE_PENDING", "RESUMING"):
            d = fm.schedule_delay(self.row(health_state=health), CFG, rng)
            self.assertTrue(36 <= d <= 54, (health, d))

    def test_wake_exhaustion_cooldown_is_excluded_x4(self):
        rng = random.Random(2)
        for outcome in ("wake_timeout", "wake_exhausted"):
            for health in ("SLEEPING", "SUSPECT"):
                d = fm.schedule_delay(
                    self.row(health_state=health, ssh_state="timeout",
                             metrics={"wake_outcome": outcome}), CFG, rng)
                self.assertTrue(960 <= d <= 1440, (outcome, health, d))

    def test_wake_exhaustion_cooldown_capped_at_backoff_cap(self):
        rng = random.Random(3)
        cfg = fm.MonitorConfig(excluded_interval=1000)
        d = fm.schedule_delay(
            self.row(health_state="SLEEPING", ssh_state="timeout",
                     metrics={"wake_outcome": "wake_timeout"}), cfg, rng)
        self.assertTrue(1440 <= d <= 2160, d)

    def test_wake_exhaustion_string_metrics(self):
        rng = random.Random(4)
        d = fm.schedule_delay(
            self.row(health_state="SLEEPING",
                     metrics='{"wake_outcome": "wake_timeout"}'), CFG, rng)
        self.assertTrue(960 <= d <= 1440, d)

    def test_plain_sleeping_and_excluded_use_excluded_interval(self):
        rng = random.Random(5)
        d = fm.schedule_delay(self.row(health_state="SLEEPING", ssh_state="timeout"), CFG, rng)
        self.assertTrue(240 <= d <= 360, d)
        d = fm.schedule_delay(self.row(health_state="DISABLED", ssh_state="skipped"), CFG, rng)
        self.assertTrue(240 <= d <= 360, d)
        d = fm.schedule_delay(self.row(health_state="AVAILABLE", ssh_state="not_applicable"), CFG, rng)
        self.assertTrue(240 <= d <= 360, d)

    def test_other_outcomes_do_not_trigger_cooldown(self):
        rng = random.Random(6)
        d = fm.schedule_delay(
            self.row(health_state="SLEEPING", ssh_state="timeout",
                     metrics={"wake_outcome": "resumed"}), CFG, rng)
        self.assertTrue(240 <= d <= 360, d)

    def test_ok_and_failing_use_ssh_interval_with_backoff(self):
        rng = random.Random(7)
        d = fm.schedule_delay(self.row(), CFG, rng)
        self.assertTrue(96 <= d <= 144, d)
        d = fm.schedule_delay(self.row(health_state="SUSPECT", ssh_state="timeout",
                                       consecutive_failures=3), CFG, rng)
        self.assertTrue(768 <= d <= 1152, d)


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


class AuditFixTests(unittest.TestCase):
    def test_single_instance_lock_blocks_second_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "monitor.lock"
            fd = fm.acquire_single_instance_lock(path)
            try:
                with self.assertRaises(fm.MonitorError):
                    fm.acquire_single_instance_lock(path)
            finally:
                fm.release_single_instance_lock(fd)
            fd2 = fm.acquire_single_instance_lock(path)  # free again after release
            fm.release_single_instance_lock(fd2)

    def test_no_probe_mode_never_calls_prober(self):
        prober = FakeProber("ok")
        row = fm.evaluate_node(node(), prober, provider_state=None, prev=None,
                               config=CFG, source="soak", now=NOW, allow_probe=False)
        self.assertEqual(prober.calls, 0)
        self.assertEqual(row["health_state"], "UNKNOWN")
        self.assertEqual(row["ssh_state"], "unknown")

    def test_sigterm_handler_installed(self):
        import signal
        previous = signal.getsignal(signal.SIGTERM)
        try:
            fm.install_sigterm_handler()
            self.assertTrue(callable(signal.getsignal(signal.SIGTERM)))
        finally:
            signal.signal(signal.SIGTERM, previous)


class EvidenceGatedTests(unittest.TestCase):
    """SSH management failures alone never prove VM unavailability."""

    def test_ssh_blocked_guest_alive_stays_suspect_not_sleeping(self):
        cls = fm.classify(node(), fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=3, config=CFG, guest_evidence="alive")
        self.assertEqual(cls.health, "SUSPECT")
        self.assertIn("guest alive", cls.detail)

    def test_sshd_stopped_guest_alive_failed_stays_suspect(self):
        prev = {"consecutive_failures": 2, "consecutive_timeouts": 0, "last_success_at": None}
        row = fm.evaluate_node(node(), FakeProber("failed"), provider_state=None, prev=prev,
                               config=CFG, source="test", now=NOW, guest_evidence="alive")
        self.assertEqual(row["health_state"], "SUSPECT")
        self.assertEqual(row["consecutive_failures"], 3)
        self.assertEqual(row["consecutive_timeouts"], 0)
        self.assertEqual(row["metrics"].get("guest_evidence"), "alive")

    def test_tailscale_only_classification_without_probe(self):
        # Primary-only service model: no SSH probe, passive evidence only.
        cls = fm.classify(node(), None, provider_state=None, consecutive_timeouts=0,
                          config=CFG, guest_evidence="alive")
        self.assertEqual(cls.health, "AVAILABLE")
        self.assertEqual(cls.ssh_state, "skipped")  # constraint-safe no-probe marker
        self.assertFalse(cls.probe_allowed)
        cls_off = fm.classify(node(), None, provider_state=None, consecutive_timeouts=0,
                              config=CFG, guest_evidence="offline")
        self.assertEqual(cls_off.health, "SLEEPING")  # idle-pause possible: paused, not failure
        cls_unavail = fm.classify(node(idle=False), None, provider_state=None,
                                  consecutive_timeouts=0, config=CFG, guest_evidence="offline")
        self.assertEqual(cls_unavail.health, "UNAVAILABLE")
        cls_none = fm.classify(node(), None, provider_state=None, consecutive_timeouts=0,
                               config=CFG)
        self.assertEqual(cls_none.health, "UNKNOWN")

    def test_evaluate_node_no_probe_uses_tailscale_evidence(self):
        class BoomProber:
            def probe(self):
                raise AssertionError("must not probe in no-probe mode")

        row = fm.evaluate_node(node(), BoomProber(), provider_state=None, prev=None,
                               config=CFG, source="test", now=NOW, allow_probe=False,
                               guest_evidence="alive")
        self.assertEqual(row["health_state"], "AVAILABLE")
        self.assertEqual(row["ssh_state"], "skipped")
        self.assertEqual(row["metrics"].get("guest_evidence"), "alive")
        row_off = fm.evaluate_node(node(), BoomProber(), provider_state=None, prev=None,
                                   config=CFG, source="test", now=NOW, allow_probe=False,
                                   guest_evidence="offline")
        self.assertEqual(row_off["health_state"], "SLEEPING")

    def test_repeated_failed_without_evidence_never_unavailable(self):
        cls = fm.classify(node(idle=False), fm.ProbeResult("failed", "machine unreachable"),
                          provider_state=None, consecutive_timeouts=0, config=CFG,
                          consecutive_failures=9)
        self.assertEqual(cls.health, "SUSPECT")

    def test_failed_offline_evidence_no_idle_becomes_unavailable(self):
        cls = fm.classify(node(idle=False), fm.ProbeResult("failed", "machine unreachable"),
                          provider_state=None, consecutive_timeouts=0, config=CFG,
                          consecutive_failures=3, guest_evidence="offline")
        self.assertEqual(cls.health, "UNAVAILABLE")
        # With idle-pause possible, offline evidence cannot distinguish pause
        # from failure -> stays SUSPECT.
        cls_idle = fm.classify(node(), fm.ProbeResult("failed", "machine unreachable"),
                               provider_state=None, consecutive_timeouts=0, config=CFG,
                               consecutive_failures=3, guest_evidence="offline")
        self.assertEqual(cls_idle.health, "SUSPECT")

    def test_provider_failed_or_stopped_is_unavailable(self):
        for pstate in ("failed", "stopped"):
            cls = fm.classify(node(), fm.ProbeResult("failed", "x"), provider_state=pstate,
                              consecutive_timeouts=1, config=CFG, consecutive_failures=1)
            self.assertEqual(cls.health, "UNAVAILABLE")

    def test_guest_alive_beats_stale_provider_down(self):
        cls = fm.classify(node(), fm.ProbeResult("failed", "x"), provider_state="failed",
                          consecutive_timeouts=0, config=CFG, consecutive_failures=9,
                          guest_evidence="alive")
        self.assertEqual(cls.health, "SUSPECT")

    def test_auth_and_config_suspect_even_with_offline_evidence(self):
        for cat in ("auth_failed", "config_error"):
            cls = fm.classify(node(idle=False), fm.ProbeResult(cat), provider_state=None,
                              consecutive_timeouts=0, config=CFG,
                              consecutive_failures=9, guest_evidence="offline")
            self.assertEqual(cls.health, "SUSPECT")

    def test_idle_pause_then_resume_with_evidence(self):
        cls = fm.classify(node(), fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=3, config=CFG, guest_evidence="offline")
        # Suspected auto-pause opens a wake episode (attempt 1), not terminal sleep.
        self.assertEqual(cls.health, "AUTO_PAUSED")
        prev = {"consecutive_failures": 3, "consecutive_timeouts": 3, "last_success_at": None}
        row = fm.evaluate_node(node(), FakeProber("ok"), provider_state=None, prev=prev,
                               config=CFG, source="test", now=NOW, guest_evidence="alive")
        self.assertEqual(row["health_state"], "AVAILABLE")
        self.assertEqual((row["consecutive_failures"], row["consecutive_timeouts"]), (0, 0))

    def test_counters_tracked_per_category(self):
        prev = {"consecutive_failures": 5, "consecutive_timeouts": 2, "last_success_at": None}
        row_t = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=prev,
                                 config=CFG, source="test", now=NOW)
        self.assertEqual((row_t["consecutive_failures"], row_t["consecutive_timeouts"]), (6, 3))
        row_f = fm.evaluate_node(node(), FakeProber("failed"), provider_state=None, prev=prev,
                                 config=CFG, source="test", now=NOW)
        self.assertEqual((row_f["consecutive_failures"], row_f["consecutive_timeouts"]), (6, 0))

    def test_categorize_gateway_unreachable_preserves_detail(self):
        r = fm.categorize_ssh(255, "", "channel 0: open failed: connect failed: machine unreachable", False)
        self.assertEqual(r.category, "failed")
        self.assertIn("machine unreachable", r.detail)

    def test_fetch_tailscale_evidence_parsing_and_failures(self):
        import json as _json
        payload = {"Self": {"HostName": "controller", "Online": True},
                   "Peer": {"k1": {"HostName": "instabox-warm-brook-3886", "Online": True},
                            "k2": {"HostName": "instabox-quick-forest-3791", "Online": False}}}

        class P:
            returncode = 0
            stdout = _json.dumps(payload)
        ev = fm.fetch_tailscale_evidence(runner=lambda *a, **k: P())
        self.assertEqual(ev["instabox-warm-brook-3886"], "alive")
        self.assertEqual(ev["instabox-quick-forest-3791"], "offline")
        self.assertEqual(ev["controller"], "alive")

        class Bad:
            returncode = 1
            stdout = ""
        self.assertEqual(fm.fetch_tailscale_evidence(runner=lambda *a, **k: Bad()), {})

        def boom(*a, **k):
            raise OSError("no tailscale")
        self.assertEqual(fm.fetch_tailscale_evidence(runner=boom), {})


class FakeWakeGuard:
    def __init__(self, held=True):
        self.held = held
        self.acquired = []
        self.released = []

    def acquire(self, node_id, ttl_seconds):
        self.acquired.append((node_id, ttl_seconds))
        return self.held

    def release(self, node_id):
        self.released.append(node_id)
        return True


def episode_prev(attempts=1, started=NOW, health="AUTO_PAUSED", timeouts=3, failures=3):
    return {"health_state": health, "consecutive_timeouts": timeouts,
            "consecutive_failures": failures, "last_success_at": None,
            "metrics": {"wake_attempts": attempts, "wake_started_at": started.isoformat()}}


class WakeFlowTests(unittest.TestCase):
    """Auto-pause wake flow: suspected pause -> controlled SSH wake -> verified."""

    def test_detection_opens_episode_attempt1(self):
        cls = fm.classify(node(), fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=3, config=CFG, wake_attempts=0)
        self.assertEqual(cls.health, "AUTO_PAUSED")
        self.assertEqual(cls.failure_category, "auto_pause_suspected")
        self.assertTrue(cls.probe_allowed)

    def test_second_timeout_is_wake_pending(self):
        cls = fm.classify(node(), fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=4, config=CFG, wake_attempts=1)
        self.assertEqual(cls.health, "WAKE_PENDING")
        self.assertEqual(cls.failure_category, "wake_pending")

    def test_transient_mid_episode_is_resuming(self):
        cls = fm.classify(node(), fm.ProbeResult("failed", "transitioning"), provider_state=None,
                          consecutive_timeouts=0, config=CFG, consecutive_failures=4,
                          wake_attempts=1)
        self.assertEqual(cls.health, "RESUMING")
        self.assertEqual(cls.failure_category, "resuming")

    def test_exhaustion_on_timeout_falls_back_to_probable_sleeping(self):
        cls = fm.classify(node(), fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=5, config=CFG, wake_attempts=2)
        self.assertEqual(cls.health, "SLEEPING")
        self.assertFalse(cls.probe_allowed)

    def test_exhaustion_on_transient_falls_back_to_suspect(self):
        cls = fm.classify(node(), fm.ProbeResult("failed", "x"), provider_state=None,
                          consecutive_timeouts=0, config=CFG, consecutive_failures=5,
                          wake_attempts=2)
        self.assertEqual(cls.health, "SUSPECT")

    def test_wake_disabled_never_opens_episode(self):
        cfg = fm.MonitorConfig(wake_enabled=False)
        cls = fm.classify(node(), fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=3, config=cfg, wake_attempts=0)
        self.assertEqual(cls.health, "SLEEPING")
        cls2 = fm.classify(node(), fm.ProbeResult("failed", "x"), provider_state=None,
                           consecutive_timeouts=0, config=cfg, consecutive_failures=4,
                           wake_attempts=1)
        self.assertEqual(cls2.health, "SUSPECT")

    def test_scheduling_ineligible_never_wakes(self):
        n = node()
        n["schedulingEligible"] = False
        cls = fm.classify(n, fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=3, config=CFG, wake_attempts=0)
        self.assertEqual(cls.health, "SLEEPING")

    def test_idle_impossible_never_wakes(self):
        cls = fm.classify(node(idle=False), fm.ProbeResult("timeout", "t"), provider_state=None,
                          consecutive_timeouts=3, config=CFG, wake_attempts=0)
        self.assertEqual(cls.health, "SUSPECT")

    def test_auth_failure_never_opens_episode(self):
        cls = fm.classify(node(), fm.ProbeResult("auth_failed"), provider_state=None,
                          consecutive_timeouts=9, config=CFG, wake_attempts=0)
        self.assertEqual(cls.health, "SUSPECT")
        self.assertEqual(cls.failure_category, "auth_failed")

    def test_evaluate_paused_wake_available_sequence(self):
        t = lambda s: NOW + timedelta(seconds=s)
        guard = FakeWakeGuard()
        r1 = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=None,
                              config=CFG, source="test", now=t(0), wake_guard=guard)
        self.assertEqual(r1["health_state"], "SUSPECT")
        self.assertNotIn("wake_attempts", r1["metrics"])
        r2 = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=r1,
                              config=CFG, source="test", now=t(120), wake_guard=guard)
        self.assertEqual(r2["health_state"], "SUSPECT")
        r3 = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=r2,
                              config=CFG, source="test", now=t(240), wake_guard=guard)
        self.assertEqual(r3["health_state"], "AUTO_PAUSED")
        self.assertEqual(r3["metrics"]["wake_attempts"], 1)
        self.assertEqual(r3["metrics"]["wake_started_at"], t(240).isoformat())
        self.assertEqual(r3["metrics"]["last_wake_attempt_at"], t(240).isoformat())
        r4 = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=r3,
                              config=CFG, source="test", now=t(285), wake_guard=guard)
        self.assertEqual(r4["health_state"], "WAKE_PENDING")
        self.assertEqual(r4["metrics"]["wake_attempts"], 2)
        self.assertEqual(r4["metrics"]["wake_started_at"], t(240).isoformat())
        self.assertEqual(guard.released, [])
        r5 = fm.evaluate_node(node(), FakeProber("ok"), provider_state=None, prev=r4,
                              config=CFG, source="test", now=t(330), do_os=True,
                              do_runtime=True, wake_guard=guard)
        self.assertEqual(r5["health_state"], "AVAILABLE")
        self.assertEqual(r5["metrics"]["wake_outcome"], "resumed")
        self.assertEqual(r5["metrics"]["wake_attempts"], 3)
        self.assertEqual(r5["metrics"]["resume_duration_seconds"], 90)
        self.assertEqual((r5["consecutive_failures"], r5["consecutive_timeouts"]), (0, 0))
        self.assertEqual(r5["runtime_state"], "ok")
        self.assertEqual(guard.released, ["n1"])  # episode closed -> lease released

    def test_evaluate_wake_exhaustion_records_timeout_outcome(self):
        t = lambda s: NOW + timedelta(seconds=s)
        prev = episode_prev(attempts=2, started=t(0), health="WAKE_PENDING", timeouts=4, failures=4)
        row = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=prev,
                               config=CFG, source="test", now=t(90))
        self.assertEqual(row["health_state"], "SLEEPING")
        self.assertEqual(row["metrics"]["wake_outcome"], "wake_timeout")
        self.assertEqual(row["metrics"]["wake_attempts"], 3)
        self.assertEqual(row["metrics"]["wake_duration_seconds"], 90)

    def test_provider_stopped_mid_episode_aborts_without_retry_loop(self):
        guard = FakeWakeGuard()
        row = fm.evaluate_node(node(), FakeProber("provider_stopped"), provider_state=None,
                               prev=episode_prev(), config=CFG, source="test",
                               now=NOW + timedelta(seconds=45), wake_guard=guard)
        self.assertEqual(row["health_state"], "UNAVAILABLE")
        self.assertEqual(row["provider_state"], "stopped")
        self.assertEqual(row["metrics"]["wake_outcome"], "provider_stopped")
        self.assertEqual(row["metrics"]["wake_attempts"], 2)
        self.assertEqual(guard.released, ["n1"])

    def test_auth_mid_episode_aborts_episode(self):
        guard = FakeWakeGuard()
        row = fm.evaluate_node(node(), FakeProber("auth_failed"), provider_state=None,
                               prev=episode_prev(), config=CFG, source="test",
                               now=NOW + timedelta(seconds=45), wake_guard=guard)
        self.assertEqual(row["health_state"], "SUSPECT")
        self.assertEqual(row["metrics"]["wake_outcome"], "aborted_auth_failed")
        self.assertEqual(guard.released, ["n1"])

    def test_guest_alive_mid_episode_aborts_episode(self):
        row = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None,
                               prev=episode_prev(), config=CFG, source="test",
                               now=NOW + timedelta(seconds=45), guest_evidence="alive")
        self.assertEqual(row["health_state"], "SUSPECT")
        self.assertEqual(row["metrics"]["wake_outcome"], "aborted_guest_alive")

    def test_blocked_by_concurrent_worker_skips_probe_and_preserves_state(self):
        guard = FakeWakeGuard(held=False)
        prober = FakeProber("ok")
        prev = episode_prev()
        prev["ssh_state"] = "timeout"
        row = fm.evaluate_node(node(), prober, provider_state=None, prev=prev,
                               config=CFG, source="test", now=NOW + timedelta(seconds=45),
                               wake_guard=guard)
        self.assertEqual(prober.calls, 0)
        self.assertEqual(row["health_state"], "AUTO_PAUSED")
        self.assertEqual((row["consecutive_timeouts"], row["consecutive_failures"]), (3, 3))
        self.assertEqual(row["metrics"]["wake_outcome"], "blocked_concurrent")
        self.assertEqual(guard.acquired[0][0], "n1")

    def test_guard_not_consulted_when_wake_disabled(self):
        guard = FakeWakeGuard(held=False)
        cfg = fm.MonitorConfig(wake_enabled=False)
        prev = {"health_state": "SUSPECT", "consecutive_timeouts": 2,
                "consecutive_failures": 2, "metrics": {}, "last_success_at": None}
        row = fm.evaluate_node(node(), FakeProber("timeout"), provider_state=None, prev=prev,
                               config=cfg, source="test", now=NOW, wake_guard=guard)
        self.assertEqual(guard.acquired, [])
        self.assertEqual(row["health_state"], "SLEEPING")


class WakeLeaseGuardTests(unittest.TestCase):
    """Guard logic over a fake lease client mirroring lease.py SQL semantics."""

    class FakeLease:
        def __init__(self):
            self.rows = {}

        def _expired(self, row):
            return row["state"] == "active" and row.get("_expired", False)

        def acquire(self, scope, job_id, runner_id, owner, ttl, db_url_env=None):
            row = self.rows.get(scope)
            if row and row["state"] == "active" and not self._expired(row):
                return {"ok": False, "reason": "lease_held"}
            generation = (row["generation"] + 1) if row else 1
            self.rows[scope] = {"job_id": job_id, "owner": owner, "generation": generation,
                                "state": "active", "_expired": False}
            return {"ok": True, "generation": generation}

        def renew(self, scope, job_id, owner, generation, ttl, db_url_env=None):
            row = self.rows.get(scope)
            if (not row or row["state"] != "active" or self._expired(row)
                    or row["job_id"] != job_id or row["owner"] != owner
                    or row["generation"] != int(generation)):
                return {"ok": False, "reason": "lease_lost"}
            return {"ok": True, "generation": int(generation)}

        def release(self, scope, job_id, owner, generation, db_url_env=None):
            row = self.rows.get(scope)
            if (not row or row["state"] != "active" or row["job_id"] != job_id
                    or row["owner"] != owner or row["generation"] != int(generation)):
                return {"ok": False, "reason": "lease_lost"}
            row["state"] = "released"
            return {"ok": True}

        def status(self, scope, db_url_env=None):
            row = self.rows.get(scope)
            if not row:
                return {"ok": True, "found": False, "scope": scope}
            return {"ok": True, "found": True, "scope": scope, "job_id": row["job_id"],
                    "owner": row["owner"], "generation": row["generation"],
                    "effective_state": "expired" if self._expired(row) else row["state"]}

        def expire(self, scope):
            self.rows[scope]["_expired"] = True

    def test_acquire_excludes_other_owner_and_release_frees(self):
        fake = self.FakeLease()
        a = fm.WakeLeaseGuard(owner="worker-a", lease_client=fake)
        b = fm.WakeLeaseGuard(owner="worker-b", lease_client=fake)
        self.assertTrue(a.acquire("n1", 300))
        self.assertFalse(b.acquire("n1", 300))
        self.assertTrue(a.release("n1"))
        self.assertTrue(b.acquire("n1", 300))

    def test_same_owner_reacquire_adopts_without_generation_bump(self):
        fake = self.FakeLease()
        a = fm.WakeLeaseGuard(owner="worker-a", lease_client=fake)
        self.assertTrue(a.acquire("n1", 300))
        gen1 = fake.rows["wake:n1"]["generation"]
        # New guard instance (e.g. one-shot CLI after the loop) same owner adopts.
        a2 = fm.WakeLeaseGuard(owner="worker-a", lease_client=fake)
        self.assertTrue(a2.acquire("n1", 300))
        self.assertEqual(fake.rows["wake:n1"]["generation"], gen1)

    def test_expired_lease_takeover_fences_old_holder(self):
        fake = self.FakeLease()
        a = fm.WakeLeaseGuard(owner="worker-a", lease_client=fake)
        b = fm.WakeLeaseGuard(owner="worker-b", lease_client=fake)
        self.assertTrue(a.acquire("n1", 300))
        fake.expire("wake:n1")
        self.assertTrue(b.acquire("n1", 300))
        self.assertEqual(fake.rows["wake:n1"]["generation"], 2)
        self.assertFalse(a.acquire("n1", 300))  # stale holder fenced out

    def test_database_error_fails_closed(self):
        class Boom:
            def status(self, *args, **kwargs):
                raise RuntimeError("connection refused")
            def acquire(self, *args, **kwargs):
                raise RuntimeError("connection refused")
            def renew(self, *args, **kwargs):
                raise RuntimeError("connection refused")
            def release(self, *args, **kwargs):
                raise RuntimeError("connection refused")
        guard = fm.WakeLeaseGuard(owner="worker-a", lease_client=Boom())
        self.assertFalse(guard.acquire("n1", 300))


class ProviderStoppedTests(unittest.TestCase):
    """Gateway 'machine is stopped' refusal is provider evidence (Priority C)."""

    GATEWAY_REFUSAL = ("channel 0: open failed: administratively prohibited: machine "
                       "m_agrewrsb7jjor2u7lhto72dina is stopped; start it in the "
                       "instabox dashboard")

    def test_categorize_gateway_stopped_refusal(self):
        r = fm.categorize_ssh(255, "", self.GATEWAY_REFUSAL, False)
        self.assertEqual(r.category, "provider_stopped")
        self.assertIn("is stopped", r.detail)

    def test_administratively_prohibited_without_stopped_stays_failed(self):
        r = fm.categorize_ssh(255, "", "channel 0: open failed: administratively prohibited", False)
        self.assertEqual(r.category, "failed")

    def test_provider_stopped_unavailable_even_when_idle_pause_possible(self):
        cls = fm.classify(node(), fm.ProbeResult("provider_stopped", self.GATEWAY_REFUSAL),
                          provider_state=None, consecutive_timeouts=0, config=CFG,
                          consecutive_failures=1)
        self.assertEqual(cls.health, "UNAVAILABLE")
        self.assertEqual(cls.failure_category, "provider_stopped")
        self.assertEqual(cls.ssh_state, "provider_stopped")

    def test_guest_alive_caps_provider_stopped_at_suspect(self):
        cls = fm.classify(node(), fm.ProbeResult("provider_stopped", self.GATEWAY_REFUSAL),
                          provider_state=None, consecutive_timeouts=0, config=CFG,
                          consecutive_failures=3, guest_evidence="alive")
        self.assertEqual(cls.health, "SUSPECT")

    def test_evaluate_node_records_gateway_provider_evidence(self):
        row = fm.evaluate_node(node(), FakeProber("provider_stopped"), provider_state=None,
                               prev=None, config=CFG, source="test", now=NOW)
        self.assertEqual(row["health_state"], "UNAVAILABLE")
        self.assertEqual(row["ssh_state"], "provider_stopped")
        self.assertEqual(row["provider_state"], "stopped")
        self.assertEqual(row["metrics"].get("provider_evidence"), "ssh_gateway_refused_stopped")
        self.assertEqual(row["consecutive_failures"], 1)
        self.assertEqual(row["consecutive_timeouts"], 0)


class ResumeGapTests(unittest.TestCase):
    def test_no_gap_when_wall_and_monotonic_advance_together(self):
        self.assertEqual(fm.resume_gap_seconds(1000.0, 10.0, 1030.0, 40.0), 0.0)

    def test_gap_detected_when_wall_jumps_beyond_monotonic(self):
        gap = fm.resume_gap_seconds(1000.0, 10.0, 4600.0, 40.0)
        self.assertAlmostEqual(gap, 3570.0)

    def test_small_drift_below_threshold_is_not_a_resume(self):
        self.assertEqual(fm.resume_gap_seconds(1000.0, 10.0, 1045.0, 40.0), 0.0)

    def test_custom_threshold(self):
        self.assertAlmostEqual(
            fm.resume_gap_seconds(0.0, 0.0, 100.0, 10.0, threshold_s=30.0), 90.0)

    def test_backward_wall_step_is_not_a_resume(self):
        self.assertEqual(fm.resume_gap_seconds(2000.0, 10.0, 1000.0, 40.0), 0.0)

    def test_loop_resume_gap_sandbox_pause_drift(self):
        # guest frozen 1h: wall +3600, monotonic +30 -> drift triggers
        self.assertAlmostEqual(fm.loop_resume_gap(1000.0, 10.0, 4600.0, 40.0), 3600.0)

    def test_loop_resume_gap_process_stall(self):
        # SIGSTOP-like: both clocks +200, no iteration ran -> stall triggers
        self.assertAlmostEqual(fm.loop_resume_gap(1000.0, 10.0, 1200.0, 210.0), 200.0)

    def test_loop_resume_gap_normal_iteration(self):
        self.assertEqual(fm.loop_resume_gap(1000.0, 10.0, 1035.0, 45.0), 0.0)


if __name__ == "__main__":
    unittest.main()
