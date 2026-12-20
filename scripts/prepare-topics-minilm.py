#!/usr/bin/env python3
"""Fetch the optional, pinned MiniLM files for offline Topics workers.

Run on a build host with Python 3.11 or later, using a new output directory.
The worker never downloads the model. Existing files are verified and kept.
"""

import argparse
import hashlib
import os
import tempfile
from pathlib import Path
from urllib.request import urlopen

REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
REPO = "sentence-transformers/all-MiniLM-L6-v2"
BASE = f"https://huggingface.co/{REPO}/resolve/{REVISION}"
FILES = {
    "onnx/model.onnx": (
        90_405_214,
        "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
    ),
    "tokenizer.json": (
        466_247,
        "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    ),
}


def verify(path: Path, size: int, digest: str) -> None:
    with path.open("rb") as data:
        if (
            os.fstat(data.fileno()).st_size != size
            or hashlib.file_digest(data, "sha256").hexdigest() != digest
        ):
            raise ValueError(f"Unexpected size or checksum for {path.name}")


def prepare(destination: Path, *, verify_only: bool) -> None:
    if not verify_only:
        destination.mkdir(parents=True, exist_ok=True)
    for source, (size, digest) in FILES.items():
        target = destination / Path(source).name
        if verify_only or target.exists():
            verify(target, size, digest)
        else:
            with tempfile.TemporaryDirectory(dir=destination) as stage:
                temporary = Path(stage) / target.name
                with urlopen(f"{BASE}/{source}", timeout=120) as response, temporary.open(
                    "xb"
                ) as output:
                    if not response.url.startswith("https://"):
                        raise ValueError("Model download redirected off HTTPS")
                    while block := response.read(1024 * 1024):
                        if output.tell() + len(block) > size:
                            raise ValueError(f"Oversized download for {target.name}")
                        output.write(block)
                verify(temporary, size, digest)
                # Publish only complete, verified files. Never replace a
                # concurrent operator's existing file or symbolic link.
                temporary.chmod(0o644)
                os.link(temporary, target)
        print(f"Verified {target.name}  {digest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--verify-only", action="store_true", help="Never use the network")
    args = parser.parse_args()
    prepare(args.directory, verify_only=args.verify_only)
