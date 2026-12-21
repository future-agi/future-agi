import base64
import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from minio.error import S3Error
from structlog.testing import capture_logs

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from simulate.models import HostedHarnessJob
from simulate.services import harness_source_generation, harness_sources
from simulate.services import harness_source_reviews as reviews
from simulate.services.harness_source_summary import resolve_legacy_filenames
from simulate.services.harness_versioning import archives, assembly, drafts, versions
from simulate.services.harness_versioning.draft_pieces import piece_files
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_unpinned_runs import _held
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
    _definition,
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as _storage_fixture,  # noqa: F401
)
from simulate.tests.test_harness_versioning_record import (
    _authoring,
    _environment,
    _save_drafts,
)
from simulate.tests.test_harness_versioning_rollback import _built, _rows

pytestmark = pytest.mark.django_db


_REAL_WORLD_SNAPSHOT_MISSING = harness_sources.world_snapshot_missing


@pytest.fixture(autouse=True)
def _world_snapshot_present(monkeypatch):
    """Fixture environments have no world snapshot; the refusal has its own test."""
    monkeypatch.setattr(
        "simulate.services.harness_sources.world_snapshot_missing", lambda env: False
    )


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture(autouse=True)
def staging_expiry_scheduled(monkeypatch):
    schedule = harness_sources._schedule_staging_expiry
    monkeypatch.setattr(harness_sources, "_schedule_staging_expiry", lambda key: None)
    return schedule


@pytest.mark.parametrize("certified", [True, False])
def test_kb_reference_import_writes_private_snapshot_and_environment_draft(
    user, workspace, request, monkeypatch, auth_client, certified
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _environment(user, workspace, "source-import")
    agent = _agent_version(_definition(user, workspace))
    _held(agent)
    environment.agent_version = agent
    environment.save(update_fields=["agent_version", "updated_at"])
    agent_source = "b" * 64
    old_seal = "sha256:" + "c" * 64
    new_seal = "sha256:" + "d" * 64
    previous_pin = {
        "id": "previous-source",
        "digest": "sha256:" + "e" * 64,
        "schema_digest": "sha256:" + "f" * 64,
    }
    pin_path = "reviewed-source.json"
    bundled_pin_path = f"environment-bundle/{pin_path}"

    def certifies(digest):
        return json.dumps(
            {"compiler": {"bundle_digest": digest}, "source": {"digest": agent_source}}
        )

    sealed = {
        assembly.SEALED_MANIFEST: json.dumps(
            {
                "digest": old_seal,
                "provenance": {"source_digest": agent_source},
                "metadata": {"reviewed_source": previous_pin},
            }
        ),
        pin_path: harness_sources._canonical(previous_pin).decode(),
        bundled_pin_path: harness_sources._canonical(previous_pin).decode(),
    }
    if certified:
        sealed[assembly.CERTIFICATE] = certifies(old_seal)
    record_authoring(
        environment,
        _authoring(sealed=False, **sealed),
        origin="authoring",
    )
    environment.refresh_from_db()
    _rows(environment)
    default_authoring = drafts._default_authoring(environment)
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Support docs",
        organization=user.organization,
        workspace=workspace,
        status=StatusType.PARTIAL_COMPLETED.value
        if certified
        else StatusType.COMPLETED.value,
    )
    file = Files.no_workspace_objects.create(
        name="guide.txt",
        uploaded_url="http://invalid.invalid/ignored",
        status=StatusType.COMPLETED.value,
    )
    kb.files.add(file)
    storage.objects[f"knowledge-base/{kb.id}/{file.id}.txt"] = b"REFERENCE_SENTINEL"
    request = SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=workspace,
        headers={},
    )
    prepared_draft = {"draft_digest": "sha256:prepared", "sources": []}
    trusted_scenarios = []

    def alk(payload):
        if payload["operation"] == "reseal_scenarios":
            assert generation.__class__.objects.get(pk=generation.id).state == "running"
            assert payload["mode"] == "existing_environment"
            assert payload["generated_scenario_keys"] == [
                case["native"]["scenario_key"] for case in trusted_scenarios
            ]
            assert payload["schema_digest"] == generation.review.basis["schema_digest"]
            tree = archives.read_archive(
                base64.b64decode(payload["authoring_archive_base64"])
            )
            assert (
                tree["contract.json"] == default_authoring.environment["contract.json"]
            )
            assert assembly.manifest_facts(tree) == (old_seal, agent_source)
            snapshot = payload["snapshot"]["data"]
            pin = {
                "id": snapshot["snapshot_id"],
                "digest": snapshot["snapshot_digest"],
                "schema_digest": payload["schema_digest"],
            }
            assert snapshot["snapshot_id"] == "snapshot-kb"
            assert tree[pin_path] == harness_sources._canonical(pin)
            assert json.loads(tree[bundled_pin_path]) == previous_pin
            sealed = {
                assembly.SEALED_MANIFEST: json.dumps(
                    {
                        "digest": new_seal,
                        "provenance": {"source_digest": agent_source},
                        "metadata": {
                            "sealed_from": drafts.sealed_from(tree),
                            "reviewed_source": pin,
                        },
                    }
                ).encode(),
                bundled_pin_path: harness_sources._canonical(pin),
            }
            if certified:
                sealed[assembly.CERTIFICATE] = certifies(new_seal).encode()
            for case in trusted_scenarios:
                folder = f"scenarios/{case['native']['name']}"
                for name in ("scenario.json", "setup.py", "ready.py"):
                    path = f"{folder}/{name}"
                    sealed[f"environment-bundle/{path}"] = tree[path]
            updated = archives.split_authoring(tree)
            return {
                "ok": True,
                "result": {
                    "authoring_archive_base64": base64.b64encode(
                        archives.pack_archive(
                            archives.compose(updated.environment, updated.suite, sealed)
                        )
                    ).decode(),
                    "bundle_digest": new_seal,
                    "reviewed_source": pin,
                },
            }
        if payload["operation"] == "prepare":
            assert "destination_schema" not in payload
            content = base64.b64decode(payload["sources"][0]["content_base64"])
            prepared_draft["sources"] = [
                {
                    "pin": {
                        "source_id": payload["sources"][0]["source_id"],
                        "source_sha256": "sha256:"
                        + hashlib.sha256(content).hexdigest(),
                        "parser_revision": "test",
                        "role": "reference",
                    }
                }
            ]
            return {"ok": True, "result": {"draft": prepared_draft}}
        if payload["operation"] == "generate_scenarios":
            assert payload["requested_count"] == len(trusted_scenarios)
            return {
                "ok": True,
                "result": {
                    "snapshot_id": "snapshot-kb",
                    "snapshot_digest": "sha256:" + "a" * 64,
                    "scenarios": trusted_scenarios,
                },
            }
        pin = prepared_draft["sources"][0]["pin"]
        return {
            "ok": True,
            "result": {
                "snapshot": {
                    "version": "environment-inputs.snapshot.v2",
                    "digest": "sha256:envelope",
                    "data": {
                        "snapshot_digest": "sha256:" + "a" * 64,
                        "snapshot_id": "snapshot-kb",
                        "sources": [{"pin": pin}],
                        "diagnostics": [],
                    },
                },
                "compiled": {
                    "agent_environments": [
                        {"kind": "retrieval", "documents": ["REFERENCE_SENTINEL"]}
                    ],
                    "evaluator_inputs": {
                        "policies": [],
                        "records": [],
                        "references": [
                            {
                                "source_id": pin["source_id"],
                                "documents": ["REFERENCE_SENTINEL"],
                            }
                        ],
                        "rules": [],
                    },
                },
            },
        }

    monkeypatch.setattr(harness_sources, "execute_source_request", alk)
    basis = drafts.draft_refs(environment)["environment"]
    prepared = harness_sources.prepare_source_import(
        request,
        environment,
        {"kb_id": str(kb.id), "file_ids": [str(file.id)]},
        expected_environment_version_id=str(environment.environment_version_id),
        expected_draft={"id": basis.id, "revision": basis.revision},
    )
    accept_args = {
        "import_ref": prepared["import_ref"],
        "expected_environment_version_id": str(environment.environment_version_id),
        "expected_draft": {"id": basis.id, "revision": basis.revision},
        "expected_draft_digest": prepared["draft_digest"],
        "review": {
            "expected_draft_digest": prepared["draft_digest"],
            "record_reviews": [],
            "policy_reviews": [],
            "reference_reviews": [
                {
                    "source_id": prepared_draft["sources"][0]["pin"]["source_id"],
                    "audience": {"tested_agent": True, "participant_ids": []},
                }
            ],
        },
    }
    accepted = harness_sources.accept_source_import(request, environment, **accept_args)
    assert accepted["draft"]["revision"] == 1
    summary = harness_sources.source_summary(
        environment, reviewer_scope=reviews.require_source_scope(request, write=False)
    )
    assert summary["sources"][0]["filename"] == "guide.txt"
    assert summary["sources"][0]["unsaved"] is True
    assert summary["generation_review_id"] == prepared["import_ref"]
    assert "guide.txt" not in json.dumps(harness_sources.source_summary(environment))
    assert accepted["validation"] == {
        "status": "structural_only",
        "affected_scenarios": [
            {
                "scenario_key": "book-ride-airport",
                "name": "book_ride_airport",
                "executed": False,
            },
            {
                "scenario_key": "cancel-active-ride",
                "name": "cancel_active_ride",
                "executed": False,
            },
        ],
    }
    assert (
        harness_sources.accept_source_import(request, environment, **accept_args)[
            "draft"
        ]
        == accepted["draft"]
    )
    generation = reviews.HarnessSourceScenarioGeneration.objects.get(
        review_id=prepared["import_ref"]
    )
    assert (
        reviews.get_review(request, prepared["import_ref"])["scenario_generation"][
            "state"
        ]
        == "queued"
    )
    original_suite_id = environment.suite_version_id
    original_environment_id = environment.environment_version_id
    drafts_path = f"/simulate/api/harness-environments/{environment.id}/drafts/"
    source_draft = drafts.fresh_draft(environment, "environment")
    source_only = [
        {
            "piece": "environment",
            "expected_parent_id": str(source_draft.parent_id),
            "expected_revision": source_draft.revision,
        }
    ]

    def save(pieces):
        return auth_client.post(
            drafts_path + "save/",
            {"drafts": pieces, "idempotency_key": "save-reviewed-sources"},
            format="json",
        )

    for status, error in (
        ("queued", "source_generation_in_progress"),
        ("failed", "source_generation_not_ready"),
        ("stale", "source_generation_not_ready"),
        ("running", "source_generation_in_progress"),
    ):
        generation.state = status
        generation.save(update_fields=["state"])
        response = save(source_only)
        assert response.status_code == 409
        assert response.json()["error"] == error
    environment.refresh_from_db()
    assert environment.environment_version_id == original_environment_id
    assert environment.suite_version_id == original_suite_id
    templates = versions.suite_documents(drafts.edit_sides(environment)["suite"])
    source_id = prepared_draft["sources"][0]["pin"]["source_id"]
    for number, template in enumerate(templates, start=1):
        case = {
            "id": f"grounded-case-{number}",
            "purpose": "Use the approved support reference.",
            "policy_reference": f"Support reference {number}.",
            "starting_facts": [],
            "citations": [{"source_id": source_id, "page": 1, "row": None}],
            "proof_digest": "sha256:" + str(number) * 64,
        }
        native = {
            **{key: value for key, value in template.items() if key != "folder"},
            "scenario_key": f"grounded-{number}",
            "name": f"grounded_{number}",
            "fixture": {"origin": "seed", "reviewed_source": case},
        }
        trusted_scenarios.append(
            {"scenario": {}, "native": native, "source_case": case}
        )

    def authored_patch(owner, files, pin, cases, *, spend_out=None):
        from simulate.services.harness_reviewed_builds import _semantic_source_digest

        if spend_out is not None:
            spend_out["executed"] = True
        patch, index, proofs = {}, [], {}
        for item in trusted_scenarios:
            native = item["native"]
            folder = "scenarios/" + native["name"]
            setup = b"def setup(world): pass\n"
            ready = b"def ready(world): return True\n"
            patch.update(
                {
                    folder + "/scenario.json": json.dumps(native).encode(),
                    folder + "/setup.py": setup,
                    folder + "/ready.py": ready,
                }
            )
            index.append(
                {**native, "steps": len(native.get("solution") or []), "folder": folder}
            )
            proofs[native["scenario_key"]] = {
                "holds": True,
                "ready": True,
                "solvable": True,
                "not_vacuous": True,
                "reviewed_source_digest": _semantic_source_digest(
                    item["source_case"], native, setup, ready
                ),
            }
        return {
            **patch,
            "scenarios.json": json.dumps(index).encode(),
            "proofs.json": json.dumps(proofs).encode(),
            harness_source_generation.POLICY_CHECKS: json.dumps(verdicts).encode(),
        }

    verdicts = {"source:writer": {"relates": True, "consistent": True, "why": "w"}}
    resealed = {}
    real_seal = harness_source_generation._seal

    def seal(owner, environment_files, suite_files, **kwargs):
        resealed["verdicts"] = kwargs.get("verdicts")
        return real_seal(owner, environment_files, suite_files, **kwargs)

    monkeypatch.setattr(
        "simulate.services.harness_source_writer.author_additions", authored_patch
    )
    monkeypatch.setattr(harness_source_generation, "_seal", seal)
    completed = harness_source_generation.process(generation.id)
    # The writer's verdicts reach the reseal, which has no model to ask again.
    assert json.loads(resealed["verdicts"]) == verdicts
    assert completed["state"] == "completed"
    assert len(completed["generated_scenarios"]) == len(templates)
    environment.refresh_from_db()
    from simulate.services.harness_versioning.review import draft_review

    generated_changes = [
        change
        for change in draft_review(environment)["changes"]
        if change["kind"] == "scenario"
    ]
    assert generated_changes
    assert all(
        {"kind": "file", "id": source_id}.items()
        <= change["sources"][0]["used"][0].items()
        for change in generated_changes
    )
    assert environment.suite_version_id == original_suite_id
    suite_draft = drafts.fresh_draft(environment, "suite")
    assert len((suite_draft.documents or {})["scenarios"]) == len(templates) * 2
    bundle = suite_draft.documents["workspace_sealed"]
    assert bundle["resealed"] is True
    assert bundle["environment_hash"] == source_draft.hash
    assert bundle["suite_hash"] == suite_draft.hash
    sealed = archives.read_archive(archives.get_archive(bundle["key"]))
    assert assembly.certifies_bundle(sealed) is certified
    assert assembly.manifest_facts(sealed) == (new_seal, agent_source)
    accepted_pin = {
        "id": "snapshot-kb",
        "digest": "sha256:" + "a" * 64,
        "schema_digest": generation.review.basis["schema_digest"],
    }
    assert (
        json.loads(sealed[assembly.SEALED_MANIFEST])["metadata"]["reviewed_source"]
        == accepted_pin
    )
    assert json.loads(sealed[bundled_pin_path]) == accepted_pin
    files = archives.read_archive(archives.get_archive(source_draft.archive_object_key))
    assert json.loads(files[pin_path]) == accepted_pin
    assert json.loads(default_authoring.environment[pin_path]) == previous_pin
    assert b"REFERENCE_SENTINEL" in files["sources/tested-agent.json"]
    assert b"REFERENCE_SENTINEL" not in files["sources/manifest.json"]
    stale_response = save(source_only)
    assert stale_response.status_code == 409
    assert stale_response.json()["error"] == "draft_changed"
    refreshed = auth_client.get(drafts_path).json()
    paired = [
        {
            "piece": piece,
            "expected_parent_id": refreshed[piece]["parent_id"],
            "expected_revision": refreshed[piece]["revision"],
        }
        for piece in ("environment", "suite")
    ]
    mismatched = [
        paired[0],
        {**paired[1], "expected_revision": suite_draft.revision + 1},
    ]
    assert save(mismatched).status_code == 409
    other = _agent_version(_definition(user, workspace, name="Different fixture agent"))
    owner = HostedHarnessJob.no_workspace_objects.filter(pk=environment.id)
    owner.update(agent_version=other)
    assert save(paired).status_code == 409
    owner.update(agent_version=agent)
    saved_response = save(paired)
    assert saved_response.status_code == 200, saved_response.json()
    saved = saved_response.json()
    environment.refresh_from_db()
    assert saved["saved"]["environment"]["id"] == str(
        environment.environment_version_id
    )
    assert saved["saved"]["suite"]["id"] == str(environment.suite_version_id)
    assert environment.suite_version_id != original_suite_id
    assert environment.payload["metadata"]["default_pair_sealed"] is True
    assert not HostedHarnessJob.no_workspace_objects.filter(
        environment=environment
    ).exists()
    assert drafts.fresh_draft(environment, "environment") is None
    private_keys = [
        key
        for key in storage.objects
        if key.startswith("environment-source-snapshots/")
    ]
    assert len(private_keys) == 2
    assert any(b"REFERENCE_SENTINEL" in storage.objects[key] for key in private_keys)
    for key in private_keys:
        if b'"snapshot"' in storage.objects[key]:
            assert key.endswith(
                f"/{hashlib.sha256(storage.objects[key]).hexdigest()}.json"
            )
        else:
            aggregate = json.loads(storage.objects[key])
            payload = {
                "schema_version": aggregate["schema_version"],
                "private_snapshot_digests": aggregate["private_snapshot_digests"],
                "source_snapshot_digests": aggregate["source_snapshot_digests"],
            }
            assert key.endswith(
                f"/{hashlib.sha256(harness_sources._canonical(payload)).hexdigest()}.json"
            )
    run = SimpleNamespace(
        environment_id=environment.id,
        organization_id=environment.organization_id,
        workspace_id=workspace.id,
        environment_version=source_draft,
    )
    resolved = harness_sources.resolve_evaluator_sources(run)
    assert resolved["snapshot_digest"] == accepted["snapshot_digest"]
    assert b"REFERENCE_SENTINEL" in harness_sources._canonical(resolved)
    leaf_key = next(
        key for key in private_keys if b'"snapshot"' in storage.objects[key]
    )
    storage.objects[leaf_key] += b" "
    with pytest.raises(HostedHarnessError) as caught:
        harness_sources.resolve_evaluator_sources(run)
    assert caught.value.code == "source_snapshot_invalid"


