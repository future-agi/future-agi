"""Self-hosted usage routes must not advertise unenforceable retention controls."""

import pytest

from ee.usage import urls

pytestmark = pytest.mark.unit


def test_self_hosted_usage_urls_do_not_offer_retention_controls() -> None:
    """Retention settings stay in the optional cloud URL overlay.

    The open app has no deletion worker, so exposing a retention-window form or
    endpoint here would let an operator save a policy that cannot be enforced.
    """
    assert urls.urlpatterns == []
