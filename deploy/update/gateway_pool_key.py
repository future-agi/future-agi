"""The LLM gateway's vault key an update fills in; no file writes and no value-bearing text.

The gateway encrypts the accounts people connect with GATEWAY_POOL_MASTER_KEY. Without
one it makes a new key at every start and cannot read what it saved before. The installer
(bin/lib/secrets.sh) and deploy/setup.sh fill it in; an install that only ever updates
gets it here. A value that is there is never changed.
"""

from __future__ import annotations

import base64
import secrets
from collections.abc import Mapping

NAME = "GATEWAY_POOL_MASTER_KEY"


def missing(env: Mapping[str, str], environ: Mapping[str, str]) -> bool:
    """True when neither the env file `env` nor the shell `environ`, which Compose prefers, has one."""

    return NAME not in environ and not (env.get(NAME) or "").strip()


def new_key() -> str:
    """32 random bytes, URL-safe base64, as the installer's gen_fernet_key."""

    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
