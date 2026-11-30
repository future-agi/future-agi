"""Best-effort controller namespace evidence before the disposable cluster is deleted."""

import json
import subprocess

# Events, describe and controller logs may echo credentials. Report known diagnostic
# signals, not arbitrary messages (even an otherwise innocuous line can contain a key).
SIGNALS = (
    "ImagePullBackOff",
    "ErrImagePull",
    "CrashLoopBackOff",
    "CreateContainerConfigError",
    "FailedMount",
    "FailedScheduling",
    "BackOff",
    "OOMKilled",
    "toomanyrequests",
    "too many requests",
    "429",
    "unauthorized",
    "denied",
    "manifest unknown",
    "not found",
    "no such host",
    "i/o timeout",
    "context deadline exceeded",
    "connection refused",
    "insufficient cpu",
    "insufficient memory",
    "readiness probe failed",
    "liveness probe failed",
    "startup probe failed",
    "argocd-redis",
    "secret-init",
    "secret",
    "forbidden",
    "permission denied",
    "connection reset",
    "no space left on device",
    "certificate",
    "pulled",
    "pulling",
    "created",
    "started",
    "already exists",
    "failed",
    "error",
)


def signals(text):
    lower = text.lower()
    return [signal for signal in SIGNALS if signal.lower() in lower]


def select(obj, *fields):
    return {field: obj[field] for field in fields if field in obj}


def container_status(status):
    result = select(
        status, "name", "ready", "started", "restartCount", "image", "imageID"
    )
    for key in ("state", "lastState"):
        result[key] = {
            phase: {
                **select(
                    details, "reason", "exitCode", "signal", "startedAt", "finishedAt"
                ),
                "signals": signals(details.get("message", "")),
            }
            for phase, details in status.get(key, {}).items()
        }
    return result


def capture(fixture):
    ns = "argocd" if fixture.controller == "argo" else "flux-system"
    prefix = "controller-" + ns + "-"
    errors = []

    def query(*args, as_json=False):
        try:
            result = fixture.kubectl("-n", ns, *args, check=False, timeout=20)
            if result.returncode == 0:
                return json.loads(result.stdout) if as_json else result.stdout
            errors.append({"command": args, "exit": result.returncode})
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            errors.append({"command": args, "error": type(exc).__name__})
        return {} if as_json else ""

    pods = query("get", "pods", "-o", "json", as_json=True)
    events = query("get", "events", "-o", "json", as_json=True)
    fixture.save(
        prefix + "events.json",
        {
            "items": [
                {
                    **select(
                        event,
                        "type",
                        "reason",
                        "count",
                        "firstTimestamp",
                        "lastTimestamp",
                        "eventTime",
                    ),
                    "involvedObject": select(
                        event.get("involvedObject", {}), "kind", "name", "fieldPath"
                    ),
                    "signals": signals(event.get("message", "")),
                }
                for event in events.get("items", [])
            ]
        },
    )
    evidence = []
    for pod in pods.get("items", []):
        name = pod["metadata"]["name"]
        status = pod.get("status", {})
        conditions = [
            select(c, "type", "status", "reason") for c in status.get("conditions", [])
        ]
        projected = {"phase": status.get("phase"), "conditions": conditions}
        spec = pod.get("spec", {})
        containers = []
        for field, key in (
            ("initContainers", "initContainerStatuses"),
            ("containers", "containerStatuses"),
        ):
            by_name = {s["name"]: s for s in status.get(key, [])}
            projected[key] = [container_status(s) for s in by_name.values()]
            for c in spec.get(field, []):
                state = by_name.get(c["name"], {})
                completed = (
                    field == "initContainers"
                    and state.get("state", {}).get("terminated", {}).get("exitCode")
                    == 0
                )
                if not state.get("ready") and not completed:
                    containers.append((c["name"], state.get("restartCount", 0)))
        evidence.append(
            {
                "metadata": {"name": name},
                "status": projected,
                "spec": {
                    field: [select(c, "name", "image") for c in spec.get(field, [])]
                    for field in ("containers", "initContainers")
                },
            }
        )
        if any(c["type"] == "Ready" and c["status"] == "True" for c in conditions):
            continue
        description = query("describe", "pod", name)
        fixture.save(
            prefix + name + "-describe.json", {"signals": signals(description)}
        )
        for container, restarts in containers:
            for previous in (False, True) if restarts else (False,):
                flags = ["--previous"] if previous else []
                logs = query("logs", name, "-c", container, "--tail=200", *flags)
                suffix = "-previous" if previous else ""
                fixture.save(
                    prefix + name + "-" + container + suffix + "-logs.json",
                    [signals(line) for line in logs.splitlines()[-200:]],
                )
    fixture.save(prefix + "pods.json", {"items": evidence})
    fixture.save(prefix + "errors.json", errors)
