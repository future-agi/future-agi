"""Destination boundary for one-shot exports and future scheduled exports.

Paths are opaque object keys chosen by the job, never caller-supplied local paths.
write consumes bytes or a binary stream from its current position, synchronously;
it must finish before returning and must not close the caller's stream. url returns
an externally usable download URL. Only completed jobs expose it through the API.
"""

import ipaddress
import json
import os
import re
import shutil
from abc import ABC, abstractmethod
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urlsplit

import structlog
from django.conf import settings

logger = structlog.get_logger(__name__)


PRIVATE_EXPORT_PREFIX = "private-observe-exports/"
DOWNLOAD_TTL_SECONDS = 900


class ExportConfigurationError(ValueError):
    """A safe, operator-actionable error that may appear in job status."""


def validate_s3_endpoint(endpoint_url, region):
    """Admit exact operator-owned origins, not customer DNS preflight results."""
    if endpoint_url is None:
        return None
    error = "Custom S3 endpoint must be an HTTPS origin in the operator allowlist."
    try:
        parsed = urlsplit(endpoint_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.port == 0
            or "\\" in endpoint_url
            or any(ord(char) <= 32 or ord(char) == 127 for char in endpoint_url)
        ):
            raise ValueError
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError
        origin = f"https://{parsed.netloc.lower()}"
        allowed = set(getattr(settings, "BULK_EXPORT_S3_ENDPOINT_ALLOWLIST", ()))
        if re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", region):
            suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
            allowed.add(f"https://s3.{region}.{suffix}")
        if origin not in allowed:
            raise ValueError
    except (TypeError, ValueError):
        raise ExportConfigurationError(error) from None
    return origin


def _string_set(value):
    """IAM accepts a string or a list wherever one value or several may appear."""
    values = value if isinstance(value, list) else [value]
    if not values or not all(isinstance(item, str) for item in values):
        raise ValueError("Unsupported policy value")
    return frozenset(values)


def _principal(value):
    if value == "*":
        return "*"
    if (
        isinstance(value, dict)
        and set(value) == {"AWS"}
        and _string_set(value["AWS"]) == {"*"}
    ):
        return "*"  # S3 and MinIO rewrite the wildcard as {"AWS": ["*"]}.
    if not isinstance(value, dict) or not value:
        raise ValueError("Unsupported policy principal")
    return frozenset((key, _string_set(item)) for key, item in value.items())


def _statement(statement):
    """Compare what a statement grants, not how a provider spelled it.

    Sid is a label and is ignored. Action names and condition keys are
    case-insensitive in IAM; resources and condition values are not.
    """
    allowed = {"Sid", "Effect", "Principal", "Action", "Resource", "Condition"}
    if not isinstance(statement, dict) or not set(statement) <= allowed:
        raise ValueError("Unsupported policy statement")
    condition = statement.get("Condition", {})
    if not isinstance(condition, dict) or not all(
        isinstance(keys, dict) for keys in condition.values()
    ):
        raise ValueError("Unsupported policy condition")
    return (
        statement.get("Effect"),
        _principal(statement.get("Principal")),
        frozenset(action.lower() for action in _string_set(statement.get("Action"))),
        _string_set(statement.get("Resource")),
        frozenset(
            (operator, key.lower(), _string_set(value))
            for operator, keys in condition.items()
            for key, value in keys.items()
        ),
    )


def _policy_statements(policy):
    statements = policy.get("Statement") if isinstance(policy, dict) else None
    if isinstance(statements, dict):
        statements = [statements]
    if not isinstance(statements, list) or not statements:
        raise ValueError("Unsupported policy")
    return {_statement(statement) for statement in statements}


def private_policy_is_enforced(existing, policy):
    """True when an existing policy keeps our deny and grants nothing.

    Version, Id and Sid differences and string/list spellings are accepted.
    A policy with any Allow (public or not) grants more than ours and is
    refused, as is one without our signed-read deny: replacing an operator's
    unrelated policy could drop their own restrictions.
    """
    try:
        statements = _policy_statements(existing)
        ours = _policy_statements(policy)
    except (AttributeError, TypeError, ValueError):
        return False
    return ours <= statements and all(effect == "Deny" for effect, *_ in statements)


# Grantees that make an ACL public: anyone, or any holder of any account.
_PUBLIC_ACL_GROUPS = (
    "http://acs.amazonaws.com/groups/global/AllUsers",
    "http://acs.amazonaws.com/groups/global/AuthenticatedUsers",
)


