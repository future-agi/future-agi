from pathlib import Path
from tempfile import TemporaryDirectory
from slots.registry import RegistryStore
from slots.runtime import SlotRuntime

def test_slot_plan_always_has_private_trajectdb_and_backend():
    with TemporaryDirectory() as directory:
        runtime = SlotRuntime(RegistryStore(Path(directory)), Path.cwd(), lambda *_: "")
        plan = runtime.plan_up("1", "none", environment={"SLOTS_MEMORY_CAP_MIB": "64000"})
        assert plan.record is not None
        assert plan.record.providers["trajectdb"] == "slot-01-trajectdb"
        assert plan.record.providers["backend"] == "slot-01-backend"
        values = runtime.environment_for(plan.record)
        assert values["SLOT_TRAJECTDB_HOST"] == "futureagi-slot-01-trajectdb"
        assert values["SLOT_TRAJECTDB_PORT"] == "20102"

def test_slot_plan_uses_only_slot_compose_stack_for_private_databases():
    with TemporaryDirectory() as directory:
        runtime = SlotRuntime(RegistryStore(Path(directory)), Path.cwd(), lambda *_: "")
        plan = runtime.plan_up("2", "backend", environment={"SLOTS_MEMORY_CAP_MIB": "64000"})
        up = next(command for command in plan.commands if command.argv[-1] == "frontend" or "trajectdb.yaml" in " ".join(command.argv))
        assert any("trajectdb.yaml" in item for item in up.argv)
