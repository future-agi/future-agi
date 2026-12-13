"""Build each E2E stack image once per run and hand it to the legs.

E2E CI's heavy legs each built the same images from the same commit. In a
merge group the source-changed layers (the frontend bundle, the gateway
binary) missed the shared layer cache, so every leg rebuilt them.

`save` runs in the E2E images job, once per image. It bakes one target of
e2e/stack/docker-bake.hcl with the job's env and bake arguments, then writes
the image (docker save, zstd) and a manifest to a directory the job uploads
as an artifact. `load` runs in a leg, after the leg downloads the run's
artifacts into $RUNNER_TEMP/e2e-images (actions/download-artifact, the run's
own token: no extra permission). For each target the leg would bake, it finds
the artifact, checks it, loads it and tags it as the leg's bake would have.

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
from concurrent.futures import ThreadPoolExecutor

BAKE = ("docker", "buildx", "bake", "-f", "e2e/stack/docker-bake.hcl")
# These choose where the image goes and which caches the build reads; they
# never change the image itself.
NOT_THE_IMAGE = {"tags", "cache-from", "cache-to", "output"}
LOAD_SECONDS = 300
LOAD_CONCURRENCY = 2


class Refused(Exception):
    """A handed-over image cannot be used; the leg builds its own."""


def require(ok: bool, message: str) -> None:
    if not ok:
        raise Refused(message)


def _exports_docker_image(definition: dict) -> bool:
    """True for targets that load a tagged image into the local Docker store."""
    if not definition.get("tags"):
        return False
    outputs = definition.get("output")
    if outputs is None:
        return True
    return any(
        isinstance(entry, dict) and entry.get("type") == "docker" for entry in outputs
    )


def _strip_non_image(definition: dict) -> dict:
    return {key: value for key, value in definition.items() if key not in NOT_THE_IMAGE}


def _resolve_target_contexts(
    definition: dict,
    all_targets: dict[str, dict],
    seen: frozenset[str] = frozenset(),
) -> dict:
    """Inline `target:<name>` build-stage contexts so helper-target changes bust the artifact hash."""
    contexts = definition.get("contexts")
    if not isinstance(contexts, dict):
        return definition
    resolved_contexts: dict[str, object] = {}
    changed = False
    for ctx_name, ctx_ref in contexts.items():
        if isinstance(ctx_ref, str) and ctx_ref.startswith("target:"):
            dep_name = ctx_ref.removeprefix("target:")
            if dep_name in all_targets and dep_name not in seen:
                dep_resolved = _resolve_target_contexts(
                    all_targets[dep_name], all_targets, seen | {dep_name}
                )
                resolved_contexts[ctx_name] = _strip_non_image(dep_resolved)
                changed = True
                continue
        resolved_contexts[ctx_name] = ctx_ref
    if not changed:
        return definition
    return {**definition, "contexts": resolved_contexts}


def plan(args: list[str]) -> dict[str, dict]:
    """The resolved bake definition of each exported image target, with this job's env."""
    printed = subprocess.run(
        [*BAKE, "--print", *args], check=True, capture_output=True, text=True
    )
    baked = json.loads(printed.stdout)
    all_targets: dict[str, dict] = baked["target"]
    requested = (baked.get("group") or {}).get("default", {}).get("targets")
    if isinstance(requested, list):
        candidates = {
            name: all_targets[name] for name in requested if name in all_targets
        }
    else:
        candidates = all_targets
    return {
        name: _resolve_target_contexts(definition, all_targets, frozenset({name}))
        for name, definition in candidates.items()
        if _exports_docker_image(definition)
    }


def artifact_label(target: str, definition: dict) -> str:
    if target == "backend":
        variant = (definition.get("args") or {}).get("IMAGE_VARIANT") or "standard"
        return f"backend-{variant}"
    return target


def artifact_name(target: str, definition: dict) -> str:
    image = _strip_non_image(definition)
    digest = hashlib.sha256(json.dumps(image, sort_keys=True).encode()).hexdigest()
    return f"e2e-image-{artifact_label(target, definition)}-{digest[:16]}"


def checkout_sha() -> str:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    require(
        head == os.environ["GITHUB_SHA"],
        f"checkout {head} is not the run's commit {os.environ['GITHUB_SHA']}",
    )
    return head


