from tfc.utils.storage_client import PRIVATE_PREFIXES, _private_objects_statement


def test_falcon_ai_prefix_is_private():
    assert "falcon-ai/" in PRIVATE_PREFIXES
    stmt = _private_objects_statement("test-bucket")
    assert "arn:aws:s3:::test-bucket/falcon-ai/*" in stmt["Resource"]