_AGENT_SOURCE = "b" * 64
_BUILD_SEAL = "sha256:" + "c" * 64
_BUNDLED = "environment-bundle/scenarios/"


def _reseal_digest(number):
    return "sha256:" + hashlib.sha256(f"reseal-{number}".encode()).hexdigest()


def _bundled(sealed):
    """The scenario folders a sealed bundle carries."""
    return {
        path[len(_BUNDLED) :].split("/")[0]
        for path in sealed
        if path.startswith(_BUNDLED)
    }


class _SourceProcessor:
    """ALK's side of a source import and its scenario generation.

    A reseal extends the bundle it is given with the generated scenarios only, so it
    refuses a bundle that does not carry every other scenario of the suite.
    """

    def __init__(self):
        self.calls = []
        self.bases = []
        self.pins = []
        self.accepted = 0
        self.natives = {}
        self.template = None
        self.writer_spend = None
        self.writer_model = ""
        self.writer_verdicts = None

    def __call__(self, payload):
        self.calls.append(payload["operation"])
        return getattr(self, payload["operation"])(payload)

    def prepare(self, payload):
        source = payload["sources"][0]
        content = base64.b64decode(source["content_base64"])
        pin = {
            "source_id": source["source_id"],
            "source_sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
            "parser_revision": "test",
            "role": "reference",
        }
        self.pins.append(pin)
        draft = {
            "draft_digest": "sha256:"
            + hashlib.sha256(f"prepared-{len(self.pins)}".encode()).hexdigest()
        }
        return {"ok": True, "result": {"draft": {**draft, "sources": [{"pin": pin}]}}}

    def accept(self, payload):
        self.accepted += 1
        number = self.accepted
        pin = self.pins[-1]
        return {
            "ok": True,
            "result": {
                "snapshot": {
                    "version": "environment-inputs.snapshot.v2",
                    "digest": "sha256:envelope",
                    "data": {
                        "snapshot_digest": "sha256:" + str(number) * 64,
                        "snapshot_id": f"snapshot-{number}",
                        "sources": [{"pin": pin}],
                        "diagnostics": [],
                    },
                },
                "compiled": {
                    "agent_environments": [
                        {"kind": "retrieval", "documents": [f"reference {number}"]}
                    ],
                    "evaluator_inputs": {
                        "policies": [],
                        "records": [],
                        "references": [
                            {
                                "source_id": pin["source_id"],
                                "documents": [f"reference {number}"],
                            }
                        ],
                        "rules": [],
                    },
                },
            },
        }

    def generate_scenarios(self, payload):
        data = payload["snapshot"]["data"]
        tag = data["snapshot_id"].removeprefix("snapshot-")
        case = {
            "id": f"grounded-case-{tag}",
            "purpose": "Use the approved support reference.",
            "policy_reference": f"Support reference {tag}.",
            "starting_facts": [],
            "citations": [
                {
                    "source_id": data["sources"][0]["pin"]["source_id"],
                    "page": 1,
                    "row": None,
                }
            ],
            "proof_digest": "sha256:" + tag * 64,
        }
        native = {
            **{k: v for k, v in self.template.items() if k != "folder"},
            "scenario_key": f"grounded-{tag}",
            "name": f"grounded_{tag}",
            "fixture": {"origin": "seed", "reviewed_source": case},
        }
        self.natives[case["id"]] = native
        return {
            "ok": True,
            "result": {
                "snapshot_id": data["snapshot_id"],
                "snapshot_digest": data["snapshot_digest"],
                "scenarios": [{"scenario": {}, "native": native, "source_case": case}],
            },
        }

    def write(self, owner, files, pin, cases, *, spend_out=None):
        from simulate.services.harness_reviewed_builds import _semantic_source_digest

        self.calls.append("writer")
        if spend_out is not None:
            spend_out["executed"] = True
            if self.writer_spend is not None:
                spend_out["spend"] = self.writer_spend
            if self.writer_model:
                spend_out["model"] = self.writer_model
        patch, index, proofs = {}, [], {}
        for case in cases:
            native = self.natives[case["id"]]
            folder = "scenarios/" + native["name"]
            setup = b"def setup(world): pass\n"
            ready = b"def ready(world): return True\n"
            patch[folder + "/scenario.json"] = json.dumps(native).encode()
            patch[folder + "/setup.py"] = setup
            patch[folder + "/ready.py"] = ready
            index.append(
                {**native, "steps": len(native.get("solution") or []), "folder": folder}
            )
            proofs[native["scenario_key"]] = {
                "holds": True,
                "ready": True,
                "solvable": True,
                "not_vacuous": True,
                "reviewed_source_digest": _semantic_source_digest(
                    case, native, setup, ready
                ),
            }
        output = {
            **patch,
            "scenarios.json": json.dumps(index).encode(),
            "proofs.json": json.dumps(proofs).encode(),
        }
        if self.writer_verdicts is not None:
            output[harness_source_generation.POLICY_CHECKS] = json.dumps(
                self.writer_verdicts
            ).encode()
        return output

    def reseal_scenarios(self, payload):
        tree = archives.read_archive(
            base64.b64decode(payload["authoring_archive_base64"])
        )
        given = archives.split_authoring(tree)
        self.bases.append(assembly.manifest_facts(given.sealed)[0])
        folders = {
            parts[1]: json.loads(body).get("scenario_key")
            for path, body in given.suite.items()
            if (parts := path.split("/"))[0] == "scenarios"
            and parts[2:] == ["scenario.json"]
        }
        added = {
            folder
            for folder, key in folders.items()
            if key in payload["generated_scenario_keys"]
        }
        if _bundled(given.sealed) != set(folders) - added:
            return {"ok": False, "error": {"code": "source_suite_invalid"}}
        data = payload["snapshot"]["data"]
        pin = {
            "id": data["snapshot_id"],
            "digest": data["snapshot_digest"],
            "schema_digest": payload["schema_digest"],
        }
        digest = _reseal_digest(len(self.bases))
        sealed = {
            path: body
            for path, body in given.sealed.items()
            if path.startswith(_BUNDLED)
        }
        for folder in added:
            for name in ("scenario.json", "setup.py", "ready.py"):
                path = f"{folder}/{name}"
                sealed[_BUNDLED + path] = tree["scenarios/" + path]
        sealed[assembly.SEALED_MANIFEST] = json.dumps(
            {
                "digest": digest,
                "provenance": {"source_digest": _AGENT_SOURCE},
                "metadata": {
                    "sealed_from": drafts.sealed_from(tree),
                    "reviewed_source": pin,
                },
            }
        ).encode()
        sealed["environment-bundle/reviewed-source.json"] = harness_sources._canonical(
            pin
        )
        output = archives.compose(given.environment, given.suite, sealed)
        return {
            "ok": True,
            "result": {
                "authoring_archive_base64": base64.b64encode(
                    archives.pack_archive(output)
                ).decode(),
                "bundle_digest": digest,
                "reviewed_source": pin,
            },
        }


