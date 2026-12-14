from tfc.utils.storage_client import PRIVATE_PREFIXES, _private_objects_statement


def test_falcon_ai_prefix_is_private():
    assert "falcon-ai/" in PRIVATE_PREFIXES
    stmt = _private_objects_statement("test-bucket")
    assert "arn:aws:s3:::test-bucket/falcon-ai/*" in stmt["Resource"]


def test_knowledge_base_prefix_is_private():
    assert "knowledge-base/" in PRIVATE_PREFIXES
    stmt = _private_objects_statement("test-bucket")
    assert "arn:aws:s3:::test-bucket/knowledge-base/*" in stmt["Resource"]
