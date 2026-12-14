"""The script that fills the fingerprint of uploads stored before they were hashed."""

import base64
import errno
import gzip
import io
import tarfile
import tempfile
import tracemalloc
import uuid
from http.client import IncompleteRead
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import urllib3
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from minio import Minio
from minio.error import S3Error, ServerError
from urllib3.exceptions import (
    MaxRetryError,
    NewConnectionError,
    ProtocolError,
    ReadTimeoutError,
    ResponseError,
)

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
        }
        size = self.declared.get(object_name, len(self.objects[object_name]))
        if size is not None:
            found.headers["Content-Length"] = str(size)
        return found


class _CutShort(io.BytesIO):
    """A body shorter than its answer said, as the connection tells of it."""

    def read(self, *_: Any) -> bytes:
        raise IncompleteRead(self.getvalue(), 999)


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


def _header(kind=b"0", size=b"%011o\0" % 0, name=b"source/agent.py", **at):
    """One tar header as bytes, with any kind and any size field. ``at`` puts bytes at
    any other place: ``at_345=b"x"``."""
    block = bytearray(tarfile.TarInfo("source/agent.py").tobuf())
    block[:100] = name.ljust(100, b"\0")
    block[124:136], block[156:157] = size, kind
    for where, data in at.items():
        start = int(where.removeprefix("at_"))
        block[start : start + len(data)] = data
    block[148:156] = b" " * 8
    block[148:156] = b"%06o\0 " % sum(block)
    return bytes(block)


def _octal(size):
    return b"%011o\0" % size


def _padded(data):
    return data + bytes(-len(data) % 512)


def _named(record):
    """A long name's header and ``record``, as the platform packs them."""
    return _header(b"x", _octal(len(record))) + _padded(record)


def _path(name):
    """The record that names a file ``name``."""
    rest = b" path=%s\n" % name
    size = len(rest) + len(str(len(rest)))
    return b"%d%s" % (len(rest) + len(str(size)), rest)


END = bytes(10_240)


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


