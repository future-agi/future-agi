"""Every bundled ClickHouse server mounts the access-control pin.

deploy/clickhouse/config.d/zz-access-control.xml sets four
access_control_improvements settings to their ClickHouse 25.3 defaults, so a
different image or config cannot silently change them. The SQL workbench
principals rely on select_from_system_db_requires_grant: system tables need an
explicit grant (tracer/sql_workbench/tests/test_clickhouse.py checks the
effect on a live server).

Files are parsed, never run: no Docker, no ClickHouse.
"""

from __future__ import annotations

import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PIN = ROOT / "deploy" / "clickhouse" / "config.d" / "zz-access-control.xml"
CHART = ROOT / "deploy" / "helm" / "futureagi"
CHART_PIN = CHART / "files" / "clickhouse" / "config.d" / "zz-access-control.xml"
CHART_TEMPLATE = CHART / "templates" / "datastores" / "clickhouse.yaml"
TARGET = "/etc/clickhouse-server/config.d/zz-access-control.xml"
SERVER_IMAGE = "clickhouse/clickhouse-server"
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

# ClickHouse servers that deliberately run without the pin, with the reason.
SKIPPED: dict[tuple[str, str], str] = {
    # standalone automatic-update layout retains enrolled binds; the pin for
    # standalone ships as a separate update-qualified change (issue #5238
    # follow-up)
    ("docker-compose.yml", "clickhouse"): "standalone automatic-update layout",
    # Every ./ bind of this file must be a bin/update deployment file
    # (deploy/update/deployment-files.txt, kept complete by
    # deploy/tests/test_update_install_cli.py), so the pin ships with the
    # same update-qualified change as Standalone's.
    ("docker-compose.distributed.yml", "clickhouse"): "bin/update deployment files",
}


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
            if str(service.get("image") or "").startswith(SERVER_IMAGE):
                relative = path.relative_to(ROOT).as_posix()
                servers[(relative, name)] = (path, service)
    return servers


# Short syntax: SOURCE:TARGET or SOURCE:TARGET:MODE.
SHORT_MOUNT = re.compile(rf"(?P<source>.+):{re.escape(TARGET)}(?::(?P<mode>\w+))?")


def _pin_mount(path: Path, service: dict) -> tuple[Path, bool] | None:
    """(resolved host source, read-only) of the mount at TARGET, if any."""
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            if volume.get("target") != TARGET:
                continue
            source = str(volume.get("source", ""))
            read_only = bool(volume.get("read_only"))
        else:
            match = SHORT_MOUNT.fullmatch(str(volume))
            if match is None:
                continue
            source = match.group("source")
            read_only = match.group("mode") == "ro"
        # Compose resolves a relative source against the file's directory.
        return (path.parent / source).resolve(), read_only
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
        ("fi-collector/test/observed-catalog/replicated.yml", "replica1"),
    ):
        assert expected in servers, expected
    for key in NOT_A_SERVER:
        assert key in servers, f"stale NOT_A_SERVER entry {key}"
        service = servers[key][1]
        assert service.get("entrypoint"), f"{key} runs the image's server"
    for key in SKIPPED:
        assert key in servers, f"stale SKIPPED entry {key}"
    missing = []
    for key, (path, service) in sorted(servers.items()):
        if key in NOT_A_SERVER or key in SKIPPED:
            continue
        mount = _pin_mount(path, service)
        if mount is None:
            missing.append(key)
            continue
        source, read_only = mount
        assert source == PIN.resolve(), (key, str(source))
        assert read_only, key
    assert missing == [], f"ClickHouse servers without {TARGET}: {missing}"


def test_api_contracts_clickhouse_mounts_the_pin() -> None:
    """The workflow ClickHouse servers started by `docker run`, not Compose."""
    mount = (
        '-v "$GITHUB_WORKSPACE/deploy/clickhouse/config.d/zz-access-control.xml:'
        f'{TARGET}:ro"'
    )
    for name in ("api-contracts.yml", "contracts-regen.yml"):
        workflow = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert mount in workflow, name
