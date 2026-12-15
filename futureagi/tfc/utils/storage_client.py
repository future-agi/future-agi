"""
Configurable storage client factory.

STORAGE_BACKEND selects the backend and is the single source of truth for
URL routing:

  s3     AWS S3. URLs use the virtual-hosted bucket form.
  gcs    GCS via S3-interop HMAC keys. URLs use storage.googleapis.com.
  minio  Self-hosted MinIO (OSS local stack). The backend client talks to
         the internal endpoint (S3_ENDPOINT_URL, e.g. http://minio:9000)
         while browser-facing URLs use MINIO_URL (e.g. http://localhost:9005).
"""

import ipaddress
import json
import os
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse, urlsplit

import certifi
import idna
import structlog
import urllib3
from minio import Minio
from minio.error import S3Error
from requests.utils import (
    get_auth_from_url,
    get_environ_proxies,
    prepend_scheme_if_needed,
    select_proxy,
)

logger = structlog.get_logger(__name__)

STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "s3").lower()
# The MinIO that the compose files and the Helm chart (bundled mode) run: only
# there does the app keep agent source private in an existing bucket's policy.
STORAGE_BUNDLED = os.getenv("STORAGE_BUNDLED", "false").lower() == "true"
DEFAULT_PRESIGN_EXPIRY = timedelta(minutes=15)
_MAX_PRESIGN_EXPIRY = timedelta(days=7)
_client = None
_presign_clients: dict[str, Minio] = {}


_ENDPOINT_ERROR = "Storage endpoint must be a host[:port] or an HTTP(S) URL"


def _split_endpoint(raw_endpoint: str):
    """(urlsplit result, whether a scheme was given) for an endpoint setting.

    Surrounding whitespace is not part of the setting: a value read from a
    secret file or a YAML block scalar ends in a newline.
    """
    endpoint = raw_endpoint.strip() if isinstance(raw_endpoint, str) else ""
    if not endpoint or any(c.isspace() for c in endpoint):
        raise ValueError(_ENDPOINT_ERROR)
    has_scheme = "://" in endpoint
    return urlsplit(endpoint if has_scheme else "//" + endpoint), has_scheme


def _parse_endpoint(raw_endpoint: str) -> tuple[str, bool | None]:
    """Parse a storage authority, optionally prefixed by HTTP(S).

    A bare host:port is not a URL scheme. Only the authority is used: anything
    after it (a trailing slash, a path prefix, a query or fragment) is
    ignored, as it always was. Minio addresses buckets at the endpoint's root,
    and generated object URLs are path-style at the root of MINIO_URL's
    authority, the shape tfc.utils.storage.is_own_storage_url recognises.
    Reject what cannot name a usable authority (an empty host, credentials,
    a scheme other than HTTP(S), a bad port) rather than deferring it to the
    first network request. Never include configuration in the error.
    """
    error = _ENDPOINT_ERROR
    try:
        parsed, has_scheme = _split_endpoint(raw_endpoint)
        if (
            (has_scheme and parsed.scheme not in ("http", "https"))
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.netloc.endswith(":")
            or parsed.port == 0
        ):
            raise ValueError(error)
        host = parsed.hostname
        if ":" in host:
            ipaddress.IPv6Address(host)
            host = f"[{host}]"
        else:
            # Public MinIO hosts may be internationalized even when the SDK
            # connects to an ASCII internal endpoint. Validate the IDNA form;
            # the SDK connection and server_reachable_url's host comparison use
            # it. Generated object URLs keep the configured form instead (see
            # _configured_authority).
            if not host.isascii():
                host = idna.encode(host, uts46=True).decode("ascii")
            if any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-._" for c in host):
                raise ValueError(error)
            if not host.strip("."):
                raise ValueError(error)
    except ValueError:
        raise ValueError(error) from None
    authority = f"{host}:{parsed.port}" if parsed.port is not None else host
    return authority, parsed.scheme == "https" if has_scheme else None