def default_private_policy_is_kept(existing):
    """True when a bucket relies on default privacy: no policy, or denies only.

    The bundled VersityGW refuses the signed-read-only deny (it accepts no
    s3:signatureversion condition) and applies a bucket policy to unsigned
    requests only, so its export bucket stays private by having nothing that
    grants. Any Allow, public or not, grants more than that and is refused.
    """
    if existing is None:
        return True
    try:
        statements = _policy_statements(existing)
    except (AttributeError, TypeError, ValueError):
        return False
    return all(effect == "Deny" for effect, *_ in statements)


def acl_is_public(acl_xml):
    """True when a bucket ACL grants anything to AllUsers or AuthenticatedUsers.

    Unparseable ACLs count as public: the caller refuses rather than trust them.
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(acl_xml)
    except ET.ParseError:
        return True
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "URI":
            continue
        if (element.text or "").strip() in _PUBLIC_ACL_GROUPS:
            return True
    return False


class ExportDestination(ABC):
    @abstractmethod
    def write(self, path: str, content: bytes | BinaryIO) -> None:
        """Store content under path, raising on upload failure."""

    @abstractmethod
    def url(self, path: str) -> str | None:
        """Return a download URL for a successfully written object."""


class _PolicyUnreadable(Exception):
    def __init__(self, error):
        super().__init__(type(error).__name__)
        self.error = error


class StorageExportDestination(ExportDestination):
    """One-shot exports never use the anonymously readable content bucket.

    This dedicated bucket is managed exclusively by exports. A deny on unsigned
    reads protects even an accidental public ACL; the general storage helper's
    public-bucket initialization must never be called here.

    The bundled VersityGW (Standalone) refuses that deny's s3:signatureversion
    condition. There the bucket keeps its default privacy instead: no policy
    is written, and an existing policy that grants anything or an ACL that
    grants to AllUsers or AuthenticatedUsers refuses the export.
    """

    # Buckets whose signed-read-only policy this process set or verified.
    _policy_enforced_buckets: set[str] = set()
    _trust_enforced_buckets = False

    @staticmethod
    def _refuse(error):
        # The error class only: provider messages can name buckets or keys.
        logger.warning(
            "private_export_policy_not_enforced", error_class=type(error).__name__
        )
        raise ExportConfigurationError(
            "Could not enforce private export storage. Configure the dedicated "
            "export bucket and permit its signed-read-only policy, then retry."
        ) from None

    def _bucket(self, path):
        if not path.startswith(PRIVATE_EXPORT_PREFIX):
            raise ExportConfigurationError(
                "Create a new private export to download this job."
            )
        if settings.STORAGE_BACKEND not in ("s3", "minio"):
            raise ExportConfigurationError(
                "Configure S3 or MinIO private export storage before exporting."
            )
        return f"{settings.UPLOAD_BUCKET_NAME}-private-exports"

    def write(self, path: str, content: bytes | BinaryIO) -> None:
        from minio.error import S3Error

        from tfc.utils import storage_client
        from tfc.utils.storage_client import get_storage_client

        bucket = self._bucket(path)
        client = get_storage_client()
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": ["s3:GetObject"],
                    "Resource": [f"arn:aws:s3:::{bucket}/*"],
                    "Condition": {
                        "StringNotEquals": {"s3:signatureversion": "AWS4-HMAC-SHA256"}
                    },
                }
            ],
        }
        # A destination that opts in does not ask again about a bucket this
        # process already set or verified: three round trips per upload add up
        # on a synchronous ingest path. Exports keep checking every write.
        if not (
            self._trust_enforced_buckets and bucket in self._policy_enforced_buckets
        ):
            try:
                if not client.bucket_exists(bucket):
                    client.make_bucket(bucket)
                    existing = None
                else:
                    try:
                        existing = json.loads(client.get_bucket_policy(bucket))
                    except S3Error as exc:
                        if exc.code != "NoSuchBucketPolicy":
                            raise _PolicyUnreadable(exc) from None
                        existing = None
                    except (OSError, ConnectionError) as exc:
                        raise _PolicyUnreadable(exc) from None
                if storage_client.BUNDLED_VERSITYGW:
                    # Default-private bucket, checked: nothing may grant reads.
                    if not default_private_policy_is_kept(existing):
                        raise ValueError("Unexpected export bucket policy")
                    if acl_is_public(self._bucket_acl(client, bucket)):
                        raise ValueError("Public export bucket ACL")
                else:
                    # Never replace an operator's unrelated policy or adopt a
                    # bucket with existing grants. Fail before uploading.
                    if existing is not None and not private_policy_is_enforced(
                        existing, policy
                    ):
                        raise ValueError("Unexpected export bucket policy")
                    if existing is None or _policy_statements(
                        existing
                    ) == _policy_statements(policy):
                        client.set_bucket_policy(bucket, json.dumps(policy))
                self._policy_enforced_buckets.add(bucket)
            except _PolicyUnreadable as unreadable:
                # Some providers let the export identity write a bucket policy
                # but not read it back. Trust only a policy this process set.
                if bucket not in self._policy_enforced_buckets:
                    self._refuse(unreadable.error)
                logger.warning(
                    "private_export_policy_unreadable_after_enforcement",
                    error_class=type(unreadable.error).__name__,
                )
            except Exception as exc:  # noqa: BLE001 - sanitize storage/policy errors via _refuse without leaking bucket details
                self._refuse(exc)
        stream = BytesIO(content) if isinstance(content, bytes) else content
        metadata = self._put_metadata(path)
        client.put_object(
            bucket_name=bucket,
            object_name=path,
            data=stream,
            length=-1,
            part_size=10 * 1024 * 1024,
            content_type=self._content_type(path),
            metadata=metadata or None,
        )

    @staticmethod
    def _bucket_acl(client, bucket) -> bytes:
        """The bucket's ACL document (GetBucketAcl); the Minio client has no
        public call for it, so it goes through the client's signed request."""
        response = client._execute("GET", bucket, query_params={"acl": ""})
        return response.data

    def _content_type(self, path: str) -> str:
        return "text/csv" if path.endswith(".csv") else "application/vnd.apache.parquet"

    def _put_metadata(self, path: str) -> dict | None:
        return None

    def url(
        self,
        path: str,
        ttl_seconds: int = DOWNLOAD_TTL_SECONDS,
        response_headers: dict | None = None,
    ) -> str:
        from tfc.utils.storage_client import _parse_endpoint, get_storage_client

        bucket = self._bucket(path)
        if settings.STORAGE_BACKEND == "minio":
            from minio import Minio

            # Sign the browser-facing authority, never rewrite a signed URL's
            # host afterward. Region is explicit so signing makes no request
            # from the worker to a potentially browser-only endpoint.
            host, scheme_hint = _parse_endpoint(settings.MINIO_URL)
            # Match get_object_url: bare MinIO authorities default to HTTP.
            client = Minio(
                host,
                secure=bool(scheme_hint),
                access_key=os.getenv("S3_ACCESS_KEY")
                or os.getenv("AWS_ACCESS_KEY_ID", ""),
                secret_key=os.getenv("S3_SECRET_KEY")
                or os.getenv("AWS_SECRET_ACCESS_KEY", ""),
                region=os.getenv("S3_REGION")
                or os.getenv("AWS_DEFAULT_REGION")
                or "us-east-1",
            )
        else:
            client = get_storage_client()
        return client.presigned_get_object(
            bucket,
            path,
            expires=timedelta(seconds=ttl_seconds),
            response_headers=response_headers or None,
        )


