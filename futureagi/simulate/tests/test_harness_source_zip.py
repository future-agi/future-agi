import io
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from simulate.services.harness_source_zip import unpack_source_zip
from simulate.services.hosted_harness import HostedHarnessError


def source_zip(entries, *, filename="repo.zip"):
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, contents in entries:
            archive.writestr(path, contents)
    return SimpleUploadedFile(filename, body.getvalue())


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
    with pytest.raises(HostedHarnessError, match="unpacked ZIP"):
        with unpack_source_zip(source_zip([("agent.py", "a" * 8192)]), 4096, 10):
            pytest.fail("Oversized archive accepted")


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


def test_zip_keeps_nested_build_and_dist_but_drops_top_level():
    wrapped = source_zip(
        [
            ("my-agent/main.py", b"from agent.build.prompts import SYSTEM"),
            ("my-agent/agent/build/prompts.py", b"SYSTEM = 'ok'"),
            ("my-agent/pkg/dist/index.js", b"export default 1;"),
            ("my-agent/build/output.bin", b"artifact"),
            ("my-agent/dist/bundle.js", b"bundle"),
            ("my-agent/pkg/venv/lib.py", b"ignored"),
            ("my-agent/pkg/node_modules/mod.js", b"ignored"),
        ]
    )
    with unpack_source_zip(wrapped, 4096, 10) as (_, paths, _):
        assert paths == [
            "main.py",
            "agent/build/prompts.py",
            "pkg/dist/index.js",
        ]

    flat = source_zip(
        [
            ("main.py", b"print(1)"),
            ("agent/build/prompts.py", b"SYSTEM = 'ok'"),
            ("pkg/dist/index.js", b"export default 1;"),
            ("build/output.bin", b"artifact"),
            ("dist/bundle.js", b"bundle"),
        ]
    )
    with unpack_source_zip(flat, 4096, 10) as (_, paths, _):
        assert paths == [
            "main.py",
            "agent/build/prompts.py",
            "pkg/dist/index.js",
        ]


def test_zip_keeps_build_inside_top_level_python_package():
    archive = source_zip(
        [
            ("agent/__init__.py", b""),
            ("agent/build/prompts.py", b"SYSTEM = 'ok'"),
        ]
    )
    with unpack_source_zip(archive, 4096, 10) as (_, paths, _):
        assert paths == ["agent/__init__.py", "agent/build/prompts.py"]


def test_zip_rejects_archive_containing_only_top_level_build_or_dist():
    archive = source_zip([("build/output.bin", b"artifact")])
    with pytest.raises(HostedHarnessError, match="no uploadable source files"):
        with unpack_source_zip(archive, 4096, 10):
            pytest.fail("Build-only archive accepted")


def test_zip_top_level_build_does_not_count_against_size_or_file_limits():
    archive = source_zip(
        [
            ("my-agent/main.py", b"print(1)"),
            ("my-agent/build/large.bin", b"x" * 8192),
        ]
    )
    with unpack_source_zip(archive, 4096, 1) as (_, paths, _):
        assert paths == ["main.py"]
