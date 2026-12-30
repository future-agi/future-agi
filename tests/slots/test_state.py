from slots.models import StateIdentity as RegistryStateIdentity
from slots.state import adapt_orchestrator_state, build_state_plan, volume_name

def test_slot_identity_keeps_trajectdb_default_database():
    identity = RegistryStateIdentity.for_slot(3)
    assert identity.trajectdb_database == "default"
    assert adapt_orchestrator_state(identity).trajectdb_database == "default"

def test_isolated_trajectdb_has_slot_scoped_volume_and_project():
    plan = build_state_plan(3, provider_slot=3, isolate_infra="trajectdb")
    assert plan.volume_for("trajectdb") == volume_name(3, "trajectdb")
    assert plan.project_for("trajectdb") == "futureagi-slot-03-trajectdb"
