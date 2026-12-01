"""The script that fills the fingerprint of uploads stored before they were hashed."""

import base64
import errno
import gzip
import io
import tarfile
import tempfile
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from minio.error import S3Error, ServerError
from urllib3.exceptions import ProtocolError

from accounts.models.organization import Organization
from simulate.management.commands import fill_upload_fingerprints as command
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessNudge,
)
from simulate.services import source_fingerprint
from simulate.services.agent_versions import credentials_version
from simulate.services.hosted_harness_gateway import (
    _source_object_key,
    stored_upload_fingerprint,
)
from simulate.tests.test_upload_fingerprint import (
    AGENT,
    KIT_FILES,
    KIT_FINGERPRINT,
    OTHER,
    _Body,
    _fingerprint_of,
    _runtime,
    _upload,
    _Uploads,
    _version,
)
from tfc.utils import storage_client

pytestmark = pytest.mark.django_db

Status = HarnessAgentVersionRuntime.PreflightStatus


# The archive the code before fingerprints stored (dev 5ed0640ef5, its own
# ``store_source_archive``) of these files, arriving in this order. Never remade.
BEFORE_FILES = {
    "z.py": b"print('z')\n",
    "run.sh": b"#!/bin/sh\necho hi\n",
    "a/b.py": b"x",
    "a.py": b"y",
    "a-b/c.py": b"z",
    ".git/config": b"g",
    "node_modules/x.js": b"n",
    "._a.py": b"\x00\x05\x16\x07rest",
    "é.txt": b"u",
}
BEFORE = base64.b64decode(
    "H4sIAAAAAAAC/+3ZTU6DQBiAYTbGpAdwXeOiupD5KdCV0aVLb9BQOhaMQsNAQnsjz+HFpGqiaTUm"
    "TZhqeJ8NhJCwIC/fZLBFXSZGrP3lyuuKbEVB8HZsbR+lVOPP88111d6vvaH0HKhtFZft471+WpZZ"
    "Xp2P1qOLgYf+se/9l3Xu27TD/idh+HP/Wm/3H0j6d+LsVMyyXNh0YJK0GKYZn4E+9h+LWXcrgF/n"
    "v1Tb/etgQv8uNCRA/23/B13/7/YvdUT/LqxIgP7b/i9nIunqG7BH/0HE/HdiTQL0b4S/yCqRFPl9"
    "tvgL/SsdhfTvwoIE6N+IvJib6VMxrx+NFY3/YA/bvw4V638nchKg/3b+T+MD7v8pubv/N6Z/J45O"
    "jktjK0roJ1/44uYubm5NPDdld/1/0/2X/3/RTv+q7b+h/85pPVzGVXr1MQdenv2qqfgH2Lf5f715"
    "7V09Y4/9PxUy/52oSQAAAAAAAAAAAAAAAAAAAOBfeQV4j3G4AFAAAA=="
)


class _Found(_Body):
    headers: dict[str, str] = {}


class _Stored(_Uploads):
    """Storage that answers a read with the object's own metadata, and counts reads."""

    def __init__(self):
        super().__init__()
        self.reads = []
        self.on_read = None
        self.declared = {}
        self.body = _Found

    def get_object(self, bucket, object_name):
        self.reads.append(object_name)
        if self.on_read is not None:
            self.on_read(object_name)
        body = super().get_object(bucket, object_name)
        found = self.body(body.read())
        found.headers = {
            f"X-Amz-Meta-{name.title()}": value
            for name, value in self.metadata.get(object_name, {}).items()
        } | {
            "Content-Length": str(
                self.declared.get(object_name, len(self.objects[object_name]))
            )
        }
        return found


@pytest.fixture(autouse=True)
def uploads(monkeypatch):
    fake = _Stored()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


