"""Editing or dropping scenarios keeps every file a later run, rerun or 'Add scenarios' needs."""

import gzip
import hashlib
import io
import json
import shlex
import tarfile
from types import SimpleNamespace

import pytest

from simulate.models import HostedHarnessJob, HostedHarnessStageOutput
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import (
    _AUTHORING_DOCUMENT_MAX_BYTES,
    _rewritten_authoring_archive,
    push_scenarios_into_live_sandbox,
)
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.tests.sandbox_reads import Oversized, answer_read
from simulate.tests.test_harness_provider import _v1_payload

NAMES = ("book_ride_airport", "cancel_active_ride", "explain_pin")


def _key(name):
    return name.replace("_", "-")


def _files(name, *, key=True, with_name=True):
    document = {"instruction": f"call about {name}", "tests": "t", "max_turns": 8}
    if with_name:
        document["name"] = name
    if key:
        document["scenario_key"] = _key(name)
    return {
        "scenario.json": json.dumps(document).encode(),
        "setup.py": b"def setup(world):\n    return None\n",
        "ready.py": b"def ready(world):\n    return True\n",
    }


def _bundle(root, names):
    entries, listed = {}, []
    for name in names:
        for file, data in _files(name).items():
            path = f"scenarios/{name}/{file}"
            entries[f"{root}/{path}"] = data
            listed.append(
                {
                    "path": path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                }
            )
    entries[f"{root}/manifest.json"] = json.dumps(
        {"schema_version": "futureagi.environment-bundle.v2", "files": listed}
    ).encode()
    return entries


def _archive(
    *, names=NAMES, folder=lambda name: name, bundles=True, prefix="", **flags
):
    entries = {"contract.json": b"{}"}
    entries["scenarios.json"] = json.dumps(
        [{"name": name, "tests": "t"} for name in names]
    ).encode()
    for name in names:
        for file, data in _files(name, **flags).items():
            entries[f"scenarios/{folder(name)}/{file}"] = data
    if bundles:
        entries.update(_bundle("environment-bundle", names))
        entries.update(_bundle("generic-harness/certified-bundle", names))
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, data in entries.items():
            member = tarfile.TarInfo(prefix + path)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return out.getvalue()


def _read(body):
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
        return {
            member.name.removeprefix("./"): tar.extractfile(member).read()
            for member in tar.getmembers()
            if member.isfile()
        }


def _suite(names=NAMES, **fields):
    return [
        {"name": name, "scenario_key": _key(name), **fields.get(name, {})}
        for name in names
    ]


def _sealed(files):
    return {
        path: data
        for path, data in files.items()
        if path.startswith(("environment-bundle/", "generic-harness/"))
    }


def test_dropping_one_scenario_keeps_the_others_and_leaves_the_sealed_bundles_intact():
    before = _read(_archive())
    after = _read(_rewritten_authoring_archive(_archive(), _suite(NAMES[:2])))

    assert not any(path.startswith("scenarios/explain_pin/") for path in after)
    for name in NAMES[:2]:
        for file in ("scenario.json", "setup.py", "ready.py"):
            assert f"scenarios/{name}/{file}" in after
    assert _sealed(after) == _sealed(before)
    assert [one["name"] for one in json.loads(after["scenarios.json"])] == list(
        NAMES[:2]
    )


def test_editing_a_scenario_changes_only_its_authoring_copy():
    suite = _suite(explain_pin={"background_noise": "street", "tests": "new"})
    before = _read(_archive())
    after = _read(_rewritten_authoring_archive(_archive(), suite))

    edited = json.loads(after["scenarios/explain_pin/scenario.json"])
    assert edited["background_noise"] == "street"
    assert edited["tests"] == "new"
    assert edited["scenario_key"] == "explain-pin"
    assert edited["instruction"] == "call about explain_pin"
    assert (
        after["scenarios/explain_pin/ready.py"]
        == before["scenarios/explain_pin/ready.py"]
    )
    assert _sealed(after) == _sealed(before)


