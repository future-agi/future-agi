import pytest

from tfc.utils.storage_client import PRIVATE_PREFIXES, _private_objects_statement


def test_falcon_ai_prefix_is_private():
    assert "falcon-ai/" in PRIVATE_PREFIXES
    stmt = _private_objects_statement("test-bucket")
    assert "arn:aws:s3:::test-bucket/falcon-ai/*" in stmt["Resource"]


def test_knowledge_base_prefix_is_private():
    assert "knowledge-base/" in PRIVATE_PREFIXES
    stmt = _private_objects_statement("test-bucket")
    assert "arn:aws:s3:::test-bucket/knowledge-base/*" in stmt["Resource"]


def test_rl_logs_and_environment_contracts_are_private_prefixes():
    assert "rl-logs/" in PRIVATE_PREFIXES
    assert "environment-contracts/" in PRIVATE_PREFIXES
    assert "harness-build-checkpoints/" in PRIVATE_PREFIXES
    assert "harness-customizations/" in PRIVATE_PREFIXES
    stmt = _private_objects_statement("futureagi")
    assert "arn:aws:s3:::futureagi/rl-logs/*" in stmt["Resource"]
    assert "arn:aws:s3:::futureagi/environment-contracts/*" in stmt["Resource"]
    assert "arn:aws:s3:::futureagi/harness-build-checkpoints/*" in stmt["Resource"]
    assert "arn:aws:s3:::futureagi/harness-customizations/*" in stmt["Resource"]


def test_ensure_bucket_retries_policy_on_create_write_failure(monkeypatch):
    from unittest.mock import MagicMock

    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard("retry-bucket")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)

    client = MagicMock()
    client.bucket_exists.side_effect = [False, True]
    client.set_bucket_policy.side_effect = [RuntimeError("transient"), None]
    client.get_bucket_policy.return_value = '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"AWS":["*"]},"Action":["s3:GetObject"],"Resource":["arn:aws:s3:::retry-bucket/*"]}]}'

    # First call fails policy write on create and must not mark bucket checked.
    storage_client.ensure_bucket(client, "retry-bucket")
    assert "retry-bucket" not in storage_client._checked_bucket_policies

    # Second call retries tightening and marks bucket checked once policy write succeeds.
    storage_client.ensure_bucket(client, "retry-bucket")
    assert "retry-bucket" in storage_client._checked_bucket_policies
    assert client.set_bucket_policy.call_count == 2


def test_startup_tighten_protects_existing_bundled_bucket(monkeypatch):
    from unittest.mock import MagicMock

    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard("startup-bucket")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)

    client = MagicMock()
    client.bucket_exists.return_value = True
    client.get_bucket_policy.return_value = '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"AWS":["*"]},"Action":["s3:GetObject"],"Resource":["arn:aws:s3:::startup-bucket/*"]}]}'
    monkeypatch.setattr(storage_client, "build_storage_client", lambda http: client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("startup-bucket")
        is True
    )
    assert "startup-bucket" in storage_client._checked_bucket_policies
    client.set_bucket_policy.assert_called_once()


def _unreachable_storage_errors():
    from xml.etree import ElementTree as ET

    import urllib3
    from minio.error import InvalidResponseError, ServerError
    from urllib3.exceptions import MaxRetryError, NewConnectionError, ReadTimeoutError

    pool = urllib3.HTTPConnectionPool("127.0.0.1", port=9005)
    refused = NewConnectionError(pool, "Failed to establish a new connection")
    return {
        "max-retries": MaxRetryError(pool, "/futureagi", refused),
        "refused": refused,
        "read-timeout": ReadTimeoutError(pool, "/futureagi", "Read timed out"),
        "proxy-502-page": ServerError("proxy error", 502),
        "html-instead-of-xml": InvalidResponseError(502, "text/html", "<html>"),
        "cut-xml": ET.ParseError("no element found: line 1, column 0"),
    }


@pytest.mark.parametrize("kind", sorted(_unreachable_storage_errors()))
def test_startup_tighten_survives_unreachable_storage(monkeypatch, kind):
    """Offline callers (the update rehearsal's loader runs django.setup() with no
    network) reach storage that is not there, or answered by something that is not
    storage. The startup tighten never raises: urllib3 reports a refused connection as
    MaxRetryError (not an OSError), and minio raises MinioException subclasses other
    than S3Error, or ElementTree's ParseError, for a non-XML answer."""
    from unittest.mock import MagicMock

    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard("offline-bucket")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)

    client = MagicMock()
    error = _unreachable_storage_errors()[kind]
    client.bucket_exists.side_effect = error
    monkeypatch.setattr(storage_client, "build_storage_client", lambda http: client)
    monkeypatch.setattr(storage_client, "logger", MagicMock())

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("offline-bucket")
        is False
    )
    client.bucket_exists.assert_called_once_with("offline-bucket")
    storage_client.logger.warning.assert_called_once_with(
        "storage_bucket_policy_startup_tighten_failed",
        bucket="offline-bucket",
        error=str(error),
    )
    # Not marked checked, so the next startup with storage up still tightens it.
    assert "offline-bucket" not in storage_client._checked_bucket_policies
    client.set_bucket_policy.assert_not_called()