class FilesystemExportDestination(ExportDestination):
    """Network-free fake; its file URLs are intended only for tests."""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def _path(self, path: str) -> Path:
        target = (self.root / path).resolve()
        if not target.is_relative_to(self.root) or target == self.root:
            raise ValueError("Export path must be beneath the destination root")
        return target

    def write(self, path: str, content: bytes | BinaryIO) -> None:
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        stream = BytesIO(content) if isinstance(content, bytes) else content
        with target.open("wb") as output:
            shutil.copyfileobj(stream, output, length=1024 * 1024)

    def url(self, path: str) -> str:
        return self._path(path).as_uri()


class _CallerOwnedStream:
    """boto3's managed upload may close its input; ownership stays with caller."""

    def __init__(self, stream):
        self.stream = stream

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def close(self):
        pass


class S3ExportDestination(ExportDestination):
    """Stream to a customer's bucket with explicit, decrypted credentials."""

    def __init__(self, *, bucket, prefix="", region, credentials, endpoint_url=None):
        import boto3
        from botocore.config import Config

        endpoint_url = validate_s3_endpoint(endpoint_url, region)
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.client = boto3.client(
            "s3",
            region_name=region,
            endpoint_url=endpoint_url,
            aws_access_key_id=credentials["aws_access_key_id"],
            aws_secret_access_key=credentials["aws_secret_access_key"],
            aws_session_token=credentials.get("aws_session_token"),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=10,
                read_timeout=60,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )

    def _key(self, path):
        return f"{self.prefix}/{path}" if self.prefix else path

    def write(self, path: str, content: bytes | BinaryIO) -> None:
        stream = BytesIO(content) if isinstance(content, bytes) else content
        self.client.upload_fileobj(
            _CallerOwnedStream(stream),
            self.bucket,
            self._key(path),
            ExtraArgs={
                "ContentType": "text/csv"
                if path.endswith(".csv")
                else "application/vnd.apache.parquet"
            },
        )

    def url(self, path: str) -> str:
        return str(
            self.client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": self._key(path)},
                ExpiresIn=900,
            )
        )


