"""find_pii leaves reference IDs and tokens alone that the language model
reads a name into, keeps finding real names and places, and keeps every other
entity (emails, phone numbers, API keys) on those IDs.

A name finding is dropped only when it has no whitespace and the token around
it either mixes letters and digits and is at least 8 long, or starts with a
known ID prefix. It is kept when the token looks like a secret or the finding
overlaps a joined capitalized name, and then only adds the characters that no
other reported finding holds. A token at the end of the text, its dot-joined
run included, may have been cut there and is never read as an ID; so is one at
the start of the window ``cut_clear`` scans when that window starts inside the
text. The start of any other scanned text is never a cut. A token beside a
marker a recorded turn put in place of media or a long base64 run may have
lost part of itself to it and is never read as an ID either."""

import sys
from itertools import pairwise
from types import SimpleNamespace
from unittest import mock

import pytest


@pytest.fixture(autouse=True)
def _reset_engines():
    """Start and leave each test with no engines."""
    from tracer.utils import pii_scrubber

    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False
    yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


# The shape of the evidence text where an ID came back with a name token in it.
SIM_TEXT = (
    "e2e-sim55-refund-xkqwz: my refund never arrived, "
    "write to jane.doe@example.com"
)


def _find_spans(text, *hits, start_may_be_cut=False):
    """``find_pii`` on *text* with a stand-in analyzer that reports each hit
    ``(entity, start, end, score)``, as ``(entity, start, end)`` findings.
    *start_may_be_cut* goes to ``find_pii`` only when set, so a test that is
    not about it calls ``find_pii`` with the text alone."""
    from tracer.utils import pii_scrubber

    results = [
        SimpleNamespace(entity_type=entity, start=start, end=end, score=score)
        for entity, start, end, score in hits
    ]
    engine = mock.Mock()
    engine.analyze_iterator.return_value = [results]
    presidio = SimpleNamespace(BatchAnalyzerEngine=mock.Mock(return_value=engine))
    flag = {"start_may_be_cut": True} if start_may_be_cut else {}
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.dict(sys.modules, {"presidio_analyzer": presidio}),
    ):
        (found,) = pii_scrubber.find_pii([text], **flag)
    assert all(text[f.start : f.end] == f.value for f in found)
    # In order and without overlaps.
    assert all(a.end <= b.start for a, b in pairwise(found))
    return [(f.entity, f.start, f.end) for f in found]


def _find(text, *tags):
    """``find_pii`` on *text* with a stand-in analyzer that reports each tag
    ``(entity, value[, score])`` where *value* first appears in *text*."""
    hits = []
    for entity, value, *score in tags:
        start = text.index(value)
        hits.append((entity, start, start + len(value), score[0] if score else 0.85))
    found = _find_spans(text, *hits)
    return [(entity, text[start:end]) for entity, start, end in found]


class TestReferenceIdsAreNotNames:
    @pytest.mark.parametrize(
        ("text", "tag"),
        [
            ("e2e-sim55-refund-xkqwz: my refund never arrived", "refund-xkqwz"),
            ("Order ORDER-8841-AB has shipped", "AB"),
            ("Order ORDER-8841-AB has shipped", "ORDER"),
            ("Invoice INV_2024_77 is overdue", "INV"),
            ("Use tok_9f8e7d6c to sign in.", "tok"),
            ("See ref#A12B9 for details", "ref"),
            ("Trace 0b5c3f2e-dead-4bee-9f1a-12ab34cd56ef failed", "dead"),
            ("Customer cus_NffrFeUfNV2Hib was charged", "NffrFeUfNV"),
            ("e2e-sim55-refund-x7k2q: my refund never arrived", "refund-x7k2q"),
            ("e2e-sim55-refund-x7k2q: my refund never arrived", "x7k2q"),
            ("e2e-sim55-refund-x7k2q: my refund", "e2e-sim55-refund-x7k2q"),
            ("Order ORDER-8841-AB has shipped", "ORDER-8841-AB"),
            ("Invoice INV_2024_77 is overdue", "INV_2024_77"),
            ("Use tok_9f8e7d6c to sign in.", "tok_9f8e7d6c"),
            ("See ref#A12B9 for details", "ref#A12B9"),
            ("Trace 0b5c3f2e-dead-4bee-9f1a-12ab34cd56ef failed", "0b5c3f2e-dead"),
            ("Customer cus_NffrFeUfNV2Hib was charged", "cus_NffrFeUfNV2Hib"),
            ("订单ORDER-8841-AB已发货", "AB"),
            ("GET /api/v2/orders/ORDER-8841-AB/items", "AB"),
            (r"line one\nORDER-8841-AB shipped", "ORDER-8841-AB"),
        ],
    )
    def test_a_name_read_into_an_id_is_dropped(self, text, tag):
        assert _find(text, ("PERSON", tag)) == []

    @pytest.mark.parametrize(
        ("text", "tag"),
        [
            ("Xk7pQ2mZ9r: hi, my refund never arrived", "Xk7pQ2mZ9r"),
            ("[user-4f9a2c71] hi, my refund never arrived", "user-4f9a2c71"),
            ("Speaker 7Kq2Wv9x said hello", "7Kq2Wv9x"),
        ],
    )
    def test_a_random_token_in_a_speaker_label_is_dropped(self, text, tag):
        assert _find(text, ("PERSON", tag)) == []

    @pytest.mark.parametrize(
        ("text", "tag"),
        [
            ("Tool call_xkqwzab returned", "xkqwzab"),
            ("Completion chatcmpl-Riley finished", "Riley"),
            ("Reply msg_Abc was cut", "Abc"),
            ("Tool call_x returned", "call_x"),
        ],
    )
    def test_a_name_read_into_an_id_with_a_known_prefix_is_dropped(self, text, tag):
        assert _find(text, ("PERSON", tag)) == []

    def test_a_mixed_token_of_eight_characters_is_dropped(self):
        assert _find("from Jane2024 today", ("PERSON", "Jane2024")) == []

    def test_an_email_next_to_an_id_is_still_found(self):
        email = "jane.doe@example.com"
        found = _find(
            SIM_TEXT, ("PERSON", "refund-xkqwz"), ("EMAIL_ADDRESS", email, 1.0)
        )
        assert found == [("EMAIL_ADDRESS", email)]

    def test_an_email_inside_an_id_is_still_found(self):
        email = "run_8841-jane@example.com"
        found = _find(
            f"reply to {email} now",
            ("PERSON", "jane", 0.95),
            ("EMAIL_ADDRESS", email, 0.9),
        )
        assert found == [("EMAIL_ADDRESS", email)]

    def test_a_phone_number_inside_an_id_is_still_found(self):
        phone = "555-123-4567"
        found = _find(
            f"ticket cb_Xk7pQ2mZ9r-{phone} logged",
            ("PERSON", "Xk7pQ2mZ9r", 0.95),
            ("PHONE_NUMBER", phone, 0.75),
        )
        assert found == [("PHONE_NUMBER", phone)]

    def test_a_phone_number_next_to_an_id_is_still_found(self):
        phone = "+1 415-555-0132"
        found = _find(
            f"e2e-sim55-refund-xkqwz: call me on {phone}",
            ("PERSON", "refund-xkqwz"),
            ("PHONE_NUMBER", phone, 0.75),
        )
        assert found == [("PHONE_NUMBER", phone)]

    def test_a_dropped_name_does_not_hide_a_value_it_overlapped(self):
        key = "sk-live-abcdefghij1234567890klmn"
        found = _find(
            f"key {key} set", ("PERSON", "abcdefghij", 0.95), ("API_KEY", key, 0.9)
        )
        assert found == [("API_KEY", key)]

    def test_a_key_read_whole_as_a_name_is_found_as_a_key(self):
        key = "sk-test-Jx7Qm2Lp9Rt4Vw8Yz1Bc5Df"
        text = f"Authorization: Bearer {key} sent"
        found = _find(text, ("PERSON", key, 0.95), ("API_KEY", key, 0.9))
        assert found == [("API_KEY", key)]

    @pytest.mark.parametrize(
        "text",
        [
            "Authorization: Bearer sk-test-Jx7Qm2Lp9Rt4Vw8Yz1Bc5Df",
            "Xk7pQ2mZ9r: my key is pk_live_abcdefghij1234567890klmn",
        ],
    )
    def test_the_key_pattern_matches_a_key_shaped_token(self, text):
        """The pattern the key recognizer and its fallback share still matches
        a key on a token-labelled line. It is the only key pattern; the other
        secret shapes only keep a name finding (``TestSecretsStayRedacted``)."""
        from tracer.utils.pii_scrubber import find_pii_basic

        ((finding,),) = find_pii_basic([text])
        assert finding.entity == "API_KEY"
        assert text.endswith(finding.value)

    @pytest.mark.parametrize(
        ("entity", "value"),
        [
            ("API_KEY", "sk-live-abcdefghijklmnopqrstuvwx"),
            ("EMAIL_ADDRESS", "jd_42@example.com"),
            ("PHONE_NUMBER", "555-123-4567"),
            ("IP_ADDRESS", "10.0.0.12"),
        ],
    )
    def test_other_values_on_an_id_shaped_token_are_kept(self, entity, value):
        assert _find(f"value {value} here", (entity, value)) == [(entity, value)]

    @pytest.mark.parametrize(
        ("text", "tag"),
        [
            ("from john_smith_42 today", "john_smith"),
            ("from john_smith_42 today", "john_smith_42"),
            ("see mary-jane-watson-4b2a1c9 now", "mary-jane-watson"),
            ("see mary-jane-watson-4b2a1c9 now", "watson"),
            ("from JaneDoe-1 today", "JaneDoe"),
            ("from JaneDoe-1 today", "JaneDoe-1"),
            ("from JANE_DOE_42 today", "JANE_DOE"),
            ("from Jane_2024 today", "Jane"),
            ("from Jane#Doe#42 today", "Jane#Doe"),
            ("from Jane__Doe_42 today", "Jane__Doe"),
            ("from JaNe_Doe_42 today", "JaNe_Doe"),
            ("from Jane-doe-42 today", "Jane-doe"),
            ("attached Jane_Doe_2024.pdf today", "2024"),
            ("from JaneDoe1985 today", "JaneDoe1985"),
            ("from Jane1985_cv today", "Jane1985_cv"),
            ("from J_K_2024 today", "J_K"),
        ],
    )
    def test_a_name_glued_to_digits_reads_as_an_id(self, text, tag):
        """Pinned trade-off: in an ID-shaped token, a name finding is kept only
        when it overlaps two adjacent parts joined by a single ``_`` or ``-``,
        the second one capitalized word (a surname particle such as ``Mc``
        allowed) and the first one too or an initial. Lower-case,
        run-together, ALL-CAPS, mixed-case, a single capitalized or CamelCase
        name glued to digits, two initials, a ``#`` joiner, a doubled joiner,
        and a finding off the pair all read as an ID."""
        assert _find(text, ("PERSON", tag)) == []

    @pytest.mark.parametrize("slash", ["/", "%2F", "\\/"])
    def test_a_base64_key_split_at_a_slash_reads_as_parts(self, slash):
        """Pinned trade-off: ``+``, ``/`` and ``=`` end a token, so the long
        random-key shape is measured on each part of a standard-base64 key,
        and a name on a part under 32 characters is dropped. A URL-encoded
        (``%2F``) or JSON-escaped (``\\/``) slash splits it the same way.
        Joining parts over those characters would also join URL paths,
        form-encoded text and ``key=value`` pairs into long mixed runs (see
        the URL path above)."""
        part = RANDOM_KEY[:16]
        key = part + slash + RANDOM_KEY[16:] + "+" + BODY[:6] + "=="
        assert _find(f"secret {key} set", ("PERSON", part)) == []


