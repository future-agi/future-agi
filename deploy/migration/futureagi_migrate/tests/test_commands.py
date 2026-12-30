import pytest

from futureagi_migrate.commands import (
    UnsupportedOption,
    bulk_convert_command,
    pg_mirror_command,
    version_key,
)
from futureagi_migrate.routing import build_routing_map, plan_rows

BULK = {"out_dir": "out", "shards": 4, "cutoff_ts": "2026-12-30T00:00:00Z", "spans": ["a.jsonl", "b.jsonl"]}
MIRROR = {"target_url": "http://t", "slot": "s", "publication": "p", "tables": ["model_hub_score", "model_hub_cell"], "checkpoint": "c"}


def pairs(command):
    return dict(zip(command, command[1:]))


def test_versions_are_numbers_and_not_text():
    assert version_key("v1.14.10") > version_key("1.14.9") > version_key("1.14.2")
    for bad in ("", "1.14", "latest", "1.14.x"):
        with pytest.raises(ValueError):
            version_key(bad)


def test_1_14_2_gets_no_option_it_does_not_have():
    bulk = bulk_convert_command(**BULK)
    assert bulk[:2] == ["trajectdb", "bulk-convert"] and bulk.count("--spans") == 2
    mirror = pg_mirror_command(**MIRROR)
    assert pairs(mirror)["--compat-columns"] == "peerdb"
    for command in (bulk, mirror):
        assert not {"--broadcast-tables", "--snapshot-synced-at"} & set(command)
    for asked, build, options in (
        ({"broadcast_tables": "default"}, bulk_convert_command, BULK),
        ({"compat_columns": "peerdb-typed"}, pg_mirror_command, MIRROR),
        ({"snapshot_synced_at": "epoch"}, pg_mirror_command, MIRROR),
    ):
        with pytest.raises(UnsupportedOption, match="needs TrajectDB 1.14.10"):
            build(**options, **asked)


def test_1_14_10_keeps_types_and_reaches_every_shard():
    new = {"version": "v1.14.10"}
    bulk = bulk_convert_command(**BULK, **new, broadcast_tables="default", companions={"end_users": "u.jsonl"})
    assert pairs(bulk)["--broadcast-tables"] == "default"
    assert pairs(bulk)["--companion"] == "end_users=u.jsonl"
    mirror = pairs(pg_mirror_command(**MIRROR, **new))
    assert (mirror["--compat-columns"], mirror["--snapshot-synced-at"]) == ("peerdb-typed", "epoch")
    assert pairs(pg_mirror_command(**MIRROR, **new, compat_columns="peerdb"))["--compat-columns"] == "peerdb"


def test_a_table_every_shard_needs_is_not_converted_to_one():
    for table in ("end_users", "curated_end_users", "model_hub_cell"):
        with pytest.raises(UnsupportedOption, match="every shard"):
            bulk_convert_command(**BULK, companions={table: "x.jsonl"})
    with pytest.raises(ValueError, match="curated_traces"):
        bulk_convert_command(**BULK, companions={"traces": "x.jsonl"})


def test_the_plan_names_the_options_of_its_version():
    old, new = build_routing_map(), build_routing_map("1.14.10")
    assert set(old) == set(new)
    assert "--broadcast-tables" not in old["spans"].command
    assert "--broadcast-tables default" in new["spans"].command
    assert "--compat-columns peerdb " in old["model_hub_score"].command
    assert "--compat-columns peerdb-typed --snapshot-synced-at epoch" in new["model_hub_score"].command
    assert len(plan_rows("1.14.10")) == len(old)
