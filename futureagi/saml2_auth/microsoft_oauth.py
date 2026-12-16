"""Verify Microsoft identity platform (v2.0) ID tokens for multi-directory sign-in."""

import hashlib
import hmac
import re

import jwt
import requests
from django.conf import settings
from django.core.cache import cache

JWKS_CACHE_SECONDS = 3600
# Microsoft signs ID tokens with RS256. Decoding accepts only this algorithm; it
# is never read from the token's header.
SIGNING_ALGORITHM = "RS256"
# Clock difference tolerated on iat, nbf and exp, so a token Microsoft issued a
# moment "in the future" by this server's clock still verifies.
CLOCK_SKEW_SECONDS = 10
# The app signs in through the "common" authority, so a token may come from any
# directory. Its issuer must name the directory in the token's own tid claim.
ISSUER_TEMPLATE = "https://login.microsoftonline.com/{tid}/v2.0"
# The directory Microsoft uses for personal accounts (outlook.com, live.com).
PERSONAL_ACCOUNTS_TENANT_ID = "9188040d-6c67-4c5b-b112-36a304b66dad"
_GUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


class MicrosoftIdTokenError(jwt.InvalidTokenError):
    """The Microsoft ID token is missing or did not verify."""


def _fetch_keys(url, cache_key):
    try:
        response = requests.get(url, timeout=10, allow_redirects=False)
        response.raise_for_status()
        keys = response.json()["keys"]
    except (requests.RequestException, ValueError, KeyError, TypeError) as error:
        raise MicrosoftIdTokenError("Microsoft signing keys unavailable") from error
    if not isinstance(keys, list) or not keys:
        raise MicrosoftIdTokenError("Microsoft signing keys unavailable")
    cache.set(cache_key, keys, timeout=JWKS_CACHE_SECONDS)
    return keys


def _signing_key(keys, kid):
    for key in keys:
        if (
            isinstance(key, dict)
            and key.get("kid") == kid
            and key.get("kty") == "RSA"
            and key.get("use", "sig") == "sig"
            and key.get("alg", SIGNING_ALGORITHM) == SIGNING_ALGORITHM
        ):
            return key
    return None


def _decode_claims(id_token, key, client_id):
    """Check the RS256 signature, audience and lifetime against one JWK.

    The issuer depends on the token's tid claim, so it is checked after the
    signature by ``_check_issuer``.
    """
    try:
        signing_key = jwt.PyJWK(key, algorithm=SIGNING_ALGORITHM)
    except (jwt.PyJWKError, jwt.InvalidKeyError) as error:
        raise MicrosoftIdTokenError("Invalid Microsoft signing key") from error
    return jwt.decode(
        id_token,
        signing_key,
        algorithms=[SIGNING_ALGORITHM],
        audience=client_id,
        leeway=CLOCK_SKEW_SECONDS,
        options={"require": ["exp", "aud", "iss", "sub"]},
    )


def _check_issuer(claims):
    """The issuer must be the v2.0 issuer of the directory named in tid, and
    the token must name the account by object id."""
    tid = claims.get("tid")
    oid = claims.get("oid")
    if not isinstance(tid, str) or not _GUID.match(tid):
        raise MicrosoftIdTokenError("Microsoft token has no directory id")
    if not isinstance(oid, str) or not _GUID.match(oid):
        raise MicrosoftIdTokenError("Microsoft token has no object id")
    if claims.get("iss") != ISSUER_TEMPLATE.format(tid=tid):
        raise MicrosoftIdTokenError("Microsoft token issuer does not match tid")


def _check_nonce(claims, expected_nonce):
    """The token must carry the nonce this browser's sign-in sent Microsoft."""
    nonce = claims.get("nonce")
    if (
        not isinstance(expected_nonce, str)
        or not expected_nonce
        or not isinstance(nonce, str)
        or not hmac.compare_digest(nonce.encode(), expected_nonce.encode())
    ):
        raise MicrosoftIdTokenError("Microsoft token nonce does not match")


def verify_microsoft_id_token(id_token, client_id, *, expected_nonce):
    """Verify signature, audience, lifetime, the per-directory issuer and the
    sign-in's nonce.

    Returns the verified claims. The caller identifies the account by
    (tid, oid), never by a profile address.

    Keys come only from the configured Microsoft endpoint, never a token's jku
    or x5u header. A cache miss fetches once; an unknown kid in a warm cache
    refreshes once so rotation does not lock out users until the TTL expires.
    """
    if not client_id:
        raise MicrosoftIdTokenError("Microsoft client is not configured")
    if not isinstance(id_token, str) or not id_token:
        raise MicrosoftIdTokenError("No Microsoft ID token")
    header = jwt.get_unverified_header(id_token)
    kid = header.get("kid")
    if header.get("alg") != SIGNING_ALGORITHM or not isinstance(kid, str) or not kid:
        raise MicrosoftIdTokenError("Invalid Microsoft signing key header")

    url = settings.MICROSOFT_OAUTH_JWKS_URL
    cache_key = "microsoft-oauth-jwks:" + hashlib.sha256(url.encode()).hexdigest()
    keys = cache.get(cache_key)
    cached = keys is not None
    if keys is None:
        keys = _fetch_keys(url, cache_key)
    key = _signing_key(keys, kid)
    if key is None and cached:
        key = _signing_key(_fetch_keys(url, cache_key), kid)
    if key is None:
        raise MicrosoftIdTokenError("Unknown Microsoft signing key")

    claims = _decode_claims(id_token, key, client_id)
    _check_issuer(claims)
    _check_nonce(claims, expected_nonce)
    return claims


def email_domain_owner_verified(claims):
    """The optional xms_edov claim: Microsoft confirmed the directory owns the
    domain of the token's email claim."""
    return str(claims.get("xms_edov")).lower() == "true"