@pytest.fixture
def source_processor(monkeypatch):
    processor = _SourceProcessor()
    monkeypatch.setattr(harness_sources, "execute_source_request", processor)
    monkeypatch.setattr(
        "simulate.services.harness_source_writer.author_additions", processor.write
    )
    return processor


def _sourced_environment(user, workspace, key):
    """E1/S1 built and sealed for its agent; the bundle carries each scenario it sealed."""
    from simulate.tests.test_harness_amend_archive import NAMES

    environment = _environment(user, workspace, key)
    agent = _agent_version(_definition(user, workspace))
    _held(agent)
    environment.agent_version = agent
    environment.save(update_fields=["agent_version", "updated_at"])
    sealed = {
        assembly.SEALED_MANIFEST: json.dumps(
            {"digest": _BUILD_SEAL, "provenance": {"source_digest": _AGENT_SOURCE}}
        ),
        **{f"{_BUNDLED}{name}/scenario.json": "{}" for name in NAMES[:2]},
    }
    record_authoring(
        environment, _authoring(sealed=False, **sealed), origin="authoring"
    )
    environment.refresh_from_db()
    _rows(environment)
    return environment


def _prepare_reference(storage, processor, environment, user, workspace, filename):
    """Prepare one Knowledge Base file; returns what accepting it needs."""
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name=filename,
        organization=user.organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
    )
    file = Files.no_workspace_objects.create(
        name=filename,
        uploaded_url="http://invalid.invalid/ignored",
        status=StatusType.COMPLETED.value,
    )
    kb.files.add(file)
    storage.objects[f"knowledge-base/{kb.id}/{file.id}.txt"] = filename.encode()
    environment.refresh_from_db()
    http = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )
    basis = drafts.draft_refs(environment)["environment"]
    expected = {"id": basis.id, "revision": basis.revision}
    version = str(environment.environment_version_id)
    prepared = harness_sources.prepare_source_import(
        http,
        environment,
        {"kb_id": str(kb.id), "file_ids": [str(file.id)]},
        expected_environment_version_id=version,
        expected_draft=expected,
    )
    accept_args = {
        "import_ref": prepared["import_ref"],
        "expected_environment_version_id": version,
        "expected_draft": expected,
        "expected_draft_digest": prepared["draft_digest"],
        "review": {
            "expected_draft_digest": prepared["draft_digest"],
            "record_reviews": [],
            "policy_reviews": [],
            "reference_reviews": [
                {
                    "source_id": processor.pins[-1]["source_id"],
                    "audience": {"tested_agent": True, "participant_ids": []},
                }
            ],
        },
    }
    return http, prepared, accept_args


def _import_reference(storage, processor, environment, user, workspace, filename):
    """Import one Knowledge Base file and accept it; its generation is left queued."""
    http, prepared, accept_args = _prepare_reference(
        storage, processor, environment, user, workspace, filename
    )
    harness_sources.accept_source_import(http, environment, **accept_args)
    generation = reviews.HarnessSourceScenarioGeneration.objects.get(
        review_id=prepared["import_ref"]
    )
    assert generation.state == "queued"
    return generation


def _save_scenario_edits(environment, user, key):
    """Save every open draft, as a Scenarios-tab edit is saved: never resealed, so the
    new pair is left for its first run to certify."""
    from django.test import override_settings

    versions_path = "simulate.services.harness_versioning.versions"
    with (
        override_settings(
            HARNESS_BUNDLE_CERTIFY_ENABLED=True,
            HARNESS_REQUIRE_VALIDATE_BEFORE_SAVE=False,
        ),
        mock.patch(f"{versions_path}._default_runtime", return_value=object()),
        mock.patch(f"{versions_path}._cached_sealed", return_value=(None, "")),
    ):
        return _save_drafts(environment, user=user, key=key)