# The prefixed secrets and the JWT below are built from pieces at run time
# (prefix apart from body, segments joined by dots), so none of them sits whole
# in the source. RANDOM_KEY, BODY and the ``sk``/``pk`` live and test keys
# elsewhere in this file are whole literals. BODY mixes lower-case letters
# and digits: ID-shaped, but too plain for the long random-key shape, so a
# prefixed value built on it is kept by its prefix alone.
BODY = "x7k2q9m4p8r3t6v1w5y0z2b4c6d8f1g3h5j7"
RANDOM_KEY = "Xk7pQ2mZ9rTb4Vw8Yz1Bc5Df3Gh6Kn0Ps"
JWT_HEADER = "eyJhbGciOiJIUzI1NiJ9"
JWT_PAYLOAD = "eyJzdWIiOiI4ODQxIn0"
JWT_SIGNATURE = "Q7xK2m9Pr4T8v3W6yZ1b5C"
JWT = ".".join((JWT_HEADER, JWT_PAYLOAD, JWT_SIGNATURE))
# An ID-shaped prefixed secret under 32 characters: 8 with its prefix.
SHORT_SECRET = "sk-" + "Jx7k9"
# (secret, a part of it the model may tag alone)
SECRETS = [
    ("sk-" + "proj-" + BODY, BODY[:10]),
    ("sk-" + BODY + "a1b2c3d4e5f6", BODY[:10]),
    ("pk-" + BODY, BODY[:10]),
    ("rk-" + BODY, BODY[:10]),
    ("sk" + "_" + BODY, BODY[:10]),
    ("pk" + "_" + "test_" + BODY, BODY[:10]),
    ("rk" + "_" + "live_" + BODY, BODY[:10]),
    ("wh" + "sec_" + BODY, BODY[:10]),
    ("gh" + "p_" + BODY, BODY[:10]),
    ("gh" + "o_" + BODY, BODY[:10]),
    ("gh" + "u_" + BODY, BODY[:10]),
    ("gh" + "s_" + BODY, BODY[:10]),
    ("gh" + "r_" + BODY, BODY[:10]),
    ("github" + "_pat_" + "11abcdefg0_" + BODY, BODY[:10]),
    ("gl" + "pat-" + BODY[:20], BODY[:10]),
    *(("xox" + f"{kind}-" + "2048813457-" + BODY, BODY[:10]) for kind in "abposr"),
    ("xa" + "pp-" + "1-" + BODY, BODY[:10]),
    ("np" + "m_" + BODY, BODY[:10]),
    ("py" + "pi-" + BODY, BODY[:10]),
    ("h" + "f_" + BODY, BODY[:10]),
    ("AK" + "IA" + "Q7XK2M9P4R8T3V6W", "Q7XK2M9P4R"),
    ("AS" + "IA" + "Q7XK2M9P4R8T3V6W", "Q7XK2M9P4R"),
    # A prefix after a joiner, not at the start of the token.
    ("user-" + "gh" + "p_" + BODY, BODY[:10]),
    ("acct-" + "sk" + "_" + BODY, BODY[:10]),
    (RANDOM_KEY, RANDOM_KEY[:10]),
    (SHORT_SECRET, SHORT_SECRET[3:]),
]
# Each secret tagged whole and in part. A JWT is tagged by segment only: a tag
# with its dots holds a character no token has and is kept before the guard.
SECRET_TAGS = [
    *((secret, tag) for secret, part in SECRETS for tag in (secret, part)),
    *((JWT, segment) for segment in (JWT_HEADER, JWT_PAYLOAD, JWT_SIGNATURE)),
]


