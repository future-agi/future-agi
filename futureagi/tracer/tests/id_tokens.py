"""Independent expectations for backend and collector id-token compatibility."""

import hashlib
import hmac
import json

TEST_ID_TOKEN_SECRET = "synthetic-id-token-test-secret"


def expected_id_token(project, value: str, entity: str = "EMAIL_ADDRESS") -> str:
    salt = f"tracer.span-row.id-token.v1:{project.pk}"
    key = hashlib.sha256((salt + TEST_ID_TOKEN_SECRET).encode()).digest()
    digest = hmac.digest(key, value.encode("utf-8", "surrogatepass"), "sha256")
    return f"<{entity}:{digest.hex()[:12]}>"


def assert_collision_logged(logs, project, *id_text, count=1):
    assert [entry for entry in logs if entry["event"] == "span_ingest_rejected"] == [
        {
            "event": "span_ingest_rejected",
            "log_level": "warning",
            "project_id": str(project.pk),
            "reason": "span_id_collision",
        }
    ] * count
    text = json.dumps(logs, default=str)
    for value in id_text:
        assert value not in text
