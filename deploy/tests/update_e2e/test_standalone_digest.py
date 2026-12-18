import subprocess
import unittest
from pathlib import Path


class StandaloneDigestTests(unittest.TestCase):
    def test_manifest_digest_lookups(self) -> None:
        script = Path(__file__).with_suffix(".sh")
        subprocess.run(["bash", str(script)], check=True)
