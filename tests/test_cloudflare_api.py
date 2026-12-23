import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cloudflare_api as cf_api  # noqa: E402
import app_cloudflare as app_cf  # noqa: E402


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    def read(self):
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class CloudflareApiTests(unittest.TestCase):
    def setUp(self):
        self.requests = []

    def fake_urlopen(self, req, timeout=None):
        self.requests.append((req.get_method(), req.full_url, dict(req.header_items())))
        path = req.full_url.replace(cf_api.CF_API, "")
        if path.startswith("/user/tokens/verify"):
            return FakeResponse({"success": True, "result": {"status": "active", "id": "tok-1"}})
        if path.startswith("/zones?"):
            return FakeResponse({"success": True, "result": [{"id": "zone-1", "name": "example.com", "status": "active"}], "result_info": {"total_pages": 1}})
        if path.startswith("/zones/zone-1/dns_records?"):
            return FakeResponse({"success": True, "result": []})
        if path.startswith("/zones/zone-1/dns_records") and req.get_method() == "POST":
            return FakeResponse({"success": True, "result": {"id": "rec-1"}})
        if path.startswith("/zones/zone-1/dns_records/rec-1") and req.get_method() == "DELETE":
            return FakeResponse({"success": True, "result": {"id": "rec-1"}})
        return FakeResponse({"success": False, "errors": [{"message": "unexpected path"}]})

    @patch("cloudflare_api.urllib.request.urlopen")
    def test_verify_and_zones_use_bearer_token(self, urlopen):
        urlopen.side_effect = self.fake_urlopen
        client = cf_api.CloudflareClient("super-secret-token")
        self.assertEqual(client.verify_token()["status"], "active")
        self.assertEqual(client.list_zones()[0]["id"], "zone-1")
        for _, _, headers in self.requests:
            self.assertEqual(headers.get("Authorization"), "Bearer super-secret-token")

    @patch("cloudflare_api.urllib.request.urlopen")
    def test_ensure_record_creates_and_deletes(self, urlopen):
        urlopen.side_effect = self.fake_urlopen
        client = cf_api.CloudflareClient("tok")
        self.assertEqual(client.create_cname("zone-1", "api.example.com", "tunnel.example.com", True)["id"], "rec-1")
        client.delete_record("zone-1", "rec-1")
        self.assertIn("DELETE", [m for m, _, _ in self.requests])

    @patch("cloudflare_api.urllib.request.urlopen")
    def test_only_exact_hostname_record_is_selected(self, urlopen):
        records = [
            {"id": "other", "name": "api.example.com.cdn.cloudflare.net", "content": "tunnel.example.com", "proxied": True},
            {"id": "match", "name": "api.example.com", "content": "old.example.com", "proxied": True},
        ]

        def urlopen_with_records(req, timeout=None):
            path = req.full_url.replace(cf_api.CF_API, "")
            if path.startswith("/zones/zone-1/dns_records?"):
                return FakeResponse({"success": True, "result": records})
            return FakeResponse({"success": False, "errors": [{"message": "unexpected"}]})

        urlopen.side_effect = urlopen_with_records
        client = cf_api.CloudflareClient("tok")
        found = client.list_records("zone-1", "api.example.com", "CNAME")
        match = next((r for r in found if str(r.get("name", "")).lower().rstrip(".") == "api.example.com"), None)
        self.assertEqual(match["id"], "match")

    @patch("cloudflare_api.urllib.request.urlopen")
    def test_cli_zones_outputs_json(self, urlopen):
        urlopen.side_effect = self.fake_urlopen
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps({"token": "tok"}))), patch.object(sys, "stdout", out):
            rc = cf_api.main(["cloudflare_api.py", "zones"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["zones"][0]["id"], "zone-1")

    @patch("cloudflare_api.urllib.request.urlopen")
    def test_cli_delete_record_removes_only_named_hostname(self, urlopen):
        calls = []

        def urlopen_delete(req, timeout=None):
            calls.append((req.get_method(), req.full_url))
            path = req.full_url.replace(cf_api.CF_API, "")
            if "dns_records?" in path:
                return FakeResponse({"success": True, "result": [{"id": "rec-9", "name": "api.example.com", "content": "t.example.com"}]})
            return FakeResponse({"success": True, "result": {"id": "rec-9"}})

        urlopen.side_effect = urlopen_delete
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps({"token": "tok", "zoneId": "zone-1", "hostname": "api.example.com"}))), patch.object(sys, "stdout", out):
            rc = cf_api.main(["cloudflare_api.py", "delete-record"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["recordId"], "rec-9")
        self.assertIn(("DELETE", cf_api.CF_API + "/zones/zone-1/dns_records/rec-9"), calls)


class EncryptionTests(unittest.TestCase):
    def test_encrypt_decrypt_roundtrip(self):
        os.environ["APP_PLATFORM_SECRET_KEY"] = "test-passphrase-value"
        try:
            ct = app_cf.encrypt_secret("my-api-token")
            self.assertNotIn("my-api-token", ct)
            self.assertEqual(app_cf.decrypt_secret(ct), "my-api-token")
        finally:
            os.environ.pop("APP_PLATFORM_SECRET_KEY", None)

    def test_missing_key_raises(self):
        os.environ.pop("APP_PLATFORM_SECRET_KEY", None)
        with self.assertRaises(app_cf.CloudflareConfigError):
            app_cf.encrypt_secret("tok")


if __name__ == "__main__":
    unittest.main()
