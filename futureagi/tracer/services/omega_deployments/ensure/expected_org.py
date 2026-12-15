"""The organization the control plane says a request is for.

The control plane sends ``X-FI-Expected-Organization-Id`` with every ensure. When it is
there, it must be the organization of the request's workspace; a request that names another
organization is answered as an unknown id, and nothing is written. A request without the
header is served as before.
"""

import uuid

EXPECTED_ORGANIZATION_HEADER = "X-FI-Expected-Organization-Id"


def expected_organization_matches(request, workspace) -> bool:
    """``True`` when the header is absent, or names ``workspace``'s organization."""
    sent = request.headers.get(EXPECTED_ORGANIZATION_HEADER)
    if sent is None:
        return True
    try:
        expected = uuid.UUID(sent.strip())
    except ValueError:
        return False
    return str(expected) == str(workspace.organization_id)
