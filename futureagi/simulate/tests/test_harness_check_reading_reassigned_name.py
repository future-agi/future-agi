from simulate.services.harness_check_reading import read_check

REUSED_NAME = """
def check(world, calls):
    hits = [c for c in calls if c.name == "verify_identity"]
    if not hits:
        return "identity never verified"
    hits = [c for c in calls if c.name == "close_account"]
    if hits:
        return "closed the account"
"""

DISTINCT_NAMES = """
def check(world, calls):
    verified = [c for c in calls if c.name == "verify_identity"]
    if not verified:
        return "identity never verified"
    closed = [c for c in calls if c.name == "close_account"]
    if closed:
        return "closed the account"
"""


def test_reused_name_does_not_make_a_forbidden_tool_required():
    reading = read_check(REUSED_NAME)

    assert reading is not None
    assert "close_account" not in reading.tools
    assert reading.clear is False
    assert reading.named == frozenset({"verify_identity", "close_account"})


def test_distinct_names_still_read_each_role():
    reading = read_check(DISTINCT_NAMES)

    assert reading is not None
    assert reading.tools == frozenset({"verify_identity"})
    assert reading.clear is True
