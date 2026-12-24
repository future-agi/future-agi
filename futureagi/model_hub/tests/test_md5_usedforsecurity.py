"""Verify non-cryptographic MD5 calls pass usedforsecurity=False."""

import ast
from pathlib import Path

FUTUREAGI_ROOT = Path(__file__).resolve().parents[2]


def _md5_calls_missing_flag(rel_path: str) -> list[int]:
    source = (FUTUREAGI_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)
    missing: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_hashlib_md5 = (
            isinstance(func, ast.Attribute)
            and func.attr == "md5"
            and isinstance(func.value, ast.Name)
            and func.value.id == "hashlib"
        )
        if not is_hashlib_md5:
            continue
        has_flag = any(
            kw.arg == "usedforsecurity"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is False
            for kw in node.keywords
        )
        if not has_flag:
            missing.append(node.lineno)
    return missing


def test_non_crypto_md5_calls_pass_usedforsecurity_false():
    assert _md5_calls_missing_flag("model_hub/views/experiments.py") == []
    assert _md5_calls_missing_flag("tfc/temporal/simulate/activities.py") == []