def _configured_authority(raw_endpoint: str) -> tuple[str, bool | None]:
    """Validate like _parse_endpoint, but keep the host[:port] as configured.

    Stored object URLs are recognised as first-party by comparing their host
    with the raw MINIO_URL setting (tfc.utils.storage.is_own_storage_url), and
    Falcon builds its upload URLs from that setting (public_base_url). An IDN MINIO_URL
    must therefore stay in its configured (Unicode) form in generated URLs;
    HTTP clients and browsers apply IDNA themselves when they connect.
    """
    _, scheme_hint = _parse_endpoint(raw_endpoint)
    parsed, _ = _split_endpoint(raw_endpoint)
    return parsed.netloc, scheme_hint


def public_base_url(raw_endpoint: str) -> str:
    """MINIO_URL as a base to append /<bucket>/<key> to, validated first.

    Falcon has always built its upload URLs this way, keeping MINIO_URL's
    path prefix and configured host form. Surrounding whitespace, trailing
    slashes and any query or fragment are dropped so the result is one URL.
    """
    _parse_endpoint(raw_endpoint)
    parsed, has_scheme = _split_endpoint(raw_endpoint)
    base = parsed.netloc + parsed.path.rstrip("/")
    return f"{parsed.scheme}://{base}" if has_scheme else base


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _environment_proxy(url: str) -> str | None:
    """The proxy the environment names for url, or None to connect directly.

    It is picked the way requests picks it: HTTPS_PROXY or HTTP_PROXY by the
    URL's scheme, then ALL_PROXY, in either case. The request goes direct when
    NO_PROXY names its host or a domain suffix of it (optionally with its
    port), its IPv4 address or a CIDR range holding it, or is exactly "*".
    Unlike requests, loopback is always direct, as in Go's proxy selection:
    no proxy can reach this machine's loopback, where Standalone runs MinIO.
    """
    if _is_loopback(urlparse(url).hostname):
        return None
    proxy = select_proxy(url, get_environ_proxies(url))
    return prepend_scheme_if_needed(proxy, "http") if proxy else None


class _EnvironmentProxyPoolManager(urllib3.PoolManager):
    """Sends each request through the proxy the environment names for its URL.

    Minio's own transport ignores HTTP_PROXY and NO_PROXY. The choice is made
    per request because Minio does not always connect to the configured
    endpoint: on AWS it connects to <bucket>.s3.<region>.amazonaws.com, and
    NO_PROXY has to match that host, as it does for requests.
    """

    def __init__(self, **connection_pool_kw):
        super().__init__(**connection_pool_kw)
        self._through: dict[str, urllib3.ProxyManager] = {}

    def urlopen(self, method, url, redirect=True, **kw):
        proxy = _environment_proxy(url)
        if proxy is None:
            return super().urlopen(method, url, redirect=redirect, **kw)
        return self._proxy_manager(proxy).urlopen(method, url, redirect=redirect, **kw)

    def _proxy_manager(self, proxy: str) -> urllib3.ProxyManager:
        if proxy not in self._through:
            username, password = get_auth_from_url(proxy)
            auth = f"{username}:{password}" if username else None
            # setdefault, so threads racing on the first request share one.
            self._through.setdefault(
                proxy,
                urllib3.ProxyManager(
                    proxy,
                    proxy_headers=auth and urllib3.make_headers(proxy_basic_auth=auth),
                    **self.connection_pool_kw,
                ),
            )
        return self._through[proxy]

    def clear(self):
        super().clear()
        for manager in self._through.values():
            manager.clear()


def storage_http_client() -> urllib3.PoolManager:
    # Minio's settings for its own transport (minio.api.Minio.__init__), so the
    # proxy changes only the route: the same timeouts, retries and trusted CAs.
    return _EnvironmentProxyPoolManager(
        timeout=urllib3.Timeout(connect=300, read=300),
        maxsize=10,
        cert_reqs="CERT_REQUIRED",
        ca_certs=os.environ.get("SSL_CERT_FILE") or certifi.where(),
        retries=urllib3.Retry(
            total=5, backoff_factor=0.2, status_forcelist=[500, 502, 503, 504]
        ),
    )