def _first(version):
    """The version's row is read before every other."""
    rows = HarnessAgentVersionRuntime.objects.filter(agent_version=version)
    assert rows.update(id=uuid.UUID(int=1)) == 1
    return version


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
            ("cafe\u0301.py", "cafe\u0301.py"),
            ("Z.py", "Z.py"),
            ("a\nb.py", "a\nb.py"),
            ("d/" * 60 + "b.py", "d/" * 60 + "b.py"),
            ("n" * 93, "n" * 93),
            ("n" * 94, "n" * 94),
            ("\u4e2d" * 80, "\u4e2d" * 80),
        ],
        ids=[
            "two_slashes",
            "dot_first",
            "dot_inside",
            "space",
            "backslash",
            "two_marks",
            "other_case",
            "newline",
            "long",
            "longest_in_one_header",
            "shortest_with_two",
            "wide",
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

    @pytest.mark.parametrize(
        "names",
        [("A.py", "a.py"), ("caf\u00e9.py", "cafe\u0301.py")],
        ids=["case", "form"],
    )
    def test_names_that_only_look_alike_are_two_files(self, agent, uploads, names):
        files = dict(zip(names, (b"1", b"2"), strict=True))
        version = _old(agent, uploads, _packed(files.items()))

        _run("--apply")

        assert _on(version) == _fingerprint_of(files)

    @pytest.mark.parametrize(
        "files",
        [
            AGENT,
            KIT_FILES,
            BEFORE_FILES,
            {"d/" * 60 + "b.py": b"1", "n" * 93: b"2", "n" * 94: b"3"},
            {"\u4e2d" * 80: b"1", "cafe\u0301.py": b"2", "caf\u00e9.py": b"3"},
            {f"{size}.bin": bytes(size) for size in (0, 1, 511, 512, 513, 10_240)},
            {"z": b"", "a b": b"", "a\nb": b"", "A": b"", "a/b": b""},
            {".git/only": b"1"},
        ],
        ids=["agent", "kit", "before", "long", "wide", "sizes", "odd", "left_out"],
    )
    def test_an_upload_of_today_gets_what_it_was_stored_with(
        self, agent, uploads, files
    ):
        source_id = _upload(agent.organization, files)
        version = _version(agent, source_id)
        rows = HarnessAgentVersionRuntime.objects.filter(agent_version=version)
        rows.update(source_fingerprint=None)
        stored = stored_upload_fingerprint(agent.organization_id, source_id)
        # Without it the script has only the files to go by.
        key = _source_object_key(agent.organization_id, source_id)
        uploads.metadata[key] = {}

        _run("--apply")

        assert stored is not None
        assert _on(version) == stored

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
        ids=[f"case_{n}" for n in range(2)],
    )
    def test_a_header_that_makes_no_sense_stops_only_its_own_upload(
        self, agent, uploads, header
    ):
        version = _first(_old(agent, uploads, _special(pax_headers=header)))
        other = _old(agent, uploads, _packed(OTHER.items()))

        text = _run("--apply")

        assert _on(version) is None
        assert _count(text, "cannot be hashed") == 1
        assert _on(other) == _fingerprint_of(OTHER)

    @pytest.mark.parametrize(
        ("blocks", "reason"),
        [
            ([_header(size=b"\x80" + b"\xff" * 11)], "broken"),
            ([_header(size=b"\x80" + (1 << 60).to_bytes(11, "big"))], "broken"),
            ([_header(size=_octal(8**11 - 1))], "broken"),
            ([_header(size=b"-0000000001\0")], "broken"),
            ([_header(b"L", _octal(2)), b"a\0".ljust(512, b"\0")], "cannot be hashed"),
            ([_header(b"L", _octal(8**11 - 1))], "broken"),
            ([_header(b"x", _octal(65_537)), bytes(66_048)], "cannot be hashed"),
        ],
        ids=[f"case_{n}" for n in range(7)],
    )
    def test_a_hostile_header_stops_only_its_own_upload(
        self, agent, uploads, blocks, reason
    ):
        body = gzip.compress(b"".join([*blocks, _header(), END]))
        version = _first(_version(agent, _put(uploads, agent.organization_id, body)))
        other = _old(agent, uploads, _packed(OTHER.items()))

        text = _run("--apply")

        assert _on(version) is None
        assert _count(text, reason) == 1
        assert _on(other) == _fingerprint_of(OTHER)

    @pytest.mark.parametrize(
        "tar",
        [
            _header(b"g", _octal(16)) + _padded(b"16 comment=all.\n") + _header(),
            _named(b"15 size=000000\n") + _header(),
            _named(_path(b"source/a.py") + b"11 mtime=0\n") + _header(),
            _named(_path(b"source/a.py")) * 2 + _header(),
            _named(_path(b"source/a.py")[:-1] + b"!") + _header(),
            _named(b"1" + _path(b"source/a.py")) + _header(),
            _header(b"x", _octal(20)) + b"20 path=source/a.py\n".ljust(512, b"!"),
            _header(at_345=b"elsewhere"),
            _header(at_257=b"ustar  \0"),
            _header(at_329=b"x"),
            _header(b"\0"),
            _header(name=b"source/\xff"),
            b"",
        ],
        ids=[f"case_{n}" for n in range(13)],
    )
    def test_a_header_the_platform_does_not_pack(self, agent, uploads, tar):
        version = _version(
            agent, _put(uploads, agent.organization_id, gzip.compress(tar + END))
        )
        self._left(version, "cannot be hashed")

    @pytest.mark.parametrize(
        "tar",
        [
            _header()[:-1] + b"!",
            _header(at_100=b"-000644\0"),
            _header(at_136=b"x"),
            _named(_path(b"source/a.py")),
        ],
        ids=[f"case_{n}" for n in range(4)],
    )
    def test_a_header_that_is_damaged(self, agent, uploads, tar):
        version = _version(
            agent, _put(uploads, agent.organization_id, gzip.compress(tar + END))
        )
        self._left(version, "broken")

    def test_a_refused_archive_takes_little_memory(self):
        size = 3 << 20
        room = io.BytesIO(_header(b"x", _octal(size)) + bytes(size) + _header() + END)
        tracemalloc.start()
        try:
            with pytest.raises(source_fingerprint.NoFingerprint):
                source_fingerprint.archive_fingerprint(room)
            assert tracemalloc.get_traced_memory()[1] < 1 << 20
        finally:
            tracemalloc.stop()

    def test_names_take_no_more_memory_than_there_is_for_them(self, monkeypatch):
        names = [b"source/%d" % n for n in range(3)]
        room = io.BytesIO(b"".join(_header(name=name) for name in names) + END)
        monkeypatch.setattr(source_fingerprint, "NAMES_MAX", 23)
        with pytest.raises(source_fingerprint.NoFingerprint, match="too large"):
            source_fingerprint.archive_fingerprint(room)
        monkeypatch.setattr(source_fingerprint, "NAMES_MAX", 24)
        assert source_fingerprint.archive_fingerprint(room)

    def test_nothing_past_the_end_of_the_archive_is_asked_for(self):
        class _Room(io.BytesIO):
            def seek(self, at, whence=0):
                if whence == 0 and at > len(self.getvalue()):
                    raise OSError(errno.EINVAL, "Invalid argument")
                return super().seek(at, whence)

        for size in (_octal(8**11 - 1), b"\x80" + (1 << 44).to_bytes(11, "big")):
            with pytest.raises(source_fingerprint.NoFingerprint, match="broken"):
                source_fingerprint.archive_fingerprint(
                    _Room(_header(size=size) + _header() + END)
                )

    def test_an_upload_memory_is_too_small_for_stops_only_itself(
        self, agent, uploads, monkeypatch
    ):
        version = _first(_old(agent, uploads))
        other = _old(agent, uploads, _packed(OTHER.items()))
        answers = Mock(side_effect=[MemoryError, _fingerprint_of(OTHER)])
        monkeypatch.setattr(command, "archive_fingerprint", answers)

        text = _run("--apply")

        assert _on(version) is None
        assert _count(text, "too large") == 1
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
            {"name": "elsewhere/agent.py"},
            {"name": "/etc/agent.py"},
        ],
        ids=[
            "symlink",
            "hard_link",
            "fifo",
            "device",
            "folder",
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

    def test_it_is_unpacked_in_parts(self):
        packed = io.BytesIO(gzip.compress(bytes(64 << 20)))
        with tempfile.TemporaryFile() as room:
            tracemalloc.start()
            try:
                source_fingerprint.unpack(packed, room, 64 << 20)
                assert tracemalloc.get_traced_memory()[1] < 16 << 20
            finally:
                tracemalloc.stop()
            assert room.tell() == 64 << 20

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
        "source",
        [
            {},
            {"archive_artifact_id": ""},
            {"archive_artifact_id": "../x"},
            {"archive_artifact_id": 5},
            5,
            [],
            True,
            1.5,
        ],
        ids=[
            "no_key",
            "no_id",
            "a_path",
            "a_number",
            "number",
            "list",
            "true",
            "fraction",
        ],
    )
    def test_a_version_that_names_no_upload(self, agent, uploads, source):
        version = _first(_old(agent, uploads))
        HarnessAgentVersionRuntime.objects.filter(agent_version=version).update(
            source=source
        )
        other = _old(agent, uploads, _packed(OTHER.items()))

        text = _run("--apply")

        assert _on(version) is None
        assert _count(text, "versions that name no upload") == 1
        assert len(uploads.reads) == 1
        assert _on(other) == _fingerprint_of(OTHER)

    @pytest.mark.parametrize("spelled", ["upper", "plain", "braces", "urn"])
    def test_an_id_in_another_spelling_is_the_same_upload(
        self, agent, uploads, spelled
    ):
        version = _old(agent, uploads)
        rows = HarnessAgentVersionRuntime.objects.filter(agent_version=version)
        tidy = uuid.UUID(rows.get().source["archive_artifact_id"])
        source_id = {
            "upper": str(tidy).upper(),
            "plain": tidy.hex,
            "braces": f"{{{tidy}}}",
            "urn": tidy.urn,
        }[spelled]
        rows.update(source={"archive_artifact_id": source_id})

        text = _run("--apply")

        assert _on(version) == _fingerprint_of(AGENT)
        assert _count(text, "versions changed meanwhile") == 0


