import io
import struct
import zipfile
import zlib

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from simulate.services.harness_source_zip import (
    _BoundedZipMember,
    _ReadBudget,
    unpack_source_zip,
)
from simulate.services.hosted_harness import HostedHarnessError


def source_zip(entries, *, filename="repo.zip"):
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, contents in entries:
            archive.writestr(path, contents)
    return SimpleUploadedFile(filename, body.getvalue())


def _zip_with_mismatched_declared_size(
    path: str,
    payload: bytes,
    declared_size: int,
    *,
    match_prefix_crc: bool = False,
) -> SimpleUploadedFile:
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(path, payload)
    raw = bytearray(body.getvalue())
    cd_offset = raw.rfind(b"PK\x01\x02")
    struct.pack_into("<I", raw, 22, declared_size)
    struct.pack_into("<I", raw, cd_offset + 24, declared_size)
    if match_prefix_crc:
        crc = zlib.crc32(payload[:declared_size]) & 0xFFFFFFFF
        struct.pack_into("<I", raw, 14, crc)
        struct.pack_into("<I", raw, cd_offset + 16, crc)
    return SimpleUploadedFile("repo.zip", bytes(raw))


def test_zip_matches_directory_layout_and_excludes_secrets():
    archive = source_zip(
        [
            ("repo/src/agent.py", b"print(1)"),
            ("repo/.env", b"private"),
            ("repo/.git/config", b"private"),
            ("repo/.env.example", b"EXAMPLE="),
        ]
    )
    with unpack_source_zip(archive, 4096, 2) as (files, paths, name):
        assert name == "repo"
        assert paths == ["src/agent.py", ".env.example"]
        assert [file.read() for file in files] == [b"print(1)", b"EXAMPLE="]


@pytest.mark.parametrize(
    "entry", ["../escape", "/absolute", "C:/windows", "repo/../escape"]
)
def test_zip_rejects_invalid_paths(entry):
    with pytest.raises(HostedHarnessError, match="invalid repository path"):
        with unpack_source_zip(source_zip([(entry, "x")]), 4096, 10):
            pytest.fail("Invalid archive accepted")


def test_zip_bounds_uncompressed_bytes():
    with pytest.raises(HostedHarnessError, match="unpacked ZIP") as refused:
        with unpack_source_zip(source_zip([("agent.py", "a" * 8192)]), 4096, 10):
            pytest.fail("Oversized archive accepted")
    assert "agent.py" in refused.value.message


def test_zip_refuses_conflicting_file_and_directory():
    archive = source_zip([("repo/src", b"file"), ("repo/src/main.py", b"code")])
    with pytest.raises(HostedHarnessError, match="conflicting source paths") as refused:
        with unpack_source_zip(archive, 4096, 10):
            pytest.fail("Conflicting paths accepted")
    # source_zip_invalid covers every bad ZIP; the text names this one.
    assert refused.value.code == "source_zip_invalid"


@pytest.mark.parametrize("package", ["support_agent", "repo"])
def test_zip_preserves_the_top_level_python_package(package):
    archive = source_zip(
        [(f"{package}/__init__.py", ""), (f"{package}/main.py", "from . import tools")]
    )
    with unpack_source_zip(archive, 4096, 10) as (_, paths, _):
        assert paths == [f"{package}/__init__.py", f"{package}/main.py"]


@pytest.mark.parametrize("filename", ["06-support-desk-v2.zip", "06-support-desk.zip"])
def test_zip_strips_a_single_wrapper_folder_whatever_its_name(filename):
    archive = source_zip(
        [
            ("06-support-desk/agent.py", "print(1)"),
            ("06-support-desk/tools/search.py", "def search(): ..."),
            ("06-support-desk/.DS_Store", "junk"),
            ("__MACOSX/06-support-desk/._agent.py", "junk"),
        ],
        filename=filename,
    )
    with unpack_source_zip(archive, 4096, 10) as (_, paths, name):
        assert paths == ["agent.py", "tools/search.py"]
        assert name == filename.removesuffix(".zip")