def test_startup_tighten_uses_its_own_bounded_transport(monkeypatch):
    """The cached client waits up to 300 s per request and retries five times, so a
    storage that never answers would hold django.setup() past any caller's own
    deadline. The startup check builds a short-lived client with a short wait, no
    retries, and closes its connections after."""
    from unittest.mock import MagicMock

    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard("bounded-bucket")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
    monkeypatch.setattr(storage_client, "_client", None)

    built = {}
    transport = MagicMock()

    def make_transport(timeout=None, retries=None):
        built["timeout"], built["retries"] = timeout, retries
        return transport

    client = MagicMock()
    client.bucket_exists.return_value = False
    monkeypatch.setattr(storage_client, "storage_http_client", make_transport)
    monkeypatch.setattr(
        storage_client,
        "build_storage_client",
        lambda http: built.update(http=http) or client,
    )
    monkeypatch.setattr(
        storage_client,
        "get_storage_client",
        lambda: pytest.fail("the startup check must not use the cached client"),
    )

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("bounded-bucket")
        is False
    )
    assert built["http"] is transport
    assert built["timeout"].connect_timeout <= 5
    assert built["timeout"].read_timeout <= 10
    assert built["retries"].total == 0
    transport.clear.assert_called_once_with()
    assert storage_client._client is None


def test_startup_tighten_closes_its_transport_when_storage_fails(monkeypatch):
    from unittest.mock import MagicMock

    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard("closing-bucket")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
    transport = MagicMock()
    client = MagicMock()
    client.bucket_exists.side_effect = OSError("down")
    monkeypatch.setattr(
        storage_client,
        "storage_http_client",
        lambda timeout=None, retries=None: transport,
    )
    monkeypatch.setattr(storage_client, "build_storage_client", lambda http: client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("closing-bucket")
        is False
    )
    transport.clear.assert_called_once_with()


def test_app_config_skips_storage_policy_tighten_for_inline_python(monkeypatch):
    import sys

    from tfc.apps import TfcConfig
    from tfc.utils import storage_client

    called = False

    def fail_if_called(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("should not contact MinIO during python -c startup")

    monkeypatch.setattr(sys, "argv", ["-c"])
    monkeypatch.setattr(
        storage_client, "tighten_bundled_bucket_policy_on_startup", fail_if_called
    )

    TfcConfig._tighten_bundled_storage_policy()
    assert called is False


def test_compare_prefix_is_in_private_prefixes_and_deny_policy():
    from tfc.utils import storage_client as sc

    assert "compare/" in sc.PRIVATE_PREFIXES
    stmt = sc._private_objects_statement("uploads")
    assert stmt["Effect"] == "Deny"
    assert "arn:aws:s3:::uploads/compare/*" in stmt["Resource"]


def test_restrict_anonymous_access_upgrades_policy_missing_compare_prefix():
    from tfc.utils import storage_client as sc

    stale_resources = [
        f"arn:aws:s3:::uploads/{prefix}*"
        for prefix in sc.PRIVATE_PREFIXES
        if prefix != "compare/"
    ]
    existing_policy = {
        "Version": "2012-10-17",
        "Statement": [
            sc._anonymous_read_statement("uploads"),
            {
                "Sid": sc.PRIVATE_OBJECTS_SID,
                "Effect": "Deny",
                "Principal": {"AWS": ["*"]},
                "Action": ["s3:GetObject"],
                "Resource": stale_resources,
                "Condition": {"StringEquals": {"aws:principaltype": ["Anonymous"]}},
            },
        ],
    }
    updated = sc._restrict_anonymous_access(
        existing_policy, "uploads", private_objects=True
    )
    assert updated is not None
    private_stmts = [
        s for s in updated["Statement"] if s.get("Sid") == sc.PRIVATE_OBJECTS_SID
    ]
    assert len(private_stmts) == 1
    assert "arn:aws:s3:::uploads/compare/*" in private_stmts[0]["Resource"]