def test_second_import_before_save_generates_into_the_draft_bundle_and_saves(
    user, workspace, request, auth_client, source_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-two-imports")
    original_suite_id = environment.suite_version_id
    source_processor.template = versions.suite_documents(
        drafts.edit_sides(environment)["suite"]
    )[0]

    first = _import_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    assert harness_source_generation.process(first.id)["state"] == "completed"
    suite_draft = drafts.fresh_draft(environment, "suite")
    assert suite_draft.documents["workspace_sealed"]["resealed"] is True

    # A second import before Save: the suite draft now differs from the saved suite.
    second = _import_reference(
        storage, source_processor, environment, user, workspace, "faq.txt"
    )
    assert drafts.fresh_draft(environment, "environment").revision == 2
    completed = harness_source_generation.process(second.id)
    assert completed["state"] == "completed", completed
    assert completed["suite_draft"] == {"id": str(suite_draft.id), "revision": 2}
    # The second reseal extended the first one's bundle, not the saved version's.
    assert source_processor.bases == [_BUILD_SEAL, _reseal_digest(1)]

    drafts_path = f"/simulate/api/harness-environments/{environment.id}/drafts/"
    refreshed = auth_client.get(drafts_path).json()
    response = auth_client.post(
        drafts_path + "save/",
        {
            "drafts": [
                {
                    "piece": piece,
                    "expected_parent_id": refreshed[piece]["parent_id"],
                    "expected_revision": refreshed[piece]["revision"],
                }
                for piece in ("environment", "suite")
            ],
            "idempotency_key": "save-two-imports",
        },
        format="json",
    )
    assert response.status_code == 200, response.json()
    environment.refresh_from_db()
    assert environment.suite_version_id != original_suite_id
    assert environment.payload["metadata"]["default_pair_sealed"] is True
    saved = drafts._default_authoring(environment)
    assert assembly.manifest_facts(saved.sealed)[0] == _reseal_digest(2)
    assert {"grounded_1", "grounded_2"} <= _bundled(saved.sealed)
    assert {one["scenario_key"] for one in versions.suite_documents(saved.suite)} >= {
        "grounded-1",
        "grounded-2",
    }


def test_evaluator_only_import_is_stored_without_generating_scenarios(
    user, workspace, request, source_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-evaluator-only")
    http, prepared, accept_args = _prepare_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    # "Make approved source facts visible to the tested agent" turned off.
    accept_args["review"]["reference_reviews"][0]["audience"]["tested_agent"] = False

    accepted = harness_sources.accept_source_import(http, environment, **accept_args)

    # Stored as before: the draft pins the snapshot with its evaluator-only facts.
    assert accepted["draft"]["revision"] == 1
    run = SimpleNamespace(
        environment_id=environment.id,
        organization_id=environment.organization_id,
        workspace_id=workspace.id,
        environment_version=drafts.fresh_draft(environment, "environment"),
    )
    resolved = harness_sources.resolve_evaluator_sources(run)
    assert resolved["snapshot_digest"] == accepted["snapshot_digest"]
    assert b"reference 1" in harness_sources._canonical(resolved)
    review = reviews.get_review(http, prepared["import_ref"])
    assert review["state"] == "accepted"
    assert review["preview"]["sources"][0]["visibility"] == "evaluator_only"
    assert review["scenario_generation"] is None
    # Accepting it again queues nothing either.
    again = harness_sources.accept_source_import(http, environment, **accept_args)
    assert again["draft"] == accepted["draft"]
    # No generation was queued, so none runs on facts the agent cannot see.
    assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
        review__owner=environment
    ).exists()
    with pytest.raises(HostedHarnessError) as skipped:
        harness_source_generation.state_for_request(http, prepared["import_ref"])
    assert skipped.value.code == "source_generation_not_found"
    assert "visible to the tested agent" in skipped.value.message

    # An import the tested agent sees still queues its generation.
    visible = _import_reference(
        storage, source_processor, environment, user, workspace, "faq.txt"
    )
    assert visible.state == "queued"


def _edit_scenarios(environment, user, processor):
    """A Scenarios-tab edit: never resealed, so no bundle carries the edited suite."""
    first, *rest = versions.suite_documents(drafts.edit_sides(environment)["suite"])
    processor.template = first
    drafts.write_suite_edit(
        environment, [{**first, "instruction": "Ask again."}, *rest], user=user
    )
    edited = drafts.fresh_draft(environment, "suite")
    assert not (edited.documents or {}).get("workspace_sealed")
    return edited


_PAID = {"generate_scenarios", "writer", "reseal_scenarios"}


def test_scenario_edits_refuse_a_source_import_up_front(
    user, workspace, request, source_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-import-after-edit")
    edited = _edit_scenarios(environment, user, source_processor)

    with pytest.raises(HostedHarnessError) as refused:
        _prepare_reference(
            storage, source_processor, environment, user, workspace, "guide.txt"
        )

    assert (refused.value.code, refused.value.status_code) == (
        harness_source_generation.UNSAVED_SCENARIO_EDITS,
        409,
    )
    assert refused.value.message == (
        "Save or discard your scenario edits before importing a source."
    )
    # Nothing was prepared, accepted, queued or spent.
    assert source_processor.calls == []
    assert not reviews.HarnessSourceReview.objects.filter(owner=environment).exists()
    assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
        review__owner=environment
    ).exists()
    assert drafts.fresh_draft(environment, "suite").revision == edited.revision
    assert drafts.fresh_draft(environment, "environment") is None


def _save_unsealed_scenario_edit(environment, user, processor, key):
    """A Scenarios-tab edit saved on its own: the saved pair has no sealed bundle."""
    _edit_scenarios(environment, user, processor)
    saved = _save_scenario_edits(environment, user, key)
    environment.refresh_from_db()
    assert set(saved["saved"]) == {"suite"}
    assert drafts.fresh_draft(environment, "suite") is None
    assert environment.payload["metadata"]["default_pair_sealed"] is False


def test_suite_only_save_without_bundle_refuses_import_before_generation(
    user, workspace, request, source_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-import-unsealed")
    _save_unsealed_scenario_edit(
        environment, user, source_processor, "save-unsealed-edit"
    )

    with pytest.raises(HostedHarnessError) as refused:
        _prepare_reference(
            storage, source_processor, environment, user, workspace, "guide.txt"
        )

    assert (refused.value.code, refused.value.status_code) == (
        "source_import_default_unsealed",
        409,
    )
    # Nothing was prepared, accepted, queued or spent.
    assert source_processor.calls == []
    assert not reviews.HarnessSourceReview.objects.filter(owner=environment).exists()
    assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
        review__owner=environment
    ).exists()


def test_queued_import_on_a_saved_pair_without_bundle_fails_before_generation(
    user, workspace, request, source_processor, monkeypatch
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-queued-unsealed")
    _save_unsealed_scenario_edit(
        environment, user, source_processor, "save-unsealed-queued"
    )
    # A job queued before the up-front refusal existed, or past it.
    monkeypatch.setattr(
        harness_source_generation,
        "require_no_unsaved_scenario_edits",
        lambda owner: None,
    )
    generation = _import_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )

    failed = harness_source_generation.process(generation.id)

    assert (failed["state"], failed["error"]) == (
        "failed",
        "source_generation_unsealed",
    )
    assert failed[harness_source_generation.BEFORE_GENERATION] is True
    # Refused before the scenario model, the writer sandbox or the reseal ran.
    assert not _PAID & set(source_processor.calls)


def test_scenario_edit_after_prepare_refuses_the_accept(
    user, workspace, request, auth_client, source_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-accept-after-edit")
    http, prepared, accept_args = _prepare_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    _edit_scenarios(environment, user, source_processor)

    with pytest.raises(HostedHarnessError) as refused:
        harness_sources.accept_source_import(http, environment, **accept_args)

    assert (refused.value.code, refused.value.status_code) == (
        harness_source_generation.UNSAVED_SCENARIO_EDITS,
        409,
    )
    # The accept request answers the same refusal.
    response = auth_client.post(
        f"/simulate/api/harness-environments/{environment.id}/sources/imports/accept/",
        accept_args,
        format="json",
    )
    assert response.status_code == 409, response.json()
    assert response.json()["error"] == harness_source_generation.UNSAVED_SCENARIO_EDITS
    assert response.json()["message"] == (
        "Save or discard your scenario edits before importing a source."
    )
    review = reviews.HarnessSourceReview.objects.get(pk=prepared["import_ref"])
    assert review.state == "ready"
    assert not review.acceptance_key
    assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
        review=review
    ).exists()
    assert source_processor.calls == ["prepare"]
    assert drafts.fresh_draft(environment, "environment") is None


def test_scenario_edit_after_prepare_refuses_a_reprepare(
    user, workspace, request, source_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-reprepare-after-edit")
    http, prepared, accept_args = _prepare_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    _edit_scenarios(environment, user, source_processor)

    with pytest.raises(HostedHarnessError) as refused:
        harness_sources.reprepare_environment_import(
            http,
            environment,
            {
                "import_ref": prepared["import_ref"],
                "expected_environment_version_id": accept_args[
                    "expected_environment_version_id"
                ],
                "expected_revision": prepared["revision"],
                "target_table": "orders",
                "idempotency_key": "repair-after-edit",
            },
            accept_args["expected_draft"],
        )

    assert (refused.value.code, refused.value.status_code) == (
        harness_source_generation.UNSAVED_SCENARIO_EDITS,
        409,
    )
    # The sources were not read again.
    assert source_processor.calls == ["prepare"]
    review = reviews.HarnessSourceReview.objects.get(pk=prepared["import_ref"])
    assert (review.state, review.revision) == ("ready", prepared["revision"])


def test_a_bundle_only_on_the_environment_draft_does_not_admit_an_import(
    monkeypatch,
):
    sealed = {"resealed": True, "suite_hash": "edited-suite", "key": "sealed"}
    pieces = {
        "suite": SimpleNamespace(hash="edited-suite", documents={}),
        "environment": SimpleNamespace(
            hash="environment", documents={"workspace_sealed": sealed}
        ),
    }
    monkeypatch.setattr(
        harness_source_generation.drafts,
        "fresh_draft",
        lambda owner, piece: pieces[piece],
    )
    owner = SimpleNamespace(environment_version=None)
    # Generation would find this bundle now, but accepting the import rewrites the
    # Environment draft without it, so the generation would be refused.
    assert harness_source_generation._suite_seals(owner)[2] == [sealed]

    with pytest.raises(HostedHarnessError) as refused:
        harness_source_generation.require_no_unsaved_scenario_edits(owner)
    assert (refused.value.code, refused.value.status_code) == (
        harness_source_generation.UNSAVED_SCENARIO_EDITS,
        409,
    )

    # The suite draft's own bundle survives the accept, so it admits the import.
    pieces["suite"].documents = {"workspace_sealed": sealed}
    harness_source_generation.require_no_unsaved_scenario_edits(owner)


def test_scenario_edit_without_a_bundle_fails_before_the_paid_generation(
    user, workspace, request, source_processor, monkeypatch
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-after-edit")
    original_suite_id = environment.suite_version_id
    edited = _edit_scenarios(environment, user, source_processor)
    # The import is refused up front; past that check, generation refuses it itself.
    monkeypatch.setattr(
        harness_source_generation,
        "require_no_unsaved_scenario_edits",
        lambda owner: None,
    )

    generation = _import_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    # The accept wrote an Environment draft with no bundle of its own.
    accepted = drafts.fresh_draft(environment, "environment")
    assert not (accepted.documents or {}).get("workspace_sealed")
    failed = harness_source_generation.process(generation.id)

    assert (failed["state"], failed["error"]) == (
        "failed",
        "source_generation_unsealed",
    )
    # Refused before the scenario model, the writer sandbox or the reseal ran.
    assert "accept" in source_processor.calls
    assert not _PAID & set(source_processor.calls)
    assert drafts.fresh_draft(environment, "suite").revision == edited.revision
    generation.refresh_from_db()
    assert generation.result == {harness_source_generation.BEFORE_GENERATION: True}
    # The UI reads the same mark to leave Save of the edits enabled.
    assert failed[harness_source_generation.BEFORE_GENERATION] is True

    # A retry claims the job afresh: the same code, raised after the paid generation
    # (a reseal that failed), is not marked.
    rows = reviews.HarnessSourceScenarioGeneration.objects.filter(pk=generation.pk)
    rows.update(state="queued", error="")
    monkeypatch.setattr(harness_source_generation, "_suite_bundle", lambda owner: None)

    def generated_then_unsealed(job, owner):
        source_processor.calls.append("generate_scenarios")
        raise harness_source_generation._unsealed()

    monkeypatch.setattr(harness_source_generation, "_generate", generated_then_unsealed)
    retried = harness_source_generation.process(generation.id)
    assert (retried["state"], retried["error"]) == (
        "failed",
        "source_generation_unsealed",
    )
    generation.refresh_from_db()
    assert generation.result == {}
    assert retried[harness_source_generation.BEFORE_GENERATION] is False

    # That failure, any other failure and a stale generation still hold Save, as before.
    with pytest.raises(HostedHarnessError) as held:
        _save_scenario_edits(environment, user, key="held-unsealed")
    assert held.value.code == "source_generation_not_ready"
    rows.update(error="source_generation_failed")
    with pytest.raises(HostedHarnessError) as held:
        _save_scenario_edits(environment, user, key="held-failed")
    assert held.value.code == "source_generation_not_ready"
    rows.update(state="stale", error="source_generation_stale")
    with pytest.raises(HostedHarnessError) as held:
        _save_scenario_edits(environment, user, key="held-stale")
    assert held.value.code == "source_generation_not_ready"
    # The mark alone does not release Save: a later failure of the job still holds it.
    marked = {harness_source_generation.BEFORE_GENERATION: True}
    rows.update(
        state="failed", error="source_generation_dispatch_failed", result=marked
    )
    with pytest.raises(HostedHarnessError) as held:
        _save_scenario_edits(environment, user, key="held-dispatch")
    assert held.value.code == "source_generation_not_ready"

    # Refused before any paid call, it no longer holds Save of the scenario edits.
    rows.update(error="source_generation_unsealed")
    saved = _save_scenario_edits(environment, user, key="save-scenario-edits")
    assert set(saved["saved"]) == {"environment", "suite"}
    assert environment.suite_version_id != original_suite_id
    assert drafts.fresh_draft(environment, "suite") is None
    assert drafts.fresh_draft(environment, "environment") is None
    assert any(
        one.get("instruction") == "Ask again."
        for one in versions.suite_documents(
            drafts.piece_files(environment, "suite", environment.suite_version)
        )
    )


def test_scenario_edits_refuse_a_new_source_review(
    user, workspace, request, source_processor
):
    request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-review-after-edit")
    _edit_scenarios(environment, user, source_processor)
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Support docs",
        organization=user.organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
    )
    http = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )

    with pytest.raises(HostedHarnessError) as refused:
        reviews.create_review(
            http,
            scope={"kind": "environment", "id": str(environment.id)},
            document_ids=[],
            knowledge_base=[{"kb_id": str(kb.id), "whole_collection": True}],
            idempotency_key="review-after-edit",
        )

    assert (refused.value.code, refused.value.status_code) == (
        harness_source_generation.UNSAVED_SCENARIO_EDITS,
        409,
    )
    # Nothing was read, staged or spent.
    assert not reviews.HarnessSourceReview.objects.filter(owner=environment).exists()
    assert source_processor.calls == []


def _refused_before_generation(
    monkeypatch, storage, processor, environment, user, workspace
):
    """Scenario edits, then an import let past the up-front refusal: its generation is
    refused for the edits before any paid call, and marked so."""
    _edit_scenarios(environment, user, processor)
    with monkeypatch.context() as bypass:
        bypass.setattr(
            harness_source_generation,
            "require_no_unsaved_scenario_edits",
            lambda owner: None,
        )
        generation = _import_reference(
            storage, processor, environment, user, workspace, "guide.txt"
        )
    failed = harness_source_generation.process(generation.id)
    assert failed[harness_source_generation.BEFORE_GENERATION] is True
    generation.refresh_from_db()
    return generation


def test_scenario_edits_refuse_a_generation_retry(
    user,
    workspace,
    request,
    source_processor,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-retry-after-edit")
    generation = _refused_before_generation(
        monkeypatch, storage, source_processor, environment, user, workspace
    )
    before = (generation.state, generation.error, generation.result)
    calls = list(source_processor.calls)
    dispatch = mock.Mock()
    monkeypatch.setattr(harness_source_generation, "dispatch", dispatch)
    http = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )

    with (
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(HostedHarnessError) as refused,
    ):
        harness_source_generation.state_for_request(
            http, generation.review_id, retry=True
        )

    assert (refused.value.code, refused.value.status_code) == (
        harness_source_generation.UNSAVED_SCENARIO_EDITS,
        409,
    )
    # Not queued again, dispatched or spent: the row keeps its mark.
    generation.refresh_from_db()
    assert (generation.state, generation.error, generation.result) == before
    dispatch.assert_not_called()
    assert source_processor.calls == calls


def test_scenario_edits_refuse_a_repeated_accept_that_would_queue_again(
    user,
    workspace,
    request,
    source_processor,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-reaccept-after-edit")
    _edit_scenarios(environment, user, source_processor)
    with monkeypatch.context() as bypass:
        bypass.setattr(
            harness_source_generation,
            "require_no_unsaved_scenario_edits",
            lambda owner: None,
        )
        http, prepared, accept_args = _prepare_reference(
            storage, source_processor, environment, user, workspace, "guide.txt"
        )
        harness_sources.accept_source_import(http, environment, **accept_args)
    rows = reviews.HarnessSourceScenarioGeneration.objects.filter(
        review_id=prepared["import_ref"]
    )
    # Its dispatch failed, so a repeated accept would queue it again.
    rows.update(state="failed", error="source_generation_dispatch_failed")
    calls = list(source_processor.calls)
    dispatch = mock.Mock()
    monkeypatch.setattr(harness_source_generation, "dispatch", dispatch)

    with (
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(HostedHarnessError) as refused,
    ):
        harness_sources.accept_source_import(http, environment, **accept_args)

    assert (refused.value.code, refused.value.status_code) == (
        harness_source_generation.UNSAVED_SCENARIO_EDITS,
        409,
    )
    generation = rows.get()
    assert (generation.state, generation.error) == (
        "failed",
        "source_generation_dispatch_failed",
    )
    dispatch.assert_not_called()
    assert source_processor.calls == calls


def test_pre_spend_refusal_alone_does_not_hold_an_environment_save(
    user, workspace, request, auth_client, source_processor, monkeypatch
):
    from django.test import override_settings

    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-environment-save")
    generation = _refused_before_generation(
        monkeypatch, storage, source_processor, environment, user, workspace
    )
    rows = reviews.HarnessSourceScenarioGeneration.objects.filter(pk=generation.pk)
    drafts_path = f"/simulate/api/harness-environments/{environment.id}/drafts/"
    versions_path = "simulate.services.harness_versioning.versions"

    def save_environment(key):
        piece = auth_client.get(drafts_path).json()["environment"]
        body = {
            "drafts": [
                {
                    "piece": "environment",
                    "expected_parent_id": piece["parent_id"],
                    "expected_revision": piece["revision"],
                }
            ],
            "idempotency_key": key,
        }
        # As _save_scenario_edits saves: the new pair is left for a run to certify.
        with (
            override_settings(
                HARNESS_BUNDLE_CERTIFY_ENABLED=True,
                HARNESS_REQUIRE_VALIDATE_BEFORE_SAVE=False,
            ),
            mock.patch(f"{versions_path}._default_runtime", return_value=object()),
            mock.patch(f"{versions_path}._cached_sealed", return_value=(None, "")),
        ):
            return auth_client.post(drafts_path + "save/", body, format="json")

    # The same failure without the mark holds Save of the Environment alone.
    rows.update(result={})
    held = save_environment("save-environment-held")
    assert held.status_code == 409, held.json()
    assert held.json()["error"] == "source_generation_not_ready"

    # Refused before any paid call, the only generation does not hold it.
    rows.update(result={harness_source_generation.BEFORE_GENERATION: True})
    saved = save_environment("save-environment-only")
    assert saved.status_code == 200, saved.json()
    assert set(saved.json()["saved"]) == {"environment"}


def test_scenario_edit_after_the_accept_leaves_the_generation_stale(
    user, workspace, request, source_processor
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-edit-after-accept")
    generation = _import_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    # Past the up-front refusal: the edit lands while the generation is queued.
    _edit_scenarios(environment, user, source_processor)

    stale = harness_source_generation.process(generation.id)

    assert (stale["state"], stale["error"]) == ("stale", "source_generation_stale")
    # The basis moved, so it is not a refusal before generation.
    assert stale[harness_source_generation.BEFORE_GENERATION] is False
    assert not _PAID & set(source_processor.calls)
    # And Save is held for it, as for any stale generation.
    with pytest.raises(HostedHarnessError) as held:
        _save_scenario_edits(environment, user, key="held-after-accept")
    assert held.value.code == "source_generation_not_ready"


def test_upload_prepare_keeps_csv_and_json_in_one_review(
    user, workspace, request, monkeypatch
):
    request.getfixturevalue("_storage_fixture")
    environment = _built(user, workspace, "source-multi-upload")
    seen = {}

    version = environment.environment_version
    version.documents["contract"]["data_schema"] = {
        "customers": {"customer_id": "TEXT"},
        "orders": {"order_id": "INTEGER"},
    }
    version.save(update_fields=["documents"])

    def alk(payload):
        seen.update(payload)
        return {
            "ok": True,
            "result": {
                "draft": {
                    "draft_digest": "sha256:prepared",
                    "sources": [],
                    "proposals": {},
                    "diagnostics": [],
                }
            },
        }

    monkeypatch.setattr(harness_sources, "execute_source_request", alk)
    basis = drafts.draft_refs(environment)["environment"]

    def upload(target_table=None):
        return harness_sources.prepare_upload_import(
            environment,
            [
                SimpleUploadedFile("customers.csv", b"customer_id\nC17\n", "text/csv"),
                SimpleUploadedFile(
                    "orders.json",
                    b'[{"order_id":"O1","buyer_id":"C17"}]',
                    "application/json",
                ),
            ],
            purpose="seed_records",
            expected_environment_version_id=str(environment.environment_version_id),
            expected_draft={"id": basis.id, "revision": basis.revision},
            target_table=target_table,
        )

    ambiguous = upload()
    assert ambiguous["state"] == "needs_repair"
    assert ambiguous["draft_digest"] == ""
    assert ambiguous["draft"]["destination_tables"] == ["customers", "orders"]
    assert not seen
    request = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )
    reloaded = reviews.get_review(request, ambiguous["import_ref"])
    args = {
        "expected_revision": reloaded["revision"],
        "idempotency_key": "choose-orders",
        "target_table": "orders",
    }
    prepared = reviews.reprepare_review(request, reloaded["id"], **args)
    assert prepared["id"] == reloaded["id"]
    assert prepared["revision"] == reloaded["revision"] + 1
    assert reviews.reprepare_review(request, reloaded["id"], **args) == prepared
    with pytest.raises(HostedHarnessError, match="changed"):
        reviews.reprepare_review(
            request, reloaded["id"], **{**args, "target_table": "customers"}
        )
    other = _built(user, workspace, "source-other-environment")
    with pytest.raises(HostedHarnessError, match="not found"):
        reviews.reprepare_review(
            request,
            reloaded["id"],
            environment=other,
            expected_draft=drafts.NO_DRAFT,
            **args,
        )
    assert seen["destination_schema"] == {
        "fields": [{"name": "order_id", "data_type": "integer", "required": False}]
    }

    assert prepared["draft_digest"] == "sha256:prepared"
    assert [source["filename"] for source in seen["sources"]] == [
        "source-1.csv",
        "source-2.json",
    ]
    assert {source["role"] for source in seen["sources"]} == {"seed_records"}


def test_staging_expiry_uses_the_review_lifetime(monkeypatch, staging_expiry_scheduled):
    from simulate.tasks.environment_source_imports import (
        expire_environment_source_import,
    )

    calls = []
    monkeypatch.setattr(
        expire_environment_source_import,
        "apply_async",
        lambda **kwargs: calls.append(kwargs),
    )
    key = f"{harness_sources.STAGING_PREFIX}/org/env/{'a' * 64}.json"

    staging_expiry_scheduled(key)

    assert calls == [
        {
            "args": [key],
            "task_id": "environment-source-import-expiry-"
            + hashlib.sha256(key.encode()).hexdigest(),
            "id_conflict_policy": harness_sources.WorkflowIDConflictPolicy.USE_EXISTING,
            "start_delay": timedelta(
                seconds=harness_sources.IMPORT_REF_MAX_AGE_SECONDS + 60
            ),
            "dispatch_timeout_seconds": 30,
        }
    ]


def test_prepare_does_not_store_originals_without_scheduled_expiry(
    user, workspace, request, monkeypatch
):
    storage = request.getfixturevalue("_storage_fixture")
    environment = _built(user, workspace, "source-expiry-required")
    monkeypatch.setattr(
        harness_sources,
        "execute_source_request",
        lambda payload: {
            "ok": True,
            "result": {
                "draft": {
                    "draft_digest": "sha256:prepared",
                    "sources": [],
                    "proposals": {},
                    "diagnostics": [],
                }
            },
        },
    )

    def unavailable(_key):
        raise ConnectionError("Temporal unavailable")

    monkeypatch.setattr(
        harness_sources,
        "_schedule_staging_expiry",
        unavailable,
    )
    basis = drafts.draft_refs(environment)["environment"]

    with pytest.raises(HostedHarnessError) as caught:
        harness_sources.prepare_upload_import(
            environment,
            [SimpleUploadedFile("guide.txt", b"private", "text/plain")],
            purpose="reference",
            expected_environment_version_id=str(environment.environment_version_id),
            expected_draft={"id": basis.id, "revision": basis.revision},
        )

    assert caught.value.code == "source_processor_unavailable"
    assert not any(
        key.startswith(f"{harness_sources.STAGING_PREFIX}/") for key in storage.objects
    )


def test_safe_version_documents_exclude_private_source_fields():
    environment = {
        "sources/manifest.json": harness_sources._canonical(
            {
                "schema_version": 1,
                "snapshot_digest": "sha256:aggregate",
                "source_count": 1,
                "sources": [
                    {
                        "source_id": "guide",
                        "purpose": "reference",
                        "private_key": "must-not-escape",
                    }
                ],
                "tested_agent_projection_sha256": "sha256:public",
                "validation_status": "accepted",
                "private_snapshot_digests": ["sha256:private"],
            }
        )
    }

    documents = versions._source_documents(environment)

    assert documents == {
        "schema_version": 1,
        "snapshot_digest": "sha256:aggregate",
        "source_count": 1,
        "sources": [{"source_id": "guide", "purpose": "reference"}],
        "tested_agent_projection_sha256": "sha256:public",
        "validation_status": "accepted",
    }
    assert "private" not in json.dumps(documents)


def test_evaluator_resolution_deduplicates_a_batch_snapshot(monkeypatch):
    leaf = harness_sources._canonical(
        {"compiled": {"evaluator_inputs": {"references": ["shared"]}}}
    )
    leaf_digest = "sha256:" + hashlib.sha256(leaf).hexdigest()
    source_digests = {"first": leaf_digest, "second": leaf_digest}
    aggregate_payload = {
        "schema_version": 1,
        "private_snapshot_digests": [leaf_digest],
        "source_snapshot_digests": source_digests,
    }
    aggregate_digest = (
        "sha256:"
        + hashlib.sha256(harness_sources._canonical(aggregate_payload)).hexdigest()
    )
    aggregate = harness_sources._canonical(
        {**aggregate_payload, "snapshot_digest": aggregate_digest}
    )
    monkeypatch.setattr(
        harness_sources.archives,
        "get_archive",
        lambda key: b"archive",
    )
    monkeypatch.setattr(
        harness_sources.archives,
        "read_archive",
        lambda body: {
            "sources/manifest.json": harness_sources._canonical(
                {
                    "snapshot_digest": aggregate_digest,
                    "sources": [
                        {"source_id": "first"},
                        {"source_id": "second"},
                    ],
                }
            )
        },
    )
    monkeypatch.setattr(
        harness_sources,
        "_get_private",
        lambda key: leaf if leaf_digest.removeprefix("sha256:") in key else aggregate,
    )
    version = SimpleNamespace(
        job_id="environment", organization_id="organization", archive_object_key="key"
    )
    run = SimpleNamespace(
        environment_id="environment",
        organization_id="organization",
        environment_version=version,
    )

    resolved = harness_sources.resolve_evaluator_sources(run)

    assert resolved["sources"] == [
        {
            "source_ids": ["first", "second"],
            "evaluator_inputs": {"references": ["shared"]},
        }
    ]


def test_participant_visibility_fails_closed(user, workspace, request, monkeypatch):
    request.getfixturevalue("_storage_fixture")
    environment = _built(user, workspace, "source-participant")
    monkeypatch.setattr(
        harness_sources,
        "prepare_draft",
        lambda *args: {"draft_digest": "sha256:prepared"},
    )
    basis = {"id": None, "revision": 0}
    prepared = harness_sources.prepare_upload_import(
        environment,
        [SimpleUploadedFile("guide.txt", b"private")],
        purpose=None,
        expected_environment_version_id=environment.environment_version_id,
        expected_draft=basis,
    )
    request = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace
    )
    with pytest.raises(HostedHarnessError) as caught:
        harness_sources.accept_source_import(
            request,
            environment,
            import_ref=prepared["import_ref"],
            expected_environment_version_id=str(environment.environment_version_id),
            expected_draft=basis,
            expected_draft_digest="sha256:prepared",
            review={
                "record_reviews": [],
                "policy_reviews": [],
                "reference_reviews": [
                    {
                        "source_id": "src_one",
                        "audience": {
                            "tested_agent": False,
                            "participant_ids": ["buyer"],
                        },
                    }
                ],
            },
        )
    assert caught.value.code == "participant_isolation_unavailable"
    assert drafts.fresh_draft(environment, "environment") is None


def test_missing_world_snapshot_stops_before_sandbox_launch(monkeypatch):
    from simulate.services import harness_source_writer as writer

    monkeypatch.setattr(
        writer.gateway, "HostedHarnessGateway", lambda: pytest.fail("sandbox requested")
    )
    with pytest.raises(HostedHarnessError) as exc:
        writer.author_additions(
            None, {"environment-bundle/manifest.json": b"{}"}, {}, []
        )
    assert exc.value.code == "source_world_snapshot_missing"


def _writer_model_route(settings, monkeypatch, writer):
    """The writer's model calls go through the platform's endpoint on a run token."""
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.setattr(
        writer.gateway,
        "_platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "harness-model"},
    )


@pytest.mark.django_db
@pytest.mark.parametrize("writer_exit", [0, 1])
def test_writer_cleanup_preserves_result_or_writer_error(
    monkeypatch, settings, organization, writer_exit
):
    from unittest.mock import Mock

    from simulate.services import harness_source_writer as writer

    provider = Mock(name="provider", max_egress_domains=8)
    provider.name = "e2b"
    sandbox = provider.create.return_value
    sandbox.delete.side_effect = ConnectionError("sandbox cleanup interrupted")
    sandbox.process.exec.return_value.exit_code = writer_exit
    files = {"scenarios.json": b"[]", "manifest.json": b"{}"}
    sandbox.fs.download_file_stream.return_value = (archives.pack_archive(files),)
    monkeypatch.setattr(
        writer.gateway, "HostedHarnessGateway", lambda: SimpleNamespace(client=provider)
    )
    _writer_model_route(settings, monkeypatch, writer)
    monkeypatch.setattr(writer.gateway, "_alk_source_overlay", lambda: None)
    owner = SimpleNamespace(
        pk="test",
        organization_id=organization.id,
        payload={"runtime": {"cpu_units": 2, "memory_mb": 2048}},
    )
    if writer_exit:
        with pytest.raises(HostedHarnessError) as exc:
            writer.author_additions(owner, files, {}, [])
        assert exc.value.code == "source_writer_failed"
    else:
        assert writer.author_additions(owner, files, {}, []) == files
    sandbox.delete.assert_called_once()


def test_writer_stops_reading_additions_past_the_size_limit(
    monkeypatch, settings, organization
):
    from unittest.mock import Mock

    from simulate.services import harness_source_writer as writer

    closed = []

    def chunks(path, timeout):
        assert (path, timeout) == ("/work/additions.tgz", 300)
        try:
            yield b"1234"
            yield b"5"
            pytest.fail("read past the additions limit")
        finally:
            closed.append(True)

    provider = Mock(name="provider", max_egress_domains=8)
    provider.name = "e2b"
    sandbox = provider.create.return_value
    sandbox.process.exec.return_value.exit_code = 0
    # The guest decides the archive's size, so it is never read whole.
    sandbox.fs.download_file.side_effect = AssertionError("additions read whole")
    sandbox.fs.download_file_stream.side_effect = chunks
    monkeypatch.setattr(writer, "ADDITIONS_MAX_BYTES", 4)
    monkeypatch.setattr(
        writer.gateway, "HostedHarnessGateway", lambda: SimpleNamespace(client=provider)
    )
    _writer_model_route(settings, monkeypatch, writer)
    monkeypatch.setattr(writer.gateway, "_alk_source_overlay", lambda: None)
    owner = SimpleNamespace(
        pk="test",
        organization_id=organization.id,
        payload={"runtime": {"cpu_units": 2, "memory_mb": 2048}},
    )
    files = {"scenarios.json": b"[]", "manifest.json": b"{}"}

    with pytest.raises(HostedHarnessError) as exc:
        writer.author_additions(owner, files, {}, [])

    assert (exc.value.code, exc.value.status_code) == ("source_writer_failed", 422)
    assert closed == [True]
    sandbox.delete.assert_called_once()


@pytest.fixture
def queued_source_job(user, workspace):
    from django.utils import timezone

    owner = _environment(user, workspace, "source-generation-retry")
    basis = harness_source_generation._basis(owner)
    review = reviews.HarnessSourceReview.objects.create(
        owner=owner,
        owner_kind="environment",
        organization=user.organization,
        workspace=workspace,
        state="accepted",
        basis={**basis, "suite_draft": basis["suite"]},
        receipt={"draft": basis["environment"]},
        expires_at=timezone.now() + timedelta(days=1),
    )
    return reviews.HarnessSourceScenarioGeneration.objects.create(
        review=review, requested_count=1, source_digest="sha256:example", basis=basis
    )


@pytest.mark.parametrize("hosted_error", [False, True])
def test_source_generation_reports_exhausted_activity_retries(
    queued_source_job, monkeypatch, hosted_error
):
    from dataclasses import replace

    from temporalio.common import RetryPolicy
    from temporalio.testing import ActivityEnvironment

    from simulate.tasks.environment_source_imports import (
        generate_environment_source_scenarios,
    )

    job = queued_source_job
    error = (
        HostedHarnessError("sandbox_unavailable", "temporary", retryable=True)
        if hosted_error
        else ConnectionError("provider disconnected")
    )

    def offline(*args):
        raise error

    # The fixture's Environment has no sealed bundle, which generation now refuses
    # before the paid call; this test is about the paid call failing.
    monkeypatch.setattr(harness_source_generation, "_suite_bundle", lambda owner: None)
    monkeypatch.setattr(harness_source_generation, "_generate", offline)
    env = ActivityEnvironment()
    for attempt in (1, 2):
        env.info = replace(
            env.info, attempt=attempt, retry_policy=RetryPolicy(maximum_attempts=2)
        )
        with pytest.raises(type(error)):
            env.run(generate_environment_source_scenarios._original_func, str(job.pk))
        job.refresh_from_db()
        assert job.state == ("queued" if attempt == 1 else "failed")
    assert job.error == (
        "sandbox_unavailable" if hosted_error else "source_generation_failed"
    )


def test_source_dispatch_failure_can_be_replayed(
    queued_source_job, monkeypatch, django_capture_on_commit_callbacks
):
    from unittest.mock import Mock

    from simulate.tasks.environment_source_imports import (
        generate_environment_source_scenarios,
    )

    job = queued_source_job
    submit = Mock(side_effect=[ConnectionError("dispatch failed"), None])
    monkeypatch.setattr(generate_environment_source_scenarios, "apply_async", submit)
    assert not harness_source_generation.dispatch(job.pk)
    job.refresh_from_db()
    assert (job.state, job.error) == ("failed", "source_generation_dispatch_failed")
    monkeypatch.setattr(
        harness_sources,
        "read_accepted_snapshot",
        lambda *_: ({}, {"snapshot_digest": job.source_digest}),
    )
    with django_capture_on_commit_callbacks(execute=True):
        harness_source_generation.reserve(job.review, job.reviewer)
    job.refresh_from_db()
    assert (job.state, job.error) == ("queued", "")
    assert submit.call_count == 2


def test_reviewer_preview_redacts_blocked_pages_and_suspected_columns():
    source = {
        "pin": {"source_id": "a"},
        "filename": "source-1.pdf",
        "fields": [
            {"source_field": "tier", "personal_data_suspected": False},
            {"source_field": "email", "personal_data_suspected": True},
        ],
        "rows": [{"values": [["tier", "gold"], ["email", "private"]]}],
        "pages": [{"page": 2, "text": "Escalate after two returns."}],
        "statements": [
            {
                "statement_id": "p",
                "text": "Escalate after two returns.",
                "span": {"page": 2},
            }
        ],
    }
    source["rejected_records"] = [
        {"source_row": 2, "reasons": ["Row 2 has 4 cells; expected 3"]},
        {
            "source_row": 3,
            "reasons": [
                "JSON item 3 field 'private-email' is nested; flatten it before upload"
            ],
        },
        {"source_row": 4, "reasons": ["private raw cell text"]},
    ]
    draft = {"sources": [source], "draft_digest": "draft"}
    origins = [{"source_id": "a", "original_name": "folder/Returns.pdf"}]
    preview = harness_sources.safe_source_preview(draft, origins)["sources"][0]
    assert preview["filename"] == "Returns.pdf"
    assert preview["statements"][0]["text"] == source["pages"][0]["text"]
    assert preview["sample_rows"] == [{"tier": "gold"}]
    assert preview["rejected_row_details"] == [
        {"row": 2, "reasons": ["Found 4 cells, expected 3."]},
        {
            "row": 3,
            "reasons": [
                "The row contains a nested object or array. Flatten it before uploading."
            ],
        },
        {"row": 4, "reasons": ["The row could not be read."]},
    ]
    draft["diagnostics"] = [
        {
            "code": "source_privacy_unresolved",
            "severity": "blocking",
            "span": {"source_id": "a", "page": 2},
        }
    ]
    blocked = harness_sources.safe_source_preview(draft, origins)["sources"][0]
    assert "text" not in blocked["statements"][0] and blocked["sample_rows"] == []


def test_legacy_kb_previews_return_only_page_metadata():
    from simulate.services.harness_source_preview import public_source_preview

    source = {
        "origin": {"kind": "knowledge_base", "kb_id": "collection"},
        "sample_rows": [{"tier": "private"}],
        "statements": [
            {"statement_id": "p", "page": 2, "text": "private", "text_truncated": False}
        ],
    }
    sanitized = public_source_preview({"sources": [source]})["sources"][0]
    assert sanitized == {
        "origin": source["origin"],
        "sample_rows": [],
        "statements": [{"statement_id": "p", "page": 2}],
    }
    assert source["statements"][0]["text"] == "private"


def test_reviewer_retry_dispatches_once_and_rejects_changed_basis(
    queued_source_job, user, workspace, monkeypatch, django_capture_on_commit_callbacks
):
    from unittest.mock import Mock

    job = queued_source_job
    job.state = "failed"
    job.error = "source_world_snapshot_missing"
    job.save()
    request = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )
    dispatch = Mock()
    monkeypatch.setattr(harness_source_generation, "dispatch", dispatch)
    with pytest.raises(HostedHarnessError) as error:
        harness_source_generation.state_for_request(request, job.review_id, retry=True)
    assert error.value.code == "source_world_snapshot_missing"
    dispatch.assert_not_called()
    job.error = "source_generation_failed"
    job.save()
    with django_capture_on_commit_callbacks(execute=True):
        for _ in range(2):
            state = harness_source_generation.state_for_request(
                request, job.review_id, retry=True
            )
            assert state["state"] == "queued"
    dispatch.assert_called_once()
    job.state = "failed"
    job.basis = {}
    job.save()
    with pytest.raises(HostedHarnessError) as error:
        harness_source_generation.state_for_request(request, job.review_id, retry=True)
    assert error.value.code == "source_generation_stale"