@pytest.mark.parametrize(
    "entries",
    [
        [("agent/main.py", "print(1)"), ("tools/search.py", "def search(): ...")],
        [("06-support-desk/agent.py", "print(1)"), ("README.md", "# Agent")],
        [("agent.py", "print(1)"), ("requirements.txt", "httpx")],
    ],
    ids=["two_top_level_folders", "wrapper_beside_a_file", "flat"],
)
def test_zip_keeps_paths_without_a_single_wrapper_folder(entries):
    with unpack_source_zip(source_zip(entries), 4096, 10) as (_, paths, _):
        assert paths == [path for path, _ in entries]


def test_zip_strips_single_common_root_when_zip_was_renamed():
    archive = source_zip(
        [
            ("my-agent/main.py", b"print('hi')"),
            ("my-agent/docker-compose.yml", b"services: {}"),
        ],
        filename="my-agent-v2 (1).zip",
    )
    with unpack_source_zip(archive, 4096, 10) as (files, paths, name):
        assert name == "my-agent-v2 (1)"
        assert paths == ["main.py", "docker-compose.yml"]
        assert [file.read() for file in files] == [b"print('hi')", b"services: {}"]


def test_zip_does_not_strip_multi_root_or_single_root_file():
    multi_root = source_zip(
        [("app/main.py", b"x"), ("config/settings.yaml", b"y")],
        filename="bundle.zip",
    )
    with unpack_source_zip(multi_root, 4096, 10) as (_, paths, _):
        assert paths == ["app/main.py", "config/settings.yaml"]

    single_file = source_zip([("main.py", b"x")], filename="single.zip")
    with unpack_source_zip(single_file, 4096, 10) as (_, paths, _):
        assert paths == ["main.py"]


def test_zip_macosx_sidecar_does_not_block_single_root_stripping():
    archive = source_zip(
        [
            ("my-agent-main/main.py", b"print(1)"),
            ("__MACOSX/my-agent-main/._main.py", b"resource-fork"),
            (".DS_Store", b"finder"),
        ],
        filename="my-agent-main (1).zip",
    )
    with unpack_source_zip(archive, 4096, 10) as (_, paths, _):
        assert paths == ["main.py"]


def test_zip_keeps_nested_build_and_dist_folders_while_dropping_root_ones():
    wrapped = source_zip(
        [
            ("my-agent/main.py", b"from agent.build.prompts import SYSTEM"),
            ("my-agent/agent/build/prompts.py", b"SYSTEM = 'hi'"),
            ("my-agent/packages/web/dist/index.js", b"console.log('ok')"),
            ("my-agent/build/artifact.o", b"drop-root-build"),
            ("my-agent/dist/bundle.js", b"drop-root-dist"),
        ],
        filename="my-agent.zip",
    )
    with unpack_source_zip(wrapped, 8192, 10) as (_, paths, _):
        assert paths == [
            "main.py",
            "agent/build/prompts.py",
            "packages/web/dist/index.js",
        ]

    unwrapped = source_zip(
        [
            ("main.py", b"x"),
            ("agent/build/prompts.py", b"y"),
            ("packages/web/dist/index.js", b"z"),
            ("build/artifact.o", b"drop"),
            ("dist/bundle.js", b"drop"),
        ],
        filename="flat.zip",
    )
    with unpack_source_zip(unwrapped, 8192, 10) as (_, paths, _):
        assert paths == [
            "main.py",
            "agent/build/prompts.py",
            "packages/web/dist/index.js",
        ]


def test_zip_excludes_root_build_and_dist_before_limits_and_single_root_strip():
    oversized_root_dist = source_zip(
        [
            ("my-agent/main.py", b"print(1)"),
            ("my-agent/dist/big.bundle.js", b"x" * 5000),
            ("build/extra.bin", b"y" * 5000),
        ],
        filename="my-agent.zip",
    )
    with unpack_source_zip(oversized_root_dist, 1024, 2) as (_, paths, _):
        assert paths == ["main.py"]


