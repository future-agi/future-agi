from futureagi_migrate.routing import *
def test_authoritative_routes():
    assert len(ROUTING_MAP)>=107
    assert route_for('spans').mechanism=='bulk-convert'
    assert route_for('curated_end_users').mechanism=='coordinator-http'
    assert route_for('model_hub_score').command.endswith('--target-prefix pg_')
    assert route_for('feedbacks').mechanism=='export-vectors'
    ok,missing=validate_broadcast_dimensions(BROADCAST_DIMENSION_TABLES); assert ok and not missing
    ok,missing=validate_broadcast_dimensions([]); assert not ok and len(missing)==12
