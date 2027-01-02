"""Words the worlds are made of. A seed picks a company and shuffles its words, so
that no name in a question tells which record is the right one."""

from __future__ import annotations

COMPANIES: tuple[dict[str, tuple[str, ...] | str], ...] = (
    {
        "name": "Halden Travel",
        "bots": (
            "booking-assistant",
            "refund-bot",
            "itinerary-planner",
            "loyalty-agent",
            "visa-helper",
            "lounge-concierge",
            "baggage-tracker",
            "fare-watcher",
        ),
        "topics": (
            "booking-questions",
            "refund-requests",
            "itinerary-edits",
            "loyalty-disputes",
            "visa-faq",
            "lounge-feedback",
        ),
        "tools": (
            "search_flights",
            "get_booking",
            "issue_refund",
            "lookup_fare_rules",
            "check_loyalty_balance",
            "send_confirmation",
        ),
        "items": ("fare class", "FARE"),
    },
    {
        "name": "Corvina Retail",
        "bots": (
            "checkout-assistant",
            "returns-bot",
            "size-advisor",
            "store-locator",
            "gift-finder",
            "order-tracker",
            "price-match-agent",
            "stock-helper",
        ),
        "topics": (
            "checkout-questions",
            "return-requests",
            "sizing-complaints",
            "store-hours-faq",
            "gift-ideas",
            "order-status",
        ),
        "tools": (
            "search_catalog",
            "get_order",
            "create_return_label",
            "lookup_price_history",
            "check_stock",
            "notify_customer",
        ),
        "items": ("article", "SKU"),
    },
    {
        "name": "Brightwater Health",
        "bots": (
            "intake-assistant",
            "scheduling-bot",
            "claims-helper",
            "pharmacy-agent",
            "triage-notes",
            "benefits-explainer",
            "records-finder",
            "referral-router",
        ),
        "topics": (
            "intake-questions",
            "scheduling-requests",
            "claims-disputes",
            "refill-faq",
            "triage-summaries",
            "benefits-questions",
        ),
        "tools": (
            "search_providers",
            "get_appointment",
            "submit_claim",
            "lookup_formulary",
            "check_coverage",
            "send_reminder",
        ),
        "items": ("medication pack", "NDC"),
    },
    {
        "name": "Meridian Freight",
        "bots": (
            "dispatch-assistant",
            "customs-bot",
            "route-planner",
            "invoice-agent",
            "driver-helper",
            "claims-desk",
            "container-tracker",
            "dock-scheduler",
        ),
        "topics": (
            "dispatch-questions",
            "customs-holds",
            "route-changes",
            "invoice-disputes",
            "driver-faq",
            "damage-claims",
        ),
        "tools": (
            "search_carriers",
            "get_shipment",
            "file_customs_form",
            "lookup_tariff",
            "check_capacity",
            "notify_consignee",
        ),
        "items": ("pallet type", "PAL"),
    },
    {
        "name": "Ostara Bank",
        "bots": (
            "card-assistant",
            "dispute-bot",
            "mortgage-advisor",
            "savings-coach",
            "branch-helper",
            "fraud-explainer",
            "transfer-agent",
            "statement-reader",
        ),
        "topics": (
            "card-questions",
            "dispute-requests",
            "mortgage-faq",
            "savings-goals",
            "branch-feedback",
            "transfer-errors",
        ),
        "tools": (
            "search_transactions",
            "get_account",
            "open_dispute",
            "lookup_rates",
            "check_limit",
            "send_secure_message",
        ),
        "items": ("rate code", "RTE"),
    },
    {
        "name": "Tessel Energy",
        "bots": (
            "meter-assistant",
            "outage-bot",
            "tariff-advisor",
            "solar-planner",
            "billing-helper",
            "ev-charger-agent",
            "field-dispatcher",
            "usage-coach",
        ),
        "topics": (
            "meter-questions",
            "outage-reports",
            "tariff-changes",
            "solar-leads",
            "billing-disputes",
            "charger-faults",
        ),
        "tools": (
            "search_sites",
            "get_meter",
            "open_outage_ticket",
            "lookup_tariff",
            "check_grid_load",
            "notify_household",
        ),
        "items": ("meter model", "MTR"),
    },
)

_SYLLABLES = tuple(c + v for c in "bdfgklmnprstvz" for v in "aeiou")


