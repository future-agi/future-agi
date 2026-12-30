from slots.cli import _parser

def test_cli_exposes_slot_lifecycle():
    assert _parser().parse_args(["up", "--slot", "1"]).action == "up"