def test_edit_and_drop_then_a_second_amend_keep_every_remaining_file():
    once = _rewritten_authoring_archive(
        _archive(),
        _suite(NAMES[:2], cancel_active_ride={"background_noise": "office"}),
    )
    twice = _read(
        _rewritten_authoring_archive(
            once, _suite(NAMES[:2], book_ride_airport={"max_turns": 4})
        )
    )

    assert (
        json.loads(twice["scenarios/cancel_active_ride/scenario.json"])[
            "background_noise"
        ]
        == "office"
    )
    assert (
        json.loads(twice["scenarios/book_ride_airport/scenario.json"])["max_turns"] == 4
    )
    assert "scenarios/cancel_active_ride/setup.py" in twice
    assert _sealed(twice) == _sealed(_read(_archive()))


def test_every_file_a_bundle_manifest_lists_is_still_in_the_archive():
    after = _read(_rewritten_authoring_archive(_archive(), _suite(NAMES[:1])))

    for root in ("environment-bundle", "generic-harness/certified-bundle"):
        listed = json.loads(after[f"{root}/manifest.json"])["files"]
        assert all(f"{root}/{record['path']}" in after for record in listed)


@pytest.mark.parametrize(
    "shape",
    [
        {"bundles": False},
        {"folder": _key},
        {"with_name": False},
        {"prefix": "./"},
    ],
    ids=[
        "older-without-bundles",
        "folders-named-by-key",
        "no-name-in-document",
        "dot-slash",
    ],
)
def test_older_archive_shapes_keep_their_folders(shape):
    folder = shape.get("folder", lambda name: name)
    after = _read(_rewritten_authoring_archive(_archive(**shape), _suite(NAMES[1:])))

    assert not any(path.startswith(f"scenarios/{folder(NAMES[0])}/") for path in after)
    for name in NAMES[1:]:
        assert f"scenarios/{folder(name)}/ready.py" in after


def test_a_suite_only_archive_is_rewritten_without_touching_folders():
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        data = json.dumps([{"name": name} for name in NAMES]).encode()
        member = tarfile.TarInfo("scenarios.json")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    after = _read(_rewritten_authoring_archive(out.getvalue(), _suite(NAMES[:1])))

    assert [one["name"] for one in json.loads(after["scenarios.json"])] == [NAMES[0]]


def test_a_folder_without_a_scenario_document_is_kept():
    body = _archive(names=NAMES[:1])
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
        members = [(m, tar.extractfile(m).read()) for m in tar.getmembers()]
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for member, data in members:
            tar.addfile(member, io.BytesIO(data))
        stray = tarfile.TarInfo("scenarios/notes/readme.txt")
        stray.size = 2
        tar.addfile(stray, io.BytesIO(b"hi"))

    after = _read(_rewritten_authoring_archive(out.getvalue(), _suite(NAMES[:1])))

    assert "scenarios/notes/readme.txt" in after


def test_a_rewrite_that_would_lose_a_kept_scenario_is_refused():
    suite = _suite() + [{"name": "never_written", "scenario_key": "never-written"}]

    assert _rewritten_authoring_archive(_archive(), suite) is None


class _Result:
    def __init__(self, result="", exit_code=0):
        self.result, self.exit_code = result, exit_code


class _Sandbox:
    def __init__(self, folders, entries=None):
        self.folders = {
            name: json.loads(_files(name)["scenario.json"]) for name in folders
        }
        self.folders.update(entries or {})
        self.removed, self.uploaded = [], {}
        self.process, self.fs = self, self

    def exec(self, command, timeout=None):
        if command.startswith("ls "):
            return _Result("\n".join(self.folders))
        files = {
            f"/work/authoring/scenarios/{name}/scenario.json": doc
            for name, doc in self.folders.items()
        }
        body_cmd = (
            command.partition("; ")[2] if command.startswith("PATH=") else command
        )
        if body_cmd.startswith("test -f "):
            # An entry given as a result answers its read with that exec result.
            own = files.get(shlex.split(body_cmd)[2])
            if isinstance(own, _Result):
                return own
        if (answer := answer_read(files, command)) is not None:
            return answer
        assert command.startswith("rm -rf ")
        folder = command.split("/work/authoring/scenarios/")[1].split("/")[0].strip("'")
        self.removed.append(folder)
        return _Result()

    def upload_file(self, data, path):
        self.uploaded[path] = json.loads(data)


