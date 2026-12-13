import json

import pytest

from simulate.models import HarnessAssembledBundle
from simulate.services.harness_versioning import archives, assembly
from simulate.tests.test_harness_pair_validation import (
    _exit,
    _start,
)
from simulate.tests.test_harness_pair_validation import (  # noqa: F401 - fixtures
    certify_on as certify_on,
)
from simulate.tests.test_harness_pair_validation import (  # noqa: F401 - fixtures
    tools_read as tools_read,
)
from simulate.tests.test_harness_versioning_assembly import (
    _environment,
    _launch,
    _row,
)
from simulate.tests.test_harness_versioning_assembly import (  # noqa: F401 - fixture
    gateway as gateway,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db

NOT_RECEIVED = {
    "tools": [{"tool": "refund", "routed": False, "reason": "not_received"}]
}
STALE = {"tools": [{"tool": "refund", "routed": True, "calls": 1}]}


class TestProveOnlyKeepsRouting:
    def test_a_prove_only_job_leaves_the_certified_routing_alone(
        self,
        user,
        workspace,
        storage,
        gateway,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        environment = _environment(user, workspace, "pv-prove-routing", storage)
        bundle = _row(environment)
        assert bundle.state == "ready"
        HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
            certificate={**(bundle.certificate or {}), "tool_routing": NOT_RECEIVED}
        )
        job = _start(environment, purpose="prove").job
        attempt = _launch(gateway, job)
        # The environment archive's copy of another agent version's routing.
        _exit(
            gateway,
            monkeypatch,
            0,
            {assembly.TOOL_ROUTING_PATH: json.dumps(STALE).encode()},
        )

        with django_capture_on_commit_callbacks(execute=True):
            gateway.reconcile_completed(attempt)

        assert _row(environment).certificate["tool_routing"] == NOT_RECEIVED


class TestRoutingFileNotArchived:
    def test_a_build_does_not_store_the_routing_file_in_the_environment(self):
        split = archives.split_authoring(
            {
                "generic-harness/tool-routing-observations.json": b"{}",
                "generic-harness/other.json": b"{}",
            }
        )

        assert split.environment == {"generic-harness/other.json": b"{}"}
        assert split.suite == {}
        assert split.sealed == {}
