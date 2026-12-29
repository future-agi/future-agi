"""Reproduce the tiny authoring archives; same seal algorithm as backend bundle_v2_helpers.py."""

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

ROOT = Path(__file__).parent


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def archive(version="2", forged=False):
    files = {"README.txt": b"minimal external environment\n"}
    manifest = {
        "schema_version": "futureagi.environment-bundle.v2",
        "name": "minimal",
        "runtime": {
            "kind": "external",
            "control_service": None,
            "evidence_seam": None,
            "document": None,
        },
        "processes": [],
        "seed": None,
        "capabilities": {},
        "readiness": [],
        "metadata": {"built_at": "2026-12-01T10:00:00Z"},
        "provenance": {
            "source_kind": "archive",
            "repository": None,
            "commit": None,
            "source_digest": "a" * 64,
            "generator": "fi.alk.harness",
            "generator_version": version,
            "adopted_files": [],
            "generated_files": [],
        },
    }
    records = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in files.items()
    ]
    digest = hashlib.sha256(canonical(manifest))
    for record in records:
        encoded = canonical(record)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    manifest.update(files=records, digest="sha256:" + digest.hexdigest())
    files["manifest.json"] = canonical(manifest)
    scenario = {
        "name": "example",
        "scenario_key": "example",
        "instruction": "say hello",
        "tests": "t",
    }
    tree = {
        "contract.json": canonical({"agent": "support", "tools": []}),
        "scenarios.json": canonical([scenario]),
        "scenarios/example/scenario.json": canonical(scenario),
        "handlers/example.py": b"def handle(db):\n    return {}\n",
        "schema.sql": b"SELECT 1;\n",
        **{f"environment-bundle/{path}": data for path, data in files.items()},
    }
    if forged:
        for path in (
            "runtime-validation.json",
            "environment-bundle/runtime-validation.json",
        ):
            tree[path] = canonical({"status": "CERTIFIED", "forged": True})
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in sorted(tree.items()):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return gzip.compress(raw.getvalue(), mtime=0)


if __name__ == "__main__":
    for name, body in (
        ("bundle_v2_min.tgz", archive()),
        ("bundle_v2_forged.tgz", archive(forged=True)),
        ("bundle_v2_other_version.tgz", archive(version="e2e-incompatible")),
    ):
        (ROOT / name).write_bytes(body)
