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
    monkeypatch.setattr(storage_client, "get_storage_client", lambda: client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("startup-bucket")
        is True
    )
    assert "startup-bucket" in storage_client._checked_bucket_policies
    client.set_bucket_policy.assert_called_once()


def test_startup_tighten_swallows_urllib3_connection_error(monkeypatch):
    from unittest.mock import MagicMock

    import urllib3

    from tfc.utils import storage_client

    storage_client._checked_bucket_policies.discard("offline-bucket")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)

    client = MagicMock()
    client.bucket_exists.side_effect = urllib3.exceptions.MaxRetryError(
        None,
        "/offline-bucket?location=",
        reason=urllib3.exceptions.NewConnectionError(None, "Connection refused"),
    )
    monkeypatch.setattr(storage_client, "get_storage_client", lambda: client)

    assert (
        storage_client.tighten_bundled_bucket_policy_on_startup("offline-bucket")
        is False
    )
    assert "offline-bucket" not in storage_client._checked_bucket_policies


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
