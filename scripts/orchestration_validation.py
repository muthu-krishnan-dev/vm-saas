from __future__ import annotations

import hashlib
import json
import re
from typing import Any

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,63}$")
NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,127}$")
ENVIRONMENT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SECRET_REF_RE = re.compile(r"^env:([A-Z][A-Z0-9_]*)$")
LABEL_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}$")
LABEL_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,511}$")
SHORT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,127}$")
VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,63}$")
SENSITIVE_ENV_RE = re.compile(r"(PASSWORD|PASSWD|SECRET|TOKEN|APIKEY|API_KEY|CREDENTIAL|PRIVATE_KEY)")

APP_TYPES = {"SERVICE", "BATCH", "STATEFUL"}
DESIRED_STATES = {"RUNNING", "STOPPED", "REMOVED"}
PLACEMENT_MODES = {"SPREAD", "PREFER", "PIN"}
DEPLOYMENT_STRATEGIES = {"recreate"}
RESTART_POLICIES = {"no", "always", "on-failure", "unless-stopped"}
PORT_PROTOCOLS = {"tcp", "udp"}
ACTUAL_STATES = {
    "NOT_DEPLOYED", "WAITING", "PULLING", "CREATING", "STARTING", "RUNNING",
    "UNHEALTHY", "EXITED", "FAILED", "STOPPED", "UNAVAILABLE", "UNKNOWN",
}


class ValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("invalid application: " + "; ".join(errors))


def config_hash(spec: dict) -> str:
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _string(errors: list[str], value: Any, field: str, *, minimum: int = 1,
            maximum: int = 512, default: str | None = None) -> str:
    if value is None and default is not None:
        return default
    if not isinstance(value, str):
        errors.append(f"{field} must be a string")
        return default or ""
    if not minimum <= len(value) <= maximum:
        errors.append(f"{field} must be {minimum}-{maximum} characters")
    if any(ord(ch) < 32 for ch in value):
        errors.append(f"{field} contains control characters")
    return value