class TestSecretsStayRedacted:
    """The key recognizer matches only ``sk``/``pk`` live, test and prod keys.
    Other secrets are redacted only where the model reads a name into them, so
    the ID rule never drops a name finding on a secret-shaped token."""

    @pytest.mark.parametrize(
        "context",
        [
            "{}: hi, my refund never arrived",
            "Authorization: Bearer {}",
            "Authorization: Bearer {} sent",
        ],
    )
    @pytest.mark.parametrize(("secret", "tag"), SECRET_TAGS)
    def test_a_name_read_into_a_secret_is_kept(self, context, secret, tag):
        text = context.format(secret)
        assert _find(text, ("PERSON", tag)) == [("PERSON", tag)]

    @pytest.mark.parametrize(
        "escape", [r"\n", r"\t", "\\" + "u00e9", r"\x20", "%20", "%2520"]
    )
    @pytest.mark.parametrize(("secret", "tag"), SECRET_TAGS)
    def test_an_escape_before_a_secret_does_not_hide_it(self, escape, secret, tag):
        """Tool-call input and output reach the scan as raw JSON, Python repr
        or URL-encoded text, where an escape glues a letter or digit onto the
        secret's prefix (the token ``nsk-...`` from ``\\nsk-...``, ``x20sk-...``
        from ``\\x20sk-...``, ``20ghp_...`` from ``%20ghp_...``, ``2520sk-...``
        from the doubly encoded ``%2520sk-...``). The name finding is still
        kept."""
        text = f'{{"result": "token:{escape}{secret}"}}'
        assert _find(text, ("PERSON", tag)) == [("PERSON", tag)]

    @pytest.mark.parametrize(
        "text",
        [
            "Ticket desk_x7k2q9m4 opened",
            "Run task-x7k2q9m4 done",
            "Path %ZZsk-x7k2q9m4 seen",
            "Path %25ZZsk-x7k2q9m4 seen",
            r"Note \qsk-x7k2q9m4 seen",
            r"Note \u12sk-x7k2q9m4 seen",
            r"Note \x2sk-x7k2q9m4 seen",
        ],
    )
    def test_a_short_prefix_inside_a_word_is_not_a_secret(self, text):
        """``sk``, ``pk`` and ``rk`` count only at a boundary: glued to a letter
        or digit that no escape explains, they are part of an ID."""
        assert _find(text, ("PERSON", "x7k2q9m4")) == []

    @pytest.mark.parametrize(
        "text",
        [
            "Line =3Dsk-x7k2q9m4 seen",
            "Line " + "\\" + "u001b[32msk-x7k2q9m4 seen",
            "Path %252520sk-x7k2q9m4 seen",
        ],
    )
    def test_other_glue_before_a_short_prefix_hides_it(self, text):
        """Pinned trade-off: only the listed escapes count as a boundary.
        Quoted-printable (``=3D``), an ANSI color code (``\\u001b[32m``) and URL
        encoding three or more times glue a letter or digit onto ``sk`` that no
        listed escape explains, so the token reads as an ID."""
        assert _find(text, ("PERSON", "x7k2q9m4")) == []

    @pytest.mark.parametrize(("secret", "tag"), SECRET_TAGS)
    def test_without_the_guard_the_id_rule_would_drop_it(self, secret, tag):
        """Each case above is decided by the secret-shape guard: every tag is
        ID-shaped, so the ID rule drops it once the guard says no secret. The
        secret does not end the text: at the end it may have been cut, and the
        name is kept without the guard."""
        from tracer.utils import pii_scrubber

        text = f"Authorization: Bearer {secret} sent"
        with mock.patch.object(pii_scrubber, "_looks_like_secret", return_value=False):
            assert _find(text, ("PERSON", tag)) == []

    def test_a_short_prefixed_secret_is_kept(self):
        """Eight characters with its prefix: an ID by length and mix, kept."""
        part = SHORT_SECRET[3:]
        text = f"Key {SHORT_SECRET} was sent"
        assert _find(text, ("PERSON", part)) == [("PERSON", part)]

    @pytest.mark.parametrize(("length", "kept"), [(31, False), (32, True)])
    def test_the_random_key_shape_starts_at_32_characters(self, length, kept):
        key = RANDOM_KEY[:length]
        found = _find(f"Speaker {key} said hello", ("PERSON", key))
        assert found == ([("PERSON", key)] if kept else [])

    @pytest.mark.parametrize(
        "token",
        [
            "0b5c3f2e-dead-4bee-9f1a-12ab34cd56ef",
            "4bf92f3577b34da6a3ce929d0e0e4736",
            BODY,
        ],
    )
    def test_a_long_lower_case_id_is_not_a_random_key(self, token):
        assert _find(f"Trace {token} failed", ("PERSON", token)) == []

    @pytest.mark.parametrize("tag", ["chatcmpl-" + RANDOM_KEY[:29], RANDOM_KEY[:10]])
    def test_a_long_id_with_a_known_prefix_is_not_a_random_key(self, tag):
        text = "Completion chatcmpl-" + RANDOM_KEY[:29] + " finished"
        assert _find(text, ("PERSON", tag)) == []

    def test_a_value_inside_a_secret_splits_the_name_around_it(self):
        """The phone number is reported as it is; the name on the secret adds
        its text on each side of it, so the whole secret is redacted."""
        secret = "sk-" + "proj-" + BODY
        found = _find(
            f"Bearer {secret} sent",
            ("PERSON", secret),
            ("PHONE_NUMBER", BODY[:10], 0.75),
        )
        assert found == [
            ("PERSON", "sk-" + "proj-"),
            ("PHONE_NUMBER", BODY[:10]),
            ("PERSON", BODY[10:]),
        ]

    def test_a_key_that_covers_the_name_is_reported_whole(self):
        secret = "sk-" + "proj-" + BODY
        found = _find(
            f"Bearer {secret} sent",
            ("PERSON", BODY[:10], 0.95),
            ("API_KEY", secret, 0.9),
        )
        assert found == [("API_KEY", secret)]

    def test_an_email_that_covers_a_joined_name_is_reported_whole(self):
        """A value of another entity than a key that holds the name is
        reported the same way, and the name adds nothing."""
        email = "Jane_Doe_2024@example.com"
        found = _find(
            f"mail {email} now",
            ("PERSON", "Jane_Doe", 0.95),
            ("EMAIL_ADDRESS", email, 0.9),
        )
        assert found == [("EMAIL_ADDRESS", email)]

    def test_a_place_that_loses_its_overlap_leaves_the_name_whole(self):
        """The place over the secret loses to a place beside it that does not
        touch the name, so no reported finding holds the name's text and the
        name is reported whole."""
        secret = "gh" + "p_" + BODY
        neighbour = "Springfield 62704"
        found = _find(
            f"token {secret} {neighbour}",
            ("PERSON", BODY[:10]),
            ("LOCATION", f"{secret} Springfield", 0.6),
            ("LOCATION", neighbour, 0.8),
        )
        assert found == [("PERSON", BODY[:10]), ("LOCATION", neighbour)]

    def test_a_name_over_a_key_adds_only_its_text_outside_the_key(self):
        """The key wins over the place, as without the names. The name on the
        key's body adds nothing; the name on the prefix, scored above the key,
        does not knock it out and adds only its ``acct-`` outside the key."""
        key = "sk" + "_" + BODY
        prefix = "acct-" + "sk" + "_" + BODY[:4]
        found = _find(
            f"token acct-{key} sent",
            ("API_KEY", key, 0.9),
            ("PERSON", BODY[:10], 0.95),
            ("PERSON", prefix, 0.95),
            ("LOCATION", f"token {prefix}", 0.3),
        )
        assert found == [("PERSON", "acct-"), ("API_KEY", key)]

    @pytest.mark.parametrize(
        ("tail", "name", "phone", "expected"),
        [
            (
                "",
                None,
                BODY[:10],
                [
                    ("PERSON", "sk-" + "proj-"),
                    ("PHONE_NUMBER", BODY[:10]),
                    ("PERSON", BODY[10:]),
                ],
            ),
            (
                "",
                BODY[:4],
                BODY[:10],
                [
                    ("PERSON", "sk-" + "proj-"),
                    ("PHONE_NUMBER", BODY[:10]),
                    ("PERSON", BODY[10:]),
                ],
            ),
            (
                " 5550100",
                BODY[-4:],
                BODY[-4:] + " 5550100",
                [
                    ("PERSON", "sk-" + "proj-" + BODY[:-4]),
                    ("PHONE_NUMBER", BODY[-4:] + " 5550100"),
                ],
            ),
        ],
    )
    def test_a_value_in_a_secret_leaves_the_secret_and_the_value_redacted(
        self, tail, name, phone, expected
    ):
        """A phone number inside the secret or across its end wins over the
        low place, as without the names, and is reported whole. The name on
        the whole secret adds the secret's text outside the phone number, and
        a short name inside the phone number adds nothing: every character of
        the secret and of the phone number is redacted."""
        secret = "sk-" + "proj-" + BODY
        text = f"Bearer {secret}{tail} sent"
        tags = [
            ("PERSON", secret, 0.85),
            ("PHONE_NUMBER", phone, 0.75),
            ("LOCATION", f"Bearer {secret}", 0.4),
        ]
        if name is not None:
            tags.append(("PERSON", name, 0.95))
        found = _find(text, *tags)
        assert found == expected
        # In order and without overlaps, the findings run from the start of
        # the secret to the end of the tail: nothing of either is left.
        assert "".join(value for _, value in found) == f"{secret}{tail}"


# A token that is ID-shaped and secret-shaped (``sk_`` after a joiner), so a
# name finding anywhere in it is kept by the guard; text after it for a value
# finding that runs past its end.
GRID_TOKEN = "acct-" + "sk" + "_" + BODY + "-q7"
GRID_TEXT = f"Bearer {GRID_TOKEN} 5550100 sent"
GRID_START = GRID_TEXT.index(GRID_TOKEN)
GRID_END = GRID_START + len(GRID_TOKEN)
# Where the value finding sits: inside the token, across its end, or over all
# of it after the ``acct-`` label.
GRID_VALUES = {
    "inside": (GRID_START + 12, GRID_START + 24),
    "across the end": (GRID_END - 6, GRID_END + 8),
    "to the end": (GRID_START + 5, GRID_END),
}
# One or two names in the token, each overlapping the value finding: from the
# token's start over the value's start, inside the value, from the value's end
# to the token's end (inside the value when the value runs to or past the
# token's end), or over the whole token.
GRID_NAMES = [
    ("over the start",),
    ("inside",),
    ("over the end",),
    ("spanning",),
    ("over the start", "over the end"),
    ("spanning", "inside"),
]


def _grid_name(shape, value_start, value_end):
    """The span of a name of *shape* in the grid token around the value."""
    end = min(value_end, GRID_END)
    return {
        "over the start": (GRID_START, value_start + 3),
        "inside": (value_start + 2, end - 2),
        "over the end": (end - 3, GRID_END),
        "spanning": (GRID_START, GRID_END),
    }[shape]


def _settle_as_before(hits):
    """``(entity, start, end, score)`` *hits* settled as without the ID rule:
    each at its own score, the higher score winning where two overlap (a tie
    to the earlier, then the shorter, span)."""
    kept = []
    for entity, start, end, _ in sorted(hits, key=lambda h: (-h[3], h[1], h[2])):
        if all(end <= s or e <= start for _, s, e in kept):
            kept.append((entity, start, end))
    return sorted(kept, key=lambda f: f[1])


def _chars(findings):
    """The positions the ``(entity, start, end)`` *findings* redact."""
    return {i for _, start, end in findings for i in range(start, end)}