def _push_live(user, workspace, monkeypatch, sandbox, suite):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=3),
        idempotency_key="live-amend",
        workspace=workspace,
    )
    register_attempt(environment.id, endpoint_base_url="https://harness.example.test")
    environment.refresh_from_db()

    class _Client:
        def get(self, ref, request_timeout=None):
            return sandbox

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedHarnessGateway.__init__",
        lambda self: setattr(self, "client", _Client()),
    )
    from simulate.models import HostedHarnessAttempt

    HostedHarnessAttempt.no_workspace_objects.filter(job=environment).update(
        provider_ref="sandbox-1"
    )
    return push_scenarios_into_live_sandbox(environment, suite)


@pytest.mark.django_db
def test_live_sandbox_keeps_the_folders_of_scenarios_still_in_the_suite(
    user, workspace, monkeypatch
):
    sandbox = _Sandbox(NAMES)

    delivered = _push_live(
        user,
        workspace,
        monkeypatch,
        sandbox,
        _suite(NAMES[:2], cancel_active_ride={"background_noise": "street"}),
    )

    assert delivered is True
    assert sandbox.removed == ["explain_pin"]
    edited = sandbox.uploaded[
        "/work/authoring/scenarios/cancel_active_ride/scenario.json"
    ]
    assert edited["background_noise"] == "street"
    assert edited["scenario_key"] == "cancel-active-ride"


@pytest.mark.parametrize(
    "entry",
    [
        {"airport_draft": Oversized(_AUTHORING_DOCUMENT_MAX_BYTES + 1)},
        # A plain file listed among the folders: its probe reports unknown (exit 2).
        {"README.md": _Result(exit_code=2)},
        {"airport_draft": _Result("no byte count")},
    ],
    ids=["too-large", "plain-file-entry", "unreadable"],
)
@pytest.mark.django_db
def test_a_scenario_file_it_cannot_read_is_kept_and_the_push_goes_on(
    user, workspace, monkeypatch, entry
):
    sandbox = _Sandbox(NAMES, entry)
    suite = _suite(NAMES[:2], cancel_active_ride={"background_noise": "street"})

    delivered = _push_live(user, workspace, monkeypatch, sandbox, suite)

    assert delivered is True
    # The entry sorts first, so every folder after it is still pruned and edited.
    assert sandbox.removed == ["explain_pin"]
    edited = sandbox.uploaded[
        "/work/authoring/scenarios/cancel_active_ride/scenario.json"
    ]
    assert edited["background_noise"] == "street"
    assert sandbox.uploaded["/work/authoring/scenarios.json"] == suite


@pytest.mark.django_db
def test_a_sandbox_gone_mid_push_delivers_nothing(user, workspace, monkeypatch):
    sandbox = _Sandbox(NAMES, {"airport_draft": SandboxNotFoundError("gone")})

    delivered = _push_live(user, workspace, monkeypatch, sandbox, _suite(NAMES[:2]))

    assert delivered is False
    assert sandbox.uploaded == {}


