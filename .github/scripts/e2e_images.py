"""Build each E2E stack image once per run and hand it to the legs.

E2E CI's heavy legs each built the same images from the same commit. In a
merge group the source-changed layers (the frontend bundle, the gateway
binary) missed the shared layer cache, so every leg rebuilt them.

`save` runs in the E2E images job, once per image. It bakes one target of
e2e/stack/docker-bake.hcl with the job's env and bake arguments, then writes
the image (docker save, zstd) and a manifest to a directory the job uploads
as an artifact. `load` runs in a leg. For each target the leg would bake, it
downloads the artifact, checks it, loads it and tags it as the leg's bake
would have.

The artifact name is the target plus a hash of its resolved bake definition
(`bake --print`, without tags, cache and output, which do not change the
image). A leg therefore finds only an image built with its own build args
and Dockerfile. The manifest binds the image to this run and commit, and the
loaded image ID must equal the one the donor saved.

`load` exits 0 only when every target is loaded. Otherwise it prints one
line saying why and exits 1, and the leg bakes all its images itself, as it
did before. It never leaves a leg without images.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys

BAKE = ("docker", "buildx", "bake", "-f", "e2e/stack/docker-bake.hcl")
# These choose where the image goes and which caches the build reads; they
# never change the image itself.
NOT_THE_IMAGE = {"tags", "cache-from", "cache-to", "output"}
DOWNLOAD_SECONDS = 300
LOAD_SECONDS = 300


class Refused(Exception):
    """A handed-over image cannot be used; the leg builds its own."""


def require(ok: bool, message: str) -> None:
    if not ok:
        raise Refused(message)


def plan(args: list[str]) -> dict[str, dict]:
    """The resolved bake definition of each target, with this job's env."""
    printed = subprocess.run([*BAKE, "--print", *args], check=True, capture_output=True, text=True)
    return json.loads(printed.stdout)["target"]


def artifact_name(target: str, definition: dict) -> str:
    image = {key: value for key, value in definition.items() if key not in NOT_THE_IMAGE}
    digest = hashlib.sha256(json.dumps(image, sort_keys=True).encode()).hexdigest()
    return f"e2e-image-{target}-{digest[:16]}"


def checkout_sha() -> str:
    head = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    require(head == os.environ["GITHUB_SHA"], f"checkout {head} is not the run's commit {os.environ['GITHUB_SHA']}")
    return head


def image_id(ref: str) -> str:
    inspected = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", ref], check=True, capture_output=True, text=True
    )
    return inspected.stdout.strip()


def save(outdir: pathlib.Path, args: list[str]) -> None:
    sha = checkout_sha()
    targets = plan(args)
    require(len(targets) == 1, f"save takes one target, got {sorted(targets)}")
    [(target, definition)] = targets.items()
    name = artifact_name(target, definition)
    subprocess.run([*BAKE, *args], check=True)
    ref = definition["tags"][0]
    directory = outdir / name
    directory.mkdir(parents=True)
    with (directory / "image.tar.zst").open("wb") as archive:
        dump = subprocess.Popen(["docker", "save", ref], stdout=subprocess.PIPE)
        packed = subprocess.run(["zstd", "-T0", "-3", "-q", "-c"], stdin=dump.stdout, stdout=archive, check=False)
        dump.stdout.close()
        require(dump.wait() == 0 and packed.returncode == 0, f"docker save {ref} failed")
    manifest = {
        "run_id": os.environ["GITHUB_RUN_ID"],
        "sha": sha,
        "target": target,
        "artifact": name,
        "ref": ref,
        "id": image_id(ref),
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest))
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"name={name}\npath={directory}\n")