# --- Warehouse destinations ---------------------------------------------------
#
# Neither google-cloud-bigquery nor snowflake-connector-python is in the
# dependency tree, so both destinations use the vendors' REST APIs through
# `requests`, google-auth (service-account tokens) and PyJWT (Snowflake
# key-pair JWT), which already are.
#
# Table schema (both warehouses, append-only): `_fi_run_id` STRING, the
# idempotency key (the export job id), then one nullable STRING column per
# exported field, named by warehouse_columns(). Nested values are JSON text,
# exactly as in the Parquet file. New fields add columns; none are dropped.

WAREHOUSE_TYPES = ("bigquery", "snowflake")
WAREHOUSE_RUN_COLUMN = "_fi_run_id"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
BIGQUERY_SCOPE = "https://www.googleapis.com/auth/bigquery"
BIGQUERY_API = "https://bigquery.googleapis.com"
HTTP_TIMEOUT = (10, 60)  # (connect, read) seconds for every warehouse request.
HTTP_ATTEMPTS = 3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
LOAD_POLL_SECONDS = 15 * 60
SNOWFLAKE_BATCH_ROWS = 500
SNOWFLAKE_BATCH_BYTES = 8 * 1024 * 1024  # bound values per INSERT statement
STAGE_SWEEP_SECONDS = 3 * 3600
BIGQUERY_RESUBMITS = 5
# The connection test runs inside a web request: one attempt, short timeouts,
# no long polling.
TEST_TIMEOUT = (5, 15)
TEST_POLL_SECONDS = 20
_RUN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_sleep = __import__("time").sleep


def _http_session():
    import requests

    return requests.Session()


def warehouse_columns(fields):
    """Deterministic, unique warehouse column names for export field ids."""
    names, seen = [], {WAREHOUSE_RUN_COLUMN}
    for field_name in fields:
        name = re.sub(r"[^0-9a-z_]", "_", str(field_name).lower())[:120]
        if not name or name[0].isdigit() or name.startswith("_fi_"):
            name = f"f_{name.lstrip('_')}" if name.startswith("_fi_") else f"f_{name}"
        candidate, suffix = name, 2
        while candidate in seen:
            candidate, suffix = f"{name}_{suffix}", suffix + 1
        seen.add(candidate)
        names.append(candidate)
    return names


def warehouse_run_id(path):
    """The export job id embedded in the object key is the run's idempotency key."""
    match = _RUN_ID.search(Path(path).name)
    if not match or not path.endswith(".parquet"):
        raise ExportConfigurationError(
            "Warehouse exports require Parquet format without compression."
        )
    return match.group(0)


def warehouse_job_id(run_id):
    return f"fi_export_{run_id.replace('-', '')}"


class WarehouseExportError(Exception):
    """Carries only a status code, never vendor text, credentials or rows."""