class TestGuardKeptNamesOnlyAddRedaction:
    """Superset property: a name the guard keeps never takes a character away
    from what is redacted without it, whatever its place and score."""

    @pytest.mark.parametrize("names", GRID_NAMES)
    @pytest.mark.parametrize("name_score", [0.95, 0.5])
    @pytest.mark.parametrize("value_entity", ["API_KEY", "PHONE_NUMBER"])
    @pytest.mark.parametrize("where", list(GRID_VALUES))
    def test_no_character_redacted_before_is_lost(
        self, names, name_score, value_entity, where
    ):
        from tracer.utils import pii_scrubber

        value_start, value_end = GRID_VALUES[where]
        value = (value_entity, value_start, value_end, 0.75)
        named = [
            ("PERSON", *_grid_name(shape, value_start, value_end), name_score)
            for shape in names
        ]
        hits = [value, *named]
        # The grid exercises the guard: every name is on an ID-shaped token,
        # and the guard keeps it.
        for _, start, end, _ in named:
            assert pii_scrubber._is_reference_id(GRID_TEXT, "PERSON", start, end)
            assert pii_scrubber._keeps_name(GRID_TEXT, start, end)

        found = _find_spans(GRID_TEXT, *hits)

        # Every character redacted with all findings at their own scores (as
        # before the ID rule) is still redacted: no name here is dropped.
        assert _chars(_settle_as_before(hits)) <= _chars(found)
        # Every finding reported without the guard-kept names is reported as
        # it is: no value finding loses a character.
        without_kept_names = [h for h in hits if h[0] != "PERSON"]
        assert set(_settle_as_before(without_kept_names)) <= set(found)
        # The value is reported whole, and the names add all their text.
        assert value[:3] in found
        assert _chars([h[:3] for h in named]) <= _chars(found)
        assert {e for e, _, _ in found} <= {value_entity, "PERSON"}


# Chains of overlapping findings with a name on an ID-shaped token in them.
# The name is kept on a secret-shaped token (``sk_`` after a joiner) and
# dropped on a plain lower-case ID. Offsets are from the start of the token.
CHAIN_TOKENS = {
    "kept": "acct-" + "sk" + "_" + BODY,
    "dropped": "order-" + BODY,
}
CHAIN_CASES = {
    # Without the rule the name knocks out the key and the place is kept.
    "name, key, place": [
        ("PERSON", 0, 10, 0.95),
        ("API_KEY", 5, 20, 0.9),
        ("LOCATION", 15, 30, 0.6),
    ],
    "place, key, name": [
        ("LOCATION", 0, 12, 0.6),
        ("API_KEY", 8, 22, 0.9),
        ("PERSON", 18, 30, 0.95),
    ],
    "name, key, place, phone": [
        ("PERSON", 0, 10, 0.95),
        ("API_KEY", 5, 20, 0.9),
        ("LOCATION", 15, 30, 0.8),
        ("PHONE_NUMBER", 25, 40, 0.7),
    ],
    "name, phone, place past the token": [
        ("PERSON", 0, 10, 0.95),
        ("PHONE_NUMBER", 5, 20, 0.75),
        ("LOCATION", 15, 50, 0.6),
    ],
    "key, name, place": [
        ("API_KEY", 0, 12, 0.9),
        ("PERSON", 8, 20, 0.95),
        ("LOCATION", 16, 30, 0.6),
    ],
    "name below the key, place": [
        ("PERSON", 0, 10, 0.5),
        ("API_KEY", 5, 20, 0.9),
        ("LOCATION", 15, 30, 0.6),
    ],
    "two names, key, place": [
        ("PERSON", 0, 10, 0.95),
        ("API_KEY", 5, 20, 0.9),
        ("PERSON", 18, 28, 0.95),
        ("LOCATION", 25, 40, 0.6),
    ],
    # The phone loses to the name without the rule and to the place with it.
    "name, phone losing to a place": [
        ("PERSON", 0, 10, 0.95),
        ("PHONE_NUMBER", 5, 20, 0.75),
        ("LOCATION", 15, 30, 0.8),
    ],
}


def _chain(kind, case, cases=CHAIN_CASES):
    """The text with the chain token of *kind*, and the hits of *case* (one
    of *cases*) on it."""
    token = CHAIN_TOKENS[kind]
    text = f"Ref {token} 5550100 sent"
    at = text.index(token)
    hits = [
        (entity, at + start, at + end, score)
        for entity, start, end, score in cases[case]
    ]
    return text, hits


class TestChainsKeepWhatWasRedacted:
    """A name on an ID-shaped token that used to knock out a value can let
    that value knock out a third finding. The result still redacts every
    character the settle without the rule redacts, except characters that
    settle gave to a dropped name and that no finding other than a name
    covers."""

    @pytest.mark.parametrize("case", list(CHAIN_CASES))
    @pytest.mark.parametrize("kind", list(CHAIN_TOKENS))
    def test_no_character_redacted_before_is_lost(self, kind, case):
        from tracer.utils import pii_scrubber

        text, hits = _chain(kind, case)
        names = [h for h in hits if h[0] == "PERSON"]
        # Every name is on an ID-shaped token; the guard keeps it on the
        # secret-shaped one only.
        for _, start, end, _ in names:
            assert pii_scrubber._is_reference_id(text, "PERSON", start, end)
            assert pii_scrubber._keeps_name(text, start, end) == (kind == "kept")

        found = _find_spans(text, *hits)

        before = _settle_as_before(hits)
        dropped = [f for f in before if f[0] == "PERSON" and kind == "dropped"]
        values = [h[:3] for h in hits if h[0] != "PERSON"]
        only_names = _chars(dropped) - _chars(values)
        assert _chars(before) - only_names <= _chars(found)
        # Every finding reported without the names is reported as it is.
        without_names = [h for h in hits if h[0] != "PERSON"]
        assert set(_settle_as_before(without_names)) <= set(found)
        if kind == "kept":
            assert _chars([h[:3] for h in names]) <= _chars(found)
        else:
            assert "PERSON" not in {e for e, _, _ in found}

    @pytest.mark.parametrize("kind", list(CHAIN_TOKENS))
    def test_a_place_beyond_a_key_keeps_its_text(self, kind):
        """A name over a key over a place: without the rule the name knocks
        out the key and the place is kept. The key now wins over the place,
        which still adds its text past the key; a kept name adds its text
        before the key, a dropped one adds nothing."""
        text, hits = _chain(kind, "name, key, place")
        at = text.index(CHAIN_TOKENS[kind])
        expected = [("API_KEY", at + 5, at + 20), ("LOCATION", at + 20, at + 30)]
        if kind == "kept":
            expected.insert(0, ("PERSON", at, at + 5))
        assert _find_spans(text, *hits) == expected

    @pytest.mark.parametrize("kind", list(CHAIN_TOKENS))
    def test_a_value_that_loses_both_settles_keeps_what_the_name_held(self, kind):
        """The phone loses to the name without the rule and to the place in
        the first settle. Its characters that a dropped name held stay
        redacted, as a phone number; the characters only the dropped name
        covers are not reported. A kept name is reported whole."""
        text, hits = _chain(kind, "name, phone losing to a place")
        at = text.index(CHAIN_TOKENS[kind])
        place = ("LOCATION", at + 15, at + 30)
        found = _find_spans(text, *hits)
        if kind == "kept":
            assert found == [("PERSON", at, at + 10), place]
        else:
            assert found == [("PHONE_NUMBER", at + 5, at + 10), place]
            assert not _chars(found) & set(range(at, at + 5))


def _merging_settle(relabel=None):
    """A stand-in for ``_without_overlaps`` that merges each chain of
    overlapping hits into one finding: the chain's lowest start and highest
    end, with the entity of its top hit (ties broken as the real settle breaks
    them), or *relabel* when set. Touching hits are not merged."""
    from tracer.utils import pii_scrubber

    def rank(hit):
        return (-hit[3], hit[1], hit[2])

    def settle(text, hits):
        chains = []  # [top hit, start, end]
        for hit in sorted(hits, key=lambda h: (h[1], h[2])):
            _, start, end, _ = hit
            if chains and start < chains[-1][2]:
                chain = chains[-1]
                chain[0] = min(chain[0], hit, key=rank)
                chain[2] = max(chain[2], end)
            else:
                chains.append([hit, start, end])
        findings = []
        for top, start, end in chains:
            entity = relabel or top[0]
            findings.append(
                pii_scrubber.PiiFinding(
                    entity=entity,
                    start=start,
                    end=end,
                    value=text[start:end],
                    replacement=pii_scrubber._TOKEN_NAMES.get(entity, f"<{entity}>"),
                )
            )
        return findings

    return settle


# Chains a merging settle turns into one finding whose span no hit has, with a
# name on the ID-shaped chain token. Offsets are from the start of the token.
MERGE_CASES = {
    # The value outscores the name, so the merged finding is the value's.
    "a value above the name": [
        ("PERSON", 0, 10, 0.5),
        ("PHONE_NUMBER", 5, 20, 0.75),
    ],
    # The name tops a chain that runs past the token.
    "a name above a chain past the token": [
        ("PERSON", 0, 10, 0.95),
        ("PHONE_NUMBER", 5, 20, 0.75),
        ("LOCATION", 15, 50, 0.6),
    ],
}


