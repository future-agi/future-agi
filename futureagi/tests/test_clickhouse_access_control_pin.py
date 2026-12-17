"""Every bundled ClickHouse server carries the access-control pin.

deploy/clickhouse/config.d/zz-access-control.xml sets four
access_control_improvements settings to their ClickHouse 25.3 defaults, so a
different image or config cannot silently change them. The SQL workbench
principals rely on select_from_system_db_requires_grant: system tables need an
explicit grant (tracer/sql_workbench/tests/test_clickhouse.py checks the
effect on a live server).

A server carries the pin when it mounts that file, or, in the bin/update
layout, which cannot gain a mount, when it mounts a retained deployment file
(deploy/update/deployment-files.txt) whose <access_control_improvements> block
equals the canonical one.

Files are parsed, never run: no Docker, no ClickHouse.
"""

from __future__ import annotations

import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PIN = ROOT / "deploy" / "clickhouse" / "config.d" / "zz-access-control.xml"
CHART = ROOT / "deploy" / "helm" / "futureagi"
CHART_PIN = CHART / "files" / "clickhouse" / "config.d" / "zz-access-control.xml"
CHART_TEMPLATE = CHART / "templates" / "datastores" / "clickhouse.yaml"
TARGET = "/etc/clickhouse-server/config.d/zz-access-control.xml"
CONFIG_DIR = "/etc/clickhouse-server/config.d/"
RETAINED_LIST = ROOT / "deploy" / "update" / "deployment-files.txt"
# Retained ClickHouse config files that carry a copy of the canonical block.
# bin/update keeps the enrolled mounts, so the pin cannot be a new bind there.
FOLDED = (
    ROOT / "futureagi" / ".ci" / "clickhouse-storage-policy.xml",
    CHART / "files" / "clickhouse" / "config.d" / "storage-policy.xml",
)
SERVER_IMAGE = "clickhouse/clickhouse-server"
# CI pulls Docker Hub images through Google's Docker Hub mirror under the same
# repository path, so a mirror.gcr.io/ name is the same server image.
DOCKER_HUB_MIRROR = "mirror.gcr.io/"
SETTINGS = (
    "users_without_row_policies_can_read_rows",
    "on_cluster_queries_require_cluster_grant",
    "select_from_system_db_requires_grant",
    "select_from_information_schema_requires_grant",
)

# (compose file, service) pairs that use the server image but run no
# ClickHouse server, so they need no pin. Keep each reason current.
NOT_A_SERVER = {
    ("docker-compose.distributed.yml", "property-catalog-clickhouse-bootstrap"): (
        "a client: its entrypoint runs the observed-attribute index bootstrap"
    ),
    ("fi-collector/test/observed-catalog/replicated.yml", "keeper"): (
        "runs clickhouse-keeper (entrypoint), not the server"
    ),
}

# E2E overlay stanzas that set image: only to pull their base service's image
# through DOCKER_HUB_MIRROR. Compose merges each over the base service, which
# this test checks (its pin mount or folded file is what the merged service
# runs), so the overlay is checked against its base instead: it must name the
# same image and must not mount anything else at the pin's target.
MIRROR_IMAGE_OVERLAYS = {
    ("e2e/stack/docker-compose.e2e.yml", "clickhouse"): (
        "docker-compose.distributed.yml",
        "clickhouse",
    ),
    ("e2e/stack/docker-compose.e2e.yml", "property-catalog-clickhouse-bootstrap"): (
        "docker-compose.distributed.yml",
        "property-catalog-clickhouse-bootstrap",
    ),
    ("e2e/stack/docker-compose.standalone-e2e.yml", "clickhouse"): (
        "docker-compose.yml",
        "clickhouse",
    ),
}


def _image(service: dict) -> str:
    """The service's image name, with a leading DOCKER_HUB_MIRROR removed."""
    image = str(service.get("image") or "")
    return image.removeprefix(DOCKER_HUB_MIRROR)


class _ComposeLoader(yaml.SafeLoader):
    """safe_load plus Compose's merge tags (!reset, !override) as plain values."""


def _tagged(loader, _suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _tagged)


def _compose_files() -> list[Path]:
    # Tracked files only: an untracked checkout (futureagi/ee, a venv) is not
    # the repository's. No git is a failure, not an empty list.
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.yml", "*.yaml"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    found = []
    for relative in filter(None, listed.split("\0")):
        # Never searched: CI workflows and other dot-directories.
        if any(part.startswith(".") for part in relative.split("/")[:-1]):
            continue
        path = ROOT / relative
        text = path.read_text(encoding="utf-8", errors="replace")
        if SERVER_IMAGE in text and re.search(r"(?m)^services:", text):
            found.append(path)
    return sorted(found)


