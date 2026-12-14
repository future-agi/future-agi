"""Security floor & deduplication regression checks for model_serving/requirements.txt."""

from __future__ import annotations

from pathlib import Path

from packaging.version import Version

REQUIREMENTS_FILE = (
    Path(__file__).resolve().parents[1] / "model_serving" / "requirements.txt"
)

MINIMUM_SAFE_VERSIONS = {
    "transformers": Version("4.48.0"),
    "starlette": Version("1.0.0"),
    "gunicorn": Version("22.0.0"),
    "jinja2": Version("3.1.6"),
    "pillow": Version("12.3.0"),
}


def _parse_pins() -> list[tuple[str, str | None]]:
    pins: list[tuple[str, str | None]] = []
    for raw in REQUIREMENTS_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "==" in line:
            name, ver = line.split("==", 1)
            pins.append((name.strip().lower(), ver.strip()))
        elif ">=" in line:
            name, ver = line.split(">=", 1)
            pins.append((name.strip().lower(), ver.strip()))
        else:
            pins.append((line.lower(), None))
    return pins


def test_model_serving_requirements_has_no_duplicate_packages():
    names = [name for name, _ in _parse_pins()]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    assert duplicates == [], f"Duplicate entries in requirements.txt: {duplicates}"


def test_model_serving_requirements_meets_cve_floors():
    pinned = dict(_parse_pins())
    for pkg, floor in MINIMUM_SAFE_VERSIONS.items():
        assert pkg in pinned, f"Expected {pkg} in model_serving/requirements.txt"
        raw_ver = pinned[pkg]
        assert raw_ver is not None, f"Expected explicit version pin for {pkg}"
        assert Version(raw_ver) >= floor, (
            f"{pkg}=={raw_ver} is below minimum safe floor {floor}"
        )
