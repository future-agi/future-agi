from django.db import models


class AgentccCountedRequest(models.Model):
    """A counted request whose log is not stored, remembered for a day.

    The gateway sends a batch again when the answer comes late. The first insert
    decides who counts the request. ``id`` is made from the organization and the
    request id; neither can be read from it.
    """

    id = models.UUIDField(primary_key=True, editable=False)
    counted_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "agentcc_counted_request"

    def __str__(self):
        return f"{self.id} {self.counted_at}"
