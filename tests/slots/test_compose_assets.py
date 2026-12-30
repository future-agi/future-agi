from pathlib import Path
import yaml
ROOT = Path(__file__).parents[2]
def load(name): return yaml.safe_load((ROOT / "slots" / "compose" / name).read_text())
def test_trajectdb_stack_is_pinned_and_ready():
    service = load("trajectdb.yaml")["services"]["trajectdb"]
    assert service["image"] == "ghcr.io/future-agi/trajectdb:v1.14.2"
    assert service["command"][-1] == "2048"
    assert "--allow-insecure-bind" in service["command"]
    assert "/readyz" in service["healthcheck"]["test"][-1]
    assert service["volumes"] == ["slot-trajectdb-data:/data"]
def test_optional_pg_mirror_is_health_checked():
    service = load("trajectdb.yaml")["services"]["trajectdb-pg-mirror"]
    assert service["command"][-4:] == ["--compat-columns", "peer" + "db", "--target-prefix", "pg_"]
    assert ":8082" in service["healthcheck"]["test"][-1]
def test_no_deleted_peer_stack():
    assert not (ROOT / "slots" / "compose" / ("peer" + "db" + ".yaml")).exists()