@pytest.mark.parametrize("match_prefix_crc", [False, True])
def test_zip_member_read_stops_before_unpacking_past_stated_size(
    monkeypatch, match_prefix_crc
):
    payload = b"\x00" * (2 * 1024 * 1024)
    archive = _zip_with_mismatched_declared_size(
        "agent.py", payload, declared_size=100, match_prefix_crc=match_prefix_crc
    )
    real_decompressobj = zipfile.zlib.decompressobj
    unpacked_bytes = 0

    class CountingDecompressor:
        def __init__(self, inner):
            self._inner = inner

        def decompress(self, data, max_length=0):
            nonlocal unpacked_bytes
            out = self._inner.decompress(data, max_length)
            unpacked_bytes += len(out)
            return out

        def flush(self, *args, **kwargs):
            nonlocal unpacked_bytes
            out = self._inner.flush(*args, **kwargs)
            unpacked_bytes += len(out)
            return out

        @property
        def eof(self):
            return self._inner.eof

        @property
        def unconsumed_tail(self):
            return self._inner.unconsumed_tail

        @property
        def unused_data(self):
            return self._inner.unused_data

    monkeypatch.setattr(
        zipfile.zlib,
        "decompressobj",
        lambda *args, **kwargs: CountingDecompressor(
            real_decompressobj(*args, **kwargs)
        ),
    )

    with pytest.raises(HostedHarnessError) as refused:
        with unpack_source_zip(archive, 1024 * 1024, 10) as (files, _, _):
            files[0].read()

    assert refused.value.code == "source_zip_invalid"
    assert "agent.py" in refused.value.message
    assert unpacked_bytes <= 64 * 1024


def test_zip_member_read_rejects_short_stream_when_stated_size_is_larger():
    archive = _zip_with_mismatched_declared_size(
        "agent.py", b"x" * 50, declared_size=100, match_prefix_crc=False
    )

    with pytest.raises(HostedHarnessError) as refused:
        with unpack_source_zip(archive, 4096, 10) as (files, _, _):
            files[0].read()

    assert refused.value.code == "source_zip_invalid"
    assert "agent.py" in refused.value.message


def test_zip_rejects_stored_member_with_mismatched_sizes():
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("agent.py", b"x" * 500)
    raw = bytearray(body.getvalue())
    cd_offset = raw.rfind(b"PK\x01\x02")
    struct.pack_into("<I", raw, 22, 100)
    struct.pack_into("<I", raw, cd_offset + 24, 100)
    crc = zlib.crc32(b"x" * 100) & 0xFFFFFFFF
    struct.pack_into("<I", raw, 14, crc)
    struct.pack_into("<I", raw, cd_offset + 16, crc)
    upload = SimpleUploadedFile("repo.zip", bytes(raw))

    with pytest.raises(HostedHarnessError) as refused:
        with unpack_source_zip(upload, 4096, 10) as (files, _, _):
            files[0].read()

    assert refused.value.code == "source_zip_invalid"
    assert "agent.py" in refused.value.message


def test_zip_reads_multi_chunk_stored_and_empty_members_in_steps():
    large = b"line\n" * 40_000
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr("large.py", large, compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr("stored.py", b"stored-body", compress_type=zipfile.ZIP_STORED)
        archive.writestr("empty.py", b"", compress_type=zipfile.ZIP_DEFLATED)
    upload = SimpleUploadedFile("repo.zip", body.getvalue())

    with unpack_source_zip(upload, len(large) + 1024, 10) as (files, paths, _):
        assert paths == ["large.py", "stored.py", "empty.py"]
        chunks = []
        while part := files[0].read(16_384):
            chunks.append(part)
        assert b"".join(chunks) == large
        assert files[1].read() == b"stored-body"
        assert files[2].read() == b""


def test_bounded_zip_member_stops_at_remaining_total_budget():
    stream = io.BytesIO(b"a" * 500)
    reader = _BoundedZipMember(stream, stated_size=500, budget=_ReadBudget(120))

    with pytest.raises(HostedHarnessError) as refused:
        reader.read()

    assert refused.value.code == "source_zip_invalid"
    assert stream.tell() == 121
