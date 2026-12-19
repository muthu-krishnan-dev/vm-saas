from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PLAYBOOK = "playbooks/orchestration_apply.yml"
TERMINAL_STATES = {
    "DEPLOY": "RUNNING",
    "STOP": "STOPPED",
    "RESTART": "RUNNING",
    "REMOVE": "NOT_DEPLOYED",
}


class ExecutorError(RuntimeError):
    pass


@dataclass
class ExecutorConfig:
    root: Path = ROOT
    playbook: str = DEFAULT_PLAYBOOK
    inventory: str | None = None
    ansible_playbook: str = "ansible-playbook"
    timeout_seconds: int = 900
    runner: object = subprocess.run


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def container_name(app_id: str, replica_index: int) -> str:
    name = f"infra-{str(app_id).lower()}-r{int(replica_index)}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,127}", name):
        raise ExecutorError(f"invalid derived container name: {name}")
    return name


def expected_state(operation_type: str) -> str:
    state = TERMINAL_STATES.get(str(operation_type).upper())
    if not state:
        raise ExecutorError(f"unsupported operation type: {operation_type}")
    return state


def _secret_refs(spec: dict) -> dict[str, str]:
    return spec.get("secretRefs") or {}


def _referenced_variables(spec: dict) -> dict[str, str]:
    refs = _secret_refs(spec)
    result = {}
    for key, ref in refs.items():
        text = str(ref)
        if not text.startswith("env:"):
            raise ExecutorError(f"secret reference for {key} is not an env reference")
        result[str(key)] = text[4:]
    return result


def build_payload(operation: dict, application: dict) -> tuple[dict, list[str]]:
    spec = copy.deepcopy(application.get("spec") or {})
    referenced = _referenced_variables(spec)
    missing = sorted({variable for variable in referenced.values()
                      if variable not in os.environ})
    if missing:
        raise ExecutorError("missing referenced environment variables: " + ", ".join(missing))
    secret_values = [os.environ[variable] for variable in referenced.values()
                     if os.environ.get(variable)]
    operation_type = str(operation.get("operationType") or "").upper()
    expected_state(operation_type)
    app_id = str(operation.get("appId") or application.get("appId") or "")
    replica_index = int(operation.get("replicaIndex", 0))
    payload = {
        "operation": {
            "operationId": str(operation.get("operationId") or uuid.uuid4()),
            "operationType": operation_type,
            "appId": app_id,
            "replicaIndex": replica_index,
            "nodeId": operation.get("nodeId"),
            "configHash": operation.get("configHash"),
            "idempotencyKey": operation.get("idempotencyKey"),
            "leaderGeneration": operation.get("leaderGeneration"),
        },
        "app": {
            "appId": app_id,
            "name": application.get("name"),
            "image": application.get("image"),
            "spec": spec,
        },
    }
    payload["orchestration"] = {
        "operation_id": payload["operation"]["operationId"],
        "operation_type": operation_type,
        "app_id": app_id,
        "name": application.get("name"),
        "replica_index": replica_index,
        "node_id": operation.get("nodeId"),
        "config_hash": operation.get("configHash"),
        "image": application.get("image"),
        "container_name": container_name(app_id, replica_index),
        "spec": spec,
    }
    return payload, secret_values


def redact_output(text: str, secret_values: list[str]) -> str:
    result = text or ""
    for value in secret_values:
        if value:
            result = result.replace(value, "[redacted]")
    return result[:12000]


def _changed(stdout: str) -> bool:
    return any(line.startswith("changed: [") for line in stdout.splitlines())


def execute(operation: dict, application: dict, *, config: ExecutorConfig | None = None,
            secrets: dict[str, str] | None = None) -> dict:
    config = config or ExecutorConfig()
    runner = config.runner
    if runner is None:
        runner = subprocess.run
    payload, secret_values = build_payload(operation, application)
    if secrets:
        secret_values = list(secret_values) + [value for value in secrets.values() if value]
    env = os.environ.copy()
    if secrets:
        env.update(secrets)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json",
                                     delete=False) as handle:
        os.chmod(handle.name, 0o600)
        json.dump(payload, handle, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    path = handle.name
    command = [config.ansible_playbook]
    if config.inventory:
        command.extend(["-i", str(config.inventory)])
    command.extend(["-l", str(payload["orchestration"]["node_id"]),
                    "-e", f"@{path}", str(config.playbook)])
    try:
        proc = runner(command, cwd=str(config.root), env=env,
                      capture_output=True, text=True,
                      timeout=config.timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExecutorError(f"ansible execution failed: {exc}") from exc
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    stdout = redact_output(proc.stdout or "", secret_values)
    stderr = redact_output(proc.stderr or "", secret_values)
    result = {
        "operationId": payload["operation"]["operationId"],
        "operationType": payload["orchestration"]["operation_type"],
        "appId": payload["orchestration"]["app_id"],
        "replicaIndex": payload["orchestration"]["replica_index"],
        "nodeId": payload["orchestration"]["node_id"],
        "containerName": payload["orchestration"]["container_name"],
        "configHash": payload["orchestration"]["config_hash"],
        "changed": _changed(proc.stdout or ""),
        "returnCode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
    }
    if proc.returncode != 0:
        raise ExecutorError(
            f"operation {result['operationId']} failed on {result['nodeId']}: "
            f"{stderr or stdout or 'ansible returned ' + str(proc.returncode)}")
    return result


def observation_from_result(operation: dict, result: dict) -> dict:
    return {
        "appId": str(result.get("appId") or operation.get("appId")),
        "replicaIndex": int(result.get("replicaIndex", operation.get("replicaIndex", 0))),
        "nodeId": result.get("nodeId") or operation.get("nodeId"),
        "actualState": expected_state(result.get("operationType", operation.get("operationType"))),
        "healthState": "UNKNOWN",
        "configHash": result.get("configHash") or operation.get("configHash"),
        "imageDigest": operation.get("imageDigest"),
        "resourceUsage": {},
        "detail": {
            "operationId": result.get("operationId"),
            "containerName": result.get("containerName"),
            "changed": bool(result.get("changed")),
        },
        "observedAt": utcnow(),
        "source": "executor",
    }