def get_storage_client() -> Minio:
    """Return a Minio client pointing at S3, MinIO, or GCS."""
    global _client
    if _client is not None:
        return _client

    if STORAGE_BACKEND == "gcs":
        _client = Minio(
            "storage.googleapis.com",
            access_key=os.getenv("GCS_HMAC_ACCESS_KEY", ""),
            secret_key=os.getenv("GCS_HMAC_SECRET_KEY", ""),
            region=os.getenv("MINIO_REGION") or "auto",
            secure=True,
            http_client=storage_http_client(),
        )
        return _client

    raw_endpoint = os.getenv("S3_ENDPOINT") or os.getenv(
        "S3_ENDPOINT_URL", "s3.amazonaws.com"
    )
    host, scheme_hint = _parse_endpoint(raw_endpoint)

    secure_env = os.getenv("S3_SECURE")
    if secure_env is not None:
        secure = secure_env.lower() == "true"
    elif scheme_hint is not None:
        secure = scheme_hint
    else:
        secure = STORAGE_BACKEND == "s3"

    _client = Minio(
        host,
        access_key=os.getenv("S3_ACCESS_KEY") or os.getenv("AWS_ACCESS_KEY_ID", ""),
        secret_key=os.getenv("S3_SECRET_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY", ""),
        region=os.getenv("S3_REGION") or os.getenv("AWS_DEFAULT_REGION", ""),
        secure=secure,
        http_client=storage_http_client(),
    )
    return _client


def reset_storage_client():
    """Reset the cached client. Useful in tests."""
    global _client
    _client = None
    _presign_clients.clear()
    _ensured_private_buckets.clear()