@pytest.fixture(autouse=True)
def temporary(monkeypatch, tmp_path):
    """The temporary folder the script works in, empty."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def other_organization(db):
    return Organization.objects.create(name="another")


def _packed(members):
    """A tar.gz of ``(name, data)`` pairs, in the order given, as uploads were packed
    before they were hashed."""
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(f"source/{name}")
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return body.getvalue()


def _special(**fields):
    """A tar.gz of one good file and one member made of ``fields``."""
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as tar:
        good = tarfile.TarInfo("source/agent.py")
        tar.addfile(good, io.BytesIO(b""))
        odd = tarfile.TarInfo("source/odd")
        for name, value in fields.items():
            setattr(odd, name, value)
        tar.addfile(odd)
    return body.getvalue()


def _header(kind=b"0", size=b"%011o\0" % 0):
    """One tar header as bytes, with any kind and any size field."""
    block = bytearray(tarfile.TarInfo("source/agent.py").tobuf(tarfile.GNU_FORMAT))
    block[124:136], block[156:157], block[148:156] = size, kind, b" " * 8
    block[148:156] = b"%06o\0 " % sum(block)
    return bytes(block)


def _put(uploads, organization_id, body, **metadata):
    source_id = str(uuid.uuid4())
    key = _source_object_key(organization_id, source_id)
    uploads.objects[key] = body
    uploads.metadata[key] = metadata
    return source_id


def _old(agent, uploads, body=None, **changes):
    """A version of an upload stored before fingerprints."""
    source_id = _put(
        uploads, agent.organization_id, body or _packed(AGENT.items()), **changes
    )
    return _version(agent, source_id)


def _on(version):
    return _runtime(version).source_fingerprint


def _by_id(rows) -> dict[uuid.UUID, dict[str, Any]]:
    return {row["id"]: dict(row) for row in rows.values()}


def _run(*args):
    out = io.StringIO()
    call_command("fill_upload_fingerprints", *args, stdout=out)
    return out.getvalue()


def _count(text, name):
    """The last number printed for ``name``."""
    found = [
        line.split(":", 1)[1].strip()
        for line in text.splitlines()
        if line.startswith(f"{name}:")
    ]
    assert found, f"{name} not printed in {text!r}"
    return int(found[-1])


class TestTheValue:
    @pytest.mark.parametrize("turned", [False, True], ids=["sorted", "reversed"])
    def test_an_upload_packed_as_it_arrived_gets_the_kits(self, agent, uploads, turned):
        members = list(KIT_FILES.items())
        version = _old(
            agent, uploads, _packed(reversed(members) if turned else members)
        )
        assert _on(version) is None

        _run("--apply")

        assert _on(version) == KIT_FINGERPRINT

    def test_an_upload_from_before_gets_what_its_files_are_stored_with_now(
        self, agent, uploads
    ):
        with tarfile.open(fileobj=io.BytesIO(BEFORE)) as tar:
            names = tar.getnames()
        assert names == [f"source/{name}" for name in BEFORE_FILES]
        version = _old(agent, uploads, BEFORE)
        now = stored_upload_fingerprint(
            agent.organization_id, _upload(agent.organization, BEFORE_FILES)
        )

        _run("--apply")

        assert now is not None
        assert _on(version) == now

    @pytest.mark.parametrize(
        ("stored", "unpacked"),
        [
            ("a//b.py", "a/b.py"),
            ("./a/b.py", "a/b.py"),
            ("a/./b.py", "a/b.py"),
            (" a/b.py", " a/b.py"),
            ("a\\b.py", "a\\b.py"),
        ],
    )
    def test_an_old_name_is_read_as_it_unpacks(self, agent, uploads, stored, unpacked):
        version = _old(agent, uploads, _packed([(stored, b"1"), ("z.py", b"2")]))

        _run("--apply")

        digest = source_fingerprint.SourceFingerprint()
        for name, data in sorted(
            [(unpacked, b"1"), ("z.py", b"2")],
            key=lambda one: source_fingerprint.path_order(one[0]),
        ):
            digest.add(name, data)
        assert _on(version) == digest.hexdigest()

    def test_an_upload_stored_with_the_same_value_gets_it(self, agent, uploads):
        version = _old(
            agent,
            uploads,
            _packed(AGENT.items()),
            **{"source-fingerprint": _fingerprint_of(AGENT)},
        )
        HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
            source_fingerprint=None
        )

        _run("--apply")

        assert _on(version) == _fingerprint_of(AGENT)


class TestLeftEmpty:
    def _left(self, version, reason, *args):
        text = _run("--apply", *args)
        assert _on(version) is None
        assert _count(text, reason) == 1
        assert _count(text, "versions filled") == 0

    def test_an_upload_that_is_gone(self, agent, uploads):
        version = _old(agent, uploads)
        uploads.objects.clear()
        self._left(version, "gone")

    @pytest.mark.parametrize(
        "body",
        [
            b"not a gzip",
            _packed(AGENT.items())[:-12],
            gzip.compress(b"not a tar" * 200),
            gzip.compress(gzip.decompress(_packed(OTHER.items()))[:514]),
            b"",
            BEFORE[:40] + b"\xff" * 40 + BEFORE[80:],
        ],
        ids=["no_gzip", "cut_gzip", "no_tar", "cut_tar", "empty", "bad_data"],
    )
    def test_an_archive_that_is_broken(self, agent, uploads, body):
        version = _version(agent, _put(uploads, agent.organization_id, body))
        self._left(version, "broken")

    @pytest.mark.parametrize(
        "header",
        [{"GNU.sparse.map": "x,y"}, {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}],
        ids=["map", "block"],
    )
    def test_a_header_that_makes_no_sense_stops_only_its_own_upload(
        self, agent, uploads, header
    ):
        version = _old(agent, uploads, _special(pax_headers=header))
        other = _old(agent, uploads, _packed(OTHER.items()))

        text = _run("--apply")

        assert _on(version) is None
        assert _count(text, "broken") == 1
        assert _on(other) == _fingerprint_of(OTHER)

    @pytest.mark.parametrize(
        "blocks",
        [
            [_header(size=b"\x80" + b"\xff" * 11)],
            [_header(b"L", b"\x80" + b"\0" * 3 + b"\x7f" + b"\xff" * 7)],
            [_header(b"x", b"\x80" + b"\0" * 3 + b"\x7f" + b"\xff" * 7)],
            [_header(b"L", b"\x80" + (1 << 50).to_bytes(11, "big"))],
            [_header(b"L", b"%011o\0" % 2), b"a\0".ljust(512, b"\0")] * 3000,
        ],
        ids=["size", "name_size", "header_size", "name_memory", "chain"],
    )
    def test_a_hostile_header_stops_only_its_own_upload(self, agent, uploads, blocks):
        body = gzip.compress(b"".join([*blocks, _header(), b"\0" * 10_240]))
        version = _version(agent, _put(uploads, agent.organization_id, body))
        other = _old(agent, uploads, _packed(OTHER.items()))

        text = _run("--apply")

        assert _on(version) is None
        assert _count(text, "broken") == 1
        assert _on(other) == _fingerprint_of(OTHER)

    @pytest.mark.parametrize(
        "end",
        [b"", b"\0" * 512, b"not a header".ljust(512, b"!") + b"\0" * 10_240],
        ids=["no_end", "half_an_end", "a_bad_header"],
    )
    def test_an_archive_that_stops_before_its_end_is_broken(self, agent, uploads, end):
        body = gzip.compress(_header() + end)
        version = _version(agent, _put(uploads, agent.organization_id, body))
        self._left(version, "broken")

    def test_a_header_for_every_file_is_not_one_of_ours(self, agent, uploads):
        body = io.BytesIO()
        with tarfile.open(
            fileobj=body, mode="w:gz", pax_headers={"comment": "all"}
        ) as tar:
            tar.addfile(tarfile.TarInfo("source/agent.py"), io.BytesIO(b""))
        version = _old(agent, uploads, body.getvalue())
        self._left(version, "cannot be hashed")

    @pytest.mark.parametrize(
        "members",
        [
            [("a.py", b"1"), ("a.py", b"2")],
            [("a//b", b"1"), ("a/b", b"2")],
            [("a", b"1"), ("a/b", b"2")],
            [("../a", b"1")],
            [("a/..", b"1")],
            [("a/", b"1")],
            [("é" * 70 + "/", b"1")],
            [("a/.", b"1")],
            [("bad\udc80.py", b"1")],
            [("é" * 70 + "\0.py", b"1")],
        ],
        ids=[
            "twice",
            "twice_unpacked",
            "file_and_folder",
            "above",
            "ends_above",
            "folder_name",
            "long_folder_name",
            "names_a_folder",
            "not_text",
            "ends_early",
        ],
    )
    def test_names_that_do_not_unpack_as_these_files(self, agent, uploads, members):
        version = _old(agent, uploads, _packed(members))
        self._left(version, "cannot be hashed")

    @pytest.mark.parametrize(
        "fields",
        [
            {"type": tarfile.SYMTYPE, "linkname": "agent.py"},
            {"type": tarfile.LNKTYPE, "linkname": "source/agent.py"},
            {"type": tarfile.FIFOTYPE},
            {"type": tarfile.CHRTYPE},
            {"type": tarfile.DIRTYPE},
            {"pax_headers": {"GNU.sparse.map": "0,0", "GNU.sparse.size": "99"}},
            {"name": "elsewhere/agent.py"},
            {"name": "/etc/agent.py"},
        ],
        ids=[
            "symlink",
            "hard_link",
            "fifo",
            "device",
            "folder",
            "sparse",
            "outside",
            "absolute",
        ],
    )
    def test_members_an_upload_never_holds(self, agent, uploads, fields):
        version = _old(agent, uploads, _special(**fields))
        self._left(version, "cannot be hashed")

    def test_an_archive_that_unpacks_to_too_much(
        self, agent, uploads, monkeypatch, temporary
    ):
        # A tar is whole 10 KiB records: this one is a single record.
        version = _old(agent, uploads)
        monkeypatch.setattr(command, "UNPACKED_MAX", 10_239)
        self._left(version, "too large")
        monkeypatch.setattr(command, "UNPACKED_MAX", 10_240)
        _run("--apply")
        assert _on(version) == _fingerprint_of(AGENT)

    def test_what_is_unpacked_is_counted_not_what_the_headers_say(
        self, agent, uploads, monkeypatch
    ):
        body = gzip.compress(
            gzip.decompress(_packed(AGENT.items())) + b"\0" * 2_000_000
        )
        version = _old(agent, uploads, body)
        wrote = []
        real = source_fingerprint.unpack

        def counting(packed, room, limit):
            try:
                return real(packed, room, limit)
            finally:
                wrote.append(room.tell())

        monkeypatch.setattr(command, "unpack", counting)
        monkeypatch.setattr(command, "UNPACKED_MAX", 50_000)
        self._left(version, "too large")
        assert wrote and max(wrote) <= 50_000

    def test_an_archive_packed_larger_than_an_upload_may_be(
        self, agent, uploads, monkeypatch
    ):
        version = _old(agent, uploads)
        size = len(_packed(AGENT.items()))
        monkeypatch.setattr(command, "packed_max", lambda: size - 1)
        self._left(version, "too large")

    def test_an_archive_of_too_many_files(self, agent, uploads, monkeypatch):
        version = _old(agent, uploads, _packed([("a", b""), ("b", b""), ("c", b"")]))
        monkeypatch.setattr(source_fingerprint, "MAX_MEMBERS", 2)
        self._left(version, "too large")
        monkeypatch.setattr(source_fingerprint, "MAX_MEMBERS", 3)
        _run("--apply")
        assert _on(version) is not None

    def test_an_upload_stored_with_another_value(self, agent, uploads):
        version = _old(agent, uploads)
        key = next(iter(uploads.objects))
        uploads.metadata[key] = {"source-fingerprint": KIT_FINGERPRINT}
        self._left(version, "disagrees")

    @pytest.mark.parametrize("value", ["", "64ca", "sha256:" + KIT_FINGERPRINT])
    def test_a_stored_value_that_is_not_one_does_not_count(self, agent, uploads, value):
        version = _old(agent, uploads, **{"source-fingerprint": value})

        _run("--apply")

        assert _on(version) == _fingerprint_of(AGENT)

    @pytest.mark.parametrize(
        "source", [{}, {"archive_artifact_id": ""}, {"archive_artifact_id": "../x"}]
    )
    def test_a_version_that_names_no_upload(self, agent, uploads, source):
        version = _old(agent, uploads)
        HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
            source=source
        )

        text = _run("--apply")

        assert _on(version) is None
        assert _count(text, "versions that name no upload") == 1
        assert uploads.reads == []


class TestStorageOutOfReach:
    @pytest.mark.parametrize(
        "error",
        [
            S3Error(Mock(), "SlowDown", "busy", "r", "q", "h"),
            S3Error(Mock(), "AccessDenied", "no", "r", "q", "h"),
            ServerError("down", 503),
            ProtocolError("reset"),
        ],
        ids=["busy", "denied", "server", "reset"],
    )
    def test_it_is_not_gone_and_the_run_fails(self, agent, uploads, error):
        version = _old(agent, uploads)
        uploads.down = error
        out = io.StringIO()

        with pytest.raises(CommandError, match="run it again"):
            call_command("fill_upload_fingerprints", "--apply", stdout=out)

        assert _on(version) is None
        assert _count(out.getvalue(), "storage errors") == 1
        assert _count(out.getvalue(), "gone") == 0

        uploads.down = None
        _run("--apply")
        assert _on(version) == _fingerprint_of(AGENT)

    def test_a_download_cut_short_is_one(self, agent, uploads):
        version = _old(agent, uploads)
        key = next(iter(uploads.objects))
        uploads.declared[key] = len(uploads.objects[key]) + 1

        with pytest.raises(CommandError, match="run it again"):
            _run("--apply")

        assert _on(version) is None

    def test_a_download_that_breaks_off_is_one_and_the_next_upload_is_read(
        self, agent, uploads
    ):
        class _Breaks(_Found):
            def read(self, *_):
                raise ProtocolError("reset")

        _old(agent, uploads)
        _old(agent, uploads, _packed(OTHER.items()))
        uploads.body = lambda body: (
            _Breaks(body) if len(uploads.reads) == 1 else _Found(body)
        )
        out = io.StringIO()

        with pytest.raises(CommandError, match="run it again"):
            call_command("fill_upload_fingerprints", "--apply", stdout=out)

        assert _count(out.getvalue(), "storage errors") == 1
        assert _count(out.getvalue(), "versions filled") == 1


class TestWhatItWrites:
    def test_a_dry_run_is_the_default_and_writes_nothing(self, agent, uploads):
        version = _old(agent, uploads)

        text = _run()

        assert _on(version) is None
        assert _count(text, "versions that would be filled") == 1
        assert len(uploads.reads) == 1

    def test_a_set_value_is_never_read_or_changed(self, agent, uploads):
        version = _old(agent, uploads)
        HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
            source_fingerprint="f" * 64
        )

        _run("--apply")

        assert _on(version) == "f" * 64
        assert uploads.reads == []

    def test_an_empty_string_is_a_set_value(self, agent, uploads):
        version = _old(agent, uploads)
        HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
            source_fingerprint=""
        )
        _run("--apply")
        assert _on(version) == ""

    @pytest.mark.parametrize(
        "meanwhile",
        [
            {"source_fingerprint": "e" * 64},
            {"source": {"archive_artifact_id": str(uuid.uuid4())}},
            {"source_kind": "github"},
            {"deleted": True},
        ],
        ids=["value", "source", "kind", "deleted"],
    )
    def test_a_row_changed_during_the_download_is_left(self, agent, uploads, meanwhile):
        version = _old(agent, uploads)
        rows = HarnessAgentVersionRuntime.all_objects.filter(agent_version=version)
        uploads.on_read = lambda _key: rows.update(**meanwhile)

        text = _run("--apply")

        assert rows.get().source_fingerprint == meanwhile.get("source_fingerprint")
        assert _count(text, "versions changed meanwhile") == 1
        assert _count(text, "versions filled") == 0

    def test_a_version_made_during_the_download_is_left_for_the_next_run(
        self, agent, uploads
    ):
        first = _old(agent, uploads)
        made: list[AgentVersion] = []

        def another(_key):
            if not made:
                made.append(
                    credentials_version(
                        agent, secret_values={"OPENAI_API_KEY": "not-a-key"}
                    )
                )

        uploads.on_read = another

        text = _run("--apply")

        assert _on(first) == _fingerprint_of(AGENT)
        assert _on(made[0]) is None
        assert _count(text, "versions filled") == 1
        assert _count(text, "versions changed meanwhile") == 0

    def test_nothing_but_the_one_column_changes(self, agent, uploads):
        first = _old(agent, uploads)
        credentials_version(agent, secret_values={"OPENAI_API_KEY": "not-a-key"})
        rows = HarnessAgentVersionRuntime.all_objects.filter(agent_definition=agent)
        rows.filter(agent_version=first).update(preflight_status=Status.FAILED)
        before = _by_id(rows)
        version_before = list(agent.versions.order_by("id").values())
        assert len(before) == 2
        assert any(row["credential_blob"] for row in before.values())

        _run("--apply")

        after = _by_id(rows)
        for row in (*before.values(), *after.values()):
            row.pop("source_fingerprint")
        assert after == before
        assert list(agent.versions.order_by("id").values()) == version_before
        assert set(rows.values_list("source_fingerprint", flat=True)) == {
            _fingerprint_of(AGENT)
        }
        assert not HarnessNudge.all_objects.exists()

    def test_the_credentials_are_never_read(self, agent, uploads):
        _old(agent, uploads)
        with CaptureQueriesContext(
            connection,
        ) as ran:
            _run("--apply")
        assert ran.captured_queries
        assert not [one for one in ran.captured_queries if "credential" in one["sql"]]

    @pytest.mark.parametrize(
        "status", [Status.LEGACY, Status.FAILED, Status.DISCARDED, Status.PASSED]
    )
    def test_a_version_of_any_status_is_filled(self, agent, uploads, status):
        version = _old(agent, uploads)
        HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
            preflight_status=status
        )
        _run("--apply")
        assert _on(version) == _fingerprint_of(AGENT)

    def test_a_deleted_version_is_not(self, agent, uploads):
        version = _old(agent, uploads)
        rows = HarnessAgentVersionRuntime.all_objects.filter(agent_version=version)
        rows.update(deleted=True)

        _run("--apply")

        assert rows.get().source_fingerprint is None
        assert uploads.reads == []

    def test_another_kind_of_source_is_not(self, agent, uploads):
        version = _old(agent, uploads)
        HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
            source_kind="github"
        )
        _run("--apply")
        assert _on(version) is None
        assert uploads.reads == []

    def test_the_versions_of_one_upload_take_one_read(self, agent, uploads):
        first = _old(agent, uploads)
        second = credentials_version(
            agent, secret_values={"OPENAI_API_KEY": "not-a-key"}
        )
        assert second.id != first.id

        text = _run("--apply")

        assert len(uploads.reads) == 1
        assert _on(first) == _on(second) == _fingerprint_of(AGENT)
        assert _count(text, "versions filled") == 2

    def test_an_organization_reads_only_its_own_upload(
        self, agent, uploads, other_organization
    ):
        """One upload id in two organizations is two uploads."""
        version = _old(agent, uploads)
        row = _runtime(version)
        other = _version(agent, str(uuid.uuid4()))
        HarnessAgentVersionRuntime.objects.filter(agent_version=other).update(
            organization=other_organization, source=row.source
        )
        theirs = _source_object_key(
            other_organization.id, row.source["archive_artifact_id"]
        )
        uploads.objects[theirs] = _packed(OTHER.items())
        uploads.metadata[theirs] = {}

        _run("--apply")

        rows = HarnessAgentVersionRuntime.all_objects
        assert _on(version) == _fingerprint_of(AGENT)
        assert rows.get(agent_version=other).source_fingerprint == _fingerprint_of(
            OTHER
        )


class TestRunAgain:
    def test_twice_is_the_same_and_the_second_reads_nothing(self, agent, uploads):
        version = _old(agent, uploads)
        _run("--apply")
        done = _runtime(version)

        text = _run("--apply")

        assert len(uploads.reads) == 1
        assert _runtime(version).source_fingerprint == done.source_fingerprint
        assert _count(text, "versions found") == 0

    def test_stopped_halfway_it_keeps_what_it_did_and_goes_on(self, agent, uploads):
        versions = [
            _old(agent, uploads, _packed([("agent.py", bytes([n]))])) for n in range(3)
        ]

        def stop(_key):
            if len(uploads.reads) == 2:
                raise KeyboardInterrupt

        uploads.on_read = stop
        out = io.StringIO()
        with pytest.raises(KeyboardInterrupt):
            call_command("fill_upload_fingerprints", "--apply", stdout=out)
        assert sum(1 for one in versions if _on(one)) == 1
        assert _count(out.getvalue(), "versions filled") == 1

        uploads.on_read = None
        _run("--apply")

        assert len({_on(one) for one in versions}) == 3
        assert all(_on(one) for one in versions)
        assert len(uploads.reads) == 4

    def test_a_limit_counts_only_what_it_fills(self, agent, uploads):
        gone = _old(agent, uploads)
        uploads.objects.clear()
        kept = [
            _old(agent, uploads, _packed([("agent.py", bytes([n]))])) for n in range(3)
        ]

        for filled in (2, 3):
            _run("--apply", "--limit", "2" if filled == 2 else "1")
            assert sum(1 for one in kept if _on(one)) == filled
        assert _on(gone) is None

    @pytest.mark.parametrize("limit", ["0", "-1", "x"])
    def test_a_limit_is_at_least_one(self, limit):
        with pytest.raises(CommandError):
            _run("--limit", limit)

    def test_a_limit_stops_a_dry_run_too(self, agent, uploads):
        for n in range(3):
            _old(agent, uploads, _packed([("agent.py", bytes([n]))]))
        text = _run("--limit", "2")
        assert len(uploads.reads) == 2
        assert _count(text, "versions that would be filled") == 2

    def test_rows_are_read_in_batches(self, agent, uploads, monkeypatch):
        monkeypatch.setattr(command, "BATCH", 1)
        versions = [
            _old(agent, uploads, _packed([("agent.py", bytes([n]))])) for n in range(3)
        ]
        _run("--apply")
        assert all(_on(one) for one in versions)

    def test_one_organization(self, agent, uploads, other_organization):
        version = _old(agent, uploads)

        _run("--apply", "--organization", str(other_organization.id))
        assert _on(version) is None
        assert uploads.reads == []

        _run("--apply", "--organization", str(agent.organization_id))
        assert _on(version) == _fingerprint_of(AGENT)

    def test_an_organization_is_a_uuid(self):
        with pytest.raises(CommandError):
            _run("--organization", "acme")


class TestWhatAPersonSees:
    def test_what_it_found_comes_before_the_first_read(self, agent, uploads):
        first = _old(agent, uploads)
        credentials_version(agent, secret_values={"OPENAI_API_KEY": "not-a-key"})
        _old(agent, uploads, _packed(OTHER.items()))
        out = io.StringIO()
        seen: list[str] = []
        uploads.on_read = lambda _key: seen.append(out.getvalue())

        call_command("fill_upload_fingerprints", stdout=out)

        assert _count(seen[0], "versions found") == 3
        assert _count(seen[0], "uploads to read") == 2
        assert _on(first) is None

    def test_it_prints_no_id_name_key_or_value(self, agent, uploads):
        version = _old(agent, uploads)
        row = _runtime(version)
        gone = _put(uploads, agent.organization_id, b"")
        _version(agent, gone)
        del uploads.objects[_source_object_key(agent.organization_id, gone)]

        text = _run() + _run("--apply")

        assert _count(text, "gone") == 1

        for hidden in (
            str(version.id),
            str(row.id),
            str(agent.organization_id),
            row.source["archive_artifact_id"],
            gone,
            "harness-sources",
            "agent.py",
            _fingerprint_of(AGENT),
        ):
            assert hidden not in text

    def test_it_says_how_much_it_read(self, agent, uploads):
        _old(agent, uploads)
        size = len(next(iter(uploads.objects.values())))
        assert _count(_run(), "bytes read") == size


class TestTheTemporaryFolder:
    def _full(self, monkeypatch, free):
        monkeypatch.setattr(
            command.shutil, "disk_usage", lambda _path: SimpleNamespace(free=free)
        )

    def test_it_stops_before_a_read_the_folder_has_no_room_for(
        self, agent, uploads, monkeypatch
    ):
        version = _old(agent, uploads)
        needed = command.packed_max() + command.UNPACKED_MAX
        self._full(monkeypatch, needed - 1)

        with pytest.raises(CommandError, match="temporary folder"):
            _run("--apply")
        assert uploads.reads == []

        self._full(monkeypatch, needed)
        _run("--apply")
        assert _on(version) == _fingerprint_of(AGENT)

    def test_the_room_is_looked_at_before_every_read(self, agent, uploads, monkeypatch):
        _old(agent, uploads)
        _old(agent, uploads, _packed(OTHER.items()))
        uploads.on_read = lambda _key: self._full(monkeypatch, 0)
        out = io.StringIO()

        with pytest.raises(CommandError, match="temporary folder"):
            call_command("fill_upload_fingerprints", "--apply", stdout=out)

        assert len(uploads.reads) == 1
        assert _count(out.getvalue(), "versions filled") == 1

    @pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT])
    def test_it_says_so_when_the_folder_fills_up_while_unpacking(
        self, agent, uploads, monkeypatch, code
    ):
        version = _old(agent, uploads)
        monkeypatch.setattr(command, "unpack", Mock(side_effect=OSError(code, "full")))

        with pytest.raises(CommandError, match="temporary folder"):
            _run("--apply")

        assert _on(version) is None

    def test_another_disk_error_is_not_called_a_full_folder(
        self, agent, uploads, monkeypatch
    ):
        _old(agent, uploads)
        broken = OSError(errno.EIO, "bad disk")
        monkeypatch.setattr(command, "unpack", Mock(side_effect=broken))

        with pytest.raises(OSError, match="bad disk"):
            _run("--apply")

    @pytest.mark.parametrize(
        "ending",
        [None, RuntimeError, KeyboardInterrupt],
        ids=["done", "error", "ctrl_c"],
    )
    def test_nothing_is_left_in_it_and_no_member_is_ever_in_it(
        self, agent, uploads, monkeypatch, temporary, ending
    ):
        _old(agent, uploads, _packed(KIT_FILES.items()))
        seen: list[str] = []
        real = command.archive_fingerprint

        def looking(room):
            seen.extend(one.name for one in temporary.rglob("*"))
            if ending is not None:
                raise ending
            return real(room)

        monkeypatch.setattr(command, "archive_fingerprint", looking)
        if ending is None:
            _run("--apply")
        else:
            with pytest.raises(ending):
                _run("--apply")

        assert not {name.rsplit("/", 1)[-1] for name in KIT_FILES} & set(seen)
        assert list(temporary.rglob("*")) == []
