from pathlib import Path

def test_slots_and_makefile_have_no_removed_stack_references():
    root = Path(__file__).parents[2]
    files = list((root / "slots").rglob("*")) + [root / "Makefile"]
    legacy = []
    for path in files:
        if path.is_file() and path.suffix not in {".pyc"}:
            text = path.read_text(errors="ignore").lower()
            for token in ("click" + "house", "peer" + "db"):
                if token in text and not (path.name == "trajectdb.yaml" and token == "peer" + "db" and "compat-columns" in text):
                    legacy.append((str(path), token))
    assert legacy == []