def _get_presign_storage_client() -> Minio:
    """Return a Minio client whose host matches what browsers connect to when signing URLs.

    On self-hosted MinIO, ``get_storage_client()`` connects to the internal endpoint
    (``S3_ENDPOINT_URL``, e.g. ``http://minio:9000``), whereas browsers request
    ``MINIO_URL`` (e.g. ``http://localhost:9005``). SigV4 binds the ``Host`` header, so
    signing must happen against ``MINIO_URL`` with an explicit region (no network lookup).
    """
    if STORAGE_BACKEND != "minio":
        return get_storage_client()
    cached = _presign_clients.get("minio")
    if cached is not None:
        return cached
    host, scheme_hint = _parse_endpoint(os.getenv("MINIO_URL", "http://localhost:9005"))
    client = Minio(
        host,
        access_key=os.getenv("S3_ACCESS_KEY") or os.getenv("AWS_ACCESS_KEY_ID", ""),
        secret_key=os.getenv("S3_SECRET_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY", ""),
        region=os.getenv("S3_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1",
        secure=bool(scheme_hint),
        http_client=storage_http_client(),
    )
    _presign_clients["minio"] = client
    return client


def get_presigned_object_url(
    bucket_name: str,
    object_key: str,
    *,
    expires: timedelta = DEFAULT_PRESIGN_EXPIRY,
    response_headers: dict[str, str | list[str] | tuple[str]] | None = None,
    request_date: datetime | None = None,
) -> str:
    """Build a short-lived signed read URL for an object under a private storage prefix."""
    if expires <= timedelta(0) or expires > _MAX_PRESIGN_EXPIRY:
        raise ValueError("Presigned URL expiry must be between 1 second and 7 days")
    client = _get_presign_storage_client()
    kwargs: dict[str, Any] = {"expires": expires}
    if response_headers:
        kwargs["response_headers"] = response_headers
    if request_date is not None:
        kwargs["request_date"] = request_date
    return client.presigned_get_object(bucket_name, object_key, **kwargs)


def get_object_url(bucket_name: str, object_key: str) -> str:
    """Build a browser-reachable URL for the given bucket/key."""
    if STORAGE_BACKEND == "gcs":
        return f"https://storage.googleapis.com/{bucket_name}/{object_key}"

    if STORAGE_BACKEND == "minio":
        host, scheme_hint = _configured_authority(
            os.getenv("MINIO_URL", "http://localhost:9005")
        )
        scheme = "https" if scheme_hint else "http"
        return f"{scheme}://{host}/{bucket_name}/{object_key}"

    region = os.getenv("AWS_DEFAULT_REGION", "us-east-2")
    return f"https://{bucket_name}.s3.{region}.amazonaws.com/{object_key}"


def server_reachable_url(file_url: str) -> str:
    """The same object, addressed the way a process inside the deployment can reach it.

    A stored MinIO URL names the browser host, which is not resolvable server side; S3 and GCS
    URLs already are, so they come back unchanged.
    """
    if STORAGE_BACKEND != "minio":
        return file_url
    try:
        browser_host, _ = _parse_endpoint(
            os.getenv("MINIO_URL", "http://localhost:9005")
        )
        internal_host, internal_secure = _parse_endpoint(
            os.getenv("S3_ENDPOINT_URL", "http://minio:9000")
        )
    except ValueError:
        # Without both endpoints there is nothing to rewrite to; leave the URL
        # as stored rather than failing the caller.
        return file_url
    if browser_host == internal_host:
        return file_url
    parsed = urlparse(file_url)
    try:
        stored_host, _ = _parse_endpoint(parsed.netloc)
    except ValueError:
        return file_url
    if stored_host != browser_host:
        return file_url
    scheme = "https" if internal_secure else "http"
    return parsed._replace(scheme=scheme, netloc=internal_host).geturl()


def extract_object_key(file_url: str, bucket_name: str) -> str:
    """Extract the object key from a storage URL (S3, GCS, or MinIO)."""
    if "storage.googleapis.com" in file_url:
        # GCS: https://storage.googleapis.com/{bucket}/{key}
        return file_url.split(f"{bucket_name}/", 1)[1]
    if "amazonaws.com" in file_url:
        # S3: https://{bucket}.s3.{region}.amazonaws.com/{key}
        return file_url.split(".amazonaws.com/", 1)[1]
    # MinIO / custom: http://host:port/{bucket}/{key}
    return file_url.split(f"{bucket_name}/", 1)[1]


ANONYMOUS_READ_ACTION = "s3:GetObject"

# Prefixes the app reads only with its own keys or serves through short-lived
# signed URLs. A new prefix read that way goes here.
PRIVATE_PREFIXES = (
    # Agent code: fix runs, uploaded sources, connected repository checkouts,
    # chat workspaces and the contracts read from them.
    "agent-fix/",
    "harness-sources/",
    "code-archives/",
    "harness-conversations/",
    "falcon-ai/",
    "agent-contracts/",
    # Harness archives and records built around the agent.
    "harness-environments/",
    "harness-suites/",
    "harness-authoring/",
    "harness-sealed/",
    "harness-assembled/",
    "harness-bundles/",
    "harness-bundle-uploads/",
    "harness-releases/",
    "harness-diagnostics/",
    "harness-build-checkpoints/",
    "harness-customizations/",
    # Source files and design documents chosen for an environment.
    "environment-source-imports/",
    "environment-source-snapshots/",
    "harness-design-documents/",
    # Trial visual media (browser/desktop screenshots and replay videos) that may capture
    # authenticated portals and must only be served through short-lived presigned URLs.
    "harness-trial-media/",
    # Knowledge base files: models read them through short-lived signed URLs,
    # users through the authenticated download route.
    "knowledge-base/",
    # RL training/session logs and approved environment contracts.
    "rl-logs/",
    "environment-contracts/",
)
PRIVATE_OBJECTS_SID = "PrivateObjectsNotAnonymous"

# Buckets whose anonymous policy this process has already checked.
_checked_bucket_policies: set[str] = set()
# Private buckets this process has already ensured exist without anonymous access.
_ensured_private_buckets: set[str] = set()


def _anonymous_read_statement(bucket_name: str) -> dict:
    """Anyone may download an object by its URL, and do nothing else.

    Stored files reach browsers as plain object URLs (get_object_url), so
    anonymous reads are needed. Uploads, overwrites, deletes and listings all
    go through the backend's own credentials. _private_objects_statement takes
    agent source back out.
    """
    return {
        "Effect": "Allow",
        "Principal": {"AWS": ["*"]},
        "Action": [ANONYMOUS_READ_ACTION],
        "Resource": [f"arn:aws:s3:::{bucket_name}/*"],
    }


def _private_objects_statement(bucket_name: str) -> dict:
    """Nobody may download agent source by its URL, whatever an Allow says.

    Anonymous callers only: on S3 a Deny for "*" with no condition also refuses
    the backend's own signed and presigned reads. Keep the key lowercase: MinIO
    refuses "aws:PrincipalType" as a MalformedPolicy and accepts only
    "aws:principaltype"; AWS key names are case-insensitive. Values are lists,
    as MinIO stores them.
    """
    return {
        "Sid": PRIVATE_OBJECTS_SID,
        "Effect": "Deny",
        "Principal": {"AWS": ["*"]},
        "Action": [ANONYMOUS_READ_ACTION],
        "Resource": [
            f"arn:aws:s3:::{bucket_name}/{prefix}*" for prefix in PRIVATE_PREFIXES
        ],
        "Condition": {"StringEquals": {"aws:principaltype": ["Anonymous"]}},
    }


def _same_statement(stored: dict, wanted: dict) -> bool:
    # MinIO keeps resources as a set, so their order comes back changed.
    return {**stored, "Resource": sorted(stored.get("Resource") or [])} == {
        **wanted,
        "Resource": sorted(wanted["Resource"]),
    }


def _is_anonymous(principal) -> bool:
    if principal == "*":
        return True
    if isinstance(principal, dict):
        aws = principal.get("AWS")
        return aws == "*" or (isinstance(aws, list) and "*" in aws)
    return False


def _restrict_anonymous_access(
    policy: dict, bucket_name: str, *, private_objects: bool
) -> dict | None:
    """The policy with anonymous access cut down to object reads, or None if it
    already is. With private_objects, reads of agent source are refused too.
    Statements for named principals are kept."""
    statements = policy.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    private = _private_objects_statement(bucket_name)
    ours = [s for s in statements if s.get("Sid") == PRIVATE_OBJECTS_SID]
    private_current = not private_objects or (
        len(ours) == 1 and _same_statement(ours[0], private)
    )
    kept, too_broad = [], False
    for statement in statements:
        if private_objects and statement.get("Sid") == PRIVATE_OBJECTS_SID:
            # Put back below with today's prefixes, so there is only ever one.
            continue
        if statement.get("Effect") == "Allow" and _is_anonymous(
            statement.get("Principal")
        ):
            actions = statement.get("Action") or []
            if isinstance(actions, str):
                actions = [actions]
            if any(action != ANONYMOUS_READ_ACTION for action in actions):
                too_broad = True
                continue
        kept.append(statement)
    if not too_broad and private_current:
        return None
    if too_broad and not any(
        statement.get("Effect") == "Allow" and _is_anonymous(statement.get("Principal"))
        for statement in kept
    ):
        kept.append(_anonymous_read_statement(bucket_name))
    if private_objects:
        kept.append(private)
    return {**policy, "Statement": kept}


def _tighten_existing_bucket_policy(client: Minio, bucket_name: str) -> bool:
    """Buckets created by earlier releases let anyone list, overwrite and delete
    every object; on the bundled MinIO, also read agent source by URL. Cut that
    back; never fail the caller. False when the policy could not be read or
    written for a reason that may pass, so the next call tries again."""
    try:
        current = client.get_bucket_policy(bucket_name)
    except Exception as exc:
        # The storage's own answer (NoSuchBucketPolicy, AccessDenied) stays the
        # same on the next call; a dropped connection may not.
        logger.debug(
            "storage_bucket_policy_unreadable", bucket=bucket_name, error=str(exc)
        )
        return isinstance(exc, S3Error)
    try:
        restricted = _restrict_anonymous_access(
            json.loads(current), bucket_name, private_objects=STORAGE_BUNDLED
        )
    except (TypeError, ValueError, AttributeError):
        return True
    if restricted is None:
        return True
    try:
        client.set_bucket_policy(bucket_name, json.dumps(restricted))
    except Exception as exc:
        logger.warning(
            "storage_bucket_policy_tighten_failed", bucket=bucket_name, error=str(exc)
        )
        return False
    logger.warning(
        "storage_bucket_policy_tightened",
        bucket=bucket_name,
        detail="anonymous access is limited to object reads",
    )
    return True


def ensure_bucket(client: Minio, bucket_name: str) -> None:
    """Create the bucket if needed, readable (not writable or listable) by URL,
    except agent source. Policy only applies on S3/MinIO."""
    if STORAGE_BACKEND == "gcs":
        # GCS buckets are pre-created via Terraform with IAM — skip
        return
    if not callable(getattr(client, "bucket_exists", None)):
        return
    try:
        exists = client.bucket_exists(bucket_name)
    except S3Error as exc:
        # External S3 buckets pre-provisioned by operators may only grant
        # object-level permissions without HeadBucket/ListBucket.
        if exc.code in {"AccessDenied", "Forbidden"}:
            logger.debug(
                "storage_bucket_exists_check_forbidden",
                bucket=bucket_name,
                code=exc.code,
            )
            return
        raise
    if not exists:
        try:
            client.make_bucket(bucket_name)
        except S3Error as exc:
            # Another worker created it between the check and here. Only this
            # code means ours: BucketAlreadyExists is someone else's bucket.
            if exc.code != "BucketAlreadyOwnedByYou":
                raise
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                _anonymous_read_statement(bucket_name),
                _private_objects_statement(bucket_name),
            ],
        }
        try:
            client.set_bucket_policy(bucket_name, json.dumps(policy))
        except (S3Error, OSError, RuntimeError, ValueError) as exc:  # noqa: BLE001
            logger.warning(
                "storage_bucket_policy_create_failed",
                bucket=bucket_name,
                error=str(exc),
            )
            return
        _checked_bucket_policies.add(bucket_name)
        return
    # MinIO only: an operator's own S3 bucket policy is theirs. Once per process,
    # counted only when the policy is known to be as tight as it gets.
    if (
        STORAGE_BACKEND == "minio"
        and bucket_name not in _checked_bucket_policies
        and _tighten_existing_bucket_policy(client, bucket_name)
    ):
        _checked_bucket_policies.add(bucket_name)