def image_id(ref: str) -> str:
    inspected = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
        check=True,
        capture_output=True,
        text=True,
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
    subprocess.run(
        [
            "bash",
            "-o",
            "pipefail",
            "-c",
            'docker save "$1" | zstd -T0 -3 -q -o "$2"',
            "save",
            ref,
            str(directory / "image.tar.zst"),
        ],
        check=True,
    )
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


def read_manifest(
    target: str, definition: dict, directory: pathlib.Path, sha: str
) -> tuple[str, dict]:
    name = artifact_name(target, definition)
    require((directory / "manifest.json").is_file(), f"no artifact {name}")
    manifest = json.loads((directory / "manifest.json").read_text())
    require(
        manifest.get("run_id") == os.environ["GITHUB_RUN_ID"],
        f"{name} is from run {manifest.get('run_id')}",
    )
    require(
        manifest.get("sha") == sha,
        f"{name} was built from {manifest.get('sha')}, not {sha}",
    )
    require(
        manifest.get("target") == target and manifest.get("artifact") == name,
        f"{name} names another image",
    )
    return name, manifest


def load_one(
    target: str,
    definition: dict,
    directory: pathlib.Path,
    sha: str,
    manifest: dict | None = None,
) -> str:
    name, resolved = (
        (artifact_name(target, definition), manifest)
        if manifest is not None
        else read_manifest(target, definition, directory, sha)
    )
    with (directory / "image.tar.zst").open("rb") as archive:
        unpack = subprocess.Popen(
            ["zstd", "-d", "-q", "-c"], stdin=archive, stdout=subprocess.PIPE
        )
        try:
            loaded = subprocess.run(
                ["docker", "load", "-q"],
                stdin=unpack.stdout,
                capture_output=True,
                text=True,
                timeout=LOAD_SECONDS,
            )
        except subprocess.TimeoutExpired:
            unpack.kill()
            unpack.wait()
            raise
        finally:
            unpack.stdout.close()
        require(
            unpack.wait() == 0 and loaded.returncode == 0,
            f"docker load of {name} failed: {loaded.stderr.strip()}",
        )
    loaded_id = image_id(resolved["ref"])
    require(
        loaded_id == resolved["id"],
        f"{name} loaded as {loaded_id}, not the saved {resolved['id']}",
    )
    for tag in definition["tags"]:
        subprocess.run(["docker", "tag", loaded_id, tag], check=True)
        require(image_id(tag) == loaded_id, f"{tag} does not point at {loaded_id}")
    return f"{' '.join(definition['tags'])} {loaded_id}"


def load(args: list[str], workdir: pathlib.Path) -> None:
    sha = checkout_sha()
    targets = plan(args)
    prepared: list[tuple[str, dict, pathlib.Path, str, dict]] = []
    for target, definition in targets.items():
        name = artifact_name(target, definition)
        directory = workdir / name
        _, manifest = read_manifest(target, definition, directory, sha)
        prepared.append((target, definition, directory, name, manifest))

    def worker(item: tuple[str, dict, pathlib.Path, str, dict]) -> tuple[str, str]:
        target, definition, directory, name, manifest = item
        loaded = load_one(target, definition, directory, sha, manifest)
        shutil.rmtree(directory)
        return name, loaded

    if prepared:
        workers = min(LOAD_CONCURRENCY, len(prepared))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker, item) for item in prepared]
            for future in futures:
                name, loaded = future.result()
                print(f"Loaded {loaded} ({name})")
    print(
        f"Using the {len(targets)} images the E2E images job built from {sha} in this run."
    )


def main(argv: list[str]) -> int:
    command, *rest = argv
    if command == "save":
        save(pathlib.Path(rest[0]), rest[1:])
        return 0
    if command != "load":
        raise SystemExit(
            f"usage: {sys.argv[0]} save <outdir> <bake args> | load <bake args>"
        )
    # needs.e2e-images.result: the job runs only on events where every leg
    # builds (not pull requests, whose legs read the shared cache).
    if os.environ.get("E2E_IMAGES", "") in ("", "skipped"):
        print(
            f"No E2E images job in this {os.environ.get('GITHUB_EVENT_NAME')} run; this leg builds its own images."
        )
        return 1
    workdir = pathlib.Path(os.environ["RUNNER_TEMP"]) / "e2e-images"
    try:
        load(rest, workdir)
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