def _integer(errors: list[str], value: Any, field: str, *, minimum: int,
             maximum: int, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{field} must be an integer")
        return default
    if not minimum <= value <= maximum:
        errors.append(f"{field} must be between {minimum} and {maximum}")
    return value


def _number(errors: list[str], value: Any, field: str, *, minimum: float,
            maximum: float, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(f"{field} must be a number")
        return default
    if not minimum <= float(value) <= maximum:
        errors.append(f"{field} must be between {minimum} and {maximum}")
    return float(value)


def _string_list(errors: list[str], value: Any, field: str, *, maximum: int = 32) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        errors.append(f"{field} must be a list with at most {maximum} items")
        return []
    result = []
    for index, item in enumerate(value):
        result.append(_string(errors, item, f"{field}[{index}]", maximum=1024))
    return result


def _labels(errors: list[str], value: Any, field: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append(f"{field} must be an object")
        return {}
    result = {}
    for key, item in value.items():
        if not LABEL_KEY_RE.fullmatch(str(key)) or not LABEL_VALUE_RE.fullmatch(str(item)):
            errors.append(f"{field} has an invalid key or value")
            continue
        result[str(key)] = str(item)
    return result


def _image(errors: list[str], value: Any) -> tuple[str, str | None, str | None]:
    image = _string(errors, value, "image", maximum=512)
    if not IMAGE_RE.fullmatch(image) or ".." in image.split("/") or "://" in image:
        errors.append("image contains unsupported characters")
    digest = None
    tag = None
    if "@sha256:" in image:
        base, digest = image.split("@sha256:", 1)
        if not base or not re.fullmatch(r"[a-f0-9]{64}", digest):
            errors.append("image digest must be 64 lowercase hex characters")
        image = f"{base}@sha256:{digest}"
    else:
        last = image.rsplit("/", 1)[-1]
        if ":" in last:
            image_part, tag = last.rsplit(":", 1)
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag or ""):
                errors.append("image tag is invalid")
            prefix = image.rsplit("/", 1)[0] + "/" if "/" in image else ""
            image = f"{prefix}{image_part}:{tag}"
    if image.startswith("-"):
        errors.append("image reference is invalid")
    return image, tag, digest


def _environment(errors: list[str], value: Any, secret_refs: dict[str, str]) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append("environment must be an object")
        return {}
    result = {}
    for key, item in value.items():
        name = str(key)
        if not ENV_NAME_RE.fullmatch(name):
            errors.append(f"environment key {name!r} is invalid")
            continue
        if SENSITIVE_ENV_RE.search(name.upper()):
            errors.append(f"environment key {name!r} must use secretRefs")
            continue
        text = _string(errors, item, f"environment.{name}", maximum=4096)
        if name in secret_refs:
            errors.append(f"environment.{name} is also present in secretRefs")
        result[name] = text
    return result


def _secret_refs(errors: list[str], value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        errors.append("secretRefs must be an object")
        return {}
    result = {}
    for key, item in value.items():
        name = str(key)
        if not ENV_NAME_RE.fullmatch(name):
            errors.append(f"secretRefs key {name!r} is invalid")
            continue
        match = SECRET_REF_RE.fullmatch(str(item)) if isinstance(item, str) else None
        if not match:
            errors.append(f"secretRefs.{name} must use env:VAR_NAME")
            continue
        if SENSITIVE_ENV_RE.search(match.group(1)) is None:
            errors.append(f"secretRefs.{name} must reference a sensitive variable")
            continue
        result[name] = str(item)
    return result


def _ports(errors: list[str], value: Any) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 32:
        errors.append("ports must be a list with at most 32 items")
        return []
    result = []
    seen = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            errors.append(f"ports[{index}] must be an object")
            continue
        container_port = _integer(errors, item.get("containerPort"),
                                  f"ports[{index}].containerPort", minimum=1, maximum=65535, default=0)
        host_port = item.get("hostPort")
        if host_port is not None:
            host_port = _integer(errors, host_port, f"ports[{index}].hostPort",
                                 minimum=1, maximum=65535, default=0)
        protocol = str(item.get("protocol") or "tcp")
        if protocol not in PORT_PROTOCOLS:
            errors.append(f"ports[{index}].protocol is invalid")
        host_ip = str(item.get("hostIp") or "0.0.0.0")
        if not re.fullmatch(r"[0-9a-fA-F.:]{1,45}", host_ip):
            errors.append(f"ports[{index}].hostIp is invalid")
        key = (host_ip, host_port, protocol)
        if key in seen:
            errors.append(f"ports[{index}] duplicates a published port")
        seen.add(key)
        result.append({
            "containerPort": container_port,
            "hostPort": host_port,
            "protocol": protocol,
            "hostIp": host_ip,
        })
    return result


def _volumes(errors: list[str], value: Any) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 32:
        errors.append("volumes must be a list with at most 32 items")
        return []
    result = []
    targets = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            errors.append(f"volumes[{index}] must be an object")
            continue
        source = _string(errors, item.get("source"), f"volumes[{index}].source", maximum=512)
        target = _string(errors, item.get("target"), f"volumes[{index}].target", maximum=512)
        if not target.startswith("/") or ".." in target.split("/"):
            errors.append(f"volumes[{index}].target must be an absolute container path")
        if source.startswith("/"):
            if ".." in source.split("/") or any(ord(ch) < 32 for ch in source):
                errors.append(f"volumes[{index}].source is not a safe absolute path")
        elif not VOLUME_NAME_RE.fullmatch(source):
            errors.append(f"volumes[{index}].source must be an absolute path or named volume")
        mode = str(item.get("mode") or "rw")
        if mode not in {"ro", "rw"}:
            errors.append(f"volumes[{index}].mode must be ro or rw")
        if target in targets:
            errors.append(f"volumes[{index}] duplicates a target path")
        targets.add(target)
        result.append({
            "source": source,
            "target": target,
            "mode": mode,
            "persistent": bool(item.get("persistent", source.startswith("/"))),
        })
    return result


def _resources(errors: list[str], value: Any) -> dict:
    value = value or {}
    if not isinstance(value, dict):
        errors.append("resources must be an object")
        value = {}
    return {
        "cpuCores": _number(errors, value.get("cpuCores"), "resources.cpuCores",
                            minimum=0.1, maximum=1024, default=0.25),
        "memoryMb": _integer(errors, value.get("memoryMb"), "resources.memoryMb",
                             minimum=16, maximum=1048576, default=128),
        "diskMb": _integer(errors, value.get("diskMb"), "resources.diskMb",
                           minimum=0, maximum=10485760, default=0),
    }


def _placement(errors: list[str], value: Any) -> dict:
    value = value or {}
    if not isinstance(value, dict):
        errors.append("placement must be an object")
        value = {}
    mode = str(value.get("mode") or "SPREAD")
    if mode not in PLACEMENT_MODES:
        errors.append("placement.mode is invalid")
    required = value.get("requiredNodeId")
    preferred = value.get("preferredNodeId")
    for field, node_id in (("requiredNodeId", required), ("preferredNodeId", preferred)):
        if node_id is not None and not NODE_ID_RE.fullmatch(str(node_id)):
            errors.append(f"placement.{field} is invalid")
    excluded = value.get("excludedNodeIds") or []
    if not isinstance(excluded, list) or any(not NODE_ID_RE.fullmatch(str(n)) for n in excluded):
        errors.append("placement.excludedNodeIds is invalid")
    if required and str(required) in {str(n) for n in excluded}:
        errors.append("placement.requiredNodeId cannot also be excluded")
    return {
        "mode": mode,
        "requiredNodeId": str(required) if required else None,
        "preferredNodeId": str(preferred) if preferred else None,
        "excludedNodeIds": [str(n) for n in excluded],
        "requiredLabels": _labels(errors, value.get("requiredLabels"), "placement.requiredLabels"),
        "requiredCapabilities": sorted(set(_string_list(
            errors, value.get("requiredCapabilities"), "placement.requiredCapabilities"))),
        "maxWorkloadCount": _integer(errors, value.get("maxWorkloadCount"),
                                     "placement.maxWorkloadCount", minimum=1, maximum=10000, default=0) or None,
        "minWorkerSeparation": _integer(errors, value.get("minWorkerSeparation"),
                                        "placement.minWorkerSeparation", minimum=1, maximum=32, default=1),
    }


def _health_check(errors: list[str], value: Any) -> dict:
    value = value or {}
    if not isinstance(value, dict):
        errors.append("healthCheck must be an object")
        value = {}
    test = _string_list(errors, value.get("test"), "healthCheck.test", maximum=16)
    enabled = bool(value.get("enabled", bool(test)))
    if enabled and not test:
        errors.append("healthCheck.test is required when enabled")
    return {
        "enabled": enabled,
        "test": test,
        "intervalSeconds": _integer(errors, value.get("intervalSeconds"),
                                    "healthCheck.intervalSeconds", minimum=1, maximum=86400, default=30),
        "timeoutSeconds": _integer(errors, value.get("timeoutSeconds"),
                                   "healthCheck.timeoutSeconds", minimum=1, maximum=3600, default=5),
        "retries": _integer(errors, value.get("retries"), "healthCheck.retries",
                            minimum=1, maximum=100, default=3),
        "startPeriodSeconds": _integer(errors, value.get("startPeriodSeconds"),
                                       "healthCheck.startPeriodSeconds", minimum=0, maximum=86400, default=0),
    }


def validate_application(data: Any) -> dict:
    errors: list[str] = []
    if not isinstance(data, dict):
        raise ValidationError(["application must be an object"])

    app_id = data.get("appId")
    if app_id is not None and not APP_ID_RE.fullmatch(str(app_id)):
        errors.append("appId is invalid")

    environment = _string(errors, data.get("environment"), "environment",
                          default="default", maximum=64)
    if not ENVIRONMENT_RE.fullmatch(environment):
        errors.append("environment is invalid")
    name = _string(errors, data.get("name"), "name", maximum=128)
    if not SHORT_NAME_RE.fullmatch(name):
        errors.append("name is invalid")
    description = _string(errors, data.get("description"), "description",
                          minimum=0, maximum=1024, default="")
    app_type = str(data.get("appType") or "SERVICE")
    if app_type not in APP_TYPES:
        errors.append("appType is invalid")
    image, tag, digest = _image(errors, data.get("image"))
    desired_state = str(data.get("desiredState") or "RUNNING")
    if desired_state not in DESIRED_STATES:
        errors.append("desiredState is invalid")

    raw_spec = data.get("spec") or {}
    if not isinstance(raw_spec, dict):
        errors.append("spec must be an object")
        raw_spec = {}
    secret_refs = _secret_refs(errors, raw_spec.get("secretRefs") or data.get("secretRefs"))
    strategy = str(raw_spec.get("strategy") or "recreate")
    if strategy not in DEPLOYMENT_STRATEGIES:
        errors.append("spec.strategy is not supported in this phase")
    restart_policy = str(raw_spec.get("restartPolicy") or "unless-stopped")
    if restart_policy not in RESTART_POLICIES:
        errors.append("spec.restartPolicy is invalid")
    replicas = _integer(errors, raw_spec.get("replicas"), "spec.replicas",
                        minimum=1, maximum=32, default=1)
    stateful = bool(raw_spec.get("stateful", app_type == "STATEFUL"))
    if stateful and replicas > 1:
        errors.append("stateful applications are limited to one replica in this phase")
    storage = raw_spec.get("storage") or {}
    if not isinstance(storage, dict):
        errors.append("spec.storage must be an object")
        storage = {}
    portability = str(storage.get("portability") or "worker-local")
    if portability not in {"worker-local", "shared"}:
        errors.append("spec.storage.portability is invalid")
    migration_strategy = str(storage.get("migrationStrategy") or "none")
    if stateful and migration_strategy != "none":
        errors.append("stateful migration strategies are not supported in this phase")
    if portability == "shared" and migration_strategy != "shared-storage":
        errors.append("shared storage requires migrationStrategy=shared-storage")

    spec = {
        "command": _string_list(errors, raw_spec.get("command"), "spec.command"),
        "args": _string_list(errors, raw_spec.get("args"), "spec.args"),
        "environment": _environment(errors, raw_spec.get("environment"), secret_refs),
        "secretRefs": secret_refs,
        "ports": _ports(errors, raw_spec.get("ports")),
        "volumes": _volumes(errors, raw_spec.get("volumes")),
        "resources": _resources(errors, raw_spec.get("resources")),
        "replicas": replicas,
        "placement": _placement(errors, raw_spec.get("placement")),
        "strategy": strategy,
        "restartPolicy": restart_policy,
        "healthCheck": _health_check(errors, raw_spec.get("healthCheck")),
        "labels": _labels(errors, raw_spec.get("labels"), "spec.labels"),
        "stateful": stateful,
        "storage": {
            "portability": portability,
            "persistent": bool(storage.get("persistent", stateful)),
            "migrationStrategy": migration_strategy,
        },
        "imageTag": tag,
        "imageDigest": digest,
    }

    if errors:
        raise ValidationError(errors)

    return {
        "appId": str(app_id) if app_id else None,
        "environment": environment,
        "name": name,
        "description": description,
        "appType": app_type,
        "image": image,
        "desiredState": desired_state,
        "spec": spec,
    }


def redact_application(application: dict) -> dict:
    result = dict(application)
    spec = dict(result.get("spec") or {})
    environment = spec.get("environment") or {}
    secret_refs = spec.get("secretRefs") or {}
    spec["environmentKeys"] = sorted(environment)
    spec["secretRefKeys"] = sorted(secret_refs)
    spec.pop("environment", None)
    spec.pop("secretRefs", None)
    result["spec"] = spec
    return result


def validate_actual_state(value: str) -> str:
    state = str(value)
    if state not in ACTUAL_STATES:
        raise ValidationError([f"actual state {state!r} is invalid"])
    return state
