#!/usr/bin/env python3
import json
import os
import subprocess
import time
import unittest
import uuid
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_registry as registry
import app_platform as p
from app_deployment_processor import process_once
from orchestration_registry import ApplicationRegistry

def docker_available():
    return subprocess.run(["docker","info"], capture_output=True, text=True).returncode == 0

@unittest.skipUnless(os.environ.get("APP_PLATFORM_DB_TEST") == "1" and docker_available(), "set APP_PLATFORM_DB_TEST=1 and docker required")
class AppPlatformDbIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = f"apptest-{uuid.uuid4().hex[:8]}"
        subprocess.check_call(["docker","rm","-f",cls.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.check_call([
            "docker","run","-d","--rm","--name",cls.name,
            "-e","POSTGRES_PASSWORD=test","-e","POSTGRES_USER=test","-e","POSTGRES_DB=test",
            "-p","127.0.0.1::5432","postgres:16-alpine"
        ], stdout=subprocess.DEVNULL)
        port = subprocess.check_output(["docker","port",cls.name,"5432/tcp"], text=True).strip().split(":")[-1]
        cls.url = f"postgresql://test:test@127.0.0.1:{port}/test"
        # wait ready
        for _ in range(60):
            try:
                with registry.connect(url=cls.url) as conn:
                    with conn.cursor() as cur: cur.execute("SELECT 1")
                break
            except Exception:
                time.sleep(1)
        else:
            raise RuntimeError("postgres did not start")
        # apply migrations
        with registry.connect(url=cls.url) as conn:
            registry.apply_migrations(conn, "infra_registry", ROOT/"db"/"migrations")
            registry.apply_migrations(conn, "infra_control", ROOT/"db"/"control_migrations")
            # minimal infra_lease_runtime role not required; grants are conditional
            conn.commit()

    @classmethod
    def tearDownClass(cls):
        subprocess.call(["docker","rm","-f",cls.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_domain_route_webhook_deployment_flow(self):
        with registry.connect(url=self.url) as conn:
            store = p.PlatformStore(conn)
            # create app row directly
            with conn.cursor() as cur:
                app_id = str(uuid.uuid4())
                cur.execute(
                    """INSERT INTO infra_registry.applications
                       (app_id, environment, name, description, app_type, image, spec, config_hash, secret_refs, desired_state)
                       VALUES (%s,'default','demo','', 'SERVICE','nginx:latest','{}'::jsonb,'h','{}'::jsonb,'RUNNING')""",
                    (app_id,)
                )
            conn.commit()
            env = store.create_environment(app_id, "production", {"replicas":1})
            self.assertEqual(env["name"], "production")
            dom = store.create_domain(app_id, "Demo.Example.COM", "production", 8080)
            self.assertEqual(dom["hostname"], "demo.example.com")
            # duplicate hostname idempotent same app
            dom2 = store.create_domain(app_id, "demo.example.com", "production", 8080)
            self.assertEqual(dom2["hostname"], "demo.example.com")
            # route
            route = store.upsert_ingress_route(app_id=app_id, hostname="demo.example.com", target_port=8080, target_host="100.64.0.10", target_node_id="node1")
            self.assertEqual(route["target_host"], "100.64.0.10")
            routes = store.list_ingress_routes(app_id=app_id, enabled_only=True)
            self.assertEqual(len(routes), 1)
            # webhook dedupe
            ev, created = store.record_webhook(provider="github", provider_delivery_id="d1", app_id=app_id, repo_url="https://github.com/a/b", ref_name="refs/heads/main", commit_sha="abc", signature_valid=True, payload={"x":1}, accepted=True, status="ACCEPTED")
            self.assertTrue(created)
            ev2, created2 = store.record_webhook(provider="github", provider_delivery_id="d1", app_id=app_id, repo_url="https://github.com/a/b", ref_name="refs/heads/main", commit_sha="abc", signature_valid=True, payload={"x":1}, accepted=True, status="ACCEPTED")
            self.assertFalse(created2)
            # deployment request idempotency
            key = p.deployment_idempotency_key(app_id, "production", "abc", "github_push")
            r1 = store.create_deployment_request(app_id, environment_name="production", source_type="github_push", commit_sha="abc", image_ref="nginx:latest", requested_by="webhook", idempotency_key=key, payload={"ref":"refs/heads/main"})
            r2 = store.create_deployment_request(app_id, environment_name="production", source_type="github_push", commit_sha="abc", image_ref="nginx:latest", requested_by="webhook", idempotency_key=key, payload={"ref":"refs/heads/main"})
            self.assertEqual(r1["request_id"], r2["request_id"])
            # status transition
            upd = store.update_deployment_request_status(r1["request_id"], "CLAIMED", expected_status="PENDING", leader_generation=1)
            self.assertEqual(upd["status"], "CLAIMED")
            with self.assertRaises(p.PlatformError):
                store.update_deployment_request_status(r1["request_id"], "SUCCESS", expected_status="CLAIMED")
            audit = store.list_audit(app_id=app_id)
            self.assertTrue(any(a["action"]=="deployment.requested" for a in audit))
            # processor: request -> operation queue
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO infra_registry.infrastructure_nodes (node_id, display_name, enabled) VALUES ('node1','node1',true) ON CONFLICT DO NOTHING""")
                cur.execute("""INSERT INTO infra_registry.application_placements (placement_id, app_id, replica_index, node_id) VALUES (gen_random_uuid(), %s, 0, 'node1') ON CONFLICT DO NOTHING""", (app_id,))
            conn.commit()
            from app_platform import deployment_idempotency_key
            store.create_deployment_request(app_id, environment_name="production", source_type="manual", image_ref="nginx:latest", idempotency_key=deployment_idempotency_key(app_id, "production", "manual", "proc-test"), payload={})
            with registry.connect(url=self.url) as cc:
                proc = process_once(cc, conn, "test-worker", 1)
            self.assertEqual(proc["created"], 1, proc)
            reqs = store.list_deployment_requests(app_id=app_id)
            self.assertEqual(reqs[0]["status"], "BUILDING")

if __name__ == "__main__":
    unittest.main()
