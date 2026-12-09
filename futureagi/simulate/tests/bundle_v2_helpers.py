"""Small V2 fixture, sealed with the published length-prefixed manifest algorithm."""

import hashlib
import json

from simulate.services.harness_versioning.archives import pack_archive


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def bundle_files(generator_version="1"):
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
        "metadata": {},
        "provenance": {
            "source_kind": "archive",
            "repository": None,
            "commit": None,
            "source_digest": "a" * 64,
            "generator": "fi.alk.harness",
            "generator_version": generator_version,
            "adopted_files": [],
            "generated_files": [],
        },
    }
    digest = hashlib.sha256(canonical(manifest))
    records = [
        {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in files.items()
    ]
    for record in records:
        encoded = canonical(record)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    manifest.update(files=records, digest="sha256:" + digest.hexdigest())
    files["manifest.json"] = canonical(manifest)
    return files


def authoring_files(generator_version="1"):
    return {
        "contract.json": b'{"name":"minimal"}',
        "scenarios/example.json": b"{}",
        "handlers/example.py": b"# handler",
        "schema.sql": b"SELECT 1;",
        **{
            f"environment-bundle/{path}": data
            for path, data in bundle_files(generator_version).items()
        },
    }


def bundle_archive(generator_version="1"):
    return pack_archive(authoring_files(generator_version))
