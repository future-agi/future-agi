"""Pick the API key to send to a specific LLM provider.

OpenAI-compatible SDK clients read ``OPENAI_API_KEY`` from the environment
whenever ``api_key`` is ``None``. A client pointed at another provider's
endpoint must therefore always receive a key meant for that provider.
"""

import os


def optional_provider_key(supplied: object, env_var: str) -> str | None:
    """Return ``env_var``'s value when set, else ``supplied`` if it is a
    non-empty string.

    The platform environment variable comes first, as it always has; a key
    supplied by the caller for this provider is the fallback. Returns ``None``
    when neither is set.
    """
    env_value = os.getenv(env_var)
    if env_value and env_value.strip():
        return env_value
    if isinstance(supplied, str) and supplied.strip():
        return supplied
    return None


def required_provider_key(provider: str, supplied: object, env_var: str) -> str:
    """Like :func:`optional_provider_key`, but raise when no key is available.

    Call this before building a client for ``provider`` so the client is never
    constructed without that provider's own key.
    """
    key = optional_provider_key(supplied, env_var)
    if key is None:
        raise ValueError(
            f"No API key configured for provider '{provider}': pass one "
            f"explicitly or set {env_var}."
        )
    return key
