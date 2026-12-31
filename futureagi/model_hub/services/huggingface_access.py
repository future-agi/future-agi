"""The Hugging Face Hub token used for an organization's dataset import.

Every Hub call made for an organization's dataset import (configuration,
preview, size, detail and load) carries the organization's own saved Hugging
Face key. An organization with no saved key calls the Hub with no token: the
platform's own token is never used, so a gated or private dataset is only
ever read with the identity of the organization that asked for it.
"""

from huggingface_hub.errors import GatedRepoError

from model_hub.models.api_key import ApiKey
from model_hub.services.gateway_provider_keys import lookup_gateway_vendor_key

# The Hub answers a gated, private or misspelled dataset the same way to a call
# without a token, so the message covers both.
ACCESS_TOKEN_NEEDED_MESSAGE = (
    "Hugging Face did not give access to this dataset without a token. "
    "Check the dataset name; if the dataset is gated or private, save your "
    "own Hugging Face token in Settings, then try again."
)

# The Hub's answers for a dataset that needs a token the call did not carry.
_NEEDS_ACCESS_STATUSES = frozenset({401, 403})


class HubAccessTokenNeeded(Exception):
    """The Hub answered that the dataset needs an access token, and the
    organization has no saved Hugging Face key."""

    def __init__(self):
        super().__init__(ACCESS_TOKEN_NEEDED_MESSAGE)


def organization_hub_token(organization_id):
    """The organization's saved Hugging Face key, else the one connected in AI
    Gateway > Providers, or None when it has neither."""
    if not organization_id:
        return None
    key = ApiKey.objects.filter(
        organization_id=organization_id, provider="huggingface"
    ).first()
    if key is None:
        return lookup_gateway_vendor_key(organization_id, "huggingface")
    if not key.key:
        return None
    return key.actual_key or None


def hub_headers(token):
    """Headers for an HTTP call to the Hub: a bearer header only with a key."""
    return {"Authorization": f"Bearer {token}"} if token else {}


def hub_client_token(token):
    """The ``token`` argument for huggingface_hub and datasets calls.

    Those libraries fall back to a locally saved login or an HF_TOKEN
    environment variable when ``token`` is None; ``False`` makes the call
    with no token at all.
    """
    return token if token else False


def _status(error):
    return getattr(getattr(error, "response", None), "status_code", None)


def _error_chain(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


def needs_access_status(status_code, token):
    """True when an HTTP answer to a call without a key says the dataset
    needs one."""
    return not token and status_code in _NEEDS_ACCESS_STATUSES


def needs_access_token(error, token):
    """True when a call without a key failed because the dataset needs one.

    The datasets library answers a gated or private dataset with its own
    not-found error raised from the Hub's answer, so the whole chain is read.
    """
    if token:
        return False
    return any(
        isinstance(link, GatedRepoError) or _status(link) in _NEEDS_ACCESS_STATUSES
        for link in _error_chain(error)
    )