def test_new_build_lists_its_pinned_sources_without_an_append_manifest(
    queued_source_job, user, workspace
):
    review = queued_source_job.review
    owner = review.owner
    review.owner_kind = reviews.Owner.BUILD_JOB
    review.snapshot_digest = "sha256:" + "3" * 64
    review.accepted_artifact_digest = "4" * 64
    review.receipt = {
        "snapshot_id": "checkpoint",
        "sources": [{"source_id": "pdf", "purpose": "policy"}],
    }
    review.preview = {
        "sources": [{"pin": {"source_id": "pdf"}, "filename": "Refunds.pdf"}]
    }
    review.save()
    owner.payload.setdefault("metadata", {})["build_source_pin"] = {
        "owner_id": str(owner.id),
        "review_id": str(review.id),
        "id": "checkpoint",
        "digest": review.snapshot_digest,
    }
    owner.save(update_fields=["payload"])
    scope = {"organization_id": user.organization_id, "workspace_id": workspace.id}
    assert harness_sources.source_summary(owner, reviewer_scope=scope)["sources"] == [
        {
            "source_id": "pdf",
            "purpose": "policy",
            "filename": "Refunds.pdf",
            "review_id": str(review.id),
            "review_owner_id": str(owner.id),
            "unsaved": False,
        }
    ]
    assert harness_sources.source_summary(owner)["sources"] == []


