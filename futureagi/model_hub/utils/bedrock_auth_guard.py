"""Keep Bedrock bearer-token calls off the default AWS credential chain.

In pinned LiteLLM (1.100.4), ``BedrockConverseLLM.completion`` invokes
``BaseAWSLLM.get_credentials`` even when a caller supplies a Bedrock bearer
``api_key`` and no AWS access keys. Without explicit AWS keys,
``get_credentials`` falls back to ambient ``AWS_*`` environment variables and
botocore's default credential chain (shared config files, ECS/EKS/IMDS
metadata), even though ``get_request_headers`` signs the request solely with
``Authorization: Bearer <api_key>``.

This module installs a process-wide, idempotent wrapper on
``BedrockConverseLLM.completion`` and ``BaseAWSLLM.get_credentials`` scoped by
a ``ContextVar`` so bearer-authenticated Bedrock calls skip default-chain
credential resolution and return an empty ``botocore.credentials.Credentials``
sentinel (which fails closed with ``NoCredentialsError`` if SigV4 signing were
ever attempted). Explicit AWS access-key, role, profile, and web-identity calls
continue delegating to ``BaseAWSLLM.get_credentials`` unchanged.
"""

from __future__ import annotations

import inspect
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any, cast

_bedrock_bearer_auth_active: ContextVar[bool] = ContextVar(
    "bedrock_bearer_auth_active",
    default=False,
)

_GUARD_ATTR = "_futureagi_bedrock_bearer_auth_guard"

_EXPLICIT_AWS_CREDENTIAL_PARAMS: frozenset[str] = frozenset(
    {
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "aws_session_name",
        "aws_profile_name",
        "aws_role_name",
        "aws_web_identity_token",
        "aws_sts_endpoint",
        "aws_external_id",
    }
)


def _has_nonempty_api_key(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_explicit_aws_credentials(bound_arguments: Mapping[str, Any]) -> bool:
    return any(
        bound_arguments.get(param) is not None
        for param in _EXPLICIT_AWS_CREDENTIAL_PARAMS
    )


def _bearer_only_credentials() -> Any:
    """Return an empty botocore ``Credentials`` sentinel for bearer calls.

    ``access_key``, ``secret_key``, and ``token`` are all ``None``, so
    LiteLLM's Bedrock Converse handler omits them from downstream params,
    ``get_request_headers`` authenticates via ``Authorization: Bearer``, and
    ``SigV4Auth`` fails closed with ``NoCredentialsError`` if ever invoked.
    """
    from botocore.credentials import Credentials

    return Credentials(access_key=None, secret_key=None, token=None)


@contextmanager
def bedrock_bearer_auth_context(active: bool = True) -> Iterator[None]:
    """Scope Bedrock bearer-auth credential-chain bypass to the current call."""
    token = _bedrock_bearer_auth_active.set(active)
    try:
        yield
    finally:
        _bedrock_bearer_auth_active.reset(token)


def install_bedrock_bearer_auth_guard() -> None:
    """Install the idempotent LiteLLM Bedrock bearer-auth guard."""
    from litellm.llms.bedrock.base_aws_llm import BaseAWSLLM
    from litellm.llms.bedrock.chat.converse_handler import BedrockConverseLLM

    orig_get_credentials = BaseAWSLLM.get_credentials
    if not getattr(orig_get_credentials, _GUARD_ATTR, False):
        get_creds_sig = inspect.signature(orig_get_credentials)

        @wraps(orig_get_credentials)
        def _guarded_get_credentials(
            self: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            if _bedrock_bearer_auth_active.get():
                try:
                    bound = get_creds_sig.bind_partial(self, *args, **kwargs)
                except TypeError:
                    bound = None
                if bound is not None and not _has_explicit_aws_credentials(
                    bound.arguments
                ):
                    return _bearer_only_credentials()
            return orig_get_credentials(self, *args, **kwargs)

        setattr(_guarded_get_credentials, _GUARD_ATTR, True)
        cast(Any, BaseAWSLLM).get_credentials = _guarded_get_credentials

    orig_completion = BedrockConverseLLM.completion
    if not getattr(orig_completion, _GUARD_ATTR, False):
        completion_sig = inspect.signature(orig_completion)

        @wraps(orig_completion)
        def _guarded_completion(
            self: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            if "api_key" in kwargs:
                api_key = kwargs["api_key"]
            else:
                try:
                    bound = completion_sig.bind_partial(self, *args, **kwargs)
                    api_key = bound.arguments.get("api_key")
                except TypeError:
                    api_key = None
            with bedrock_bearer_auth_context(_has_nonempty_api_key(api_key)):
                return orig_completion(self, *args, **kwargs)

        setattr(_guarded_completion, _GUARD_ATTR, True)
        cast(Any, BedrockConverseLLM).completion = _guarded_completion
