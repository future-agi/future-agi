"""Keys of the object storage bundled in the Standalone image (VersityGW).

docker-compose.yml passes MINIO_ROOT_USER and MINIO_ROOT_PASSWORD, with
S3_ACCESS_KEY and S3_SECRET_KEY following them, and ./bin/install writes a
random MINIO_ROOT_PASSWORD to .env. Without one, every key is the compose
default ``futureagi``, and an .env.example copied by hand gives the password
as its placeholder ``CHANGEME-set-by-bin-install``. When every key is such a
shipped value (``is_shipped_key``), deploy/standalone/bin/start gives the store
a random pair, kept in KEYS_FILE, and exports it to every process it starts. A
process it does not start, such as ``docker compose exec app python manage.py
shell``, still has the shipped values: settings.py calls
``apply_bundled_store_keys`` so that it signs with the store's keys too.
bin/start and this module tell shipped values apart and read KEYS_FILE by the
same rules. Nothing here imports Django.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, MutableMapping
from pathlib import Path

KEYS_FILE = Path("/data/secrets/object-storage")
DEFAULT_KEY = "futureagi"
# Prefix of the installer's placeholders (bin/lib/secrets.sh counts any value
# starting with it as unset).
PLACEHOLDER_PREFIX = "CHANGEME-"
# In the order bin/start resolves them: the first one set wins.
ACCESS_KEY_NAMES = ("ROOT_ACCESS_KEY_ID", "S3_ACCESS_KEY", "MINIO_ROOT_USER")
SECRET_KEY_NAMES = ("ROOT_SECRET_ACCESS_KEY", "S3_SECRET_KEY", "MINIO_ROOT_PASSWORD")

_KEY = re.compile(r"[A-Za-z0-9]{16,128}")
# Where the Standalone app reaches the store bundled in its container
# (tfc/utils/storage_client.py, _BUNDLED_STORE_AUTHORITIES).
_BUNDLED_STORE_AUTHORITIES = frozenset(
    f"{host}:{port}"
    for host in ("127.0.0.1", "localhost", "[::1]")
    for port in (9005, 9007)
)


def _resolved(environ: Mapping[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        value = environ.get(name)
        if value:
            return value
    return DEFAULT_KEY


def is_shipped_key(value: str) -> bool:
    """Whether ``value`` is a key this repository ships rather than one chosen
    for the install: the compose default or a ``CHANGEME-`` placeholder
    (bin/start's standalone_is_shipped_object_storage_key)."""
    return value == DEFAULT_KEY or value.startswith(PLACEHOLDER_PREFIX)


def _uses_bundled_store(environ: Mapping[str, str]) -> bool:
    """Whether the app's object storage is the VersityGW in this container."""
    endpoint = environ.get("S3_ENDPOINT") or environ.get("S3_ENDPOINT_URL") or ""
    authority = "".join(endpoint.split()).lower()
    authority = authority.removeprefix("http://").removeprefix("https://")
    authority = re.split(r"[/?#]", authority, maxsplit=1)[0]
    return (
        environ.get("STORAGE_BUNDLED_SERVER") == "versitygw"
        and environ.get("STORAGE_BACKEND", "").lower() == "minio"
        and environ.get("STORAGE_BUNDLED", "").lower() == "true"
        and authority in _BUNDLED_STORE_AUTHORITIES
    )


def read_keys(path: Path = KEYS_FILE) -> tuple[str, str] | None:
    """The (access key, secret key) pair in ``path``, or None when it is
    missing, unreadable, or does not hold two keys of 16 to 128 letters and
    digits."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    access = secret = ""
    for line in text.split("\n"):
        if line.startswith("access_key="):
            access = line.removeprefix("access_key=")
        elif line.startswith("secret_key="):
            secret = line.removeprefix("secret_key=")
    if _KEY.fullmatch(access) and _KEY.fullmatch(secret):
        return access, secret
    return None


def apply_bundled_store_keys(
    environ: MutableMapping[str, str] | None = None, path: Path = KEYS_FILE
) -> bool:
    """Put the bundled store's keys in ``environ`` (the process environment by
    default) in place of the shipped values; return whether it did.

    Acts only when both keys resolve, as bin/start resolves them, to shipped
    values (the compose default or a ``CHANGEME-`` placeholder), the app's
    endpoint is the bundled VersityGW, and ``path`` holds a valid pair. Keys an
    operator set are left as they are.
    """
    env: MutableMapping[str, str] = os.environ if environ is None else environ
    if (
        not _uses_bundled_store(env)
        or not is_shipped_key(_resolved(env, ACCESS_KEY_NAMES))
        or not is_shipped_key(_resolved(env, SECRET_KEY_NAMES))
    ):
        return False
    keys = read_keys(path)
    if keys is None:
        return False
    access, secret = keys
    for name in ACCESS_KEY_NAMES:
        env[name] = access
    for name in SECRET_KEY_NAMES:
        env[name] = secret
    return True
