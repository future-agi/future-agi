"""find_pii leaves reference IDs and tokens alone that the language model
reads a name or a place into, and keeps finding real names."""

import sys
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


def _find(text, *tags):
    """``find_pii`` on *text* with a stand-in analyzer that reports each tag
    ``(entity, value[, score])`` where *value* first appears in *text*."""
    from tracer.utils import pii_scrubber

    results = []
    for entity, value, *score in tags:
        start = text.index(value)
        results.append(
            SimpleNamespace(
                entity_type=entity,
                start=start,
                end=start + len(value),
                score=score[0] if score else 0.85,
            )
        )
    engine = mock.Mock()
    engine.analyze_iterator.return_value = [results]
    presidio = SimpleNamespace(BatchAnalyzerEngine=mock.Mock(return_value=engine))
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.dict(sys.modules, {"presidio_analyzer": presidio}),
    ):
        (found,) = pii_scrubber.find_pii([text])
    assert all(text[f.start : f.end] == f.value for f in found)
    return [(f.entity, f.value) for f in found]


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
            ("Run nightly-refund-check passed", "refund-check"),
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
        ],
    )
    def test_a_name_read_into_an_id_is_dropped(self, text, tag):
        assert _find(text, ("PERSON", tag)) == []

    @pytest.mark.parametrize(
        ("text", "tag"),
        [
            ("Ticket e2e-paris-x7k2 is open", "paris"),
            ("Invoice INV_2024_77 is overdue", "INV"),
        ],
    )
    def test_a_place_read_into_an_id_is_dropped(self, text, tag):
        assert _find(text, ("LOCATION", tag)) == []

    def test_an_email_next_to_an_id_is_still_found(self):
        email = "jane.doe@example.com"
        found = _find(
            SIM_TEXT, ("PERSON", "refund-xkqwz"), ("EMAIL_ADDRESS", email, 1.0)
        )
        assert found == [("EMAIL_ADDRESS", email)]

    def test_a_dropped_name_does_not_hide_a_value_it_overlapped(self):
        key = "sk-live-abcdefghij1234567890klmn"
        found = _find(
            f"key {key}", ("PERSON", "abcdefghij", 0.95), ("API_KEY", key, 0.9)
        )
        assert found == [("API_KEY", key)]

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
        ],
    )
    def test_a_name_is_kept(self, text, name):
        assert _find(text, ("PERSON", name)) == [("PERSON", name)]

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
    """With the real engines: the ID stays whole, and the email is found. A
    smoke check only, as whether the model reads a name into this ID depends on
    its random suffix; the stand-in analyzer cases above cover the rule."""
    from tracer.utils.pii_scrubber import find_pii

    (found,) = find_pii([SIM_TEXT])

    id_end = SIM_TEXT.index(":")
    assert not [
        f for f in found if f.entity in ("PERSON", "LOCATION") and f.start < id_end
    ]
    assert ("EMAIL_ADDRESS", "jane.doe@example.com") in [
        (f.entity, f.value) for f in found
    ]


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
