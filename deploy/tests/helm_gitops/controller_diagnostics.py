"""Capture controller readiness before cleanup. Save fixed signal words from free text,
plus selected Kubernetes reason, kind, workload/container name, image and status fields.
Raw messages, descriptions and logs are not saved.
"""

import hashlib
import json
import re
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


NAMED_EVENT_KINDS = (
    "Pod",
    "ReplicaSet",
    "Deployment",
    "StatefulSet",
    "DaemonSet",
    "Job",
)


def signals(text):
    if not isinstance(text, str):
        return []
    lower = text.lower()
    return [
        signal
        for signal in SIGNALS
        if (
            re.search(r"\b429\b", lower) if signal == "429" else signal.lower() in lower
        )
    ]


def mapping(value):
    return value if isinstance(value, dict) else {}


def records(obj, key):
    items = mapping(obj).get(key)
    return (
        [item for item in items if isinstance(item, dict)]
        if isinstance(items, list)
        else []
    )


def event_object(event):
    ref = mapping(event.get("involvedObject"))
    fields = ("kind", "name") if ref.get("kind") in NAMED_EVENT_KINDS else ("kind",)
    return select(ref, *fields)


# Kubernetes reason fields are extensible, not enums. Only persist known values.
KNOWN_REASONS = frozenset(SIGNALS) | {
    "Scheduled",
    "Unschedulable",
    "ContainersNotReady",
    "ContainersNotInitialized",
    "PodInitializing",
    "ContainerCreating",
    "Completed",
    "Error",
    "Failed",
    "Unhealthy",
    "Pulled",
    "Pulling",
    "Created",
    "Started",
    "Killing",
    "Evicted",
}


def select(obj, *fields):
    return {
        field: (
            "Unknown"
            if field == "reason" and obj[field] not in KNOWN_REASONS
            else obj[field]
        )
        for field in fields
        if isinstance(obj.get(field), (str, bool, int, float))
    }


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
            for phase, details in mapping(status.get(key)).items()
            if phase in ("running", "waiting", "terminated")
            and isinstance(details, dict)
        }
    return result


def capture(fixture):
    ns = "argocd" if fixture.controller == "argo" else "flux-system"
    prefix = "controller-" + ns + "-"
    errors = []
    timed_out = False

    def save(filename, data):
        try:
            fixture.save(prefix + filename, data)
        except Exception:  # noqa: BLE001 - failure capture must survive any single write
            # Do not expose exception text or lose evidence from later pods.
            errors.append({"artifact": filename, "error": "save failed"})

    def detail_name(kind, *key):
        digest = hashlib.sha256(json.dumps(key).encode("ascii")).hexdigest()
        return f"{digest}-{kind}.json"

    def query(*args, as_json=False):
        nonlocal timed_out
        if timed_out:
            errors.append({"command": args, "error": "skipped after timeout"})
            return {} if as_json else ""
        try:
            result = fixture.kubectl("-n", ns, *args, check=False, timeout=20)
            if result.returncode == 0:
                return json.loads(result.stdout) if as_json else result.stdout
            errors.append({"command": args, "exit": result.returncode})
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            timed_out = isinstance(exc, subprocess.TimeoutExpired)
            errors.append({"command": args, "error": type(exc).__name__})
        return {} if as_json else ""

    pods = query("get", "pods", "-o", "json", as_json=True)
    events = query("get", "events", "-o", "json", as_json=True)
    save(
        "events.json",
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
                    "involvedObject": event_object(event),
                    "signals": signals(event.get("message", "")),
                }
                for event in records(events, "items")
            ]
        },
    )
    evidence = []
    for pod in records(pods, "items"):
        name = mapping(pod.get("metadata")).get("name")
        if not isinstance(name, str) or not name:
            continue
        status = mapping(pod.get("status"))
        conditions = [
            select(c, "type", "status", "reason") for c in records(status, "conditions")
        ]
        projected = {**select(status, "phase"), "conditions": conditions}
        spec = mapping(pod.get("spec"))
        containers = []
        for field, key in (
            ("initContainers", "initContainerStatuses"),
            ("containers", "containerStatuses"),
        ):
            by_name = {
                s["name"]: s
                for s in records(status, key)
                if isinstance(s.get("name"), str)
            }
            projected[key] = [container_status(s) for s in by_name.values()]
            for c in records(spec, field):
                if not isinstance(c.get("name"), str):
                    continue
                state = by_name.get(c["name"], {})
                completed = (
                    field == "initContainers"
                    and mapping(mapping(state.get("state")).get("terminated")).get(
                        "exitCode"
                    )
                    == 0
                )
                if not state.get("ready") and not completed:
                    containers.append((c["name"], state.get("restartCount", 0)))
        evidence.append(
            {
                "metadata": {"name": name},
                "status": projected,
                "spec": {
                    field: [select(c, "name", "image") for c in records(spec, field)]
                    for field in ("containers", "initContainers")
                },
            }
        )
        if any(
            c.get("type") == "Ready" and c.get("status") == "True" for c in conditions
        ):
            continue
        description = query("describe", "pod", name)
        save(
            detail_name("describe", name),
            {"pod": name, "signals": signals(description)},
        )
        for container, restarts in containers:
            for previous in (False, True) if restarts else (False,):
                flags = ["--previous"] if previous else []
                logs = query("logs", name, "-c", container, "--tail=200", *flags)
                save(
                    detail_name("logs", name, container, previous),
                    {
                        "pod": name,
                        "container": container,
                        "previous": previous,
                        "signals": [signals(line) for line in logs.splitlines()[-200:]],
                    },
                )
    save("pods.json", {"items": evidence})
    save("errors.json", errors)
