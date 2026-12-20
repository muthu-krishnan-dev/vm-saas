import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app_dns_reconcile as dns  # noqa: E402


class FakeClient:
    def __init__(self, records):
        self.records = records
        self.actions = []

    def list_records(self, zone_id, hostname):
        self.actions.append(("list", zone_id, hostname))
        return self.records

    def create_record(self, zone_id, hostname, target):
        self.actions.append(("create", zone_id, hostname, target))
        return {"id": "new-id"}

    def update_record(self, zone_id, record_id, hostname, target):
        self.actions.append(("update", zone_id, record_id, hostname, target))
        return {"id": record_id}


class DnsReconcileTests(unittest.TestCase):
    def tearDown(self):
        for key in ("APP_DNS_CLOUDFLARE_ENABLED",):
            os.environ.pop(key, None)

    def test_apply_requires_explicit_opt_in(self):
        os.environ.pop("APP_DNS_CLOUDFLARE_ENABLED", None)
        self.assertFalse(dns.enable_requested(True))
        self.assertFalse(dns.enable_requested(False))
        os.environ["APP_DNS_CLOUDFLARE_ENABLED"] = "1"
        self.assertTrue(dns.enable_requested(True))
        self.assertFalse(dns.enable_requested(False))

    def test_desired_records_are_idempotent_and_zone_aware(self):
        domains = [
            {"domain_id": "d1", "hostname": "App.Example.COM.", "target_port": 80, "status": "PENDING", "config": {"cloudflareZoneId": "zone-1"}},
            {"domain_id": "d2", "hostname": "other.example.net", "target_port": 443, "status": "ACTIVE", "config": {}},
        ]
        records = dns.desired_records(domains, "tunnel.example.com.", "zone-default")
        self.assertEqual(records[0], {
            "hostname": "app.example.com", "target": "tunnel.example.com", "zone_id": "zone-1",
            "domain_id": "d1", "record_id": None, "status": "PENDING",
        })
        self.assertEqual(records[1]["zone_id"], "zone-default")

    def test_reconcile_dry_run_does_not_mutate(self):
        client = FakeClient([{"id": "old", "name": "app.example.com", "content": "stale.example.com"}])
        record = {"hostname": "app.example.com", "target": "tunnel.example.com", "zone_id": "zone-1", "domain_id": "d1", "record_id": None}
        result = dns.reconcile_record(client, record, False)
        self.assertEqual(result["action"], "update")
        self.assertEqual([a[0] for a in client.actions], ["list"])

    def test_reconcile_apply_creates_or_updates(self):
        client = FakeClient([])
        record = {"hostname": "app.example.com", "target": "tunnel.example.com", "zone_id": "zone-1", "domain_id": "d1", "record_id": None}
        self.assertEqual(dns.reconcile_record(client, record, True)["action"], "create")
        client.records = [{"id": "old", "name": "app.example.com", "content": "tunnel.example.com"}]
        self.assertEqual(dns.reconcile_record(client, record, True)["action"], "noop")


if __name__ == "__main__":
    unittest.main()