@pytest.mark.django_db
def test_a_selected_run_carries_the_current_edits_of_its_scenarios(user, workspace):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=2),
        idempotency_key="edited-environment",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Edited suite",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": _key(name),
                    "name": name,
                    "role": "customer",
                    "situation": "s",
                    "outcome": "o",
                    "persona": {"name": name},
                }
                for name in NAMES[:2]
            ],
        },
    )
    environment.refresh_from_db()
    HostedHarnessStageOutput.no_workspace_objects.create(
        job=environment,
        title="Scenarios",
        summary="2 pre-authored scenarios",
        kind="scenarios",
        data=[
            {
                "name": NAMES[0],
                "background_noise": "street",
                "persona": {"accent": "Indian", "name": "kept out"},
                "instruction": "not editable",
            },
            {"name": NAMES[1], "tests": "t"},
        ],
    )
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": "harness/environments/edited.tar.gz",
    }
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=[_key(NAMES[0])],
        trials=1,
        idempotency_key="edited-run",
    )

    edits = run.payload["metadata"]["scenario_edits"]
    assert edits == {
        _key(NAMES[0]): {"background_noise": "street", "persona": {"accent": "Indian"}}
    }


def _run_environment(user, workspace, key):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=2),
        idempotency_key=key,
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Suite",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": _key(name),
                    "name": name,
                    "role": "customer",
                    "situation": "s",
                    "outcome": "o",
                    "persona": {"name": name},
                }
                for name in NAMES[:2]
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": (
            f"harness-authoring/{environment.organization_id}/{environment.id}/"
            f"{key}.tar.gz"
        ),
    }
    environment.payload = payload
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    return environment


@pytest.mark.django_db
def test_dropping_a_scenario_that_has_run_keeps_its_row_for_the_history(
    user, workspace
):
    from simulate.models import HostedHarnessExecution, HostedHarnessScenario
    from simulate.services.harness_scenarios import index_scenarios

    environment = _run_environment(user, workspace, "dropped-after-run")
    create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[1])], trials=1, idempotency_key="ran"
    )

    index_scenarios(environment, [{"name": NAMES[0]}], prune=True)

    # The historical row remains for the old Run, but it is hidden from the active suite
    # and cannot be selected for another Run.
    visible = HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    assert list(visible.values_list("scenario_key", flat=True)) == [_key(NAMES[0])]
    historical = HostedHarnessScenario.all_objects.get(
        job=environment, scenario_key=_key(NAMES[1])
    )
    assert historical.deleted is True
    assert HostedHarnessExecution.no_workspace_objects.filter(
        source_scenario=historical
    ).exists()
    with pytest.raises(HostedHarnessError) as error:
        create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[1])],
            trials=1,
            idempotency_key="dropped-again",
        )
    assert error.value.code == "scenario_selection_unknown"

    index_scenarios(environment, [{"name": NAMES[0]}, {"name": NAMES[1]}], prune=True)

    assert sorted(
        HostedHarnessScenario.no_workspace_objects.filter(job=environment).values_list(
            "scenario_key", flat=True
        )
    ) == sorted(_key(name) for name in NAMES[:2])
    assert HostedHarnessScenario.all_objects.filter(job=environment).count() == 2


@pytest.fixture
def storage(monkeypatch):
    from simulate.tests.test_hosted_harness_conversation import _Storage
    from tfc.utils import storage_client

    fake = _Storage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


@pytest.mark.django_db
def test_an_unversioned_amend_writes_a_new_object_and_keeps_a_pending_extend(
    user, workspace, storage, settings
):
    from simulate.services.harness_versioning import archives
    from simulate.services.hosted_harness_gateway import (
        authoring_content_digest,
        rewrite_authoring_scenarios,
    )

    settings.HARNESS_VERSIONING_ENABLED = False
    environment = _run_environment(user, workspace, "amend-unversioned")
    old_key = environment.payload["metadata"]["authoring_object_key"]
    original = _archive()
    storage.objects[old_key] = original
    payload = dict(environment.payload)
    payload["metadata"] = {
        **payload["metadata"],
        "authoring_mode": "extend",
        "scenario_extend": {"count": 1},
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )

    returned = rewrite_authoring_scenarios(
        environment, _suite(explain_pin={"background_noise": "street"})
    )

    environment.refresh_from_db()
    metadata = environment.payload["metadata"]
    new_key = metadata["authoring_object_key"]
    assert storage.objects[old_key] == original
    assert returned == new_key != old_key
    rewritten = storage.objects[new_key]
    assert new_key == archives.pair_key(
        environment.organization_id, environment.id, rewritten
    )
    assert metadata["authoring_revision"] == authoring_content_digest(rewritten)
    assert metadata["authoring_mode"] == "extend"
    assert metadata["scenario_extend"] == {"count": 1}
    assert environment.environment_version_id is None

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=[_key(NAMES[0])],
        trials=1,
        idempotency_key="after-amend",
    )

    assert run.payload["metadata"]["authoring_object_key"] == new_key


