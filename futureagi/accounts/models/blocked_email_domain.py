"""Email domains that may not create a new account, edited in Django admin.

The team adds a domain here the moment a wave of spam sign-ups shows up, and
new sign-ups from it, and from its subdomains, are refused at once, with no
code change or deploy. The disposable-email list stays in code
(``tfc.constants.email``); this table only holds the domains people add.
"""

import uuid

from django.core.exceptions import ValidationError
from django.db import models

from tfc.constants.email import normalize_email_domain


def normalize_blocked_domain(value: str) -> str:
    """`@Spam.Example.com.` and `spam.example.com` are the same domain.

    Uses the sign-up lookup's normalizer, so an internationalized domain is
    stored as the same punycode the lookup compares against.
    """
    return normalize_email_domain((value or "").strip().lstrip("@"))


class BlockedEmailDomain(models.Model):
    """An email domain, with its subdomains, that may not sign up."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    domain = models.CharField(
        max_length=255,
        unique=True,
        help_text="For example spam-domain.com. Subdomains are blocked as well.",
    )
    reason = models.TextField(blank=True)
    # The admin's email, kept as text so the row stays readable after that
    # account is removed (and the new table adds no lock on the users table).
    added_by = models.CharField(max_length=254, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "accounts_blocked_email_domain"
        ordering = ["domain"]

    def __str__(self):
        return self.domain

    def clean(self):
        raw = (self.domain or "").strip().lstrip("@")
        domain = normalize_blocked_domain(raw)
        if "@" in raw or " " in raw or "." not in domain or not domain:
            raise ValidationError(
                {
                    "domain": (
                        "Enter a domain such as example.com, not an email "
                        "address or a bare top-level domain."
                    )
                }
            )
        self.domain = domain

    def save(self, *args, **kwargs):
        self.domain = normalize_blocked_domain(self.domain)
        super().save(*args, **kwargs)
