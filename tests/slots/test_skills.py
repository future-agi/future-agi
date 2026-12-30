from pathlib import Path

def test_slot_assets_are_present():
    root = Path(__file__).parents[2]
    assert (root / "slots" / "compose" / "trajectdb.yaml").is_file()
    assert (root / "slots" / "config" / "compose-catalog.yaml").is_file()
