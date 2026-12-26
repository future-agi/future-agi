from enum import Enum, auto

from accounts.disposable_domains import DISPOSABLE_EMAIL_DOMAINS

_IDNA_DOTS = {0x3002: ".", 0xFF0E: ".", 0xFF61: "."}

# Only these shared providers qualify for the larger daily sign-up cap.
SHARED_MAIL_PROVIDER_DOMAINS = frozenset(
    {
        "aol.com",
        "gmail.com",
        "googlemail.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "me.com",
        "msn.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "yahoo.com",
    }
)

# These personal mailbox domains take the general daily cap.
OTHER_PERSONAL_MAIL_DOMAINS = frozenset(
    {
        "foxmail.com",
        "gmx.com",
        "mail.com",
        "qq.com",
        "rediffmail.com",
        "rocketmail.com",
        "yandex.com",
        "yandex.ru",
        "zoho.com",
    }
)

TEST_EMAIL_DOMAINS = frozenset({"example.com", "github.com", "noreply.github.com"})

# Local entries supplement the weekly refresh in accounts.disposable_domains.
EXTRA_DISPOSABLE_EMAIL_DOMAINS = frozenset(
    {
        "acme-corp.io",
        "ethereal.email",
        "euploading.com",
        "freelet.org",
        "futureagi-probe.com",
        "g3m4.dev",
        "hackermail.com",
        "hackermail.net",
        "hackermail.org",
        "inbox.mailtrap.io",
        "insight-travel.my.id",
        "mailinator.com",
        "mailosaur.net",
        "passbox.pw",
        "securitytest.net",
        "spamgourmet.com",
        "strixsecuritytest.com",
        "testmail.app",
        "uberip.com",
        "web-library.net",
        "yopmail.com",
    }
)
NEVER_DISPOSABLE_EMAIL_DOMAINS = frozenset({"agent.qq.com"})


class EmailDomainKind(Enum):
    COMPANY = auto()
    SHARED_PROVIDER = auto()
    PERSONAL = auto()
    DISPOSABLE = auto()
    TEST = auto()


def normalize_domain_separators(domain: str) -> str:
    """Use ASCII dots at IDNA label boundaries without changing the labels."""
    return domain.translate(_IDNA_DOTS)


def normalize_email_domain(domain_or_email: str) -> str:
    """The lowercased domain (from a bare domain or email); IDN as punycode."""
    domain = domain_or_email.rsplit("@", 1)[-1]
    cleaned = normalize_domain_separators(domain).strip().rstrip(".")
    try:
        return cleaned.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        return cleaned.lower()


def _matches_domain_suffix(domain: str, candidates: frozenset[str]) -> bool:
    parts = [part for part in domain.split(".") if part]
    for i in range(len(parts) - 1):
        if ".".join(parts[i:]) in candidates:
            return True
    return False


def is_disposable_email_domain(domain: str) -> bool:
    """Use the most specific listed suffix or exception, excluding the bare TLD."""
    normalized = normalize_email_domain(domain)
    parts = [part for part in normalized.split(".") if part]
    for i in range(len(parts) - 1):
        suffix = ".".join(parts[i:])
        if suffix in NEVER_DISPOSABLE_EMAIL_DOMAINS:
            return False
        if (
            suffix in DISPOSABLE_EMAIL_DOMAINS
            or suffix in EXTRA_DISPOSABLE_EMAIL_DOMAINS
        ):
            return True
    return False


def classify_email_domain(domain: str) -> EmailDomainKind:
    """Classify a normalized domain. Disposable and test entries match by suffix."""
    normalized = normalize_email_domain(domain)
    if is_disposable_email_domain(normalized):
        return EmailDomainKind.DISPOSABLE
    if _matches_domain_suffix(normalized, TEST_EMAIL_DOMAINS):
        return EmailDomainKind.TEST
    if normalized in SHARED_MAIL_PROVIDER_DOMAINS:
        return EmailDomainKind.SHARED_PROVIDER
    if normalized in OTHER_PERSONAL_MAIL_DOMAINS:
        return EmailDomainKind.PERSONAL
    return EmailDomainKind.COMPANY


def default_organization_name(email: str) -> str:
    """Use a company's first domain label, in its display spelling."""
    _, separator, domain = email.strip().lower().rpartition("@")
    if not separator:
        return ""
    kind = classify_email_domain(normalize_email_domain(domain))
    if kind is not EmailDomainKind.COMPANY:
        return ""
    return normalize_domain_separators(domain).partition(".")[0]