def _server_services() -> dict[tuple[str, str], tuple[Path, dict]]:
    servers = {}
    for path in _compose_files():
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)
        services = document.get("services") if isinstance(document, dict) else None
        if not isinstance(services, dict):
            continue
        for name, service in services.items():
            if not isinstance(service, dict):
                continue
            if _image(service).startswith(SERVER_IMAGE):
                relative = path.relative_to(ROOT).as_posix()
                servers[(relative, name)] = (path, service)
    return servers


# Short syntax: SOURCE:TARGET or SOURCE:TARGET:MODE.
SHORT_MOUNT = re.compile(r"(?P<source>.+?):(?P<target>/[^:]*)(?::(?P<mode>\w+))?")


def _mounts(path: Path, service: dict) -> list[tuple[str, Path, bool]]:
    """(target, resolved host source, read-only) of each bind-style mount."""
    found = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            target = str(volume.get("target", ""))
            source = str(volume.get("source", ""))
            read_only = bool(volume.get("read_only"))
        else:
            match = SHORT_MOUNT.fullmatch(str(volume))
            if match is None:
                continue
            target = match.group("target")
            source = match.group("source")
            read_only = match.group("mode") == "ro"
        if not source.startswith((".", "/")):
            continue  # a named volume
        # Compose resolves a relative source against the file's directory.
        found.append((target, (path.parent / source).resolve(), read_only))
    return found


def _pin_mount(path: Path, service: dict) -> tuple[Path | None, bool] | None:
    """(resolved host source or None, read-only) of any mount at TARGET.

    Every volume entry is inspected before any source or mode filtering, so an
    interpolated, named or unusually moded mount at the canonical target is
    still checked here (an unresolvable source is None and fails the caller),
    instead of falling through to the folded-file fallback.
    """
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            if str(volume.get("target", "")) != TARGET:
                continue
            source = str(volume.get("source", ""))
            read_only = bool(volume.get("read_only"))
        else:
            text = str(volume)
            if text == TARGET or text.startswith(f"{TARGET}:"):
                # An anonymous volume at the target: no host file to check.
                return None, False
            head, found, rest = text.partition(f":{TARGET}")
            if not found or (rest and not rest.startswith(":")):
                continue
            source = head
            read_only = "ro" in rest[1:].split(",")
        resolved = (
            (path.parent / source).resolve() if source.startswith((".", "/")) else None
        )
        return resolved, read_only
    return None


def _block(path: Path) -> list | None:
    """The <access_control_improvements> section as comparable data, or None."""
    root = ET.parse(path).getroot()
    sections = root.findall("access_control_improvements")
    if not sections:
        return None
    assert len(sections) == 1, path
    section = sections[0]
    # Child order is not meaning: ClickHouse reads each setting by name.
    children = sorted(
        (c.tag, sorted(c.attrib.items()), (c.text or "").strip()) for c in section
    )
    return [(section.tag, sorted(section.attrib.items()), "")] + children


