"""Independent expectations for backend and collector id-token compatibility."""

import hashlib
import hmac

TEST_ID_TOKEN_SECRET = "synthetic-id-token-test-secret"


def expected_id_token(project, value: str, entity: str = "EMAIL_ADDRESS") -> str:
    salt = f"tracer.span-row.id-token.v1:{project.pk}"
    key = hashlib.sha256((salt + TEST_ID_TOKEN_SECRET).encode()).digest()
    digest = hmac.digest(key, value.encode("utf-8", "surrogatepass"), "sha256")
    return f"<{entity}:{digest.hex()[:12]}>"
