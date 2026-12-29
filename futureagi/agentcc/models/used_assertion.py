"""Host assertions already spent, so a second use is refused on every replica.

The EE settings write (``agentcc/services/ee_host_assertion.py``) inserts the
assertion's ``jti`` here inside the request's transaction; the unique constraint
turns a replay, from this process or another, into a refusal. The table is the
only replay state: nothing depends on a cache. Rows older than ``expires_at``
plus a minute are purged by the next verification.
"""

from django.db import models


class AgentccUsedAssertion(models.Model):
    jti = models.CharField(max_length=128, unique=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "agentcc_used_assertion"
