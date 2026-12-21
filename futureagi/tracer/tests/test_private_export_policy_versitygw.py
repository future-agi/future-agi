"""Private export bucket policy on the bundled VersityGW (standalone image).

VersityGW refuses a bucket policy that names s3:signatureversion, so the
signed-read-only Deny carries that condition only on S3 and MinIO, where an
unconditional Deny would also refuse the app's own signed reads.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from tracer.services.export_destination import (
    PRIVATE_EXPORT_PREFIX,
    StorageExportDestination,
)

pytestmark = pytest.mark.unit


def _written_policy(bundled_versitygw, bucket_prefix):
    client = MagicMock()
    client.bucket_exists.return_value = False
    StorageExportDestination._policy_enforced_buckets.discard(
        f"{bucket_prefix}-private-exports"
    )
    with (
        override_settings(STORAGE_BACKEND="minio", UPLOAD_BUCKET_NAME=bucket_prefix),
        patch("tfc.utils.storage_client.BUNDLED_VERSITYGW", bundled_versitygw),
        patch("tfc.utils.storage_client.get_storage_client", return_value=client),
    ):
        StorageExportDestination().write(f"{PRIVATE_EXPORT_PREFIX}job.csv", b"a,b\n")
    client.make_bucket.assert_called_once_with(f"{bucket_prefix}-private-exports")
    client.put_object.assert_called_once()
    (bucket, policy), _ = client.set_bucket_policy.call_args
    assert bucket == f"{bucket_prefix}-private-exports"
    return json.loads(policy)


def test_bundled_versitygw_policy_has_no_signatureversion_condition():
    policy = _written_policy(True, "e2e-versitygw")
    (statement,) = policy["Statement"]
    assert statement["Effect"] == "Deny"
    assert statement["Action"] == ["s3:GetObject"]
    assert statement["Resource"] == ["arn:aws:s3:::e2e-versitygw-private-exports/*"]
    assert "Condition" not in statement


def test_s3_and_minio_policy_keeps_the_signed_read_condition():
    policy = _written_policy(False, "e2e-minio")
    (statement,) = policy["Statement"]
    assert statement["Effect"] == "Deny"
    assert statement["Condition"] == {
        "StringNotEquals": {"s3:signatureversion": "AWS4-HMAC-SHA256"}
    }