def test_the_index_only_keys_are_the_ones_alk_adds_to_an_index_entry():
    """Pinned to what ALK's write_index emits beyond a case's own fields, so a new index key cannot slip into a case's
    file or the change review unnoticed."""
    from pathlib import Path

    from simulate.services.harness_versioning.hashing import INDEX_ONLY_FIELDS

    fixture = Path(__file__).parent / "fixtures" / "alk_suite_index_only_keys.json"
    emitted = json.loads(fixture.read_text(encoding="utf-8"))["index_only"]

    assert INDEX_ONLY_FIELDS == frozenset(emitted)


def test_an_amend_writes_only_the_cases_own_fields_into_its_file():
    """The edit is the case's suite index entry: its bookkeeping stays in the index, and a file that took it from an
    earlier rewrite is written back without it."""
    entry = {"tests": "new", "steps": 2, "folder": "scenarios/explain_pin"}
    polluted = {
        "instruction": "call",
        "steps": 3,
        "folder": "scenarios/book_ride_airport",
    }
    archive = _read(_archive())
    archive["scenarios/book_ride_airport/scenario.json"] = json.dumps(
        {**json.loads(archive["scenarios/book_ride_airport/scenario.json"]), **polluted}
    ).encode()
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, data in archive.items():
            member = tarfile.TarInfo(path)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))

    after = _read(
        _rewritten_authoring_archive(
            out.getvalue(),
            _suite(explain_pin=entry, book_ride_airport={"tests": "also new"}),
        )
    )

    for name in ("explain_pin", "book_ride_airport"):
        written = json.loads(after[f"scenarios/{name}/scenario.json"])
        assert not {"folder", "steps"} & set(written), (name, written)
    assert json.loads(after["scenarios/explain_pin/scenario.json"])["tests"] == "new"
    index = {one["name"]: one for one in json.loads(after["scenarios.json"])}
    assert (index["explain_pin"]["steps"], index["explain_pin"]["folder"]) == (
        2,
        "scenarios/explain_pin",
    )


def _clock_at(monkeypatch, seconds):
    """Freeze the clock gzip stamps a header with when it is given no mtime."""
    monkeypatch.setattr(gzip, "time", SimpleNamespace(time=lambda: seconds))


def test_a_rewrite_gives_the_same_bytes_and_key_whenever_it_is_written(monkeypatch):
    from simulate.services.harness_versioning import archives

    body = _archive()
    suite = _suite(explain_pin={"background_noise": "street"})

    _clock_at(monkeypatch, 1_700_000_000.0)
    first = _rewritten_authoring_archive(body, suite)
    _clock_at(monkeypatch, 1_700_000_002.0)
    second = _rewritten_authoring_archive(body, suite)

    first_key = archives.pair_key("org", "job", first)
    assert first == second
    assert first_key == archives.pair_key("org", "job", second)


def test_a_rewrite_writes_the_same_index_whatever_order_the_suite_keys_are_in():
    entry = {"name": NAMES[0], "scenario_key": _key(NAMES[0]), "tests": "t"}
    reordered = dict(reversed(list(entry.items())))
    rest = _suite(NAMES[1:])

    once = _rewritten_authoring_archive(_archive(), [entry, *rest])
    again = _rewritten_authoring_archive(_archive(), [reordered, *rest])

    assert once == again


