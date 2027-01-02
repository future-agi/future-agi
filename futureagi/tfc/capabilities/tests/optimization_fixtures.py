from __future__ import annotations

from collections.abc import Callable

import pytest


@pytest.fixture
def optimization_license(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Opt in to licensed runs, with a way to remove the license mid-test."""
    from tfc.capabilities import service
    from tfc.licensing.types import (
        DeploymentFlavor,
        DeploymentLocation,
        LicenseSnapshot,
        LicenseState,
    )

    class Resolver:
        snapshot: LicenseSnapshot

        def get_snapshot(self) -> LicenseSnapshot:
            return self.snapshot

    resolver = Resolver()

    def configure(licensed: bool) -> None:
        resolver.snapshot = (
            LicenseSnapshot(
                state=LicenseState.ACTIVE, features=frozenset({"optimization"})
            )
            if licensed
            else LicenseSnapshot(state=LicenseState.MISSING)
        )

    configure(True)
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(service, "_deployment_flavor", DeploymentFlavor.SELF_HOSTED_EE)
    monkeypatch.setattr(service, "_deployment_location", DeploymentLocation.SELF_HOSTED)
    monkeypatch.setattr(service, "_license_resolver", resolver)
    return configure