def test_legacy_kb_name_is_only_recovered_in_its_organizations_default_workspace(
    user, workspace
):
    from accounts.models.workspace import Workspace

    org = user.organization
    other = Workspace.objects.create(
        organization=org, name="secondary", display_name="Secondary", created_by=user
    )
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Legacy", organization=org, workspace=None
    )
    file = Files.no_workspace_objects.create(
        name="Legacy guide.txt", uploaded_url="http://invalid.invalid/unused"
    )
    kb.files.add(file)
    for workspace_id, expected in [
        (None, "source-1.txt"),
        (other.id, "source-1.txt"),
        (workspace.id, "Legacy guide.txt"),
    ]:
        source = {
            "filename": "source-1.txt",
            "origin": {
                "kind": "knowledge_base",
                "kb_id": str(kb.id),
                "file_id": str(file.id),
            },
        }
        row = SimpleNamespace(preview={"sources": [source]})
        resolve_legacy_filenames(
            [row], {"workspace_id": workspace_id, "organization_id": org.id}
        )
        assert source["filename"] == expected


def test_clipped_policy_rule_can_only_be_retained_as_reference():
    text = "A" * (harness_sources.STATEMENT_PREVIEW_LIMIT + 1)
    statement = {"statement_id": "s1", "text": text, "span": {"page": 1}}
    rule = {"rule_id": "r1", "statement_id": "s1", "status": "supported"}
    draft = {
        "draft_digest": "d",
        "sources": [
            {
                "pin": {"source_id": "p", "role": "policy"},
                "pages": [{"page": 1, "text": text}],
                "statements": [statement],
            }
        ],
        "proposals": {"policy_rules": [rule]},
    }
    staged = {"draft_payload": draft, "origins": []}
    rendered = harness_sources.safe_source_preview(draft, [])["sources"][0][
        "statements"
    ][0]
    assert (
        rendered["text_truncated"]
        and len(rendered["text"]) == harness_sources.STATEMENT_PREVIEW_LIMIT
    )
    decision = {"rule_id": "r1", "decision": "reference_only"}
    review = {"policy_reviews": [{"source_id": "p", "rules": [decision]}]}
    assert (
        harness_sources._checked_review(None, staged, review)["policy_reviews"][0][
            "rules"
        ][0]["decision"]
        == "reference_only"
    )
    decision["decision"] = "accepted"
    with pytest.raises(HostedHarnessError, match="as reference") as refused:
        harness_sources._checked_review(None, staged, review)
    # source_request_invalid covers every malformed review; the text names this one.
    assert refused.value.code == "source_request_invalid"


