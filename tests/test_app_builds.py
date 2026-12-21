import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app_builds as builds  # noqa: E402


class BuildTests(unittest.TestCase):
    def test_sanitize_ref_rejects_shell(self):
        with self.assertRaises(builds.BuildError):
            builds.sanitize_ref("main;rm -rf /")

    def test_build_repo_image_runs_git_and_docker(self):
        calls = []

        def fake_run(cmd, cwd=None, timeout=300, env=None):
            calls.append((cmd, str(cwd) if cwd else None))
            if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                return "abcdef1234567890"
            return ""

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # create fake dockerfile in the clone destination by intercepting clone
            real_run = fake_run

            def fake_run_clone(cmd, cwd=None, timeout=300, env=None):
                if cmd[:2] == ["git", "clone"]:
                    src = Path(cmd[-1])
                    src.mkdir(parents=True, exist_ok=True)
                    (src / "Dockerfile").write_text("FROM scratch\n")
                return real_run(cmd, cwd=cwd, timeout=timeout, env=env)

            with patch.object(builds, "_run", side_effect=fake_run_clone):
                result = builds.build_repo_image(
                    repo_url="https://example.com/repo.git",
                    ref="main",
                    commit_sha=None,
                    app_name="My App",
                    request_id="req-1",
                    config=builds.BuildConfig(work_root=root),
                )
        self.assertEqual(result["image"], "my-app:abcdef123456")
        self.assertEqual(result["commitSha"], "abcdef1234567890")
        self.assertTrue(any(cmd[0] == "docker" and cmd[1] == "build" for cmd, _ in calls))

    def test_push_requires_registry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            def fake_run(cmd, cwd=None, timeout=300, env=None):
                if cmd[:2] == ["git", "clone"]:
                    src = Path(cmd[-1]); src.mkdir(parents=True, exist_ok=True); (src/"Dockerfile").write_text("FROM scratch\n")
                if cmd[:3] == ["git", "rev-parse", "HEAD"]:
                    return "abcdef1234567890"
                return ""
            with patch.object(builds, "_run", side_effect=fake_run):
                with self.assertRaises(builds.BuildError):
                    builds.build_repo_image(repo_url="https://example.com/repo.git", ref=None, commit_sha=None, app_name="x", request_id="r", config=builds.BuildConfig(work_root=root, push=True))


if __name__ == "__main__":
    unittest.main()