class TestStorageOutOfReach:
    @pytest.mark.parametrize(
        ("error", "kind"),
        [
            (S3Error(Mock(), "SlowDown", "busy", "r", "q", "h"), "SlowDown"),
            (S3Error(Mock(), "AccessDenied", "no", "r", "q", "h"), "AccessDenied"),
            (S3Error(Mock(), "a page's words", "no", "r", "q", "h"), "S3Error"),
            (ServerError("down", 503), "ServerError"),
            (ProtocolError("reset"), "ProtocolError"),
        ],
        ids=["busy", "denied", "odd_code", "server", "reset"],
    )
    def test_it_is_not_gone_and_the_run_fails(self, agent, uploads, error, kind):
        version = _old(agent, uploads)
        uploads.down = error
        out = io.StringIO()

        with pytest.raises(CommandError, match=rf"1 \({kind} 1\).* run it again"):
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

        _first(_old(agent, uploads))
        _old(agent, uploads, _packed(OTHER.items()))
        uploads.body = lambda body: (
            _Breaks(body) if len(uploads.reads) == 1 else _Found(body)
        )
        out = io.StringIO()

        with pytest.raises(CommandError, match="run it again"):
            call_command("fill_upload_fingerprints", "--apply", stdout=out)

        assert _count(out.getvalue(), "storage errors") == 1
        assert _count(out.getvalue(), "versions filled") == 1

    @pytest.mark.parametrize(
        ("content_type", "page"),
        [
            ("text/html", b"\xff\xfe not text"),
            ("application/xml", b"not xml"),
            ("text/html", b"<html>no</html>"),
            ("", b""),
        ],
        ids=["not_text", "not_xml", "a_page", "nothing"],
    )
    @pytest.mark.parametrize("status", [403, 404, 503])
    def test_an_answer_that_is_not_storages_own_is_one_and_the_next_upload_is_read(
        self, agent, uploads, monkeypatch, content_type, page, status
    ):
        """Through the real client: what it raises for a page of a proxy's."""
        version = _first(_old(agent, uploads))
        other = _old(agent, uploads, _packed(OTHER.items()))
        expected = _fingerprint_of(OTHER)
        source_id = _runtime(other).source["archive_artifact_id"]
        body = uploads.objects[_source_object_key(agent.organization_id, source_id)]

        class _Proxy(urllib3.PoolManager):
            asked = 0

            def urlopen(self, *_: Any, **__: Any) -> urllib3.HTTPResponse:
                self.asked += 1
                first = self.asked == 1
                return urllib3.HTTPResponse(
                    body=io.BytesIO(page if first else body),
                    status=status if first else 200,
                    headers={"Content-Type": content_type} if first else {},
                    preload_content=False,
                )

        monkeypatch.setattr(
            storage_client,
            "_client",
            Minio(
                "storage.test",
                access_key="key",
                secret_key="value",
                region="us-east-1",
                http_client=_Proxy(),
            ),
        )
        out = io.StringIO()

        with pytest.raises(CommandError, match="run it again"):
            call_command("fill_upload_fingerprints", "--apply", stdout=out)

        assert _count(out.getvalue(), "storage errors") == 1
        assert _on(version) is None
        assert _on(other) == expected

    @pytest.mark.parametrize(
        ("error", "reads"),
        [
            (MaxRetryError(Mock(), "/", NewConnectionError(Mock(), "no")), 3),
            (
                MaxRetryError(Mock(), "/", ReadTimeoutError(Mock(), "/", "timed out")),
                3,
            ),
            (ProtocolError("an answer that broke off"), 5),
            (MaxRetryError(Mock(), "/", ResponseError("too many 503")), 5),
            (S3Error(Mock(), "AccessDenied", "no", "r", "q", "h"), 5),
            (ServerError("down", 503), 5),
        ],
        ids=[
            "no_connection",
            "timed_out",
            "broke_off",
            "refused_each_time",
            "denied",
            "server",
        ],
    )
    def test_only_storage_that_says_nothing_three_times_ends_the_run(
        self, agent, uploads, error, reads
    ):
        for n in range(5):
            _old(agent, uploads, _packed([("agent.py", bytes([n]))]))
        uploads.down = error
        out = io.StringIO()

        with pytest.raises(CommandError, match="run it again") as ended:
            call_command("fill_upload_fingerprints", "--apply", stdout=out)

        assert len(uploads.reads) == reads
        assert _count(out.getvalue(), "storage errors") == reads
        # An early end says so, and how much is left.
        stopped = "the run stopped: 2 uploads were not read"
        assert (stopped in str(ended.value)) == (reads == 3)

    @pytest.mark.parametrize(
        ("status", "headers", "answer"),
        [
            (403, {"Content-Type": "application/xml"}, _CutShort),
            (403, {"Content-Encoding": "gzip"}, io.BytesIO),
            (404, {"Content-Encoding": "gzip"}, io.BytesIO),
        ],
        ids=["cut_short", "denied_not_gzip", "gone_not_gzip"],
    )
    def test_an_answer_that_cannot_be_read_never_ends_the_run(
        self, agent, uploads, monkeypatch, status, headers, answer
    ):
        """Through the real client: three in a row, then uploads that can be read."""
        made = [_old(agent, uploads, _packed([("a", bytes([n]))])) for n in range(5)]
        rows = sorted((_runtime(one) for one in made), key=lambda row: row.id)
        bodies = [
            uploads.objects[
                _source_object_key(
                    agent.organization_id, row.source["archive_artifact_id"]
                )
            ]
            for row in rows
        ]

        class _Proxy(urllib3.PoolManager):
            asked = 0

            def urlopen(self, *_: Any, **__: Any) -> urllib3.HTTPResponse:
                self.asked += 1
                bad = self.asked <= 3
                found = io.BytesIO(bodies[self.asked - 1])
                return urllib3.HTTPResponse(
                    body=answer(b"<Error>") if bad else found,
                    status=status if bad else 200,
                    headers=headers if bad else {},
                    preload_content=False,
                    request_method="GET",
                )

        proxy = _Proxy()
        monkeypatch.setattr(
            storage_client,
            "_client",
            Minio(
                "storage.test",
                access_key="key",
                secret_key="value",
                region="us-east-1",
                http_client=proxy,
            ),
        )
        out = io.StringIO()

        with pytest.raises(CommandError, match="run it again") as ended:
            call_command("fill_upload_fingerprints", "--apply", stdout=out)

        assert proxy.asked == 5
        assert _count(out.getvalue(), "storage errors") == 3
        assert _count(out.getvalue(), "versions filled") == 2
        assert "stopped" not in str(ended.value)

    @pytest.mark.parametrize("between", ["answer", "denied", "gone"])
    def test_an_answer_in_between_starts_the_count_again(self, agent, uploads, between):
        timed_out = ReadTimeoutError(Mock(), "/", "timed out")
        nothing = MaxRetryError(Mock(), "/", timed_out)
        said = {
            "answer": None,
            "denied": S3Error(Mock(), "AccessDenied", "no", "r", "q", "h"),
            "gone": S3Error(Mock(), "NoSuchKey", "no", "r", "q", "h"),
        }[between]
        for n in range(5):
            _old(agent, uploads, _packed([("agent.py", bytes([n]))]))
        downs = iter([nothing, nothing, said, nothing, nothing])

        def next_one(_key):
            uploads.down = next(downs)

        uploads.on_read = next_one
        with pytest.raises(CommandError, match="run it again"):
            _run("--apply")

        assert len(uploads.reads) == 5

    def test_a_read_that_breaks_off_is_an_answer(self, agent, uploads):
        class _Breaks(_Found):
            def read(self, *_):
                raise ProtocolError("reset")

        for n in range(4):
            _old(agent, uploads, _packed([("agent.py", bytes([n]))]))
        uploads.body = _Breaks

        with pytest.raises(CommandError, match="run it again"):
            _run("--apply")

        assert len(uploads.reads) == 4

    def test_an_answer_without_a_length_is_read(self, agent, uploads):
        version = _old(agent, uploads)
        uploads.declared[next(iter(uploads.objects))] = None
        _run("--apply")
        assert _on(version) == _fingerprint_of(AGENT)

    def test_every_answer_is_closed_and_read_in_parts(self, agent, uploads):
        seen: list[Any] = []

        class _Counts(_Found):
            released = False

            def read(self, size=None):
                assert size is not None and 0 < size <= 1 << 20
                return super().read(size)

            def release_conn(self):
                self.released = True

        def counted(body):
            seen.append(_Counts(body))
            return seen[-1]

        uploads.body = counted
        _old(agent, uploads)
        _old(agent, uploads, b"not a gzip")

        _run("--apply")

        assert len(seen) == 2
        assert all(one.closed and one.released for one in seen)

    def test_what_a_failed_read_took_is_counted(self, agent, uploads):
        class _Half(_Found):
            given = False

            def read(self, *_):
                if self.given:
                    raise ProtocolError("reset")
                self.given = True
                return b"x" * 7

        _old(agent, uploads)
        uploads.body = _Half
        out = io.StringIO()
        with pytest.raises(CommandError, match="run it again"):
            call_command("fill_upload_fingerprints", "--apply", stdout=out)
        assert _count(out.getvalue(), "bytes read") == 7