def _retained() -> set[Path]:
    names = [
        line.strip()
        for line in RETAINED_LIST.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    return {(ROOT / name).resolve() for name in names}


def _folded_pin_mount(path: Path, service: dict) -> Path | None:
    """A retained config.d file the server mounts read-only whose block is the pin."""
    canonical = _block(PIN)
    retained = _retained()
    for target, source, read_only in _mounts(path, service):
        if (
            target.startswith(CONFIG_DIR)
            and target.endswith(".xml")
            and read_only
            and source in retained
            and source.is_file()
            and _block(source) == canonical
        ):
            return source
    return None


def test_pin_sets_the_four_settings_to_true_with_a_plain_merge() -> None:
    root = ET.parse(PIN).getroot()
    assert root.tag == "clickhouse"
    assert root.attrib == {}
    assert [child.tag for child in root] == ["access_control_improvements"]
    section = root.find("access_control_improvements")
    # No replace/remove attribute: the file merges into the server's config.
    assert section.attrib == {}
    assert [child.tag for child in section] == list(SETTINGS)
    for child in section:
        assert child.attrib == {}, child.tag
        assert (child.text or "").strip() == "true", child.tag
    assert b"\r" not in PIN.read_bytes()


def test_helm_chart_ships_the_same_bytes() -> None:
    assert CHART_PIN.read_bytes() == PIN.read_bytes()


def test_helm_bundled_clickhouse_mounts_the_pin() -> None:
    text = CHART_TEMPLATE.read_text(encoding="utf-8")
    files_get = '.Files.Get "files/clickhouse/config.d/zz-access-control.xml"'
    # Once for the ConfigMap key, once for the checksum that rolls the pod.
    assert text.count(files_get) == 2
    assert "  zz-access-control.xml: |\n" in text
    mount = (
        f"              mountPath: {TARGET}\n"
        "              subPath: zz-access-control.xml\n"
        "              readOnly: true\n"
    )
    assert mount in text
    # Unconditional: not inside the lowMemory block.
    block = text.split("{{- if $bundled.lowMemory }}")
    assert all(files_get not in part.split("{{- end }}")[0] for part in block[1:])
    assert all(TARGET not in part.split("{{- end }}")[0] for part in block[1:])


def test_every_bundled_clickhouse_server_mounts_the_pin() -> None:
    servers = _server_services()
    # The walk really found the stacks this test exists for.
    for expected in (
        ("docker-compose.yml", "clickhouse"),
        ("docker-compose.distributed.yml", "clickhouse"),
        ("futureagi/docker-compose.test.yml", "test-clickhouse"),
        ("fi-collector/benchmark/ci-compose.yml", "clickhouse"),
        ("fi-collector/test/observed-catalog/replicated.yml", "replica1"),
    ):
        assert expected in servers, expected
    for overlay, base in MIRROR_IMAGE_OVERLAYS.items():
        assert overlay in servers, f"stale MIRROR_IMAGE_OVERLAYS entry {overlay}"
        assert base in servers, (overlay, base)
        overlay_path, overlay_service = servers[overlay]
        assert _image(overlay_service) == _image(servers[base][1]), overlay
        mount = _pin_mount(overlay_path, overlay_service)
        if mount is not None:
            assert mount == (PIN.resolve(), True), (overlay, str(mount[0]))
    for key in NOT_A_SERVER:
        assert key in servers, f"stale NOT_A_SERVER entry {key}"
        service = servers[key][1]
        assert service.get("entrypoint"), f"{key} runs the image's server"
    missing = []
    for key, (path, service) in sorted(servers.items()):
        if key in NOT_A_SERVER or key in MIRROR_IMAGE_OVERLAYS:
            continue
        mount = _pin_mount(path, service)
        if mount is None:
            if _folded_pin_mount(path, service) is None:
                missing.append(key)
            continue
        source, read_only = mount
        assert source == PIN.resolve(), (key, str(source))
        assert read_only, key
    assert missing == [], f"ClickHouse servers without {TARGET}: {missing}"


@pytest.mark.parametrize(
    "volume",
    [
        "${CH_ACCESS_FILE:-./local.xml}:" + TARGET + ":ro",
        "./other.xml:" + TARGET + ":ro,z",
        "~/access.xml:" + TARGET + ":ro",
        {"type": "volume", "source": "named", "target": TARGET, "read_only": True},
        TARGET,
    ],
)
def test_any_mount_at_the_canonical_target_is_checked(volume) -> None:
    # A mount at the pin's target sorts after the folded file and wins the
    # config.d merge, so it must be the canonical file, never skipped.
    mount = _pin_mount(ROOT / "docker-compose.yml", {"volumes": [volume]})
    assert mount is not None
    assert mount[0] != PIN.resolve()


def test_bin_update_servers_carry_the_pin_in_a_retained_file() -> None:
    servers = _server_services()
    for key in (
        ("docker-compose.yml", "clickhouse"),
        ("docker-compose.distributed.yml", "clickhouse"),
    ):
        path, service = servers[key]
        # No new bind: the layout bin/update enrolled has no zz-access-control mount.
        assert _pin_mount(path, service) is None, key
        folded = _folded_pin_mount(path, service)
        assert folded is not None, key
        assert folded in {f.resolve() for f in FOLDED}, (key, str(folded))


def test_folded_blocks_equal_the_canonical_block() -> None:
    canonical = _block(PIN)
    assert canonical is not None
    assert canonical[1:] == sorted((name, [], "true") for name in SETTINGS)
    retained = _retained()
    for folded in FOLDED:
        assert folded.resolve() in retained or folded.is_relative_to(CHART), folded
        assert _block(folded) == canonical, folded
        assert b"\r" not in folded.read_bytes(), folded


def test_api_contracts_clickhouse_mounts_the_pin() -> None:
    """The workflow ClickHouse servers started by `docker run`, not Compose."""
    mount = (
        '-v "$GITHUB_WORKSPACE/deploy/clickhouse/config.d/zz-access-control.xml:'
        f'{TARGET}:ro"'
    )
    for name in ("api-contracts.yml", "contracts-regen.yml"):
        workflow = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert mount in workflow, name