def download(names: list[str], workdir: pathlib.Path, token: str) -> None:
    """All of a leg's artifacts at once; the backend one dominates."""
    run = os.environ["GITHUB_RUN_ID"]
    repo = os.environ["GITHUB_REPOSITORY"]
    pulls = {
        name: subprocess.Popen(
            ["gh", "run", "download", run, "-R", repo, "-n", name, "-D", str(workdir / name)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            # Only gh gets the job token; docker, git and zstd never see it.
            env={**os.environ, "GH_TOKEN": token},
        )
        for name in names
    }
    failed = []
    for name, pull in pulls.items():
        try:
            _, err = pull.communicate(timeout=DOWNLOAD_SECONDS)
        except subprocess.TimeoutExpired:
            pull.kill()
            pull.communicate()
            failed.append(f"{name} (timed out)")
            continue
        if pull.returncode != 0:
            reason = err.strip().splitlines()[-1] if err.strip() else f"gh exited {pull.returncode}"
            failed.append(f"{name} ({reason})")
    require(not failed, "no artifact " + ", ".join(failed))


def load_one(target: str, definition: dict, directory: pathlib.Path, sha: str) -> str:
    manifest = json.loads((directory / "manifest.json").read_text())
    name = artifact_name(target, definition)
    require(manifest.get("run_id") == os.environ["GITHUB_RUN_ID"], f"{name} is from run {manifest.get('run_id')}")
    require(manifest.get("sha") == sha, f"{name} was built from {manifest.get('sha')}, not {sha}")
    require(manifest.get("target") == target and manifest.get("artifact") == name, f"{name} names another image")
    with (directory / "image.tar.zst").open("rb") as archive:
        unpack = subprocess.Popen(["zstd", "-d", "-q", "-c"], stdin=archive, stdout=subprocess.PIPE)
        try:
            loaded = subprocess.run(
                ["docker", "load", "-q"], stdin=unpack.stdout, capture_output=True, text=True, timeout=LOAD_SECONDS
            )
        except subprocess.TimeoutExpired:
            unpack.kill()
            raise
        finally:
            unpack.stdout.close()
        require(unpack.wait() == 0 and loaded.returncode == 0, f"docker load of {name} failed: {loaded.stderr.strip()}")
    loaded_id = image_id(manifest["ref"])
    require(loaded_id == manifest["id"], f"{name} loaded as {loaded_id}, not the saved {manifest['id']}")
    for tag in definition["tags"]:
        subprocess.run(["docker", "tag", loaded_id, tag], check=True)
        require(image_id(tag) == loaded_id, f"{tag} does not point at {loaded_id}")
    return f"{' '.join(definition['tags'])} {loaded_id}"


def load(args: list[str], workdir: pathlib.Path, token: str) -> None:
    sha = checkout_sha()
    targets = plan(args)
    names = {target: artifact_name(target, definition) for target, definition in targets.items()}
    download(list(names.values()), workdir, token)
    for target, definition in targets.items():
        print(f"Loaded {load_one(target, definition, workdir / names[target], sha)} ({names[target]})")
        shutil.rmtree(workdir / names[target])
    print(f"Using the {len(targets)} images the E2E images job built from {sha} in this run.")


def main(argv: list[str]) -> int:
    command, *rest = argv
    if command == "save":
        save(pathlib.Path(rest[0]), rest[1:])
        return 0
    if command != "load":
        raise SystemExit(f"usage: {sys.argv[0]} save <outdir> <bake args> | load <bake args>")
    # needs.e2e-images.result: the job runs only on events where every leg
    # builds (not pull requests, whose legs read the shared cache).
    if os.environ.get("E2E_IMAGES", "") in ("", "skipped"):
        print(f"No E2E images job in this {os.environ.get('GITHUB_EVENT_NAME')} run; this leg builds its own images.")
        return 1
    token = os.environ.pop("GH_TOKEN", "")
    workdir = pathlib.Path(os.environ["RUNNER_TEMP"]) / "e2e-images"
    try:
        load(rest, workdir, token)
        return 0
    except Exception as error:  # noqa: BLE001 - any failure falls back to the leg's own build, logged
        # The one line a reader of the leg's log needs; the bake follows it.
        print(
            f"::warning title=E2E images::Not using the handed-over images ({type(error).__name__}: {error}); "
            "this leg builds its own."
        )
        return 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
