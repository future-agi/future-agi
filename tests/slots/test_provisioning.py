from pathlib import Path
from slots.provisioning import build_provision_plan, build_purge_plan, provision_state
from slots.state import build_state_plan

def test_schema_provisioning_is_http_compose_runner():
    plan = provision_state(3, provider_slot=3, state_dir=Path("/tmp/state"))
    schema = next(command for command in plan.commands if command.operation == "apply_trajectdb_schema")
    assert schema.argv[-1] == "trajectdb-schema-init"
    assert any("trajectdb.yaml" in item for item in schema.argv)
    assert "trajectdb.yaml" in " ".join(schema.argv)

def test_trajectdb_isolated_start_uses_private_volume():
    plan = build_provision_plan(build_state_plan(3, provider_slot=3, isolate_infra="trajectdb"), state_dir=Path("/tmp/state"))
    assert any(command.target == "futureagi_slot_03_trajectdb_data" for command in plan.commands)
    assert not any(command.operation == "apply_trajectdb_schema" for command in plan.commands)

def test_purge_does_not_drop_trajectdb_database():
    plan = build_purge_plan(build_state_plan(3, provider_slot=3), confirm=3)
    assert not any(command.operation == "drop_trajectdb_database" for command in plan.commands)
