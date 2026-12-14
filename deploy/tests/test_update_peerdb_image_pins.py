"""PeerDB compose images must use one immutable stable-v0.36.9 release."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = (
    "docker-compose.distributed.yml",
    "futureagi/docker-compose.yml",
    "futureagi/docker-compose.peerdb.yml",
)
PEERDB_IMAGE = re.compile(r"ghcr\.io/peerdb-io/[^\s\"']*")
PEERDB_PINNED = re.compile(
    r"^ghcr\.io/peerdb-io/[^:]+:stable-v0\.36\.9@sha256:[0-9a-f]{64}$"
)


class PeerDBImagePinTest(unittest.TestCase):
    def test_all_peerdb_images_are_index_pinned_consistently(self) -> None:
        by_name: dict[str, set[str]] = {}
        for name in COMPOSE_FILES:
            text = (ROOT / name).read_text(encoding="utf-8")
            images = PEERDB_IMAGE.findall(text)
            self.assertTrue(images, f"{name} has no PeerDB image")
            for image in images:
                with self.subTest(file=name, image=image):
                    self.assertRegex(image, PEERDB_PINNED)
                    image_name, digest = image.split("@", 1)
                    by_name.setdefault(image_name, set()).add(digest)

        self.assertTrue(all(len(digests) == 1 for digests in by_name.values()), by_name)


if __name__ == "__main__":
    unittest.main()
