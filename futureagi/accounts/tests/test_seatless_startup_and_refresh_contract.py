"""Tests for seatless startup read allowlist and refresh request contract."""

from types import SimpleNamespace

import pytest
from rest_framework.exceptions import PermissionDenied

from accounts.no_workspace_access import (
    NO_WORKSPACE_ACCESS_CODE,
    NO_WORKSPACE_ALLOWED_URL_NAMES,
    NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES,
    refuse_without_workspace,
)
from accounts.serializers.contracts import TokenRefreshRequestSerializer

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "url_name,path",
    [
        ("first-checks", "/accounts/first-checks/"),
        ("current_organization", "/accounts/organizations/current/"),
    ],
)
def test_seatless_startup_reads_are_allowlisted_read_only(url_name, path):
    assert url_name in NO_WORKSPACE_ALLOWED_URL_NAMES
    assert url_name not in NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES

    get_req = SimpleNamespace(
        method="GET",
        path=path,
        path_info=path,
        resolver_match=SimpleNamespace(url_name=url_name, view_name=url_name),
    )
    refuse_without_workspace(get_req)

    post_req = SimpleNamespace(
        method="POST",
        path=path,
        path_info=path,
        resolver_match=SimpleNamespace(url_name=url_name, view_name=url_name),
    )
    with pytest.raises(PermissionDenied) as exc_info:
        refuse_without_workspace(post_req)
    assert exc_info.value.get_codes() == NO_WORKSPACE_ACCESS_CODE


def test_token_refresh_request_serializer_omits_localhost_bypass():
    serializer = TokenRefreshRequestSerializer()
    assert "localhost_bypass" not in serializer.fields
    assert set(serializer.fields) == {"refresh", "recaptcha_response"}