def _strip_anonymous_allow_from_private_bucket(client: Minio, bucket_name: str) -> bool:
    """Ensure a bundled private MinIO bucket has no anonymous Allow policy."""
    try:
        current = client.get_bucket_policy(bucket_name)
    except (S3Error, OSError, RuntimeError, ValueError) as exc:
        logger.debug(
            "private_bucket_policy_unreadable", bucket=bucket_name, error=str(exc)
        )
        return isinstance(exc, S3Error)
    try:
        policy = json.loads(current)
    except (TypeError, ValueError):
        return True
    statements = policy.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    kept = [
        stmt
        for stmt in statements
        if not (stmt.get("Effect") == "Allow" and _is_anonymous(stmt.get("Principal")))
    ]
    if len(kept) == len(statements):
        return True
    try:
        if kept:
            client.set_bucket_policy(
                bucket_name, json.dumps({**policy, "Statement": kept})
            )
        elif hasattr(client, "delete_bucket_policy"):
            client.delete_bucket_policy(bucket_name)
        else:
            client.set_bucket_policy(
                bucket_name, json.dumps({**policy, "Statement": []})
            )
    except (S3Error, OSError, RuntimeError, ValueError) as exc:
        logger.warning(
            "private_bucket_policy_strip_failed", bucket=bucket_name, error=str(exc)
        )
        return False
    logger.warning(
        "private_bucket_anonymous_policy_removed",
        bucket=bucket_name,
    )
    return True