def test_preview_titles_checkable_rules_but_not_withheld_ones():
    from simulate.services.harness_source_preview import safe_source_preview

    def source(sid):
        return {
            "pin": {"source_id": sid, "role": "policy"},
            "pages": [{"page": 1, "text": "Responses must contain approved."}],
            "statements": [
                {
                    "statement_id": f"{sid}:s1",
                    "text": "Responses must contain approved.",
                    "span": {"page": 1},
                }
            ],
        }

    def rule(sid, status="supported"):
        return {
            "rule_id": f"{sid}-r",
            "statement_id": f"{sid}:s1",
            "kind": "required_behavior",
            "check_type": "contains",
            "check_arguments": {"value": "approved"},
            "status": status,
        }

    draft = {
        "draft_digest": "sha256:" + "0" * 64,
        "sources": [source("open"), source("kb"), source("prose")],
        "proposals": {
            "policy_rules": [rule("open"), rule("kb"), rule("prose", "unsupported")]
        },
    }
    origins = [
        {"source_id": "open", "kind": "upload"},
        {"source_id": "kb", "kind": "knowledge_base"},
        {"source_id": "prose", "kind": "upload"},
    ]
    rules = {
        item["rule_id"]: item
        for item in safe_source_preview(draft, origins)["proposals"]["policy_rules"]
    }

    assert rules["open-r"]["title"] == "Responses must include “approved”"
    assert "title" not in rules["kb-r"]
    assert "title" not in rules["prose-r"]
    assert "check_arguments" not in rules["open-r"]


@pytest.mark.django_db
def test_sources_are_refused_up_front_without_a_world_snapshot(
    user, workspace, monkeypatch, request
):
    from simulate.services.harness_source_writer import (
        MISSING_SNAPSHOT,
        missing_snapshot_error,
    )
    from simulate.tests.test_harness_versioning_rollback import _built

    request.getfixturevalue("_storage_fixture")

    environment = _built(user, workspace, "no-snapshot")
    monkeypatch.setattr(
        "simulate.services.harness_sources.world_snapshot_missing", lambda env: True
    )
    caps = harness_sources.source_capabilities(environment)
    assert caps["upload"]["enabled"] is False
    # Capabilities carry no code; the reason is the refusal's own message.
    assert caps["upload"]["reason"] == missing_snapshot_error().message
    assert caps["knowledge_base"]["enabled"] is False
    with pytest.raises(HostedHarnessError) as refused:
        harness_sources.require_world_snapshot(environment)
    assert refused.value.code == MISSING_SNAPSHOT
    # The basis check under the accept lock no longer reads archives.
    harness_sources._require_import_basis(
        environment,
        str(environment.environment_version_id),
        {"id": None, "revision": 0},
    )


@pytest.mark.django_db
def test_world_snapshot_is_read_from_the_environment_files(user, workspace, request):
    from simulate.tests.test_harness_versioning_rollback import _built

    request.getfixturevalue("_storage_fixture")

    # The fixture builds have no world manifest, like environments made before snapshots.
    assert (
        _REAL_WORLD_SNAPSHOT_MISSING(_built(user, workspace, "snapshot-read")) is True
    )


def _no_such_key(resource: str = "/bucket/missing.tar.gz"):
    return S3Error(
        code="NoSuchKey",
        message="The specified key does not exist.",
        resource=resource,
        request_id="req-1",
        host_id="host-1",
        response=SimpleNamespace(status=404),
    )


@pytest.mark.django_db
def test_piece_files_and_sources_endpoint_handle_missing_minio_archive_key(
    user, workspace, request, auth_client, monkeypatch
):
    request.getfixturevalue("_storage_fixture")
    environment = _built(user, workspace, "missing-archive")

    monkeypatch.setattr(
        archives,
        "get_archive",
        lambda key: (_ for _ in ()).throw(_no_such_key(key)),
    )

    with capture_logs() as piece_logs, pytest.raises(HostedHarnessError) as refused:
        piece_files(environment, "environment", environment.environment_version)

    assert (refused.value.code, refused.value.status_code) == (
        "version_archive_missing",
        409,
    )
    assert any(
        entry.get("event") == "harness_version_archive_missing"
        and entry.get("environment_id") == str(environment.id)
        and entry.get("archive_object_key")
        == environment.environment_version.archive_object_key
        for entry in piece_logs
    )

    with capture_logs() as summary_logs:
        response = auth_client.get(
            f"/simulate/api/harness-environments/{environment.id}/sources/"
        )

    assert response.status_code == 200, response.content
    assert response.json() == {
        "draft": False,
        "snapshot_digest": None,
        "sources": [],
        "validation_status": None,
    }
    assert any(
        entry.get("event") == "harness_source_summary_archive_missing"
        and entry.get("environment_id") == str(environment.id)
        and entry.get("archive_object_key")
        == environment.environment_version.archive_object_key
        for entry in summary_logs
    )


def _s3_error(code: str, resource: str = "/bucket/archive.tar.gz"):
    return S3Error(
        code=code,
        message=f"S3 error: {code}",
        resource=resource,
        request_id="req-2",
        host_id="host-2",
        response=SimpleNamespace(status=403 if code == "AccessDenied" else 404),
    )


@pytest.mark.django_db
def test_piece_files_preserves_non_missing_s3_error_when_fallback_is_missing(
    user, workspace, request, monkeypatch
):
    request.getfixturevalue("_storage_fixture")
    environment = _built(user, workspace, "denied-archive")
    primary_key = environment.environment_version.archive_object_key
    fallback_key = "fallback/authoring.tar.gz"
    monkeypatch.setattr(archives, "own_authoring_key", lambda env: fallback_key)

    def _get(key):
        if key == primary_key:
            raise _s3_error("AccessDenied", key)
        raise _no_such_key(key)

    monkeypatch.setattr(archives, "get_archive", _get)

    with pytest.raises(S3Error) as exc_info:
        piece_files(environment, "environment", environment.environment_version)
    assert exc_info.value.code == "AccessDenied"

    with pytest.raises(S3Error) as summary_exc:
        harness_sources.source_summary(environment)
    assert summary_exc.value.code == "AccessDenied"


@pytest.mark.django_db
def test_piece_files_falls_back_when_primary_missing_and_fallback_exists(
    user, workspace, request, monkeypatch
):
    request.getfixturevalue("_storage_fixture")
    environment = _built(user, workspace, "fallback-archive")
    primary_key = environment.environment_version.archive_object_key
    real_get = archives.get_archive
    fallback_bytes = real_get(primary_key)
    fallback_key = "fallback/authoring.tar.gz"
    monkeypatch.setattr(archives, "own_authoring_key", lambda env: fallback_key)

    def _get(key):
        if key == primary_key:
            raise _no_such_key(key)
        return fallback_bytes

    monkeypatch.setattr(archives, "get_archive", _get)

    files = piece_files(environment, "environment", environment.environment_version)
    assert "contract.json" in files


@pytest.mark.requires_ee
def test_out_of_credits_refuses_environment_accept_and_retry_without_dispatching(
    user,
    workspace,
    request,
    auth_client,
    source_processor,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering
    from simulate.services import harness_usage

    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-credit-gate")
    source_processor.template = versions.suite_documents(
        drafts.edit_sides(environment)["suite"]
    )[0]
    _http, prepared, accept_args = _prepare_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    review_row = reviews.HarnessSourceReview.objects.get(pk=prepared["import_ref"])
    allowed = {"authoring": False}

    def fake_check_usage(org_id, event_type, amount=0):
        if event_type == "harness_authoring" and not allowed["authoring"]:
            return CheckResult(
                allowed=False,
                error_code="FREE_TIER_LIMIT",
                dimension="ai_credits",
                reason="Free tier AI Credits limit reached (100 / 100 credits)",
                current_usage=100,
                limit=100,
            )
        return CheckResult(allowed=True)

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(metering, "check_usage", fake_check_usage)
    dispatch = mock.Mock()
    monkeypatch.setattr(harness_source_generation, "dispatch", dispatch)

    review_accept_payload = {
        "expected_revision": review_row.revision,
        "expected_draft_digest": review_row.draft_digest,
        "expected_schema_digest": review_row.basis["schema_digest"],
        "decisions": accept_args["review"],
        "idempotency_key": "accept-review-over-limit",
    }
    with django_capture_on_commit_callbacks(execute=True):
        review_response = auth_client.post(
            f"/simulate/api/harness-source-reviews/{review_row.id}/accept/",
            review_accept_payload,
            format="json",
        )
    assert review_response.status_code == 402, review_response.json()
    assert review_response.json()["error_code"] == "FREE_TIER_LIMIT"
    review_row.refresh_from_db()
    assert review_row.state == "ready"
    assert not review_row.acceptance_key
    assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
        review=review_row
    ).exists()
    dispatch.assert_not_called()

    with django_capture_on_commit_callbacks(execute=True):
        env_response = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/sources/imports/accept/",
            accept_args,
            format="json",
        )
    assert env_response.status_code == 402, env_response.json()
    assert env_response.json()["error_code"] == "FREE_TIER_LIMIT"
    review_row.refresh_from_db()
    assert review_row.state == "ready"
    assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
        review=review_row
    ).exists()
    dispatch.assert_not_called()

    # Evaluator-only imports do not generate scenarios, so they are still accepted when out of credits.
    _http_hidden, hidden_prepared, hidden_accept_args = _prepare_reference(
        storage, source_processor, environment, user, workspace, "rubric.txt"
    )
    hidden_accept_args["review"]["reference_reviews"][0]["audience"]["tested_agent"] = (
        False
    )
    with django_capture_on_commit_callbacks(execute=True):
        hidden_response = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/sources/imports/accept/",
            hidden_accept_args,
            format="json",
        )
    assert hidden_response.status_code == 200, hidden_response.json()
    assert (
        reviews.HarnessSourceReview.objects.get(pk=hidden_prepared["import_ref"]).state
        == "accepted"
    )
    assert not reviews.HarnessSourceScenarioGeneration.objects.filter(
        review__owner=environment
    ).exists()
    dispatch.assert_not_called()

    # Re-prepare after the evaluator-only draft advance, accept while credits are available, then exhaust credits.
    _http_ok, ok_prepared, ok_accept_args = _prepare_reference(
        storage, source_processor, environment, user, workspace, "faq.txt"
    )
    ok_review = reviews.HarnessSourceReview.objects.get(pk=ok_prepared["import_ref"])
    allowed["authoring"] = True
    with django_capture_on_commit_callbacks(execute=True):
        accepted_response = auth_client.post(
            f"/simulate/api/harness-source-reviews/{ok_review.id}/accept/",
            {
                "expected_revision": ok_review.revision,
                "expected_draft_digest": ok_review.draft_digest,
                "expected_schema_digest": ok_review.basis["schema_digest"],
                "decisions": ok_accept_args["review"],
                "idempotency_key": "accept-review-with-credits",
            },
            format="json",
        )
    assert accepted_response.status_code == 200, accepted_response.json()
    generation = reviews.HarnessSourceScenarioGeneration.objects.get(review=ok_review)
    dispatch.assert_called_once_with(generation.id)
    dispatch.reset_mock()

    generation.state = "failed"
    generation.error = "source_generation_failed"
    generation.save(update_fields=["state", "error"])
    allowed["authoring"] = False
    with django_capture_on_commit_callbacks(execute=True):
        retry_response = auth_client.post(
            f"/simulate/api/harness-source-reviews/{ok_review.id}/scenario-generation/",
            {},
            format="json",
        )
    assert retry_response.status_code == 402, retry_response.json()
    assert retry_response.json()["error_code"] == "FREE_TIER_LIMIT"
    generation.refresh_from_db()
    assert generation.state == "failed"
    assert generation.manual_retries == 0
    dispatch.assert_not_called()

    # Defense-in-depth in process(): fails closed as non-retryable usage_limit without calling the writer.
    generation.state = "queued"
    generation.error = ""
    generation.save(update_fields=["state", "error"])
    calls_before = list(source_processor.calls)
    failed = harness_source_generation.process(generation.id, retry_available=True)
    assert (failed["state"], failed["error"]) == ("failed", "usage_limit")
    assert source_processor.calls == calls_before


