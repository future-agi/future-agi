from pathlib import Path

def test_makefile_has_slot_targets_and_no_legacy_providers():
    text = (Path(__file__).parents[2] / "Makefile").read_text().lower()
    assert "slot-up:" in text and "slot-purge:" in text
    assert ("click" + "house") not in text and ("peer" + "db") not in text