class TestAMergingSettleKeepsWhatWasRedacted:
    """A settle may merge each chain of overlapping hits into one finding
    whose span no single hit has. Pass (c) reads that finding's score from the
    hits inside it, so the merged span is redacted and nothing is redacted
    less than that settle redacts on its own."""

    @pytest.mark.parametrize("case", list(MERGE_CASES))
    @pytest.mark.parametrize("kind", list(CHAIN_TOKENS))
    def test_a_merged_span_is_redacted(self, kind, case):
        from tracer.utils import pii_scrubber

        text, hits = _chain(kind, case, MERGE_CASES)
        settle = _merging_settle()
        # The name is on an ID-shaped token, so the rule's passes run; the
        # merged finding is no hit's span and no name on an ID-shaped token,
        # so pass (c) looks its score up.
        for entity, start, end, _ in hits:
            if entity == "PERSON":
                assert pii_scrubber._is_reference_id(text, entity, start, end)
        (merged,) = settle(text, hits)
        assert (merged.entity, merged.start, merged.end) not in {h[:3] for h in hits}
        assert not pii_scrubber._is_reference_id(
            text, merged.entity, merged.start, merged.end
        )

        # No exception, with the merging settle in every pass.
        with mock.patch.object(pii_scrubber, "_without_overlaps", settle):
            found = _find_spans(text, *hits)

        assert set(range(merged.start, merged.end)) <= _chars(found)
        merged_before = [(f.entity, f.start, f.end) for f in settle(text, hits)]
        assert _chars(merged_before) <= _chars(found)
        assert _chars(_settle_as_before(hits)) <= _chars(found)

    @pytest.mark.parametrize("kind", list(CHAIN_TOKENS))
    def test_a_merged_finding_no_hit_explains_is_redacted(self, kind):
        """A merged finding of an entity no hit has is still added."""
        from tracer.utils import pii_scrubber

        text, hits = _chain(kind, "a value above the name", MERGE_CASES)
        assert "LOCATION" not in {entity for entity, _, _, _ in hits}
        settle = _merging_settle(relabel="LOCATION")
        (merged,) = settle(text, hits)

        with mock.patch.object(pii_scrubber, "_without_overlaps", settle):
            found = _find_spans(text, *hits)

        assert set(range(merged.start, merged.end)) <= _chars(found)


class TestSpanScore:
    """``_span_score``: the score of the hits with exactly the finding's
    entity and span, else the top score of the hits of its entity inside the
    span, else ``_MISS_SCORE``."""

    HITS = (
        ("PHONE_NUMBER", 10, 20, 0.6),
        ("PHONE_NUMBER", 10, 20, 0.4),
        ("PHONE_NUMBER", 12, 18, 0.9),
        # Sticks out of every span read below but the widest.
        ("PHONE_NUMBER", 5, 25, 0.99),
        # Another entity inside the spans.
        ("PERSON", 11, 19, 0.95),
    )

    def test_an_exact_hit_gives_its_score(self):
        from tracer.utils import pii_scrubber

        assert pii_scrubber._span_score(self.HITS, "PHONE_NUMBER", 10, 20) == 0.6
        assert pii_scrubber._span_score(self.HITS, "PERSON", 11, 19) == 0.95

    def test_a_merged_span_gives_the_top_score_inside_it(self):
        from tracer.utils import pii_scrubber

        assert pii_scrubber._span_score(self.HITS, "PHONE_NUMBER", 8, 22) == 0.9
        assert pii_scrubber._span_score(self.HITS, "PHONE_NUMBER", 0, 30) == 0.99
        assert pii_scrubber._span_score(self.HITS, "PERSON", 0, 30) == 0.95

    def test_a_span_no_hit_explains_redacts(self):
        from tracer.utils import pii_scrubber

        miss = pii_scrubber._MISS_SCORE
        assert miss >= 1.0
        assert miss >= max(score for _, _, _, score in self.HITS)
        assert pii_scrubber._span_score(self.HITS, "LOCATION", 0, 30) == miss
        assert pii_scrubber._span_score(self.HITS, "PHONE_NUMBER", 0, 8) == miss
        assert pii_scrubber._span_score(self.HITS, "PHONE_NUMBER", 13, 17) == miss
        assert pii_scrubber._span_score([], "PHONE_NUMBER", 10, 20) == miss


# Groups of touching findings ``find_pii`` reports for one value, offsets from
# the start of the token: the token, the analyzer's hits on it, and the parts
# reported. A guard-kept name over a secret is reported around a phone number
# in it (name prefix, phone, name rest); a phone number that loses to a place
# in the first settle is reported around two guard-kept names in it.
SPLIT_SECRET = "sk-" + "proj-" + BODY
CUT_GROUPS = {
    "a name split around a value": (
        SPLIT_SECRET,
        [("PERSON", 0, len(SPLIT_SECRET), 0.85), ("PHONE_NUMBER", 8, 18, 0.75)],
        [
            ("PERSON", 0, 8),
            ("PHONE_NUMBER", 8, 18),
            ("PERSON", 18, len(SPLIT_SECRET)),
        ],
    ),
    "a value split by two names": (
        CHAIN_TOKENS["kept"],
        [
            ("PERSON", 0, 10, 0.95),
            ("LOCATION", 8, 14, 0.8),
            ("PHONE_NUMBER", 12, 40, 0.75),
            ("PERSON", 18, 22, 0.5),
            ("PERSON", 28, 32, 0.5),
        ],
        [
            ("PERSON", 0, 8),
            ("LOCATION", 8, 14),
            ("PHONE_NUMBER", 14, 18),
            ("PERSON", 18, 22),
            ("PHONE_NUMBER", 22, 28),
            ("PERSON", 28, 32),
            ("PHONE_NUMBER", 32, 40),
        ],
    ),
}


def _cut_clear_at(text, limits, *hits):
    """``cut_clear`` on *text* at each of *limits*, with a stand-in analyzer
    that reports each hit ``(entity, start, end, score)``. The text is shorter
    than the scanned window, so the hits' offsets are the text's."""
    from tracer.utils import pii_scrubber

    assert len(text) < pii_scrubber.STRADDLE_CHARS
    results = [
        SimpleNamespace(entity_type=entity, start=start, end=end, score=score)
        for entity, start, end, score in hits
    ]
    engine = mock.Mock()
    engine.analyze_iterator.return_value = [results]
    presidio = SimpleNamespace(BatchAnalyzerEngine=mock.Mock(return_value=engine))
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.dict(sys.modules, {"presidio_analyzer": presidio}),
    ):
        return {limit: pii_scrubber.cut_clear(text, limit) for limit in limits}


class TestCutsKeepNoPartOfAValue:
    """``find_pii`` can report one value in several touching parts. A cut
    inside such a group, or on a boundary between two of its parts, keeps no
    character of any of them. Findings with a character between them are cut
    apart, each on its own."""

    @pytest.mark.parametrize("case", list(CUT_GROUPS))
    def test_a_cut_in_a_group_of_touching_parts_keeps_none_of_it(self, case):
        token, spans, parts = CUT_GROUPS[case]
        text = f"Bearer {token} 5550100 sent"
        at = text.index(token)
        hits = [(entity, at + s, at + e, score) for entity, s, e, score in spans]
        found = _find_spans(text, *hits)
        # The value is reported in touching parts, as listed.
        assert found == [(entity, at + s, at + e) for entity, s, e in parts]
        assert all(a[2] == b[1] for a, b in pairwise(found))
        start, end = found[0][1], found[-1][2]
        # Every internal boundary and every offset inside the group.
        limits = range(start + 1, end)
        assert {f[2] for f in found[:-1]} <= set(limits)

        cuts = _cut_clear_at(text, limits, *hits)

        # No character of any part survives before the cut.
        assert [limit for limit, cut in cuts.items() if len(cut) > start] == []
        assert set(cuts.values()) == {text[:start].rstrip()}

    def test_findings_a_character_apart_are_cut_apart(self):
        """Control: one uncovered character between two findings keeps the
        cut as it was, each finding on its own."""
        text = f"Bearer {SPLIT_SECRET} 5550100 sent"
        at = text.index(SPLIT_SECRET)
        first = (at + 8, at + 18)
        second = (at + 19, at + 29)
        hits = [("PHONE_NUMBER", *first, 0.75), ("PHONE_NUMBER", *second, 0.75)]
        assert _find_spans(text, *hits) == [
            ("PHONE_NUMBER", *first),
            ("PHONE_NUMBER", *second),
        ]

        cuts = _cut_clear_at(text, range(first[0], second[1] + 1), *hits)

        # A cut at or inside the first finding keeps the clear text before it,
        # unchanged.
        for limit in range(first[0], first[1]):
            assert cuts[limit] == text[: first[0]]
        # A cut at the first finding's end, or on the character after it,
        # keeps the first finding whole.
        assert cuts[first[1]] == text[: first[1]]
        assert cuts[second[0]] == text[: second[0]]
        # A cut inside the second finding moves back to its start only.
        for limit in range(second[0] + 1, second[1]):
            assert cuts[limit] == text[: second[0]]
        assert cuts[second[1]] == text[: second[1]]