class TestWhatItWrites:
    @pytest.mark.parametrize("by", ["default", "limit", "organization"])
    def test_a_dry_run_is_the_default_and_writes_nothing(self, agent, uploads, by):
        _old(agent, uploads)
        credentials_version(agent, secret_values={"OPENAI_API_KEY": "not-a-key"})
        rows = HarnessAgentVersionRuntime.all_objects
        before = _by_id(rows)
        stored = dict(uploads.objects)

        text = _run(
            *{
                "default": [],
                "limit": ["--limit", "1"],
                "organization": ["--organization", str(agent.organization_id)],
            }[by]
        )

        assert _by_id(rows) == before
        assert len(before) == 2
        assert uploads.objects == stored
        # The two versions of one upload.
        assert _count(text, "versions that would be filled") == 2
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

    def test_a_row_moved_to_another_organization_meanwhile_is_left(
        self, agent, uploads, other_organization
    ):
        version = _old(agent, uploads)
        rows = HarnessAgentVersionRuntime.all_objects.filter(agent_version=version)
        uploads.on_read = lambda _key: rows.update(organization=other_organization)

        text = _run("--apply")

        assert rows.get().source_fingerprint is None
        assert _count(text, "versions changed meanwhile") == 1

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
        gone = _first(_old(agent, uploads))
        uploads.objects.clear()
        kept = [
            _old(agent, uploads, _packed([("agent.py", bytes([n]))])) for n in range(3)
        ]

        for filled in (2, 3):
            _run("--apply", "--limit", "2" if filled == 2 else "1")
            assert sum(1 for one in kept if _on(one)) == filled
        assert _on(gone) is None

    def test_a_limit_is_of_uploads(self, agent, uploads):
        first = _first(_old(agent, uploads))
        credentials_version(agent, secret_values={"OPENAI_API_KEY": "not-a-key"})
        second = _old(agent, uploads, _packed(OTHER.items()))

        text = _run("--apply", "--limit", "2")

        assert _on(first) and _on(second)
        assert _count(text, "versions filled") == 3

    def test_a_limit_does_not_count_what_changed_meanwhile(self, agent, uploads):
        first = _first(_old(agent, uploads))
        second = _old(agent, uploads, _packed(OTHER.items()))
        rows = HarnessAgentVersionRuntime.all_objects.filter(agent_version=first)
        uploads.on_read = lambda _key: rows.update(source_kind="github")

        _run("--apply", "--limit", "1")

        assert _on(first) is None
        assert _on(second) == _fingerprint_of(OTHER)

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
