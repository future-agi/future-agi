"""Base contracts for production certification case runners."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar


@dataclass(frozen=True)
class Submission:
    """Outcome of submitting a certification case.

    Attributes:
        job: Linked ``HostedHarnessJob`` if one was created, else ``None``
            (e.g. expected admission refusal, preflight-only, or catalog check).
        settled: When ``True``, skip the job-polling wait loop and reconcile
            immediately.
        run_after_build: When ``True`` and the build job completes, submit the
            selected child simulation run (``verify == "simulate"``).
    """

    job: Any | None
    settled: bool = False
    run_after_build: bool = True


class CaseRunner(ABC):
    """Strategy interface for one certification runner kind."""

    kind: ClassVar[str]

    def check_admission(self, spec: dict[str, Any], organization: Any) -> None:
        """Fail fast at campaign admission if prerequisites (credentials, fixtures) are missing."""
        del spec, organization

    @abstractmethod
    def submit(self, case: Any, campaign: Any) -> Submission:
        """Submit or execute the case once and return a ``Submission``."""

    def advance(self, case: Any, campaign: Any) -> bool:
        """Optionally advance an interactive/parked job (design review, customize continue).

        Returns ``True`` when the runner took an action that may move the job forward.
        """
        del case, campaign
        return False

    def reconcile(self, case: Any, expected_terminal: str) -> dict[str, Any]:
        """Verify case evidence against its declared ``expect`` and ``verify`` rules."""
        from simulate.services.certification_runners.expectations import (
            reconcile_expectation,
        )

        return reconcile_expectation(case, expected_terminal)
