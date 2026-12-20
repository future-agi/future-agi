"""Run the production credential helper from this checkout with python3 -I."""

import importlib.util
import sys
from pathlib import Path


def main() -> int:
    # Bind relative imports to this release, independently of installed packages.
    package = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        "_futureagi_production_compose",
        package / "admin_tokens.py",
        submodule_search_locations=[str(package)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