def ensure_private_bucket(
    client: Minio,
    bucket_name: str,
    *,
    upload_bucket: str | None = None,
) -> None:
    """Ensure a dedicated private bucket exists without anonymous access.

    On GCS, buckets are provisioned with IAM and HMAC keys may lack ListBucket,
    so this is a no-op. During single-bucket deprecation fallback (when
    ``bucket_name`` equals ``upload_bucket``), delegates to ``ensure_bucket``
    so the shared upload bucket keeps its private-prefix Deny policy.
    """
    if STORAGE_BACKEND == "gcs":
        return
    if upload_bucket and bucket_name.lower() == upload_bucket.lower():
        ensure_bucket(client, bucket_name)
        return
    if bucket_name in _ensured_private_buckets:
        return
    if not callable(getattr(client, "bucket_exists", None)):
        return
    try:
        exists = client.bucket_exists(bucket_name)
    except S3Error as exc:
        # External S3 buckets pre-provisioned by operators may only grant
        # object-level permissions without HeadBucket/ListBucket.
        if exc.code in {"AccessDenied", "Forbidden"}:
            logger.debug(
                "private_bucket_exists_check_forbidden",
                bucket=bucket_name,
                code=exc.code,
            )
            _ensured_private_buckets.add(bucket_name)
            return
        raise
    if not exists:
        try:
            client.make_bucket(bucket_name)
        except S3Error as exc:
            if exc.code != "BucketAlreadyOwnedByYou":
                raise
        _ensured_private_buckets.add(bucket_name)
        return
    if STORAGE_BUNDLED and STORAGE_BACKEND == "minio":
        if _strip_anonymous_allow_from_private_bucket(client, bucket_name):
            _ensured_private_buckets.add(bucket_name)
        return
    _ensured_private_buckets.add(bucket_name)


