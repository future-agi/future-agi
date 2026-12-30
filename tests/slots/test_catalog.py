from slots.catalog import CATALOG, expand_services, parse_isolated_infra, parse_services, private_ports

def test_trajectdb_is_a_slot_provider_and_backend_dependency():
    assert CATALOG["backend"].dependencies == ("trajectdb",)
    assert "trajectdb" in expand_services("backend")

def test_service_validation_and_slot_ports():
    assert parse_services("backend,collector") == ("backend", "collector")
    assert parse_isolated_infra("postgres,trajectdb") == ("postgres", "trajectdb")
    assert private_ports(3, ("trajectdb",))["trajectdb"] == 20302

def test_invalid_services_rejected():
    import pytest
    with pytest.raises(ValueError): parse_services("backend,backend")
