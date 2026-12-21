"""Private export bucket: signed-read-only policy, or default privacy on VersityGW."""

import json
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings
from minio.error import S3Error

from tracer.services import export_destination as ed

PATH = f"{ed.PRIVATE_EXPORT_PREFIX}job-1.csv"
BUCKET = "uploads-private-exports"

PRIVATE_ACL = b"""<?xml version="1.0" encoding="UTF-8"?>
<AccessControlPolicy xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Owner><ID>root</ID></Owner>
  <AccessControlList>
    <Grant>
      <Grantee xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:type="CanonicalUser"><ID>root</ID></Grantee>
      <Permission>FULL_CONTROL</Permission>
    </Grant>
  </AccessControlList>
</AccessControlPolicy>"""


def _public_acl(group):
    return PRIVATE_ACL.replace(
        b"</AccessControlList>",
        b'<Grant><Grantee xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        b'xsi:type="Group"><URI>http://acs.amazonaws.com/groups/global/'
        + group
        + b"</URI></Grantee><Permission>READ</Permission></Grant></AccessControlList>",
    )


def _no_policy():
    return S3Error(
        "NoSuchBucketPolicy", "no policy", "resource", "request", "host", None
    )


@pytest.fixture(autouse=True)
def _fresh_buckets():
    ed.StorageExportDestination._policy_enforced_buckets = set()
    yield
    ed.StorageExportDestination._policy_enforced_buckets = set()


def _client(*, exists, policy=None, acl=PRIVATE_ACL):
    client = MagicMock()
    client.bucket_exists.return_value = exists
    if policy is None:
        client.get_bucket_policy.side_effect = _no_policy()
    else:
        client.get_bucket_policy.return_value = json.dumps(policy)
    client._execute.return_value.data = acl
    return client


def _write(client, *, versitygw):
    with (
        override_settings(STORAGE_BACKEND="minio", UPLOAD_BUCKET_NAME="uploads"),
        patch("tfc.utils.storage_client.get_storage_client", return_value=client),
        patch("tfc.utils.storage_client.BUNDLED_VERSITYGW", versitygw),
    ):
        ed.StorageExportDestination().write(PATH, b"a,b\n")


def _allow_policy():
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": ["*"]},
                "Action": ["s3:GetObject"],
                "Resource": [f"arn:aws:s3:::{BUCKET}/*"],
            }
        ],
    }


class TestVersityGW:
    def test_new_bucket_writes_no_policy_checks_the_acl_and_uploads(self):
        client = _client(exists=False)
        _write(client, versitygw=True)
        client.make_bucket.assert_called_once_with(BUCKET)
        client.set_bucket_policy.assert_not_called()
        client._execute.assert_called_once_with(
            "GET", BUCKET, query_params={"acl": ""}
        )
        client.put_object.assert_called_once()

    def test_existing_bucket_without_a_policy_uploads(self):
        client = _client(exists=True)
        _write(client, versitygw=True)
        client.set_bucket_policy.assert_not_called()
        client.put_object.assert_called_once()

    def test_a_deny_only_policy_is_kept_and_uploads(self):
        deny = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{BUCKET}/*",
                }
            ],
        }
        client = _client(exists=True, policy=deny)
        _write(client, versitygw=True)
        client.set_bucket_policy.assert_not_called()
        client.put_object.assert_called_once()

    def test_a_policy_that_grants_reads_refuses_before_upload(self):
        client = _client(exists=True, policy=_allow_policy())
        with pytest.raises(ed.ExportConfigurationError):
            _write(client, versitygw=True)
        client.set_bucket_policy.assert_not_called()
        client.put_object.assert_not_called()

    @pytest.mark.parametrize("group", [b"AllUsers", b"AuthenticatedUsers"])
    def test_a_public_acl_refuses_before_upload(self, group):
        client = _client(exists=True, acl=_public_acl(group))
        with pytest.raises(ed.ExportConfigurationError):
            _write(client, versitygw=True)
        client.put_object.assert_not_called()

    def test_an_unreadable_acl_refuses(self):
        client = _client(exists=True)
        client._execute.side_effect = OSError("connection reset")
        with pytest.raises(ed.ExportConfigurationError):
            _write(client, versitygw=True)
        client.put_object.assert_not_called()


class TestOtherStores:
    def test_s3_and_minio_still_set_the_signed_read_only_policy(self):
        client = _client(exists=False)
        _write(client, versitygw=False)
        client._execute.assert_not_called()
        (bucket, written), _ = client.set_bucket_policy.call_args
        assert bucket == BUCKET
        statement = json.loads(written)["Statement"][0]
        assert statement["Effect"] == "Deny"
        assert statement["Condition"] == {
            "StringNotEquals": {"s3:signatureversion": "AWS4-HMAC-SHA256"}
        }
        client.put_object.assert_called_once()

    def test_a_granting_policy_still_refuses(self):
        client = _client(exists=True, policy=_allow_policy())
        with pytest.raises(ed.ExportConfigurationError):
            _write(client, versitygw=False)
        client.put_object.assert_not_called()


class TestAclIsPublic:
    def test_owner_only_acl_is_private(self):
        assert ed.acl_is_public(PRIVATE_ACL) is False

    @pytest.mark.parametrize("group", [b"AllUsers", b"AuthenticatedUsers"])
    def test_public_groups_are_public(self, group):
        assert ed.acl_is_public(_public_acl(group)) is True

    def test_unparseable_acl_counts_as_public(self):
        assert ed.acl_is_public(b"<not xml") is True