def tighten_bundled_bucket_policy_on_startup(bucket_name: str | None = None) -> bool:
    """Tighten the bundled MinIO upload bucket policy on app startup so upgraded
    installs immediately protect newly added private prefixes without waiting for
    the next upload. Never raises on startup."""
    if not STORAGE_BUNDLED or STORAGE_BACKEND != "minio":
        return False
    target_bucket = (
        bucket_name
        or os.getenv("UPLOAD_BUCKET_NAME", "").strip()
        or os.getenv("S3_BUCKET", "").strip()
        or "futureagi"
    )
    if not target_bucket or target_bucket in _checked_bucket_policies:
        return False
    try:
        client = get_storage_client()
        if not client.bucket_exists(target_bucket):
            return False
        if _tighten_existing_bucket_policy(client, target_bucket):
            _checked_bucket_policies.add(target_bucket)
            return True
    except (S3Error, OSError, RuntimeError, ValueError) as exc:  # noqa: BLE001
        logger.warning(
            "storage_bucket_policy_startup_tighten_failed",
            bucket=target_bucket,
            error=str(exc),
        )
    return False


def ensure_bundled_private_bucket_on_startup(bucket_name: str | None = None) -> bool:
    """Create the bundled MinIO private bucket on app startup with no anonymous
    access so fresh and upgraded local installs start with both buckets ready.
    Never raises on startup."""
    if not STORAGE_BUNDLED or STORAGE_BACKEND != "minio":
        return False
    upload_bucket = (
        os.getenv("UPLOAD_BUCKET_NAME", "").strip()
        or os.getenv("S3_BUCKET", "").strip()
        or "futureagi"
    )
    explicit = bucket_name or os.getenv("PRIVATE_STORAGE_BUCKET", "").strip()
    if explicit:
        target_bucket = explicit
    else:
        target_bucket = (
            f"{upload_bucket}-private"
            if upload_bucket.lower() == "futureagi-private"
            else "futureagi-private"
        )
    if target_bucket.lower() == upload_bucket.lower():
        return False
    try:
        client = get_storage_client()
        ensure_private_bucket(client, target_bucket, upload_bucket=upload_bucket)
        return True
    except (S3Error, OSError, RuntimeError, ValueError) as exc:  # noqa: BLE001
        logger.warning(
            "private_bucket_startup_ensure_failed",
            bucket=target_bucket,
            error=str(exc),
        )
    return False