def _clip(hits, lo, hi):
    """``(entity, start, end, score)`` *hits* on ``text[lo:hi]``: each clipped
    to it and shifted to its offsets, the ones outside it left out."""
    clipped = []
    for entity, start, end, score in hits:
        left, right = max(start, lo) - lo, min(end, hi) - lo
        if left < right:
            clipped.append((entity, left, right, score))
    return clipped


def _missed_after_cuts(text, cuts, *hits, start_may_be_cut=False):
    """The ``(lo, hi)`` of *cuts* where ``find_pii`` on ``text[lo:hi]``, with a
    stand-in analyzer that reports *hits* clipped to it, leaves a character
    unredacted that the settle without the ID rule redacts. *start_may_be_cut*
    goes to ``find_pii`` only when set."""
    flag = {"start_may_be_cut": True} if start_may_be_cut else {}
    missed = []
    for lo, hi in cuts:
        clipped = _clip(hits, lo, hi)
        found = _find_spans(text[lo:hi], *clipped, **flag)
        if not _chars(_settle_as_before(clipped)) <= _chars(found):
            missed.append((lo, hi))
    return missed


def _window_scan(text, limit, *hits):
    """``cut_clear(text, limit)`` with a stand-in analyzer that reports each
    hit ``(entity, start, end, score)`` of *text* clipped to the window the cut
    scans. Returns the clipped hits and the ``(entity, start, end)`` findings
    of the window scan, both in the window's offsets. Asserts that the cut
    tells ``find_pii`` the window's start may be a cut exactly when the window
    does not start the text."""
    from tracer.utils import pii_scrubber

    lo = max(0, limit - pii_scrubber.STRADDLE_CHARS)
    hi = limit + pii_scrubber.STRADDLE_CHARS
    clipped = _clip(hits, lo, hi)
    results = [
        SimpleNamespace(entity_type=entity, start=start, end=end, score=score)
        for entity, start, end, score in clipped
    ]
    engine = mock.Mock()
    engine.analyze_iterator.return_value = [results]
    presidio = SimpleNamespace(BatchAnalyzerEngine=mock.Mock(return_value=engine))
    real_find_pii = pii_scrubber.find_pii
    scans = []

    def scan(texts, **kwargs):
        found = real_find_pii(texts, **kwargs)
        scans.append((list(texts), kwargs, found))
        return found

    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.dict(sys.modules, {"presidio_analyzer": presidio}),
        mock.patch.object(pii_scrubber, "find_pii", side_effect=scan),
    ):
        pii_scrubber.cut_clear(text, limit)
    ((texts, kwargs, found),) = scans
    assert texts == [text[lo:hi]]
    assert kwargs == {"start_may_be_cut": lo > 0}
    return clipped, [(f.entity, f.start, f.end) for f in found[0]]


# Tokens a cut can shorten, as (text before, token, text after, the part the
# model tags as a name). Cut at the end: a random key that drops under 32
# characters, and a JWT tagged on its header that loses a later segment. Cut
# at the start, as only the window ``cut_clear`` scans can be: a prefixed
# secret that loses its prefix, a secret that loses the backslash of the
# escape glued on before it, and a JWT tagged on its signature that loses its
# header.
CUT_AT_END = {
    "a random key": ("Speaker ", RANDOM_KEY, " said hello", RANDOM_KEY),
    "a JWT tagged on its header": ("Bearer ", JWT, " sent", JWT_HEADER),
}
CUT_AT_START = {
    "a prefixed secret": (
        "Bearer ",
        "gh" + "p_" + BODY,
        " sent",
        "gh" + "p_" + BODY,
    ),
    "a secret behind an escape": (
        '{"result": "token:' + "\\" + "n",
        "sk-" + "proj-" + BODY,
        '"}',
        "sk-" + "proj-" + BODY,
    ),
    "a JWT tagged on its signature": ("Bearer ", JWT, " sent", JWT_SIGNATURE),
}


class TestATruncatedTokenKeepsItsName:
    """A scanned text can be cut inside a token, and what made the token a
    secret shape (its prefix, its length, the escape glued on before it, a
    JWT's other segments) may lie past the cut. Any scanned text may be cut at
    its end (a cut field keeps a prefix); only the window ``cut_clear`` scans
    can also start inside a token, and then the cut tells ``find_pii`` so. A
    token whose run, dots included, touches the end of the scanned text, or
    its start when that start may be a cut, is never read as an ID, so every
    character of a name on it that the settle without the ID rule redacts
    stays redacted. Each case is cut at every offset in the token and scanned
    as cut text is."""

    @pytest.mark.parametrize("case", list(CUT_AT_END))
    def test_a_token_cut_at_the_end_keeps_its_name(self, case):
        before, token, after, tag = CUT_AT_END[case]
        text = before + token + after
        at = text.index(token)
        start = text.index(tag)
        hits = [("PERSON", start, start + len(tag), 0.85)]
        cuts = [(0, hi) for hi in range(at + 1, at + len(token) + 1)]
        assert _missed_after_cuts(text, cuts, *hits) == []

    @pytest.mark.parametrize("case", list(CUT_AT_START))
    def test_a_token_cut_at_the_start_keeps_its_name(self, case):
        """Scanned as a window whose start may be a cut."""
        before, token, after, tag = CUT_AT_START[case]
        text = before + token + after
        at = text.index(token)
        start = text.index(tag)
        hits = [("PERSON", start, start + len(tag), 0.85)]
        cuts = [(lo, len(text)) for lo in range(at - 2, at + len(token))]
        missed = _missed_after_cuts(text, cuts, *hits, start_may_be_cut=True)
        assert missed == []

    def test_a_token_cut_at_the_window_start_keeps_its_name(self):
        from tracer.utils import pii_scrubber

        straddle = pii_scrubber.STRADDLE_CHARS
        secret = "gh" + "p_" + BODY
        text = f"Bearer {secret} sent " + "word " * 120
        at = text.index(secret)
        hits = [("PERSON", at, at + len(secret), 0.85)]
        # Each limit, the first included, starts the scanned window inside the
        # secret, so no window holds its whole prefix.
        limits = range(at + 1 + straddle, at + len(secret) + straddle)
        assert len(text) > limits[-1]
        missed = []
        for limit in limits:
            clipped, found = _window_scan(text, limit, *hits)
            if not _chars(_settle_as_before(clipped)) <= _chars(found):
                missed.append(limit)
        assert missed == []

    def test_a_token_cut_at_the_window_end_keeps_its_name(self):
        from tracer.utils import pii_scrubber

        straddle = pii_scrubber.STRADDLE_CHARS
        text = "word " * 60 + f"Speaker {RANDOM_KEY} said hello"
        at = text.index(RANDOM_KEY)
        hits = [("PERSON", at, at + len(RANDOM_KEY), 0.85)]
        # Each limit puts the end of the scanned window inside the key.
        limits = range(at + 1 - straddle, at + len(RANDOM_KEY) - straddle)
        assert limits[0] > 0
        missed = []
        for limit in limits:
            clipped, found = _window_scan(text, limit, *hits)
            if not _chars(_settle_as_before(clipped)) <= _chars(found):
                missed.append(limit)
        assert missed == []

    def test_an_id_strictly_inside_a_cut_text_still_drops_the_name(self):
        """Control: a cut that leaves the ID strictly inside the text keeps
        the ID rule, so the name on it is dropped."""
        token = CHAIN_TOKENS["dropped"]
        text = f"Ref {token} 5550100 sent"
        at = text.index(token)
        end = at + len(token)
        hits = [("PERSON", at, end, 0.85)]
        cuts = [(0, hi) for hi in range(end + 1, len(text) + 1)]
        cuts += [(lo, len(text)) for lo in range(at)]
        reported = [
            (lo, hi)
            for lo, hi in cuts
            if _find_spans(text[lo:hi], *_clip(hits, lo, hi))
        ]
        assert reported == []

    def test_an_id_strictly_inside_the_window_still_drops_the_name(self):
        """Control: an ID strictly inside the window ``cut_clear`` scans keeps
        the ID rule."""
        token = CHAIN_TOKENS["dropped"]
        text = "word " * 60 + f"Ref {token} sent " + "word " * 60
        at = text.index(token)
        hits = [("PERSON", at, at + len(token), 0.85)]
        clipped, found = _window_scan(text, at, *hits)
        assert [end - start for _, start, end, _ in clipped] == [len(token)]
        assert found == []

    def test_an_id_that_opens_a_text_still_drops_the_name(self):
        """Control: the start of a text ``find_pii`` is given is never a cut,
        so an ID that opens it keeps the ID rule and the name on it is
        dropped. Only when told the start may be a cut is the name kept."""
        token = CHAIN_TOKENS["dropped"]
        text = f"{token} 5550100 sent"
        hits = [("PERSON", 0, len(token), 0.85)]
        assert _find_spans(text, *hits) == []
        kept = _find_spans(text, *hits, start_may_be_cut=True)
        assert kept == [("PERSON", 0, len(token))]

    def test_an_id_that_opens_the_text_in_the_window_still_drops_the_name(self):
        """Control: a window ``cut_clear`` scans from the start of the text
        does not start at a cut, so an ID that opens the text keeps the ID
        rule there."""
        token = CHAIN_TOKENS["dropped"]
        text = f"{token} sent " + "word " * 120
        hits = [("PERSON", 0, len(token), 0.85)]
        clipped, found = _window_scan(text, len(token) + 20, *hits)
        assert clipped == hits
        assert found == []

    @pytest.mark.parametrize(
        ("text", "tag"),
        [
            ("Order shipped: ORDER-8841-AB", "AB"),
            ("Your order is ORDER-8841-AB.", "AB"),
            ("ORDER-8841-AB", "ORDER-8841-AB"),
            ("attached Jane_Doe_2024.pdf", "2024"),
        ],
    )
    def test_an_id_at_the_end_of_the_text_is_kept_as_a_name(self, text, tag):
        """Pinned trade-off: an ID at the end of the scanned text, or joined to
        it by dots, may have been cut there, so it is not read as an ID and a
        name on it is reported as without the ID rule: an ID that ends a text,
        one followed only by a sentence-final period, a value that is a whole
        ID, a file name that ends a text."""
        assert _find(text, ("PERSON", tag)) == [("PERSON", tag)]


