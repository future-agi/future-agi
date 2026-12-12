from django.conf import settings
from django.db import models


class CredentialGeneration(models.Model):
    """How many times every session of a user has been ended.

    An open socket carries the value it connected with and closes once it
    changes. No row means generation 0.

    Kept apart from ``User``: the auth cache hands out user objects loaded
    days earlier, and saving one whole must never write an older value back.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="+",
        # A row can be written while its account is being deleted (deleting
        # a membership with the account ends its sessions). Without a
        # database constraint that row never fails the deletion, and writing
        # it takes no lock on the account row.
        db_constraint=False,
    )
    generation = models.PositiveBigIntegerField(default=0)

    def __str__(self) -> str:
        return f"{self.user_id}:{self.generation}"
