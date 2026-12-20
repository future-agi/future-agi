import pytest

from tfc.utils.storage_client import PRIVATE_PREFIXES, _private_objects_statement


@pytest.fixture(autouse=True)
def no_background_retry_unless_asked(monkeypatch):
    """A startup tighten that fails would otherwise leave a thread that wakes in the
    middle of another test and calls whatever that test has patched in."""
    from tfc.utils import storage_client

    monkeypatch.setattr(storage_client, "_STARTUP_RETRY_GAPS", (), raising=False)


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
    stmt = _private_objects_statement("futureagi")
    assert "arn:aws:s3:::futureagi/rl-logs/*" in stmt["Resource"]
    assert "arn:aws:s3:::futureagi/environment-contracts/*" in stmt["Resource"]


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
    retries, and closes its connections after. The transport is the real one from
    storage_http_client, so the values that reach its pool settings are the ones
    checked, not the arguments a stub was given."""
    from unittest.mock import MagicMock

    import urllib3

    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard("bounded-bucket")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
    monkeypatch.setattr(storage_client, "_client", None)

    built = {}
    cleared = []
    original_clear = urllib3.PoolManager.clear

    def spy_clear(self):
        cleared.append(self)
        return original_clear(self)

    monkeypatch.setattr(urllib3.PoolManager, "clear", spy_clear)

    client = MagicMock()
    client.bucket_exists.return_value = False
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
    pool_settings = built["http"].connection_pool_kw
    assert pool_settings["timeout"].connect_timeout <= 5
    assert pool_settings["timeout"].read_timeout <= 10
    assert pool_settings["retries"].total == 0
    assert cleared == [built["http"]]
    assert storage_client._client is None


def test_ordinary_media_transport_keeps_its_long_waits_and_retries():
    from tfc.utils import storage_client

    pool_settings = storage_client.storage_http_client().connection_pool_kw
    assert pool_settings["timeout"].connect_timeout == 300
    assert pool_settings["timeout"].read_timeout == 300
    assert pool_settings["retries"].total == 5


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


LOOSE_POLICY = '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"AWS":["*"]},"Action":["s3:GetObject"],"Resource":["arn:aws:s3:::%s/*"]}]}'


def _await_background_tighten():
    import threading

    for thread in threading.enumerate():
        if thread.name == "storage-startup-tighten-retry":
            thread.join(timeout=10)
            assert not thread.is_alive()


def _background_retry_setup(monkeypatch, bucket, client):
    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard(bucket)
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
    # Not on dev yet, so no raising: the test then fails on what it checks.
    monkeypatch.setattr(
        storage_client, "_STARTUP_RETRY_GAPS", (0.01, 0.01), raising=False
    )
    monkeypatch.setattr(storage_client, "build_storage_client", lambda http: client)
    return storage_client


def test_startup_tighten_that_storage_was_too_slow_for_is_retried_in_the_background(
    monkeypatch,
):
    """A bucket made by an older release is loose until it is tightened. If storage
    is slow to start, the startup attempt gives up after a few seconds; the process
    must go on trying instead of leaving the bucket loose until its first upload."""
    from unittest.mock import MagicMock

    client = MagicMock()
    client.bucket_exists.side_effect = [OSError("still starting"), True]
    client.get_bucket_policy.return_value = LOOSE_POLICY % "slow-bucket"
    storage_client = _background_retry_setup(monkeypatch, "slow-bucket", client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("slow-bucket") is False
    )
    _await_background_tighten()

    client.set_bucket_policy.assert_called_once()
    assert "slow-bucket" in storage_client._checked_bucket_policies


def test_a_policy_write_that_failed_at_startup_is_retried_in_the_background(
    monkeypatch,
):
    from unittest.mock import MagicMock

    client = MagicMock()
    client.bucket_exists.return_value = True
    client.get_bucket_policy.return_value = LOOSE_POLICY % "write-bucket"
    client.set_bucket_policy.side_effect = [RuntimeError("busy"), None]
    storage_client = _background_retry_setup(monkeypatch, "write-bucket", client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("write-bucket") is False
    )
    _await_background_tighten()

    assert client.set_bucket_policy.call_count == 2
    assert "write-bucket" in storage_client._checked_bucket_policies


def test_background_tighten_gives_up_after_its_last_try(monkeypatch):
    from unittest.mock import MagicMock

    client = MagicMock()
    client.bucket_exists.side_effect = OSError("down")
    storage_client = _background_retry_setup(monkeypatch, "down-bucket", client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("down-bucket") is False
    )
    _await_background_tighten()

    # The startup try and one try after each gap, then no more.
    assert client.bucket_exists.call_count == 3
    assert "down-bucket" not in storage_client._checked_bucket_policies


def test_background_tighten_is_not_started_for_a_bucket_that_does_not_exist(
    monkeypatch,
):
    """A missing bucket is created, with its policy, by the first upload."""
    from unittest.mock import MagicMock

    client = MagicMock()
    client.bucket_exists.return_value = False
    storage_client = _background_retry_setup(monkeypatch, "absent-bucket", client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("absent-bucket")
        is False
    )
    _await_background_tighten()

    assert client.bucket_exists.call_count == 1


def test_background_tighten_stops_once_an_upload_has_checked_the_bucket(monkeypatch):
    """ensure_bucket does the same work on the first storage call; whichever comes
    first is enough."""
    import threading
    from unittest.mock import MagicMock

    client = MagicMock()
    storage_client = _background_retry_setup(monkeypatch, "raced-bucket", client)
    started = threading.Event()

    def fail_then_mark_checked(name):
        storage_client._checked_bucket_policies.add(name)
        started.set()
        raise OSError("still starting")

    client.bucket_exists.side_effect = fail_then_mark_checked

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("raced-bucket") is False
    )
    _await_background_tighten()

    assert client.bucket_exists.call_count == 1
    client.set_bucket_policy.assert_not_called()


def test_background_tighten_stops_if_storage_is_no_longer_bundled(monkeypatch):
    from unittest.mock import MagicMock

    client = MagicMock()
    storage_client = _background_retry_setup(monkeypatch, "moved-bucket", client)

    def fail_and_leave_bundled_mode(name):
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)
        raise OSError("down")

    client.bucket_exists.side_effect = fail_and_leave_bundled_mode

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("moved-bucket") is False
    )
    _await_background_tighten()

    assert client.bucket_exists.call_count == 1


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
