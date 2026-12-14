# Free email providers where we cannot derive an org name from the domain.
FREE_EMAIL_DOMAINS = frozenset(
    [
        "gmail.com",
        "yahoo.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
    ]
)


# Large shared consumer mail providers. Sign-up gives each its own, larger
# daily per-domain cap (SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY), because one
# such domain is shared by unrelated people. Disposable and test domains are
# deliberately absent: they keep the general per-domain cap.
SHARED_MAIL_PROVIDER_DOMAINS = FREE_EMAIL_DOMAINS | frozenset(
    [
        "googlemail.com",
        "icloud.com",
        "me.com",
        "proton.me",
        "protonmail.com",
        "aol.com",
        "msn.com",
    ]
)


def normalize_email_domain(email: str) -> str:
    """The lowercased domain of ``email``; internationalised names as punycode."""
    domain = email.rsplit("@", 1)[-1].lower()
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        return domain
