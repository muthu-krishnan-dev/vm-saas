#!/usr/bin/env python3
"""Git clone/build helpers for deployment requests.

Builds are opt-in and local to the leader host. No registry push occurs unless
APP_BUILD_PUSH=1 and a registry/image name is configured.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@:-]{1,200}$")
SAFE_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


class BuildError(RuntimeError):
    pass


@dataclass
class BuildConfig:
    work_root: Path
    push: bool = False
    registry: str = ""
    docker_bin: str = "docker"
    git_bin: str = "git"
    timeout_seconds: int = 1800


def _redact(text: str) -> str:
    # redact URL userinfo and common token patterns
    text = re.sub(r"(https?://)([^/@\s]+)@", r"\1***@", text)
    text = re.sub(r"(ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|x-access-token:[^@\s]+)", "***", text)
    return text


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 300, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        raise BuildError(_redact(f"command failed ({' '.join(cmd[:3])}...): {out.strip()[:2000]}"))
    return (proc.stdout or "").strip()


def sanitize_ref(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if not SAFE_REF_RE.fullmatch(value):
        raise BuildError(f"unsafe git ref: {value!r}")
    return value


def sanitize_sha(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip().lower()
    if not SAFE_SHA_RE.fullmatch(value):
        raise BuildError(f"unsafe commit sha: {value!r}")
    return value


def build_repo_image(*, repo_url: str, ref: str | None, commit_sha: str | None, app_name: str, request_id: str, config: BuildConfig) -> dict:
    ref = sanitize_ref(ref)
    commit_sha = sanitize_sha(commit_sha)
    if not repo_url or any(ch.isspace() for ch in repo_url):
        raise BuildError("invalid repo_url")
    config.work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="app-build-", dir=str(config.work_root)) as tmp:
        src = Path(tmp) / "src"
        clone_cmd = [config.git_bin, "clone", "--depth", "1"]
        if ref:
            clone_cmd.extend(["--branch", ref])
        clone_cmd.extend([repo_url, str(src)])
        _run(clone_cmd, timeout=min(config.timeout_seconds, 600))
        if commit_sha:
            _run([config.git_bin, "fetch", "--depth", "1", "origin", commit_sha], cwd=src, timeout=min(config.timeout_seconds, 300))
            _run([config.git_bin, "checkout", commit_sha], cwd=src, timeout=60)
        actual_sha = _run([config.git_bin, "rev-parse", "HEAD"], cwd=src, timeout=30)
        dockerfile = src / "Dockerfile"
        if not dockerfile.exists():
            raise BuildError("Dockerfile not found in repository root")
        safe_name = re.sub(r"[^a-z0-9_.-]+", "-", app_name.lower()).strip("-") or "app"
        tag = f"{safe_name}:{actual_sha[:12]}"
        image = f"{config.registry.rstrip('/')}/{tag}" if config.registry else tag
        _run([config.docker_bin, "build", "-t", image, str(src)], cwd=src, timeout=config.timeout_seconds)
        pushed = False
        if config.push:
            if not config.registry:
                raise BuildError("APP_BUILD_PUSH requires APP_BUILD_REGISTRY")
            _run([config.docker_bin, "push", image], cwd=src, timeout=config.timeout_seconds)
            pushed = True
        return {"image": image, "commitSha": actual_sha, "pushed": pushed, "dockerfile": "Dockerfile"}
