import io
import tarfile
import uuid
from unittest.mock import patch

import pytest
from django.core.cache.backends.locmem import LocMemCache

from simulate.services import agent_code


def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(f"source/{name}")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


class _Loader:
    def __init__(self, archive: bytes):
        self.archive = archive
        self.calls = 0

    def __call__(self) -> bytes:
        self.calls += 1
        return self.archive


@pytest.fixture
def loader():
    return _Loader(
        _archive(
            {
                "app.py": b"print('a')\n",
                "lib.py": b"print('b')\n",
                "blob.bin": b"\x00\x01\x02",
            }
        )
    )


@pytest.fixture(autouse=True)
def local_cache():
    # A private cache, so the test does not depend on the configured backend.
    with patch.object(agent_code, "cache", LocMemCache(str(uuid.uuid4()), {})):
        yield


@pytest.fixture
def served(loader):
    def fresh_code(_version):
        # A new VersionCode per call, as the request path builds one each time.
        return agent_code.VersionCode(
            identity="archive:org:artifact", subfolder="", load=loader
        )

    with patch.object(agent_code, "version_code", fresh_code):
        yield loader


class TestReadFileCache:
    def test_repeat_read_does_not_reload_archive(self, served):
        first = agent_code.read_file(None, "app.py")
        loads_after_first = served.calls
        second = agent_code.read_file(None, "app.py")

        assert first["content"] == "print('a')\n"
        assert second == first
        assert loads_after_first == 1
        assert served.calls == loads_after_first

    def test_each_cold_path_loads_once_then_is_served_from_cache(self, served):
        agent_code.read_file(None, "app.py")
        agent_code.read_file(None, "lib.py")
        assert served.calls == 2

        again = agent_code.read_file(None, "lib.py")
        assert again["content"] == "print('b')\n"
        assert served.calls == 2

    def test_cache_is_keyed_by_content_hash(self, served):
        agent_code.read_file(None, "app.py")
        served.archive = _archive({"app.py": b"print('changed')\n"})
        # Same identity and path, new content: only the index is dropped, so the
        # old text stays cached under the old hash and must not be served.
        agent_code.cache.delete("agent-code:index:archive:org:artifact")
        changed = agent_code.read_file(None, "app.py")
        assert changed["content"] == "print('changed')\n"

    def test_binary_file_never_loads_archive_once_indexed(self, served):
        agent_code.read_file(None, "blob.bin")
        calls = served.calls
        result = agent_code.read_file(None, "blob.bin")

        assert result["kind"] == agent_code.KIND_BINARY
        assert "content" not in result
        assert served.calls == calls