# A run long enough for a recorded turn to replace it with a marker, a JWT
# whose middle segment is that long, and a data URI whose payload stops at a
# joiner, as a base64url payload can, all built at run time. The fragments a
# marker leaves of a joined token are each ID-shaped and not secret-shaped on
# their own, as are the JWT's header and signature without the dots between.
LONG_RUN = (BODY + RANDOM_KEY) * 3
LONG_JWT = ".".join((JWT_HEADER, LONG_RUN, JWT_SIGNATURE))
DATA_URI = "data:image/png;base64," + BODY
FRAGMENT_BEFORE = "e2e-sim55"
FRAGMENT_AFTER = "refund-4kq8zt"
FRAGMENTS = {"before": FRAGMENT_BEFORE, "after": FRAGMENT_AFTER}
JWT_SEGMENTS = {"header": JWT_HEADER, "signature": JWT_SIGNATURE}
MARKED = {"binary run": LONG_RUN, "data URI": DATA_URI}


def _turn_text(value):
    """The text a recorded turn keeps of *value*, which is short enough that
    the turn is not cut (so no scan runs while the turn is built)."""
    from tracer.selectors.observe_evidence import recorded_turn

    turn = recorded_turn("user", value, "", None)
    assert not turn.truncated
    return turn.text


def _name_on(text, value, **flag):
    """``find_pii`` on *text* with a name tagged on all of *value*, and that
    name's span, which is what the settle without the ID rule reports."""
    start = text.index(value)
    span = ("PERSON", start, start + len(value))
    found = _find_spans(text, (*span, 0.85), **flag)
    assert _settle_as_before([(*span, 0.85)]) == [span]
    return found, span


class TestAFragmentBesideATurnMarkerKeepsItsName:
    """A recorded turn replaces every run of 200 or more base64 characters and
    every data URI with a marker before any scan. Neither pattern crosses
    ``-``, ``_``, ``.`` or ``#``, so a joined key, or a JWT with a long
    segment, loses that segment and leaves fragments beside the marker. A
    fragment can be ID-shaped where the whole token was a secret, so one that
    touches a marker is read as possibly cut there: a name on it is settled as
    without the ID rule and every character of it stays redacted. Only the
    exact markers count, and a token apart from one keeps the rule."""

    def test_the_turn_puts_markers_in_place_of_media_and_long_runs(self):
        assert len(LONG_RUN) >= 200
        binary, media = _turn_text(LONG_RUN), _turn_text(DATA_URI)
        assert LONG_RUN not in binary
        assert BODY not in media
        assert binary != media

    @pytest.mark.parametrize("side", list(FRAGMENTS))
    @pytest.mark.parametrize("joiner", ["-", "_"])
    def test_a_joined_token_that_lost_a_segment_keeps_its_name(self, joiner, side):
        fragment = FRAGMENTS[side]
        binary = _turn_text(LONG_RUN)
        token = joiner.join((FRAGMENT_BEFORE, LONG_RUN, FRAGMENT_AFTER))
        text = _turn_text(f"Run {token} passed")
        assert text == f"Run {token.replace(LONG_RUN, binary)} passed"

        found, span = _name_on(text, fragment)
        # As the settle without the ID rule: the whole fragment is redacted.
        assert found == [span]

        # Twin: the same fragment beside another bracketed word is an ID.
        twin = text.replace(binary, "[note]")
        assert _name_on(twin, fragment)[0] == []

    @pytest.mark.parametrize("which", list(JWT_SEGMENTS))
    def test_a_jwt_that_lost_its_long_segment_keeps_its_name(self, which):
        segment = JWT_SEGMENTS[which]
        binary = _turn_text(LONG_RUN)
        text = _turn_text(f"Bearer {LONG_JWT} sent")
        assert text == f"Bearer {JWT_HEADER}.{binary}.{JWT_SIGNATURE} sent"

        found, span = _name_on(text, segment)
        assert found == [span]

        # Twin: without the marker, the segment alone has lost its JWT shape.
        twin = text.replace(binary, "[note]")
        assert _name_on(twin, segment)[0] == []

    @pytest.mark.parametrize("side", list(FRAGMENTS))
    def test_a_fragment_beside_a_media_marker_keeps_its_name(self, side):
        fragment = FRAGMENTS[side]
        media = _turn_text(DATA_URI)
        text = _turn_text(f"see {FRAGMENT_BEFORE}-{DATA_URI}-{FRAGMENT_AFTER} sent")
        assert text == f"see {FRAGMENT_BEFORE}-{media}-{FRAGMENT_AFTER} sent"

        found, span = _name_on(text, fragment)
        assert found == [span]

        twin = text.replace(media, "[note]")
        assert _name_on(twin, fragment)[0] == []

    def test_an_id_apart_from_a_marker_still_drops_its_name(self):
        """Control: in a turn with both markers, an ID and fragments that a
        space keeps from each marker keep the ID rule."""
        binary, media = _turn_text(LONG_RUN), _turn_text(DATA_URI)
        token = CHAIN_TOKENS["dropped"]
        text = _turn_text(
            f"Ref {token} then {LONG_RUN} {FRAGMENT_AFTER}"
            f" and {DATA_URI} {FRAGMENT_BEFORE} sent"
        )
        assert text == (
            f"Ref {token} then {binary} {FRAGMENT_AFTER}"
            f" and {media} {FRAGMENT_BEFORE} sent"
        )
        for value in (token, FRAGMENT_AFTER, FRAGMENT_BEFORE):
            assert _name_on(text, value)[0] == []

    @pytest.mark.parametrize("marked", list(MARKED))
    def test_a_marker_split_by_a_cut_still_counts(self, marked):
        """A cut can land inside a marker: a turn cut to its size can end in a
        start of one (so a fragment that a lone ``[`` follows at the end of a
        text keeps its name too), and the window ``cut_clear`` scans can start
        in an end of one. The start counts only when the scan is told the
        start may be a cut; the start of any other text is never one."""
        marker = _turn_text(MARKED[marked])
        # The split offsets where a name is not settled as expected.
        missed_at_end = []
        missed_at_start = []
        kept_without_flag = []
        for i in range(1, len(marker)):
            text = f"Run {FRAGMENT_BEFORE}-{marker[:i]}"
            found, span = _name_on(text, FRAGMENT_BEFORE)
            if found != [span]:
                missed_at_end.append(i)
            text = f"{marker[i:]}-{FRAGMENT_AFTER} sent"
            found, span = _name_on(text, FRAGMENT_AFTER, start_may_be_cut=True)
            if found != [span]:
                missed_at_start.append(i)
            if _name_on(text, FRAGMENT_AFTER)[0] != []:
                kept_without_flag.append(i)
        assert missed_at_end == []
        assert missed_at_start == []
        assert kept_without_flag == []


# Joined capitalized names in ID-shaped tokens, as (text, the part the model
# tags as a name). Text follows each token, so the token touches no edge of the
# text and the joined-name guard alone keeps the name.
JOINED_NAMES = [
    ("attached Jane_Doe_2024.pdf today", "Jane_Doe"),
    ("attached Jane_Doe_2024.pdf today", "Jane"),
    ("attached Jane_Doe_2024.pdf today", "Jane_Doe_2024"),
    ("see Mary-Jane-Watson-4b2a1c9 today", "Mary-Jane-Watson"),
    ("see Mary-Jane-Watson-4b2a1c9 today", "Watson"),
    ("ticket Order-Status-8841 shipped", "Status"),
    ("from Jane_Doe1985 today", "Jane_Doe1985"),
    ("from Jane_Doe1985 today", "Doe"),
    ("file John-Smith2024_cv.pdf today", "John-Smith"),
    ("from Jane_McDonald_42 today", "Jane_McDonald"),
    ("from Jane_McDonald_42 today", "McDonald"),
    ("from Ann-DeLuca-7 today", "Ann-DeLuca"),
    ("from J_Smith_2024 today", "J_Smith"),
    ("from J_Smith_2024 today", "J_Smith_2024"),
]