def test_rewrite_is_identical_for_reordered_new_case_fields():
    body = _archive()
    source = {"kind": "file", "ref": "rules.txt", "quote": "Hold the line"}
    fields = {"background_noise": "street", "keywords": ["pin"], "sources": [source]}
    reordered = {
        "sources": [dict(reversed(list(source.items())))],
        "keywords": ["pin"],
        "background_noise": "street",
    }

    once = _rewritten_authoring_archive(body, _suite(explain_pin=fields))
    again = _rewritten_authoring_archive(body, _suite(explain_pin=reordered))

    path = "scenarios/explain_pin/scenario.json"
    original = json.loads(_read(body)[path])
    in_order = {key: source[key] for key in sorted(source)}
    expected = json.dumps(
        {**original, **fields, "sources": [in_order]}, indent=2
    ).encode()
    assert _read(once)[path] == _read(again)[path] == expected
    assert once == again


def _unpinned(environment):
    """The pre-versioning shape: no version pair, so a new Run is not pinned and its
    replay is decided by the stored request digest, not by _replayed_run."""
    from simulate.services.hosted_harness import resolve_run_pins

    environment.environment_version_id = None
    environment.suite_version_id = None
    environment.save(update_fields=["environment_version_id", "suite_version_id"])
    environment.refresh_from_db()
    assert resolve_run_pins(environment) is None


@pytest.mark.django_db
def test_an_unversioned_run_replays_its_key_after_the_archive_is_rewritten(
    user, workspace, storage, settings
):
    from simulate.services.hosted_harness_gateway import rewrite_authoring_scenarios

    settings.HARNESS_VERSIONING_ENABLED = False
    environment = _run_environment(user, workspace, "replay-after-amend")
    _unpinned(environment)
    old_key = environment.payload["metadata"]["authoring_object_key"]
    storage.objects[old_key] = _archive()

    run, created = create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="K"
    )
    again, replayed = create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="K"
    )
    assert (created, again.id, replayed) == (True, run.id, False)

    rewrite_authoring_scenarios(
        environment, _suite(explain_pin={"background_noise": "street"})
    )
    environment.refresh_from_db()
    assert environment.payload["metadata"]["authoring_object_key"] != old_key
    assert run.payload["metadata"]["authoring_object_key"] == old_key

    after, created_after = create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="K"
    )

    runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
    assert (after.id, created_after) == (run.id, False)
    assert runs.count() == 1


@pytest.mark.django_db
def test_an_unversioned_run_key_reused_for_other_trials_is_still_refused(
    user, workspace, storage, settings
):
    settings.HARNESS_VERSIONING_ENABLED = False
    environment = _run_environment(user, workspace, "reused-key")
    _unpinned(environment)
    create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="K"
    )

    with pytest.raises(HostedHarnessError) as caught:
        create_selected_harness_run(
            environment, scenario_keys=[_key(NAMES[0])], trials=2, idempotency_key="K"
        )

    assert (caught.value.code, caught.value.status_code) == (
        "idempotency_conflict",
        409,
    )


@pytest.mark.django_db
def test_a_run_stored_with_its_payload_digest_still_replays(
    user, workspace, storage, settings, monkeypatch
):
    """A Run created before its digest was of the client request keeps replaying."""
    from simulate.services import hosted_harness

    settings.HARNESS_VERSIONING_ENABLED = False
    environment = _run_environment(user, workspace, "payload-digest")
    _unpinned(environment)
    original = hosted_harness.create_hosted_job

    def keyed_by_payload(organization, payload, **kwargs):
        # As a Run stored before caller-intent replay: no run_request in its metadata,
        # and its digest is the payload's.
        kwargs.pop("request_digest", None)
        legacy = json.loads(json.dumps(payload))
        (legacy.get("metadata") or {}).pop("run_request", None)
        return original(organization, legacy, **kwargs)

    monkeypatch.setattr(hosted_harness, "create_hosted_job", keyed_by_payload)
    run, _ = create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="K"
    )
    monkeypatch.setattr(hosted_harness, "create_hosted_job", original)

    again, created = create_selected_harness_run(
        environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="K"
    )

    assert (again.id, created) == (run.id, False)