@pytest.mark.requires_ee
def test_source_generation_records_usage_for_every_writer_attempt(
    user, workspace, request, source_processor, monkeypatch
):
    from uuid import uuid5

    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import emitter, metering
    from simulate.services import harness_usage

    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-writer-billing")
    source_processor.template = versions.suite_documents(
        drafts.edit_sides(environment)["suite"]
    )[0]
    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        metering, "check_usage", lambda *args, **kwargs: CheckResult(allowed=True)
    )
    monkeypatch.setattr(emitter, "emit", events.append)

    source_processor.writer_spend = {
        "schema": "futureagi.harness-spend.v1",
        "total_usd": 0.42,
        "stages": [
            {
                "stage": "reviewed-append",
                "models": ["gemini-3.7-flash"],
                "tokens_in": 100_000,
                "tokens_out": 10_000,
                "tokens_cached": 0,
            }
        ],
    }
    first = _import_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    completed = harness_source_generation.process(first.id)
    assert completed["state"] == "completed", completed
    first.refresh_from_db()
    assert first.writer_attempts == 1
    assert len(first.usage_reports) == 1
    assert first.usage_reports[0]["attempt_index"] == 1
    assert len(events) == 1
    assert events[0].org_id == str(user.organization_id)
    assert events[0].event_type == "harness_authoring"
    assert events[0].amount > 0
    expected_event_id = str(
        uuid5(
            uuid5(first.id, "source-generation-attempt:1"),
            "authoring:reviewed-append",
        )
    )
    assert events[0].event_id == expected_event_id

    # A failed writer attempt with no journal falls back to a billable event, and a retry bills a second attempt.
    source_processor.writer_spend = None
    source_processor.writer_model = "claude-sonnet-4-5"
    second = _import_reference(
        storage, source_processor, environment, user, workspace, "faq.txt"
    )
    writer_runs = {"count": 0}
    real_write = source_processor.write

    def flaky_write(owner, files, pin, cases, *, spend_out=None):
        writer_runs["count"] += 1
        if writer_runs["count"] == 1:
            if spend_out is not None:
                spend_out["executed"] = True
                spend_out["model"] = "claude-sonnet-4-5"
            raise HostedHarnessError(
                "source_writer_failed",
                "The ALK scenario writer could not prove the additions.",
                status_code=422,
            )
        return real_write(owner, files, pin, cases, spend_out=spend_out)

    monkeypatch.setattr(
        "simulate.services.harness_source_writer.author_additions", flaky_write
    )
    failed = harness_source_generation.process(second.id)
    assert (failed["state"], failed["error"]) == ("failed", "source_writer_failed")
    second.refresh_from_db()
    assert second.writer_attempts == 1
    assert len(second.usage_reports) == 1
    assert len(events) == 2
    assert events[1].org_id == str(user.organization_id)
    assert events[1].event_type == "harness_authoring"
    assert events[1].amount >= 1.0

    http = SimpleNamespace(
        user=user, organization=user.organization, workspace=workspace, headers={}
    )
    monkeypatch.setattr(harness_source_generation, "dispatch", lambda *a, **kw: True)
    retried = harness_source_generation.state_for_request(
        http, second.review_id, retry=True
    )
    assert retried["state"] == "queued"
    finished = harness_source_generation.process(second.id)
    assert finished["state"] == "completed", finished
    second.refresh_from_db()
    assert second.writer_attempts == 2
    assert len(second.usage_reports) == 2
    assert len(events) == 3
    assert events[2].event_id != events[1].event_id


def test_reseal_transient_failure_reuses_persisted_writer_output_on_retry(
    user, workspace, request, source_processor, monkeypatch
):
    from tfc.ee_loader import has_ee

    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-reseal-resume")
    source_processor.template = versions.suite_documents(
        drafts.edit_sides(environment)["suite"]
    )[0]
    source_processor.writer_verdicts = {
        "source:writer": {"relates": True, "consistent": True, "why": "proved"}
    }
    events = []
    if has_ee("ee.usage"):
        from ee.usage.schemas.events import CheckResult
        from ee.usage.services import emitter, metering
        from simulate.services import harness_usage

        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(
            metering, "check_usage", lambda *args, **kwargs: CheckResult(allowed=True)
        )
        monkeypatch.setattr(emitter, "emit", events.append)

    generation = _import_reference(
        storage, source_processor, environment, user, workspace, "guide.txt"
    )
    reseal_attempts = {"count": 0}

    def flaky_alk(payload):
        if payload["operation"] == "reseal_scenarios":
            reseal_attempts["count"] += 1
            if reseal_attempts["count"] == 1:
                source_processor.calls.append("reseal_scenarios")
                raise HostedHarnessError(
                    "source_processor_unavailable",
                    "Environment source processing is temporarily unavailable",
                    status_code=503,
                    retryable=True,
                )
        return source_processor(payload)

    monkeypatch.setattr(harness_sources, "execute_source_request", flaky_alk)
    seen_verdicts = []
    real_seal = harness_source_generation._seal

    def spy_seal(owner, environment_files, suite_files, **kwargs):
        seen_verdicts.append(kwargs.get("verdicts"))
        return real_seal(owner, environment_files, suite_files, **kwargs)

    monkeypatch.setattr(harness_source_generation, "_seal", spy_seal)

    with pytest.raises(HostedHarnessError) as outage:
        harness_source_generation.process(generation.id, retry_available=True)
    assert outage.value.code == "source_processor_unavailable"
    generation.refresh_from_db()
    assert generation.state == "queued"
    assert generation.writer_output is not None
    assert generation.writer_attempts == 1

    completed = harness_source_generation.process(generation.id, retry_available=False)
    assert completed["state"] == "completed", completed
    assert source_processor.calls.count("writer") == 1
    assert source_processor.calls.count("generate_scenarios") == 1
    assert source_processor.calls.count("reseal_scenarios") == 2
    assert len(seen_verdicts) == 2
    assert json.loads(seen_verdicts[1]) == source_processor.writer_verdicts
    generation.refresh_from_db()
    assert generation.writer_output is None
    assert generation.writer_attempts == 1
    if has_ee("ee.usage"):
        assert len(events) == 1


def test_manual_retry_cap_and_per_environment_generation_cap(
    queued_source_job,
    user,
    workspace,
    request,
    auth_client,
    source_processor,
    settings,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    settings.HARNESS_SOURCE_GENERATION_MAX_RETRIES = 2
    dispatch = mock.Mock()
    monkeypatch.setattr(harness_source_generation, "dispatch", dispatch)

    job = queued_source_job
    retry_url = (
        f"/simulate/api/harness-source-reviews/{job.review_id}/scenario-generation/"
    )
    for expected_retries in (1, 2):
        job.state = "failed"
        job.error = "source_generation_failed"
        job.save(update_fields=["state", "error"])
        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(retry_url, {}, format="json")
        assert response.status_code == 200, response.json()
        assert response.json()["state"] == "queued"
        job.refresh_from_db()
        assert job.manual_retries == expected_retries
    assert dispatch.call_count == 2

    job.state = "failed"
    job.error = "source_generation_failed"
    job.save(update_fields=["state", "error"])
    with django_capture_on_commit_callbacks(execute=True):
        capped = auth_client.post(retry_url, {}, format="json")
    assert capped.status_code == 429, capped.json()
    assert capped.json()["error"] == "source_generation_retry_limit_exceeded"
    job.refresh_from_db()
    assert job.state == "failed"
    assert job.manual_retries == 2
    assert dispatch.call_count == 2

    settings.HARNESS_SOURCE_MAX_GENERATIONS_PER_ENVIRONMENT = 2
    storage = request.getfixturevalue("_storage_fixture")
    environment = _sourced_environment(user, workspace, "source-env-gen-cap")
    source_processor.template = versions.suite_documents(
        drafts.edit_sides(environment)["suite"]
    )[0]
    first = _import_reference(
        storage, source_processor, environment, user, workspace, "guide-1.txt"
    )
    assert harness_source_generation.process(first.id)["state"] == "completed"
    second = _import_reference(
        storage, source_processor, environment, user, workspace, "guide-2.txt"
    )
    assert harness_source_generation.process(second.id)["state"] == "completed"

    _http, third_prepared, third_accept_args = _prepare_reference(
        storage, source_processor, environment, user, workspace, "guide-3.txt"
    )
    accept_url = (
        f"/simulate/api/harness-environments/{environment.id}/sources/imports/accept/"
    )
    refused = auth_client.post(accept_url, third_accept_args, format="json")
    assert refused.status_code == 429, refused.json()
    assert refused.json()["error"] == "source_generation_limit_exceeded"
    third_review = reviews.HarnessSourceReview.objects.get(
        pk=third_prepared["import_ref"]
    )
    assert third_review.state == "ready"
    assert (
        reviews.HarnessSourceScenarioGeneration.objects.filter(
            review__owner=environment
        ).count()
        == 2
    )

    # Evaluator-only imports remain allowed even at the per-environment generation cap.
    third_accept_args["review"]["reference_reviews"][0]["audience"]["tested_agent"] = (
        False
    )
    allowed = auth_client.post(accept_url, third_accept_args, format="json")
    assert allowed.status_code == 200, allowed.json()
    third_review.refresh_from_db()
    assert third_review.state == "accepted"
    assert (
        reviews.HarnessSourceScenarioGeneration.objects.filter(
            review__owner=environment
        ).count()
        == 2
    )


def test_source_reseal_accepts_with_state_stamp_and_rejects_stale_state(monkeypatch):
    agent_source = "a" * 64
    old_seal = "sha256:" + "1" * 64
    new_seal = "sha256:" + "2" * 64
    schema_digest = "sha256:" + "3" * 64
    pin = {
        "id": "snapshot-state",
        "digest": "sha256:" + "4" * 64,
        "schema_digest": schema_digest,
    }
    default_sealed = {
        assembly.SEALED_MANIFEST: json.dumps(
            {"digest": old_seal, "provenance": {"source_digest": agent_source}}
        ).encode(),
    }
    environment = {
        "contract.json": b'{"version": 1}',
        "state.json": b'{"seed": 1}',
        "reviewed-source.json": harness_sources._canonical(pin),
    }
    suite = {"scenarios/s1/scenario.json": b'{"scenario_key": "s1"}'}
    default_split = archives.SplitArchive(
        environment=environment, suite=suite, sealed=default_sealed
    )
    monkeypatch.setattr(drafts, "_default_authoring", lambda _owner: default_split)

    def _run_seal(stamp_for_tree):
        def _execute(payload):
            tree = archives.read_archive(
                base64.b64decode(payload["authoring_archive_base64"])
            )
            given = archives.split_authoring(tree)
            sealed = {
                assembly.SEALED_MANIFEST: json.dumps(
                    {
                        "digest": new_seal,
                        "provenance": {"source_digest": agent_source},
                        "metadata": {
                            "sealed_from": stamp_for_tree(tree),
                            "reviewed_source": pin,
                        },
                    }
                ).encode(),
                "environment-bundle/reviewed-source.json": harness_sources._canonical(
                    pin
                ),
            }
            output = archives.compose(given.environment, given.suite, sealed)
            return {
                "ok": True,
                "result": {
                    "authoring_archive_base64": base64.b64encode(
                        archives.pack_archive(output)
                    ).decode(),
                    "bundle_digest": new_seal,
                    "reviewed_source": pin,
                },
            }

        monkeypatch.setattr(harness_sources, "execute_source_request", _execute)
        return harness_source_generation._seal(
            SimpleNamespace(),
            environment,
            suite,
            snapshot={
                "data": {"snapshot_id": pin["id"], "snapshot_digest": pin["digest"]}
            },
            result={
                "snapshot_id": pin["id"],
                "snapshot_digest": pin["digest"],
                "source_task": "task",
            },
            schema_digest=schema_digest,
            generated_keys=["s1"],
            requested_count=1,
        )

    packed, digest = _run_seal(
        lambda tree: drafts.sealed_from(tree, inputs=drafts._RESEAL_INPUTS_WITH_STATE)
    )
    assert digest == new_seal
    assert b"state.json" in packed or "state.json" in archives.read_archive(packed)

    stale_stamp = drafts.sealed_from(
        {**environment, **suite, "state.json": b'{"seed": 2}'},
        inputs=drafts._RESEAL_INPUTS_WITH_STATE,
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        _run_seal(lambda _tree: stale_stamp)
    assert exc_info.value.code == "source_generation_unsealed"
