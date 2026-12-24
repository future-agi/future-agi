"""Resolve a Hub ref once so configuration, preview and imports use one snapshot.

A branch or tag on the Hub can move while an import is queued. The
configuration answer resolves the ref to an immutable commit, and create and
add-rows requests that send that commit back preview and load exactly that
snapshot.
"""

from huggingface_hub import HfApi

from model_hub.services.huggingface_access import (
    HubAccessTokenNeeded,
    hub_client_token,
    needs_access_token,
    organization_hub_token,
)
from tfc.utils.lazy_extras import load_extra

_HUB_TIMEOUT_SECONDS = 30


class RevisionImportError(ValueError):
    """A create or add-rows request the pinned commit cannot serve. The
    message is written for the person who sent the request."""


def resolve_commit(dataset_path, organization_id, revision="main"):
    """The immutable commit a Hub dataset ref points at.

    The call carries the organization's saved key, or no token.
    """
    return _resolve_commit(
        dataset_path, organization_hub_token(organization_id), revision
    )


def _resolve_commit(dataset_path, token, revision):
    try:
        commit = (
            HfApi()
            .dataset_info(
                dataset_path,
                revision=revision or "main",
                token=hub_client_token(token),
                timeout=_HUB_TIMEOUT_SECONDS,
            )
            .sha
        )
    except Exception as error:
        if needs_access_token(error, token):
            raise HubAccessTokenNeeded() from error
        raise
    if not commit:
        raise RevisionImportError("The dataset revision could not be resolved")
    return commit


def revision_info(dataset_path, organization_id, revision="main"):
    """Subsets, splits and row counts of a dataset at one resolved commit.

    Needs the optional `ml` extra (the datasets package).
    """
    token = organization_hub_token(organization_id)
    commit = _resolve_commit(dataset_path, token, revision)
    try:
        infos = load_extra("datasets", "ml").get_dataset_infos(
            dataset_path, revision=commit, token=hub_client_token(token)
        )
    except Exception as error:
        if needs_access_token(error, token):
            raise HubAccessTokenNeeded() from error
        raise
    return {
        "revision": commit,
        "splits": {name: list(_splits_of(info)) for name, info in infos.items()},
        "num_rows": {
            name: {
                split: _row_count(details)
                for split, details in _splits_of(info).items()
            }
            for name, info in infos.items()
        },
    }


def _field(value, name):
    """Read a field from an object or, for a card with no dataset_info, a dict."""
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _splits_of(info):
    return _field(info, "splits") or {}


def _row_count(details):
    # The library uses zero when streaming metadata has no known size.
    count = _field(details, "num_examples")
    return count if isinstance(count, int) and count > 0 else None


def _requested_split(dataset_path, token, commit, config, split):
    """The subset name and the row count of one split at ``commit``.

    Reads only the requested subset: a dataset can have hundreds of them, and
    reading them all would hold the create or add-rows request for minutes.
    """
    datasets = load_extra("datasets", "ml")
    hub_token = hub_client_token(token)
    try:
        configs = datasets.get_dataset_config_names(
            dataset_path, revision=commit, token=hub_token
        )
        if not config and len(configs) == 1:
            config = configs[0]
        splits = (
            _splits_of(
                datasets.get_dataset_config_info(
                    dataset_path, config, revision=commit, token=hub_token
                )
            )
            if config in configs
            else {}
        )
    except Exception as error:
        if needs_access_token(error, token):
            raise HubAccessTokenNeeded() from error
        raise
    if split not in splits:
        raise RevisionImportError("The subset or split does not exist at this revision")
    return config, _row_count(splits[split])


def import_revision(dataset_path, config, split, organization_id, revision, requested):
    """Resolve ``revision`` and check the subset and split exist there.

    Returns ``(commit, config, row_count)``. The row count is the requested
    count capped at the split's size, or the whole split when none was asked.
    Raises ``RevisionImportError`` with a readable message for a request the commit
    cannot serve.
    """
    token = organization_hub_token(organization_id)
    commit = _resolve_commit(dataset_path, token, revision)
    config, total = _requested_split(dataset_path, token, commit, config, split)
    requested = int(requested) if requested else None
    if total is None:
        if not requested:
            raise RevisionImportError(
                "Specify a row count for a split without a known size"
            )
        count = requested
    else:
        count = min(requested, total) if requested else total
    if count <= 0:
        raise RevisionImportError("The selected split has no rows to import")
    return commit, config, count