def tag_of(seed: int) -> str:
    """A name for each seed that no other seed has: the seed itself, written in
    syllables. So two worlds of one company never share an address."""
    if seed < 0:
        raise ValueError("A seed is a whole number from 0 up.")
    written = ""
    while seed or len(written) < 4:
        seed, digit = divmod(seed, len(_SYLLABLES))
        written = _SYLLABLES[digit] + written
    return written.capitalize()


FIRST = (
    "Priya",
    "Marcus",
    "Elena",
    "Tomasz",
    "Aisha",
    "Daniel",
    "Ingrid",
    "Rafael",
    "Mei",
    "Oluwaseun",
    "Hannah",
    "Karim",
    "Sofia",
    "Bjorn",
    "Leila",
    "Gareth",
    "Noor",
    "Viktor",
    "Camila",
    "Dmitri",
    "Yuki",
    "Fatima",
    "Owen",
    "Zanele",
    "Lucas",
    "Anneke",
    "Ravi",
    "Chiara",
    "Samuel",
    "Freya",
    "Hugo",
    "Amara",
)
LAST = (
    "Nair",
    "Whitfield",
    "Marchetti",
    "Kowalski",
    "Rahman",
    "Osei",
    "Lindqvist",
    "Duarte",
    "Tanaka",
    "Adeyemi",
    "Brenner",
    "Haddad",
    "Petrova",
    "Solberg",
    "Farouk",
    "Llewellyn",
    "Siddiqui",
    "Horvat",
    "Restrepo",
    "Volkov",
    "Mori",
    "Zahra",
    "Gallagher",
    "Dlamini",
    "Moreau",
    "Visser",
    "Iyer",
    "Ricci",
    "Okafor",
    "Nyberg",
    "Laurent",
    "Diallo",
)
# Pairs that are easy to mix up. The second name of each is one letter away.
NEAR_LAST = {
    "Nair": "Nayar",
    "Whitfield": "Whitefield",
    "Kowalski": "Kowalsky",
    "Rahman": "Rehman",
    "Brenner": "Brener",
    "Moreau": "Moreaux",
    "Petrova": "Petrovna",
    "Horvat": "Horvath",
    "Tanaka": "Tanabe",
    "Lindqvist": "Lindquist",
    "Ricci": "Rizzi",
    "Okafor": "Okoro",
}

MODELS = ("gpt-4.1-mini", "gpt-4.1", "claude-sonnet-4-5", "gemini-2.5-flash")
REGIONS = ("eu-west", "us-east", "ap-south")
CHANNELS = ("web", "ios", "android")
LANGUAGES = ("English", "German", "French", "Spanish", "Dutch")
PRIORITIES = ("low", "medium", "high")

# What broke, as the span says it, and the title the Error Feed gives it.
FAILURES = (
    (
        "upstream_timeout",
        "{tool} timed out after 30000 ms",
        "{tool} times out under load",
    ),
    (
        "schema_mismatch",
        "{tool} returned a list where an object was expected",
        "{tool} answers in the wrong shape",
    ),
    ("rate_limited", "{tool} answered 429 Too Many Requests", "{tool} is rate limited"),
    (
        "bad_arguments",
        "{tool} was called without the required field `reference`",
        "{tool} is called without a reference",
    ),
    (
        "empty_retrieval",
        "retriever returned 0 passages for the query",
        "Knowledge lookup comes back empty",
    ),
    (
        "guardrail_block",
        "output guardrail blocked the reply: personal data",
        "Replies blocked for personal data",
    ),
)

QUESTIONS = (
    "Hi, I need help with {topic}, my reference is {ref}.",
    "Can you check {ref} for me? It has been pending since Monday.",
    "Why was I charged twice on {ref}?",
    "Please change the date on {ref} to next Friday.",
    "Is there anything cheaper than what I have on {ref}?",
    "I got an error when I tried this in the app. Reference {ref}.",
    "Could someone call me back about {ref}? I have written three times.",
)
ANSWERS = (
    "I looked up {ref}. Everything is confirmed and nothing else is needed from you.",
    "I have found {ref}. The change is possible and costs {amount} EUR.",
    "Thanks for waiting. {ref} was charged once, the second line is a reservation "
    "that disappears within five days.",
    "I am sorry, I could not finish this for {ref}. A colleague will take over.",
    "Your request for {ref} is with the team. You will hear from us by tomorrow noon.",
)