def _send(
    session,
    method,
    url,
    *,
    rewind=None,
    params=None,
    retry_params=None,
    attempts=HTTP_ATTEMPTS,
    **kwargs,
):
    """Bounded timeouts and retries for transient failures (429/5xx/network)."""
    import requests

    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    for attempt in range(1, attempts + 1):
        if rewind is not None:
            rewind()
        query = {
            **(params or {}),
            **(retry_params if attempt > 1 and retry_params else {}),
        }
        try:
            response = session.request(method, url, params=query or None, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == attempts:
                raise WarehouseExportError(type(exc).__name__) from None
        else:
            if response.status_code not in RETRY_STATUSES or attempt == attempts:
                return response
        _sleep(2 ** (attempt - 1))
    raise AssertionError("unreachable")


def _parquet_source(content):
    """Warehouse columns and a reader over the job's Parquet file."""
    import pyarrow.parquet as pq

    parquet = pq.ParquetFile(
        BytesIO(content) if isinstance(content, bytes) else content
    )
    return [
        WAREHOUSE_RUN_COLUMN,
        *warehouse_columns(parquet.schema_arrow.names),
    ], parquet


class _WarehouseBudget:
    """Per-destination request budget and the job's deadline.

    ``deadline`` (epoch seconds) is set by the export run; every wait and batch
    checks it. The connection test swaps in a short budget for its own calls.
    """

    deadline: float | None = None
    attempts = HTTP_ATTEMPTS
    timeout = HTTP_TIMEOUT
    poll_seconds = LOAD_POLL_SECONDS

    def _check_deadline(self):
        import time

        if self.deadline is not None and time.time() >= self.deadline:
            raise WarehouseExportError("export deadline")

    def _short_budget(self):
        from contextlib import contextmanager

        @contextmanager
        def swap():
            saved = (self.attempts, self.timeout, self.poll_seconds)
            self.attempts, self.timeout, self.poll_seconds = (
                1,
                TEST_TIMEOUT,
                TEST_POLL_SECONDS,
            )
            try:
                yield
            finally:
                self.attempts, self.timeout, self.poll_seconds = saved

        return swap()


class BigQueryExportDestination(_WarehouseBudget, ExportDestination):
    """Parquet load jobs, appended, with the job id derived from the run id."""

    def __init__(
        self, *, project_id, dataset, table, location=None, credentials, session=None
    ):
        self.project_id = project_id
        self.dataset = dataset
        self.table = table
        self.location = location
        # Never trust a customer-supplied token endpoint with a signed assertion.
        self.info = {**credentials["service_account"], "token_uri": GOOGLE_TOKEN_URI}
        self.session = session or _http_session()

    def _headers(self):
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account

        try:
            token = service_account.Credentials.from_service_account_info(
                self.info, scopes=[BIGQUERY_SCOPE]
            )
            token.refresh(Request(session=self.session))
        except (GoogleAuthError, ValueError, KeyError, TypeError):
            raise ExportConfigurationError(
                "BigQuery rejected the service account credentials."
            ) from None
        return {"Authorization": f"Bearer {token.token}"}

    @staticmethod
    def _check(response, what):
        if response.status_code in (401, 403):
            raise ExportConfigurationError(f"BigQuery denied permission to the {what}.")
        if response.status_code == 404:
            raise ExportConfigurationError(f"BigQuery could not find the {what}.")
        if response.status_code >= 400:
            raise WarehouseExportError(response.status_code)
        return response

    def test_connection(self):
        url = f"{BIGQUERY_API}/bigquery/v2/projects/{self.project_id}/datasets/{self.dataset}"
        with self._short_budget():
            response = _send(
                self.session,
                "GET",
                url,
                headers=self._headers(),
                attempts=self.attempts,
                timeout=self.timeout,
            )
        self._check(response, "dataset")

    def _job_config(self, job_id, columns):
        reference = {"projectId": self.project_id, "jobId": job_id}
        if self.location:
            reference["location"] = self.location
        return {
            "jobReference": reference,
            "configuration": {
                "load": {
                    "sourceFormat": "PARQUET",
                    "destinationTable": {
                        "projectId": self.project_id,
                        "datasetId": self.dataset,
                        "tableId": self.table,
                    },
                    "createDisposition": "CREATE_IF_NEEDED",
                    "writeDisposition": "WRITE_APPEND",
                    "schemaUpdateOptions": ["ALLOW_FIELD_ADDITION"],
                    "schema": {
                        "fields": [
                            {"name": name, "type": "STRING", "mode": "NULLABLE"}
                            for name in columns
                        ]
                    },
                }
            },
        }

    def write(self, path: str, content: bytes | BinaryIO) -> None:
        import tempfile

        import pyarrow as pa
        import pyarrow.parquet as pq

        self._check_deadline()
        run_id = warehouse_run_id(path)
        base_id = warehouse_job_id(run_id)
        columns, source = _parquet_source(content)
        schema = pa.schema([(name, pa.string()) for name in columns])
        headers = self._headers()
        with tempfile.TemporaryFile() as upload:
            with pq.ParquetWriter(upload, schema) as writer:
                for batch in source.iter_batches(batch_size=SNOWFLAKE_BATCH_ROWS):
                    self._check_deadline()
                    arrays = [
                        pa.array([run_id] * batch.num_rows, pa.string()),
                        *batch.columns,
                    ]
                    writer.write_table(pa.Table.from_arrays(arrays, schema=schema))
            upload.flush()
            # A BigQuery load is atomic, so a job id that exists means this
            # run key was already submitted: adopt its outcome. Only a load
            # that failed (nothing landed) is submitted again, under the next
            # suffixed id, so a retried window never appends its rows twice.
            for attempt in range(BIGQUERY_RESUBMITS):
                self._check_deadline()
                job_id = base_id if attempt == 0 else f"{base_id}_r{attempt}"
                init = _send(
                    self.session,
                    "POST",
                    f"{BIGQUERY_API}/upload/bigquery/v2/projects/{self.project_id}/jobs",
                    params={"uploadType": "resumable"},
                    json=self._job_config(job_id, columns),
                    headers={
                        **headers,
                        "X-Upload-Content-Type": "application/octet-stream",
                    },
                )
                if init.status_code == 409:
                    # This run never saw the load's response, so the job's
                    # location comes from the dataset (jobs.get needs it
                    # outside US and EU).
                    self._learn_location(headers)
                    if not self._wait(job_id, headers, raise_on_error=False):
                        return
                    continue
                self._check(init, "dataset")
                session_url = init.headers.get("Location", "")
                if not session_url.startswith(f"{BIGQUERY_API}/upload/"):
                    raise WarehouseExportError("upload session")
                loaded = self._check(
                    _send(
                        self.session,
                        "PUT",
                        session_url,
                        data=upload,
                        rewind=lambda: upload.seek(0),
                        headers={**headers, "Content-Type": "application/octet-stream"},
                        timeout=(HTTP_TIMEOUT[0], 120),
                    ),
                    "table",
                )
                # Jobs live in the dataset's region; poll there even when unset.
                try:
                    location = (loaded.json().get("jobReference") or {}).get("location")
                except ValueError:
                    location = None
                self.location = self.location or location
                self._wait(job_id, headers)
                return
        raise ExportConfigurationError(
            "BigQuery rejected the load job. Check the table schema and permissions."
        )

    def _learn_location(self, headers):
        if self.location:
            return
        url = f"{BIGQUERY_API}/bigquery/v2/projects/{self.project_id}/datasets/{self.dataset}"
        response = self._check(
            _send(
                self.session,
                "GET",
                url,
                headers=headers,
                attempts=self.attempts,
                timeout=self.timeout,
            ),
            "dataset",
        )
        try:
            self.location = (response.json() or {}).get("location") or None
        except ValueError:
            self.location = None

    def _wait(self, job_id, headers, *, raise_on_error=True):
        """Poll a load job to DONE. Returns True when it finished with an error
        (only when ``raise_on_error`` is False)."""
        url = f"{BIGQUERY_API}/bigquery/v2/projects/{self.project_id}/jobs/{job_id}"
        params = {"location": self.location} if self.location else None
        waited, delay = 0, 1
        while True:
            self._check_deadline()
            job = self._check(
                _send(
                    self.session,
                    "GET",
                    url,
                    params=params,
                    headers=headers,
                    attempts=self.attempts,
                    timeout=self.timeout,
                ),
                "load job",
            ).json()
            status = job.get("status") or {}
            if status.get("state") == "DONE":
                if status.get("errorResult"):
                    if not raise_on_error:
                        return True
                    # Row-level vendor messages may quote customer data.
                    raise ExportConfigurationError(
                        "BigQuery rejected the load job. Check the table schema and permissions."
                    )
                return False
            if waited >= self.poll_seconds:
                raise WarehouseExportError("load job timeout")
            step = min(delay, self.poll_seconds - waited)
            _sleep(step)
            waited, delay = waited + step, min(delay * 2, 10)

    def url(self, path: str) -> None:
        return None  # Rows land in the customer's table; there is no file to download.


class SnowflakeExportDestination(_WarehouseBudget, ExportDestination):
    """SQL API v2 with key-pair JWT auth.

    The public SQL API cannot PUT files to an internal stage, so rows are
    staged in a per-run transient table with array bindings, then copied into
    the target by one INSERT ... SELECT guarded by the run id. Every request
    carries a deterministic requestId, so a resubmission never re-executes.
    """

    def __init__(
        self,
        *,
        account,
        user,
        warehouse,
        database,
        schema,
        table,
        role=None,
        credentials,
        session=None,
    ):
        self.account = account
        self.user = user
        self.context = {"warehouse": warehouse, "database": database, "schema": schema}
        if role:
            self.context["role"] = role
        self.target = f"{database}.{schema}.{table}"
        self.credentials = credentials
        self.host = (
            f"https://{account.lower().replace('_', '-')}.snowflakecomputing.com"
        )
        self.session = session or _http_session()

    def _token(self):
        import base64
        import hashlib
        import time

        import jwt
        from cryptography.hazmat.primitives import serialization

        passphrase = self.credentials.get("private_key_passphrase")
        try:
            key = serialization.load_pem_private_key(
                self.credentials["private_key"].encode(),
                password=passphrase.encode() if passphrase else None,
            )
        except (ValueError, TypeError, KeyError):
            raise ExportConfigurationError(
                "The Snowflake private key could not be read."
            ) from None
        der = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        fingerprint = base64.b64encode(hashlib.sha256(der).digest()).decode()
        account = self.account.split(".")[0].upper()
        qualified = f"{account}.{self.user.upper()}"
        now = int(time.time())
        return jwt.encode(
            {
                "iss": f"{qualified}.SHA256:{fingerprint}",
                "sub": qualified,
                "iat": now,
                "exp": now + 3600,
            },
            cast(Any, key),
            algorithm="RS256",
        )

    def _execute(
        self,
        statement,
        request_id,
        *,
        token,
        bindings=None,
        parameters=None,
        check_deadline=True,
    ):
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Snowflake-Authorization-Token-Type": "KEYPAIR_JWT",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        body = {"statement": statement, "timeout": 120, **self.context}
        if bindings:
            body["bindings"] = bindings
        if parameters:
            body["parameters"] = parameters
        if check_deadline:
            self._check_deadline()
        response = _send(
            self.session,
            "POST",
            f"{self.host}/api/v2/statements",
            json=body,
            headers=headers,
            params={"requestId": request_id},
            retry_params={"retry": "true"},
            attempts=self.attempts,
            timeout=self.timeout,
        )
        waited, delay = 0, 1
        while response.status_code == 202:
            if check_deadline:
                self._check_deadline()
            handle = response.json().get("statementHandle", "")
            if (
                not re.fullmatch(r"[0-9A-Za-z-]{1,128}", handle)
                or waited >= self.poll_seconds
            ):
                raise WarehouseExportError("statement timeout")
            step = min(delay, self.poll_seconds - waited)
            _sleep(step)
            waited, delay = waited + step, min(delay * 2, 10)
            response = _send(
                self.session,
                "GET",
                f"{self.host}/api/v2/statements/{handle}",
                headers=headers,
                attempts=self.attempts,
                timeout=self.timeout,
            )
        if response.status_code in (401, 403):
            raise ExportConfigurationError(
                "Snowflake rejected the key-pair credentials or role."
            )
        if response.status_code != 200:
            # 422 carries SQL compilation text that can name customer objects.
            raise WarehouseExportError(response.status_code)
        return response

    def test_connection(self):
        import uuid

        token = self._token()
        with self._short_budget():
            self._execute("SELECT 1", str(uuid.uuid4()), token=token)

    def _batches(self, source):
        """Row batches capped by rows and by bytes of bound values."""
        rows: list[Any] = []
        size = 0
        for batch in source.iter_batches(batch_size=SNOWFLAKE_BATCH_ROWS):
            for row in zip(
                *(column.to_pylist() for column in batch.columns), strict=True
            ):
                weight = sum(len(value.encode()) for value in row if value)
                if rows and (
                    len(rows) >= SNOWFLAKE_BATCH_ROWS
                    or size + weight > SNOWFLAKE_BATCH_BYTES
                ):
                    yield rows
                    rows, size = [], 0
                rows.append(row)
                size += weight
        if rows:
            yield rows

    def _sweep_stale_stages(self, run):
        """Drop stage tables a crashed run left behind (they hold span content)."""
        database, schema, table = (part.upper() for part in self.target.split("."))
        found = run(
            "SELECT TABLE_NAME FROM " + f"{database}.INFORMATION_SCHEMA.TABLES "
            f"WHERE TABLE_SCHEMA = '{schema}' AND TABLE_NAME LIKE '{table}_FI_STAGE_%' "
            f"AND CREATED < DATEADD(second, -{STAGE_SWEEP_SECONDS}, CURRENT_TIMESTAMP())"
        )
        try:
            names = [row[0] for row in found.json().get("data") or []]
        except (ValueError, TypeError, IndexError):
            return
        for name in names:
            # `_` is a LIKE wildcard: only exact stage names are ever dropped.
            if re.fullmatch(re.escape(table) + r"_FI_STAGE_[0-9A-F]{32}", str(name)):
                run(f"DROP TABLE IF EXISTS {database}.{schema}.{name}")

    def write(self, path: str, content: bytes | BinaryIO) -> None:
        import uuid

        self._check_deadline()
        run_id = warehouse_run_id(path)
        columns, source = _parquet_source(content)
        token = self._token()
        # A requestId is remembered by Snowflake: a statement resent under a
        # known id is not executed again. Every write() gets its own namespace
        # (and its own stage), so a later run of the same window never has a
        # statement answered with an earlier run's result. Resends inside this
        # call keep their id and carry retry=true (_send).
        nonce = uuid.uuid4()
        sequence = iter(range(1_000_000))

        def run(statement, bindings=None, *, parameters=None, check_deadline=True):
            request_id = str(uuid.uuid5(nonce, f"{next(sequence)}"))
            return self._execute(
                statement,
                request_id,
                token=token,
                bindings=bindings,
                parameters=parameters,
                check_deadline=check_deadline,
            )

        quoted = ", ".join(f'"{name}"' for name in columns)
        typed = ", ".join(f'"{name}" VARCHAR' for name in columns)
        stage = f"{self.target}_FI_STAGE_{nonce.hex.upper()}"
        run(f"CREATE TABLE IF NOT EXISTS {self.target} ({typed})")
        run(f"ALTER TABLE {self.target} ADD COLUMN IF NOT EXISTS {typed}")
        try:
            self._sweep_stale_stages(run)
        except Exception:  # noqa: BLE001 - best-effort stale stage housekeeping must not abort load
            # Housekeeping must never fail a load; the next run sweeps again.
            logger.warning("snowflake_stage_sweep_failed")
        placeholders = ", ".join("?" for _ in columns)
        try:
            run(f"CREATE OR REPLACE TRANSIENT TABLE {stage} ({typed})")
            for rows in self._batches(source):
                self._check_deadline()
                values = [
                    [run_id] * len(rows),
                    *(list(column) for column in zip(*rows, strict=True)),
                ]
                run(
                    f"INSERT INTO {stage} ({quoted}) VALUES ({placeholders})",
                    {
                        str(index): {"type": "TEXT", "value": value}
                        for index, value in enumerate(values, 1)
                    },
                )
            # The stage now holds the whole window. Replace the run's rows by
            # key in one transaction (a multi-statement request rolls back as
            # a unit), so a window loaded earlier, completely or partially,
            # ends up in the table exactly once.
            run(
                "BEGIN; "
                "DELETE FROM "
                + f"{self.target} WHERE \"{WAREHOUSE_RUN_COLUMN}\" = '{run_id}'; "
                f"INSERT INTO {self.target} ({quoted}) SELECT {quoted} FROM "
                + f"{stage}; "
                "COMMIT;",
                parameters={"MULTI_STATEMENT_COUNT": 4},
            )
        finally:
            # Whether the load worked or not, the stage holds span content. The
            # drop ignores the job deadline: it is cleanup, not work.
            try:
                run(f"DROP TABLE IF EXISTS {stage}", check_deadline=False)
            except Exception:  # noqa: BLE001 - best-effort stage table cleanup in finally; never mask load outcome
                logger.warning("snowflake_stage_cleanup_failed")

    def url(self, path: str) -> None:
        return None


def build_destination(destination, credentials, *, session=None) -> ExportDestination:
    options = dict(destination)
    options.pop("run_key", None)  # the window's idempotency key, not a setting
    kind = options.pop("type", "s3")
    if kind == "bigquery":
        return BigQueryExportDestination(
            **options, credentials=credentials, session=session
        )
    if kind == "snowflake":
        return SnowflakeExportDestination(
            **options, credentials=credentials, session=session
        )
    return S3ExportDestination(**options, credentials=credentials)


def get_export_destination(job=None) -> ExportDestination:
    if job is not None and job.destination:
        from integrations.services.credentials import CredentialManager

        return build_destination(
            job.destination, CredentialManager.decrypt(bytes(job.encrypted_credentials))
        )
    return StorageExportDestination()
