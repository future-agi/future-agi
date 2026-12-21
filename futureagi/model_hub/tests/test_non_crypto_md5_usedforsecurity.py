import ast
from pathlib import Path


TARGET_FILES = [
    Path(__file__).resolve().parents[1] / "views" / "experiments.py",
    Path(__file__).resolve().parents[2] / "tfc" / "temporal" / "simulate" / "activities.py",
]


def _md5_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    calls = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "md5"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "hashlib"
        ):
            calls.append(node)
    return calls


def test_non_crypto_md5_calls_pass_usedforsecurity_false():
    for path in TARGET_FILES:
        calls = _md5_calls(path)
        assert calls, f"Expected at least one hashlib.md5 call in {path.name}"
        for call in calls:
            kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
            assert "usedforsecurity" in kw, (
                f"hashlib.md5 call at {path.name}:{call.lineno} missing usedforsecurity=False"
            )
            assert isinstance(kw["usedforsecurity"], ast.Constant) and kw["usedforsecurity"].value is False, (
                f"hashlib.md5 call at {path.name}:{call.lineno} must pass usedforsecurity=False"
            )