class TestRealNamesAreStillFound:
    @pytest.mark.parametrize(
        ("text", "name"),
        [
            ("Jane Doe called about her refund", "Jane Doe"),
            ("Mary-Jane Watson called", "Mary-Jane Watson"),
            ("Mary-Jane Watson called", "Jane"),
            ("Hola, soy José García.", "José García"),
            ("Please pass this to O'Brien.", "O'Brien"),
            ('{"customer":"Jane","order":8841}', "Jane"),
            ("customer=Jane&order=8841", "Jane"),
            ("Thanks, _Jane_", "Jane"),
            ("Henry 8th was king", "Henry 8th"),
            ("attached Jane_Doe_passport.pdf", "Jane_Doe"),
            ("assignee=jane_doe", "jane_doe"),
            ('"username": "john_smith"', "john_smith"),
            ("see linkedin.com/in/mary-jane-watson", "mary-jane-watson"),
            ("this is jean-luc-picard calling", "jean-luc-picard"),
            ("Jane¹ wrote this", "Jane"),
            ("张伟的订单号是12345", "张伟"),
            ("张伟25岁", "张伟"),
            ("订单8841张伟", "张伟"),
            ("张伟的订单号是12345", "张伟的订单号是12345"),
            ("张伟25岁", "张伟25岁"),
            ("订单8841张伟", "订单8841张伟"),
            ("Иванов-42 позвонил", "Иванов-42"),
            ("Генрих 8 был королём", "Генрих 8"),
            ("张伟 nightly-refund-check", "张伟 nightly-refund"),
            ("42 张伟", "42 张伟"),
            ("Хорошо, Иван", "Иван"),
            ("Ivan-Иванов2024 wrote", "Ivan-Иванов2024"),
        ],
    )
    def test_a_name_is_kept(self, text, name):
        assert _find(text, ("PERSON", name)) == [("PERSON", name)]

    @pytest.mark.parametrize(
        ("text", "name"),
        [
            ("riley: can you help me?", "riley"),
            ("Xkqwz: hi, my refund never arrived", "Xkqwz"),
            ("Speaker Xkqwzabcd said hello", "Xkqwzabcd"),
            ("Run nightly-refund-check passed", "refund-check"),
            ("from Jane42 today", "Jane42"),
            ("from Jane202 today", "Jane202"),
            ("from _Jane42_ today", "Jane42"),
            ("ask call me later", "call"),
            ("from Call_Jones today", "Call_Jones"),
            ("Tool call_ returned", "call_"),
            ("Reply msg_ was cut", "msg"),
            ("Completion chatcmpl- finished", "chatcmpl-"),
        ],
    )
    def test_a_word_that_is_not_id_shaped_is_kept(self, text, name):
        """All letters at any length, or letters and digits under 8 characters
        (edge joiners not counted), with no known ID prefix. A bare ID prefix
        with nothing after it is a word, not an ID."""
        assert _find(text, ("PERSON", name)) == [("PERSON", name)]

    @pytest.mark.parametrize(("text", "name"), JOINED_NAMES)
    def test_a_joined_capitalized_name_in_an_id_is_kept(self, text, name):
        """Two capitalized words joined by ``_`` or ``-`` stay a name inside an
        ID-shaped token, so a word pair in an ID (``Order-Status``) is kept
        too. A part ends where letters meet digits (``Doe1985``), the second
        word may start with a surname particle (``McDonald``, ``DeLuca``), and
        the first may be an initial (``J_Smith``). Text follows every token, so
        the end-of-text rule does not keep it."""
        assert _find(text, ("PERSON", name)) == [("PERSON", name)]

    @pytest.mark.parametrize(("text", "name"), JOINED_NAMES)
    def test_the_joined_name_guard_is_what_keeps_it(self, text, name):
        """With the joined-name guard forced off, each of those names is
        dropped: the token is ID-shaped, not secret-shaped, and not at an edge,
        so only the guard keeps it."""
        from tracer.utils import pii_scrubber

        with mock.patch.object(pii_scrubber, "_in_joined_name", return_value=False):
            assert _find(text, ("PERSON", name)) == []

    @pytest.mark.parametrize(
        ("text", "place"),
        [
            ("Ticket e2e-paris-x7k2 is open", "paris"),
            ("Invoice INV_2024_77 is overdue", "INV"),
        ],
    )
    def test_a_place_read_into_an_id_is_kept(self, text, place):
        """The ID rule is for names only; place findings are unchanged."""
        assert _find(text, ("LOCATION", place)) == [("LOCATION", place)]

    def test_a_name_beside_an_email_with_digits_is_kept(self):
        email = "jd42@example.com"
        found = _find(
            f"Jane Doe <{email}>",
            ("PERSON", "Jane Doe"),
            ("EMAIL_ADDRESS", email, 1.0),
        )
        assert found == [("PERSON", "Jane Doe"), ("EMAIL_ADDRESS", email)]

    @pytest.mark.parametrize(
        ("text", "place"),
        [
            ("Ship it to 221B Baker Street", "221B Baker Street"),
            ("The postcode is SW1A 1AA", "SW1A 1AA"),
            ("i live in stratford-upon-avon", "stratford-upon-avon"),
            ("i live in stratford-upon-avon", "avon"),
            ("Flat-302, Sector-62, Noida", "Flat-302"),
            ("Flat-302, Sector-62, Noida", "Sector-62"),
            ("Unit#12B, 5 Main St", "Unit#12B"),
            ("東京都港区1-2-3", "東京都港区1"),
        ],
    )
    def test_a_whole_place_or_a_place_without_an_id_is_kept(self, text, place):
        assert _find(text, ("LOCATION", place)) == [("LOCATION", place)]


def test_the_language_model_reads_no_name_into_a_reference_id():
    """With the real engines: no name is found in the ID, and the email is. A
    smoke check only, as whether the model reads a name into this ID depends on
    its random suffix; the stand-in analyzer cases above cover the rule."""
    from tracer.utils.pii_scrubber import find_pii

    (found,) = find_pii([SIM_TEXT])

    id_end = SIM_TEXT.index(":")
    assert not [f for f in found if f.entity == "PERSON" and f.start < id_end]
    assert ("EMAIL_ADDRESS", "jane.doe@example.com") in [
        (f.entity, f.value) for f in found
    ]


def test_the_key_recognizer_still_finds_a_key_after_a_token_label():
    """With the real engines: a key-shaped token is still found as a key."""
    from tracer.utils.pii_scrubber import find_pii

    key = "sk-live-Jx7Qm2Lp9Rt4Vw8Yz1Bc5Df"
    (found,) = find_pii([f"Xk7pQ2mZ9r: use Bearer {key} for the call"])

    assert ("API_KEY", key) in [(f.entity, f.value) for f in found]


class TestIngestRedactionIsUnchanged:
    """The ID rule applies to ``find_pii`` only. Trace ingest redaction
    (``scrub_pii_in_string``, used by the batch, single-span and Langfuse paths)
    never consults it and keeps its own entity list, which has no names."""

    HANDLE = "ping @JaneDoe92 or mail jane.doe92@example.com"

    def _scrub(self, analyzer_results):
        from tracer.utils import pii_scrubber

        analyzer = mock.Mock()
        analyzer.analyze.return_value = analyzer_results
        anonymizer = mock.Mock()
        anonymizer.anonymize.return_value = SimpleNamespace(
            text="ping @JaneDoe92 or mail <EMAIL_ADDRESS>"
        )
        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(pii_scrubber, "_analyzer", analyzer),
            mock.patch.object(pii_scrubber, "_anonymizer", anonymizer),
            mock.patch.object(
                pii_scrubber,
                "_is_reference_id",
                side_effect=AssertionError("ingest must not use the ID rule"),
            ),
        ):
            stored = pii_scrubber.scrub_pii_in_string(self.HANDLE, strict=True)
        return analyzer, anonymizer, stored

    def test_ingest_never_consults_the_id_rule(self):
        start = self.HANDLE.index("jane.doe92@")
        email = SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=start, end=len(self.HANDLE), score=1.0
        )

        analyzer, anonymizer, stored = self._scrub([email])

        # Every analyzer result reaches the anonymizer unfiltered.
        assert anonymizer.anonymize.call_args.kwargs["analyzer_results"] == [email]
        assert stored == "ping @JaneDoe92 or mail <EMAIL_ADDRESS>"

    def test_ingest_entity_list_is_unchanged(self):
        from tracer.utils import pii_scrubber

        analyzer, _anonymizer, _stored = self._scrub([])

        requested = analyzer.analyze.call_args.kwargs["entities"]
        assert requested == list(pii_scrubber._ENTITY_OPERATORS)
        assert "PERSON" not in requested
        assert "LOCATION" not in requested
