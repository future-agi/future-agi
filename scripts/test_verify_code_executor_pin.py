"""scripts/verify-code-executor-pin.py offline: a fake Docker Hub, temporary pins and compose files."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "verify-code-executor-pin.py"
spec = importlib.util.spec_from_file_location("verify_code_executor_pin", SCRIPT)
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)

IMAGE = "futureagi/code-executor"
REVISION = "a" * 40


def digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


def blob(document: dict) -> bytes:
    return json.dumps(document, sort_keys=True).encode()


class FakeHub:
    """Docker Hub's token, manifests and blobs for one two-platform index."""

    def __init__(self, revisions: dict | None = None) -> None:
        self.bodies: dict[str, bytes] = {}
        entries = []
        for arch in ("amd64", "arm64"):
            labels = {verify.REVISION: (revisions or {}).get(arch, REVISION), verify.VERSION: "v1.2.3"}
            config = self.add(blob({"architecture": arch, "config": {"Labels": labels}}))
            manifest = self.add(blob({"mediaType": verify.MANIFEST_TYPES[0], "config": {"digest": config}}))
            entries.append({"digest": manifest, "platform": {"os": "linux", "architecture": arch}})
        entries.append({"digest": self.add(b"{}"), "platform": {"os": "unknown", "architecture": "unknown"}})
        self.platforms = {f"linux/{e['platform']['architecture']}": e["digest"] for e in entries[:2]}
        self.index = self.add(blob({"mediaType": verify.INDEX_TYPES[0], "manifests": entries}))

    def add(self, body: bytes) -> str:
        self.bodies[digest(body)] = body
        return digest(body)

    def get(self, url: str, headers: dict, auth: str = "") -> bytes:
        if url.startswith("https://auth.docker.io/token"):
            return b'{"token": "synthetic-token"}'
        assert auth == "synthetic-token", url
        return self.bodies[url.rsplit("/", 1)[1]]


class VerifyPinTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)

    def pin(self, hub: FakeHub, **changes) -> Path:
        record = {"image": IMAGE, "version": "v1.2.3", "digest": hub.index, "revision": REVISION,
                  "platforms": hub.platforms, **changes}
        path = self.dir / "pin.json"
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def run_registry(self, hub: FakeHub, pin: Path, *extra: str) -> tuple[int, str]:
        with mock.patch.object(verify.Registry, "_get", staticmethod(hub.get)), \
                mock.patch("sys.stderr") as stderr, mock.patch("sys.stdout"):
            code = verify.main(["--pin", str(pin), "--source", "registry", *extra])
        return code, "".join(call.args[0] for call in stderr.write.call_args_list)

    def test_every_platform_at_the_pinned_revision_passes(self) -> None:
        hub = FakeHub()
        self.assertEqual(self.run_registry(hub, self.pin(hub)), (0, ""))

    def test_one_platform_at_another_revision_fails(self) -> None:
        hub = FakeHub({"arm64": "b" * 40})
        code, errors = self.run_registry(hub, self.pin(hub))
        self.assertEqual(code, 1)
        self.assertIn("linux/arm64: revision label", errors)
        self.assertNotIn("linux/amd64", errors)

    def test_another_version_label_fails(self) -> None:
        hub = FakeHub()
        code, errors = self.run_registry(hub, self.pin(hub, version="v1.2.4"))
        self.assertEqual(code, 1)
        self.assertIn("version label", errors)

    def test_content_that_does_not_hash_to_its_digest_fails(self) -> None:
        hub = FakeHub()
        hub.bodies[hub.index] = hub.bodies[hub.index] + b" "
        code, errors = self.run_registry(hub, self.pin(hub))
        self.assertEqual(code, 1)
        self.assertIn("returned content whose digest is", errors)

    def test_platforms_other_than_the_record_fail(self) -> None:
        hub = FakeHub()
        code, errors = self.run_registry(hub, self.pin(hub, platforms={"linux/amd64": hub.platforms["linux/amd64"]}))
        self.assertEqual(code, 1)
        self.assertIn("lists platforms", errors)

    def test_compose_default_must_be_the_pin(self) -> None:
        hub = FakeHub()
        good = self.dir / "good.yml"
        good.write_text("services:\n  code-executor:\n"
                        f"    image: {IMAGE}:${{CODE_EXECUTOR_VERSION:-v1.2.3@{hub.index}}}\n")
        stale = self.dir / "stale.yml"
        stale.write_text(f"services:\n  code-executor:\n    image: {IMAGE}:${{CODE_EXECUTOR_VERSION:-latest}}\n")
        self.assertEqual(self.run_registry(hub, self.pin(hub), "--compose", str(good)), (0, ""))
        code, errors = self.run_registry(hub, self.pin(hub), "--compose", str(good), str(stale))
        self.assertEqual(code, 1)
        self.assertIn(f"{stale}: the compose default is latest", errors)

    def test_malformed_pin_fails_before_any_read(self) -> None:
        hub = FakeHub()
        get = mock.Mock(side_effect=AssertionError("no read expected"))
        with mock.patch.object(verify.Registry, "_get", staticmethod(get)), mock.patch("sys.stderr"):
            self.assertEqual(verify.main(["--pin", str(self.pin(hub, revision="HEAD"))]), 1)
        get.assert_not_called()

    def test_repository_compose_defaults_are_the_repository_pin(self) -> None:
        pin = verify.load_pin(verify.DEFAULT_PIN)
        self.assertEqual(pin["image"], IMAGE)
        files = [verify.ROOT / name for name in ("docker-compose.yml", "docker-compose.distributed.yml")]
        self.assertEqual(verify.verify_compose(pin, files), [])


if __name__ == "__main__":
    unittest.main()
