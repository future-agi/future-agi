"""Tests for tracer.utils.pii_scrubber."""

import base64
import contextlib
import json
import time
import traceback
from collections import Counter
from itertools import pairwise
from unittest import mock

import pytest


@pytest.fixture(autouse=True)
def _reset_engines():
    """Reset module-level singletons between tests."""
    from tracer.utils import pii_scrubber

    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False
    yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


# ---------------------------------------------------------------------------
# _ensure_engines — init-failure latch
# ---------------------------------------------------------------------------
class TestEnsureEnginesLatch:
    """The fail-closed batch path makes the latch load-bearing: it must only
    stick for failures that can never resolve without a rebuild/restart."""

    @staticmethod
    def _patch_analyzer(side_effect):
        return mock.patch("presidio_analyzer.AnalyzerEngine", side_effect=side_effect)

    def test_import_error_latches_permanently(self):
        from tracer.utils import pii_scrubber

        with self._patch_analyzer(ImportError("No module named presidio_analyzer")):
            assert pii_scrubber._ensure_engines() is False
        assert pii_scrubber._INIT_FAILED is True

        # Latched: no re-initialisation attempt on subsequent calls.
        with self._patch_analyzer(AssertionError("must not retry")):
            assert pii_scrubber._ensure_engines() is False

    def test_missing_spacy_model_latches_permanently(self):
        from tracer.utils import pii_scrubber

        with self._patch_analyzer(OSError("[E050] Can't find model 'en_core_web_sm'.")):
            assert pii_scrubber._ensure_engines() is False
        assert pii_scrubber._INIT_FAILED is True

    def test_transient_failure_does_not_latch_and_retries(self):
        from tracer.utils import pii_scrubber

        with self._patch_analyzer(MemoryError("model load OOM")):
            assert pii_scrubber._ensure_engines() is False
        assert pii_scrubber._INIT_FAILED is False
        assert pii_scrubber._analyzer is None
        assert pii_scrubber._anonymizer is None

        # Next call re-attempts and succeeds with the real engines.
        assert pii_scrubber._ensure_engines() is True
        assert pii_scrubber._analyzer is not None
        assert pii_scrubber._anonymizer is not None

    def test_transient_os_error_does_not_latch(self):
        from tracer.utils import pii_scrubber

        # An OSError that is *not* spaCy's missing-model code (e.g. file
        # contention on first load) must be retried, not latched.
        with self._patch_analyzer(PermissionError("resource temporarily locked")):
            assert pii_scrubber._ensure_engines() is False
        assert pii_scrubber._INIT_FAILED is False

    def test_half_initialised_state_is_never_published(self):
        from tracer.utils import pii_scrubber

        with mock.patch(
            "presidio_anonymizer.AnonymizerEngine",
            side_effect=RuntimeError("anonymizer boom"),
        ):
            assert pii_scrubber._ensure_engines() is False
        # Analyzer construction succeeded, but must not be exposed alone.
        assert pii_scrubber._analyzer is None
        assert pii_scrubber._anonymizer is None
        assert pii_scrubber._INIT_FAILED is False

    def test_is_permanent_init_error_classification(self):
        from tracer.utils.pii_scrubber import _is_permanent_init_error

        assert _is_permanent_init_error(ImportError("x")) is True
        assert _is_permanent_init_error(ModuleNotFoundError("x")) is True
        assert _is_permanent_init_error(OSError("[E050] Can't find model")) is True
        assert _is_permanent_init_error(OSError("disk I/O error")) is False
        assert _is_permanent_init_error(MemoryError()) is False
        assert _is_permanent_init_error(RuntimeError("x")) is False


# ---------------------------------------------------------------------------
# scrub_pii_in_string
# ---------------------------------------------------------------------------
class TestScrubPiiInString:
    def test_email(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        result = scrub_pii_in_string("Contact john@example.com for info")
        assert "<EMAIL_ADDRESS>" in result
        assert "john@example.com" not in result

    def test_phone(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        result = scrub_pii_in_string("Call 555-123-4567 now")
        assert "<PHONE_NUMBER>" in result
        assert "555-123-4567" not in result

    def test_credit_card(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        result = scrub_pii_in_string("Card: 4111 1111 1111 1111")
        assert "<CREDIT_CARD>" in result
        assert "4111" not in result

    def test_ssn(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        # Note: Presidio's US_SSN recognizer has limited detection with
        # en_core_web_sm. With en_core_web_lg it performs better.
        # We verify at minimum that the function doesn't crash.
        result = scrub_pii_in_string("SSN: 123-45-6789")
        assert isinstance(result, str)

    def test_ip_address(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        result = scrub_pii_in_string("Server at 192.168.1.100 is down")
        assert "<IP_ADDRESS>" in result
        assert "192.168.1.100" not in result

    def test_no_pii(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        text = "Hello, this is a normal sentence."
        assert scrub_pii_in_string(text) == text

    def test_empty_string(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        assert scrub_pii_in_string("") == ""

    def test_fail_open_on_error(self):
        # Force analyzer to raise
        from tracer.utils import pii_scrubber
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        pii_scrubber._ensure_engines()
        original_analyze = pii_scrubber._analyzer.analyze
        pii_scrubber._analyzer.analyze = mock.Mock(side_effect=RuntimeError("boom"))
        result = scrub_pii_in_string("test@example.com")
        assert result == "test@example.com"
        pii_scrubber._analyzer.analyze = original_analyze


# ---------------------------------------------------------------------------
# find_pii — the redaction preview; it never fails open
# ---------------------------------------------------------------------------
class TestFindPii:
    def test_finds_each_value_with_its_place_and_token(self):
        from tracer.utils.pii_scrubber import find_pii

        text = "Mail john@example.com or call 555-123-4567"
        (found,) = find_pii([text])

        emails = [f for f in found if f.entity == "EMAIL_ADDRESS"]
        assert [(f.value, f.replacement) for f in emails] == [
            ("john@example.com", "<EMAIL_ADDRESS>")
        ]
        assert all(text[f.start : f.end] == f.value for f in found)
        assert [f.start for f in found] == sorted(f.start for f in found)

    def test_one_list_of_findings_per_text_in_order(self):
        from tracer.utils.pii_scrubber import find_pii

        found = find_pii(["nothing here", "", "write to a@b.co"])

        assert [len(hits) for hits in found[:2]] == [0, 0]
        assert [f.value for f in found[2]] == ["a@b.co"]

    def test_finds_names_though_ingestion_keeps_them(self):
        from tracer.utils.pii_scrubber import find_pii

        (found,) = find_pii(["My name is Riley Shaw."])

        assert any(f.entity == "PERSON" and "Riley" in f.value for f in found)

    def test_findings_never_overlap(self):
        from tracer.utils.pii_scrubber import find_pii

        (found,) = find_pii(
            ["Contact jane.doe@example.com at 10.0.0.1 or 555-123-4567"]
        )

        assert all(a.end <= b.start for a, b in pairwise(found))

    def test_nothing_to_find(self):
        from tracer.utils.pii_scrubber import find_pii

        assert find_pii(["Hello, this is a normal sentence."]) == [[]]
        assert find_pii([]) == []

    def test_no_engines_is_none_not_nothing_found(self):
        from tracer.utils import pii_scrubber
        from tracer.utils.pii_scrubber import find_pii

        with mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False):
            assert find_pii(["john@example.com"]) is None

    def test_a_failed_analysis_is_none_not_nothing_found(self):
        from tracer.utils.pii_scrubber import find_pii

        with mock.patch(
            "presidio_analyzer.BatchAnalyzerEngine.analyze_iterator",
            side_effect=RuntimeError("boom"),
        ):
            assert find_pii(["john@example.com"]) is None

    def test_underscore_separated_suffix_leaves_identifier_unredacted_and_redacts_email(
        self,
    ):
        from tracer.utils.pii_scrubber import find_pii, redact

        # Control: the old base-36 (mx96y18z) and all-digit hex (19987654321) suffixes at
        # these instants trip Presidio PERSON and PHONE_NUMBER recognizers on this model.
        old_base36_ask = (
            "e2e-sim55-refund-0-mx96y18z: my refund never arrived, "
            "write to e2e-sim55-0-mx96y18z@example.com"
        )
        old_hex_ask = (
            "User: e2e-ask-0-19987654321-a: my refund never arrived, "
            "write to e2e-0-19987654321@example.com\n"
            "Agent: I have issued a second refund."
        )
        old_results = find_pii([old_base36_ask, old_hex_ask])
        assert old_results is not None
        assert any(
            f.entity == "PERSON" and f.value == "mx96y18z" for f in old_results[0]
        )
        assert "e2e-sim55-refund-0-mx96y18z" not in redact(
            old_base36_ask, old_results[0]
        )
        assert any(
            f.entity == "PHONE_NUMBER" and f.value == "0-19987654321"
            for f in old_results[1]
        )

        # Same two millisecond instants plus phone-, card-, and IP-shaped digit runs.
        instants = (
            1796401288403,
            1758913184545,
            1415555013400,
            4111111111111,
            1998765432100,
            1921680010010,
        )
        cases: list[tuple[str, str | None, str]] = []
        for worker in (0, 12):
            worker_token = "_".join(str(worker))
            for ms in instants:
                suffix = f"{worker_token}-{'_'.join(str(ms))}"
                refund = f"e2e-sim55-refund-{suffix}"
                sim55_email = f"e2e-sim55-{suffix}@example.com"
                cases.append(
                    (
                        refund,
                        sim55_email,
                        f"{refund}: my refund never arrived, write to {sim55_email}",
                    )
                )
                epoch_name = f"e2e-sim52-{suffix}-0"
                cases.append(
                    (
                        epoch_name,
                        None,
                        f"User: {epoch_name}: where is my parcel?\nAgent: It left the depot today.",
                    )
                )
                observe_ask = f"e2e-ask-a-{suffix}"
                observe_email = f"e2e-{suffix}@example.com"
                cases.append(
                    (
                        observe_ask,
                        observe_email,
                        f"{observe_ask}: my refund never arrived, write to {observe_email}",
                    )
                )
                reply = f"e2e-reply-0-{suffix}"
                cases.append((reply, None, reply))

        results = find_pii([text for _, _, text in cases])
        assert results is not None
        for (token, email, text), found in zip(cases, results, strict=True):
            expected = [("EMAIL_ADDRESS", email)] if email is not None else []
            assert [(f.entity, f.value) for f in found] == expected
            redacted = redact(text, found)
            assert token in redacted
            if email is not None:
                assert email not in redacted
                assert "<EMAIL_ADDRESS>" in redacted


# ---------------------------------------------------------------------------
# find_pii_basic — the fixed-shape stand-in for a server without Presidio
# ---------------------------------------------------------------------------
class TestFindPiiBasic:
    def _entities(self, text):
        from tracer.utils.pii_scrubber import find_pii_basic

        (found,) = find_pii_basic([text])
        assert all(text[f.start : f.end] == f.value for f in found)
        return [(f.entity, f.value) for f in found]

    def test_fixed_shape_values(self):
        assert self._entities(
            "jane.doe@example.com, +1 415-555-0134, 123-45-6789, 10.0.0.12, "
            "sk-live-abcdefghijklmnopqrstuvwx"
        ) == [
            ("EMAIL_ADDRESS", "jane.doe@example.com"),
            ("PHONE_NUMBER", "+1 415-555-0134"),
            ("US_SSN", "123-45-6789"),
            ("IP_ADDRESS", "10.0.0.12"),
            ("API_KEY", "sk-live-abcdefghijklmnopqrstuvwx"),
        ]

    def test_a_card_number_must_pass_the_luhn_check(self):
        assert self._entities("card 4111 1111 1111 1111") == [
            ("CREDIT_CARD", "4111 1111 1111 1111")
        ]
        assert self._entities("order 4111 1111 1111 1112") == []

    def test_it_finds_no_names(self):
        assert self._entities("My name is Riley Shaw.") == []


# ---------------------------------------------------------------------------
# scrub_pii_in_value
# ---------------------------------------------------------------------------
class TestScrubPiiInValue:
    def test_plain_string(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        result = scrub_pii_in_value("Email: test@example.com")
        assert "<EMAIL_ADDRESS>" in result

    def test_json_string(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        data = json.dumps({"content": "Contact john@example.com"})
        result = scrub_pii_in_value(data)
        parsed = json.loads(result)
        assert "<EMAIL_ADDRESS>" in parsed["content"]

    def test_dict(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        result = scrub_pii_in_value({"text": "Email: a@b.com", "count": 42})
        assert "<EMAIL_ADDRESS>" in result["text"]
        assert result["count"] == 42

    def test_list(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        result = scrub_pii_in_value(["a@b.com", "clean", 42])
        assert "<EMAIL_ADDRESS>" in result[0]
        assert result[1] == "clean"
        assert result[2] == 42

    def test_nested_dict(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        data = {"messages": [{"content": "user@test.com"}]}
        result = scrub_pii_in_value(data)
        assert "<EMAIL_ADDRESS>" in result["messages"][0]["content"]

    def test_non_string_passthrough(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        assert scrub_pii_in_value(42) == 42
        assert scrub_pii_in_value(3.14) == 3.14
        assert scrub_pii_in_value(True) is True
        assert scrub_pii_in_value(None) is None


# ---------------------------------------------------------------------------
# _is_content_key
# ---------------------------------------------------------------------------
class TestIsContentKey:
    def test_content_keys(self):
        from tracer.utils.pii_scrubber import _is_content_key

        assert _is_content_key("fi.input.value") is True
        assert _is_content_key("fi.output.value") is True
        assert _is_content_key("gen_ai.input.messages") is True
        assert _is_content_key("fi.llm.message.content") is True
        assert _is_content_key("user.query") is True
        assert _is_content_key("fi.completion") is True

    def test_structural_keys(self):
        from tracer.utils.pii_scrubber import _is_content_key

        assert _is_content_key("gen_ai.request.model") is False
        assert _is_content_key("fi.span.kind") is False
        assert _is_content_key("gen_ai.response.finish_reason") is False
        assert _is_content_key("fi.tool_call_id") is False

    def test_tool_call_arguments_are_content(self):
        from tracer.utils.pii_scrubber import _is_content_key, scrub_span_attributes

        prefix = "llm.output_messages.0.message.tool_calls.0.tool_call.function"
        name_key, arguments_key = f"{prefix}.name", f"{prefix}.arguments"
        arguments = json.dumps({"to": "jane.doe@example.com"})

        assert _is_content_key(arguments_key) is True
        assert _is_content_key(name_key) is False
        scrubbed = scrub_span_attributes(
            {name_key: "send_email", arguments_key: arguments}, strict=True
        )

        assert scrubbed == {
            name_key: "send_email",
            arguments_key: json.dumps({"to": "<EMAIL_ADDRESS>"}),
        }

    def test_unverified_skill_read_name_is_content(self):
        from tracer.utils.pii_scrubber import _is_content_key

        # The name comes from tool arguments, so it is scanned like them, even
        # though it ends in ".name". The other marker keys hold fixed values.
        assert _is_content_key("fi.external.skill_read.name") is True
        assert _is_content_key("fi.external.skill_read.evidence") is False
        assert _is_content_key("fi.external.skill_read.tool") is False

    @pytest.mark.parametrize(
        "arguments_key",
        [
            "gen_ai.completion.0.tool_calls.0.function.arguments",
            "llm.tool_calls.0.function.arguments",
            "conversation.transcript.3.tool_calls.0.tool_call.function.arguments",
        ],
    )
    def test_tool_call_arguments_without_message_in_the_key_are_content(
        self, arguments_key
    ):
        from tracer.utils.pii_scrubber import _is_content_key, scrub_span_attributes

        name_key = arguments_key.removesuffix(".arguments") + ".name"
        arguments = json.dumps({"to": "jane.doe@example.com"})

        assert "message" not in arguments_key
        assert _is_content_key(arguments_key) is True
        assert _is_content_key(name_key) is False
        scrubbed = scrub_span_attributes(
            {name_key: "send_email", arguments_key: arguments}, strict=True
        )

        assert scrubbed == {
            name_key: "send_email",
            arguments_key: json.dumps({"to": "<EMAIL_ADDRESS>"}),
        }


# ---------------------------------------------------------------------------
# The keys conversion stores as a span's input and output
# ---------------------------------------------------------------------------
CONVERSION_KEYS = ("fi.llm.input", "fi.llm.output", "raw.input", "raw.output")
# The adapters' copies of the input and output text.
ADAPTER_COPY_KEYS = ("query", "response")
# OTel GenAI attributes the adapter keeps, which hold model or user text.
GENAI_TEXT_KEYS = (
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "gen_ai.system_instructions",
)


class TestConversionKeys:
    """Conversion stores these keys as the span's input and output columns, and
    the adapters copy the input and output text to ``query`` and ``response``,
    so the scrub selects them by their whole names."""

    RAW = "Escalations go to jane.doe@example.com"
    SCRUBBED = "Escalations go to <EMAIL_ADDRESS>"

    @pytest.mark.parametrize(
        "key", CONVERSION_KEYS + ADAPTER_COPY_KEYS + GENAI_TEXT_KEYS
    )
    def test_each_key_is_scrubbed(self, key):
        from tracer.utils.pii_scrubber import _is_content_key, scrub_span_attributes

        assert _is_content_key(key) is True
        scrubbed = scrub_span_attributes(
            {key: self.RAW, "fi.span.kind": "LLM"}, strict=True
        )

        assert scrubbed == {key: self.SCRUBBED, "fi.span.kind": "LLM"}

    def test_a_disabled_project_keeps_them(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        attributes = dict.fromkeys(CONVERSION_KEYS + ADAPTER_COPY_KEYS, self.RAW)
        spans = [{"project_name": "proj", "attributes": dict(attributes)}]
        scrub_pii_in_span_batch(spans, {"proj": False})

        assert spans[0]["attributes"] == attributes

    def test_longer_sibling_keys_keep_their_handling(self):
        from tracer.utils.pii_scrubber import _is_content_key, scrub_span_attributes

        # A whole-name match: a key that only starts with one of them is judged
        # by the other rules, as before.
        assert _is_content_key("fi.llm.input_messages") is True  # "message"
        assert _is_content_key("raw.input_tokens") is False
        assert _is_content_key("fi.llm.output_tokens") is False
        role = "fi.llm.input_messages.0.message.role"
        scrubbed = scrub_span_attributes(
            {"fi.llm.input_messages": self.RAW, role: self.RAW}, strict=True
        )

        assert scrubbed == {"fi.llm.input_messages": self.SCRUBBED, role: self.RAW}


# ---------------------------------------------------------------------------
# scrub_pii_in_span_batch
# ---------------------------------------------------------------------------
class TestScrubPiiInSpanBatch:
    @pytest.mark.parametrize("encoded", [False, True])
    def test_nested_member_name_collisions_preserve_all_values(self, encoded):
        from tracer.utils import pii_scrubber

        token = "<EMAIL_ADDRESS>"
        content = [{"a@example.com": 1, "b@example.com": 2, token: 3, f"{token}_2": 4}]
        attributes = {
            "fi.input.value": json.dumps(content) if encoded else content,
            "gen_ai.response.id": "a@example.com",
        }

        def scrub(text, *, strict):
            assert strict
            assert text not in attributes  # attribute names are structural
            return token if "@" in text else text

        with mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scrub):
            result = pii_scrubber.scrub_span_attributes(attributes, strict=True)

        output = result["fi.input.value"]
        assert (json.loads(output) if encoded else output) == [
            {f"{token}_3": 1, f"{token}_4": 2, token: 3, f"{token}_2": 4}
        ]
        assert result["gen_ai.response.id"] == "a@example.com"

    def test_enabled_project_fails_closed_when_engines_unavailable(self):
        from tracer.utils.pii_scrubber import PIIScrubError, scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj",
                "attributes": {"fi.input.value": "Email: a@b.com"},
            }
        ]
        with mock.patch(
            "tracer.utils.pii_scrubber._ensure_engines", return_value=False
        ):
            # A PIIScrubError, so trace ingestion retries the batch.
            with pytest.raises(PIIScrubError, match="EXTRAS=pii"):
                scrub_pii_in_span_batch(spans, {"proj": True})

        assert spans[0]["attributes"]["fi.input.value"] == "Email: a@b.com"

    @staticmethod
    def _engines(*, analyze=None, anonymize=None):
        """Ready stand-in engines; ``analyze``/``anonymize`` are side effects."""
        from tracer.utils import pii_scrubber

        analyzer = mock.Mock()
        analyzer.analyze = mock.Mock(side_effect=analyze, return_value=[mock.Mock()])
        anonymizer = mock.Mock()
        anonymizer.anonymize = mock.Mock(side_effect=anonymize)
        pii_scrubber._analyzer = analyzer
        pii_scrubber._anonymizer = anonymizer
        return mock.patch.object(pii_scrubber, "_get_operator_config", return_value={})

    @pytest.mark.parametrize(
        "failure",
        [
            {"analyze": RuntimeError("engine crashed")},
            {"analyze": MemoryError("model evicted")},
            {"anonymize": RuntimeError("anonymizer failed")},
        ],
        ids=["analysis", "memory", "anonymization"],
    )
    def test_a_failure_a_retry_may_clear_rejects_the_batch(self, failure):
        # With the engines installed, an engine failure must not keep the raw
        # value; the batch is rejected so its retry can scrub it.
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj",
                "attributes": {"fi.input.value": "Email: a@b.com"},
            }
        ]
        with self._engines(**failure):
            with pytest.raises(RuntimeError) as raised:
                scrub_pii_in_span_batch(spans, {"proj": True})

        assert type(raised.value).__name__ == "PIIScrubError"
        assert "a@b.com" not in str(raised.value)

    @pytest.mark.parametrize(
        "error, reason",
        [
            (
                ValueError("[E088] Text of length 1000001 exceeds maximum of 1000000."),
                "too_long",
            ),
            (
                UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"),
                "undecodable",
            ),
        ],
        ids=["too-long", "undecodable"],
    )
    def test_a_value_that_can_never_be_scanned_is_masked_and_the_batch_kept(
        self, error, reason
    ):
        # A retry would fail the same way and drop every other span with it.
        from tracer.utils import pii_scrubber
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        unscannable = "Email: a@b.com, and much more than spaCy will read"
        spans = [
            {
                "project_name": "proj",
                "attributes": {"fi.input.value": unscannable, "fi.span.kind": "LLM"},
            },
            {"project_name": "proj", "attributes": {"fi.output.value": "all good"}},
        ]

        def analyze(text, **kwargs):
            if text == unscannable:
                raise error
            return []

        with (
            self._engines(analyze=analyze),
            mock.patch.object(pii_scrubber, "logger") as log,
        ):
            scrub_pii_in_span_batch(spans, {"proj": True})

        assert spans[0]["attributes"] == {
            "fi.input.value": "[REDACTED: could not be scanned]",
            "fi.span.kind": "LLM",
        }
        assert spans[1]["attributes"] == {"fi.output.value": "all good"}
        log.warning.assert_called_once_with("pii_scrub_value_masked", reason=reason)

    def test_a_failure_carries_no_text_of_the_value_in_its_traceback(self):
        # Engine errors can quote their input; the chained cause would carry it into
        # the ingestion log (format_exc) and the task's failure record.
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj",
                "attributes": {"fi.input.value": "mail jane@example.com"},
            }
        ]
        with self._engines(
            analyze=RuntimeError("cannot parse 'mail jane@example.com'")
        ):
            with pytest.raises(RuntimeError) as raised:
                scrub_pii_in_span_batch(spans, {"proj": True})

        assert raised.value.__cause__ is None
        assert "jane@example.com" not in "".join(
            traceback.format_exception(raised.value)
        )

    def test_a_json_encoded_value_fails_closed_too(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj",
                "resource_attributes": {
                    "fi.input.value": json.dumps({"messages": ["mail a@b.com"]})
                },
            }
        ]
        with self._engines(analyze=ValueError("boom")):
            with pytest.raises(RuntimeError) as raised:
                scrub_pii_in_span_batch(spans, {"proj": True})

        assert type(raised.value).__name__ == "PIIScrubError"

    def test_a_disabled_project_is_untouched_when_the_engines_fail(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj",
                "attributes": {"fi.input.value": "Email: a@b.com"},
            }
        ]
        with self._engines(analyze=ValueError("boom")):
            scrub_pii_in_span_batch(spans, {"proj": False})

        assert spans[0]["attributes"]["fi.input.value"] == "Email: a@b.com"

    def test_explicit_callers_stay_best_effort(self):
        from tracer.utils.pii_scrubber import scrub_span_attributes

        with self._engines(analyze=ValueError("boom")):
            with mock.patch(
                "tracer.utils.pii_scrubber._ensure_engines", return_value=True
            ):
                scrubbed = scrub_span_attributes({"fi.input.value": "a@b.com"})

        assert scrubbed == {"fi.input.value": "a@b.com"}

    def test_disabled_projects_do_not_require_engines(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj",
                "attributes": {"fi.input.value": "Email: a@b.com"},
            }
        ]
        with mock.patch("tracer.utils.pii_scrubber._ensure_engines") as ensure_engines:
            scrub_pii_in_span_batch(spans, {"proj": False})

        ensure_engines.assert_not_called()

    def test_scrubs_enabled_project_only(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj-a",
                "attributes": {"fi.input.value": "Email: a@b.com"},
            },
            {
                "project_name": "proj-b",
                "attributes": {"fi.input.value": "Email: c@d.com"},
            },
        ]
        settings = {"proj-a": True, "proj-b": False}
        scrub_pii_in_span_batch(spans, settings)

        # proj-a should be scrubbed
        assert "<EMAIL_ADDRESS>" in spans[0]["attributes"]["fi.input.value"]
        # proj-b should be untouched
        assert "c@d.com" in spans[1]["attributes"]["fi.input.value"]

    def test_missing_project_name_skipped(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [{"attributes": {"fi.input.value": "a@b.com"}}]
        scrub_pii_in_span_batch(spans, {})
        assert spans[0]["attributes"]["fi.input.value"] == "a@b.com"

    def test_skips_non_content_keys(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [
            {
                "project_name": "proj",
                "attributes": {
                    "fi.span.kind": "LLM",
                    "fi.input.value": "a@b.com",
                },
            },
        ]
        scrub_pii_in_span_batch(spans, {"proj": True})
        assert spans[0]["attributes"]["fi.span.kind"] == "LLM"
        assert "<EMAIL_ADDRESS>" in spans[0]["attributes"]["fi.input.value"]

    @staticmethod
    def _event_spans():
        return [
            {
                "project_name": "proj",
                "attributes": {"fi.span.kind": "LLM"},
                "events": [
                    {
                        "name": "gen_ai.choice",
                        "timestamp": "2026-12-04T10:00:00",
                        "attributes": {
                            "index": 0,
                            "answer": "Write to jane.doe@example.com",
                        },
                    },
                    {
                        "name": "exception",
                        "timestamp": "2026-12-04T10:00:01",
                        "attributes": {
                            "exception.type": "ValueError",
                            "exception.message": "No account for jane.doe@example.com",
                            "exception.stacktrace": (
                                "Traceback:\nValueError: jane.doe@example.com"
                            ),
                        },
                    },
                ],
            }
        ]

    def test_event_attributes_are_scrubbed_under_any_name(self):
        from tracer.utils.pii_scrubber import _is_content_key, scrub_pii_in_span_batch

        # Event attribute names are free text, so values of other keys are scanned.
        assert not _is_content_key("answer")
        assert not _is_content_key("exception.stacktrace")
        spans = self._event_spans()

        scrub_pii_in_span_batch(spans, {"proj": True})

        choice, exception = spans[0]["events"]
        assert choice == {
            "name": "gen_ai.choice",
            "timestamp": "2026-12-04T10:00:00",
            "attributes": {"index": 0, "answer": "Write to <EMAIL_ADDRESS>"},
        }
        assert exception["name"] == "exception"
        assert exception["timestamp"] == "2026-12-04T10:00:01"
        attributes = exception["attributes"]
        assert attributes["exception.type"] == "ValueError"
        assert attributes["exception.message"] == "No account for <EMAIL_ADDRESS>"
        assert "<EMAIL_ADDRESS>" in attributes["exception.stacktrace"]
        assert "jane.doe@example.com" not in json.dumps(spans)

    def test_events_of_a_disabled_project_are_unchanged(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = self._event_spans()
        scrub_pii_in_span_batch(spans, {"proj": False})

        assert spans == self._event_spans()

    def test_event_attributes_that_are_not_a_dict_are_left_as_sent(self):
        from tracer.utils import pii_scrubber

        def events():
            return [
                {"name": "log", "attributes": "mail jane.doe@example.com"},
                {"name": "log", "attributes": None},
                {"name": "log"},
                "mail jane.doe@example.com",
            ]

        spans = [{"project_name": "proj", "events": events()}]
        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(pii_scrubber, "scrub_pii_in_string") as scanned,
        ):
            pii_scrubber.scrub_pii_in_span_batch(spans, {"proj": True})

        assert spans[0]["events"] == events()
        scanned.assert_not_called()


# ---------------------------------------------------------------------------
# bulk_create_observation_span_task — a project name that is not a string
# ---------------------------------------------------------------------------
def test_a_non_string_project_name_is_scrubbed_and_stored_as_a_string():
    from tracer.utils import trace_ingestion

    spans = [{"project_name": 123, "project_type": "observe", "attributes": {}}]
    with (
        mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
        mock.patch.object(
            trace_ingestion.transaction, "atomic", contextlib.nullcontext
        ),
        mock.patch.object(
            trace_ingestion.payload_storage, "retrieve", return_value=b"x"
        ),
        mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
        mock.patch.object(trace_ingestion, "_parse_otel_request", return_value=spans),
        mock.patch.object(trace_ingestion, "normalize_span_attributes"),
        mock.patch.object(
            trace_ingestion,
            "get_pii_settings_for_projects",
            return_value={"123": True},
        ) as settings,
        mock.patch.object(trace_ingestion, "scrub_pii_in_span_batch") as scrub,
        mock.patch.object(
            trace_ingestion,
            "bulk_convert_otel_spans_to_observation_spans",
            return_value=[],
        ) as converted,
    ):
        trace_ingestion.bulk_create_observation_span_task._original_func(
            "payload:in", "org", "user", "ws", "protobuf"
        )

    settings.assert_called_once_with({("123", "observe")}, "org", "ws")
    # The third argument holds the batch's scrub results for the later scrubs.
    scrub.assert_called_once_with(spans, {"123": True}, mock.ANY)
    assert spans[0]["project_name"] == "123"
    converted.assert_called_once_with(spans, "org", "user", "ws", pricing_models={})


# ---------------------------------------------------------------------------
# Resource attributes as the OTLP request parser writes them
# ---------------------------------------------------------------------------
class TestParsedResourceAttributes:
    """The parser keeps resource attributes under ``resource.attributes``; the
    batch scrub must reach them there, so the converted span stores no raw value."""

    RAW = "Escalations go to jane.doe@example.com"

    @staticmethod
    def _kv(key, value):
        from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

        return KeyValue(key=key, value=AnyValue(string_value=value))

    @staticmethod
    def _int_kv(key, value):
        from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

        return KeyValue(key=key, value=AnyValue(int_value=value))

    def _parsed(self, events=()):
        """A protobuf OTLP export, read the way the ingestion task reads one."""
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
        from opentelemetry.proto.resource.v1.resource_pb2 import Resource
        from opentelemetry.proto.trace.v1.trace_pb2 import (
            ResourceSpans,
            ScopeSpans,
            Span,
        )

        from tracer.utils.parsers import deserialize_trace_payload
        from tracer.utils.trace_ingestion import _parse_otel_request

        span = Span(
            trace_id=b"\x01" * 16,
            span_id=b"\x02" * 8,
            name="chat",
            start_time_unix_nano=1792024600000000000,
            end_time_unix_nano=1792024601000000000,
            attributes=[self._kv("fi.span.kind", "LLM")],
            events=list(events),
        )
        resource = Resource(
            attributes=[
                self._kv("project_name", "proj"),
                self._kv("project_type", "observe"),
                self._kv("service.name", "support-bot"),
                self._kv("app.support.message", self.RAW),
            ],
        )
        scope_spans = [ScopeSpans(spans=[span])]
        request = ExportTraceServiceRequest(
            resource_spans=[ResourceSpans(resource=resource, scope_spans=scope_spans)],
        )
        payload = request.SerializeToString()
        return _parse_otel_request(deserialize_trace_payload(payload, "protobuf"))

    def test_the_batch_scrub_reaches_parsed_resource_attributes(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = self._parsed()
        assert spans[0]["resource"]["attributes"]["app.support.message"] == self.RAW

        scrub_pii_in_span_batch(spans, {"proj": True})

        resource = spans[0]["resource"]["attributes"]
        assert resource["app.support.message"] == "Escalations go to <EMAIL_ADDRESS>"
        assert resource["service.name"] == "support-bot"
        assert resource["project_name"] == "proj"
        assert "jane.doe@example.com" not in json.dumps(spans, default=str)

    def test_a_disabled_project_keeps_its_parsed_resource_attributes(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = self._parsed()
        scrub_pii_in_span_batch(spans, {"proj": False})

        assert spans[0]["resource"]["attributes"]["app.support.message"] == self.RAW

    def test_the_converted_span_stores_the_scrubbed_resource_attributes(self):
        from types import SimpleNamespace

        from tracer.utils import otel
        from tracer.utils.adapters import normalize_span_attributes
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = self._parsed()
        # The ingestion task's order: parse, normalize, scrub, convert.
        normalize_span_attributes(spans)
        scrub_pii_in_span_batch(spans, {"proj": True})
        project = SimpleNamespace(id="project", trace_type="observe")
        projects = {("proj", "org", "observe"): project}
        with mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0):
            converted = otel._convert_single_span(spans[0], projects, {}, "org")

        stored = converted["observation_span"]["resource_attributes"]
        assert stored["app.support.message"] == "Escalations go to <EMAIL_ADDRESS>"
        assert stored["service.name"] == "support-bot"

    def test_the_converted_span_stores_scrubbed_span_events(self):
        from types import SimpleNamespace

        from opentelemetry.proto.trace.v1.trace_pb2 import Span

        from tracer.utils import otel
        from tracer.utils.adapters import normalize_span_attributes
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        events = [
            Span.Event(
                time_unix_nano=1792024600500000000,
                name="gen_ai.choice",
                attributes=[self._kv("answer", "Write to jane.doe@example.com")],
            ),
            Span.Event(
                time_unix_nano=1792024600600000000,
                name="exception",
                attributes=[
                    self._kv("exception.type", "ValueError"),
                    self._kv("exception.message", self.RAW),
                ],
            ),
        ]
        spans = self._parsed(events)
        normalize_span_attributes(spans)
        scrub_pii_in_span_batch(spans, {"proj": True})
        project = SimpleNamespace(id="project", trace_type="observe")
        projects = {("proj", "org", "observe"): project}
        with mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0):
            converted = otel._convert_single_span(spans[0], projects, {}, "org")

        stored = converted["observation_span"]["span_events"]
        assert [event["name"] for event in stored] == ["gen_ai.choice", "exception"]
        assert stored[0]["attributes"] == {"answer": "Write to <EMAIL_ADDRESS>"}
        assert stored[1]["attributes"] == {
            "exception.type": "ValueError",
            "exception.message": "Escalations go to <EMAIL_ADDRESS>",
        }
        assert "jane.doe@example.com" not in json.dumps(stored, default=str)

    def test_integer_span_event_attributes_are_scrubbed_as_integers(self):
        from types import SimpleNamespace

        from opentelemetry.proto.trace.v1.trace_pb2 import Span

        from tracer.utils import otel
        from tracer.utils.adapters import normalize_span_attributes
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        # A 10-digit id the phone recogniser accepts as text, and an epoch in
        # milliseconds; protobuf gives both to the parser as decimal strings.
        event = Span.Event(
            time_unix_nano=1792024600500000000,
            name="user.lookup",
            attributes=[
                self._int_kv("user.id", 9876543210),
                self._int_kv("lookup.at_ms", 1792024600500),
                self._kv("user.email", "jane.doe@example.com"),
            ],
        )
        spans = self._parsed([event])
        parsed = spans[0]["events"][0]["attributes"]
        assert type(parsed["user.id"]) is int
        assert type(parsed["lookup.at_ms"]) is int

        normalize_span_attributes(spans)
        scrub_pii_in_span_batch(spans, {"proj": True})

        expected = {
            "user.id": 9876543210,
            "lookup.at_ms": 1792024600500,
            "user.email": "<EMAIL_ADDRESS>",
        }
        assert spans[0]["events"][0]["attributes"] == expected
        project = SimpleNamespace(id="project", trace_type="observe")
        projects = {("proj", "org", "observe"): project}
        with mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0):
            converted = otel._convert_single_span(spans[0], projects, {}, "org")
        stored = converted["observation_span"]["span_events"]
        assert stored[0]["attributes"] == expected
        assert type(stored[0]["attributes"]["user.id"]) is int


# ---------------------------------------------------------------------------
# Input and output keys, from the OTLP request to the converted span
# ---------------------------------------------------------------------------
INPUT_OUTPUT_KEYS = pytest.mark.parametrize(
    "input_key, output_key",
    [("fi.llm.input", "fi.llm.output"), ("raw.input", "raw.output")],
    ids=["fi-llm", "raw"],
)


class TestParsedConversionKeys:
    """Conversion takes the span's input and output columns from these keys
    (``fi.llm.*`` first, ``raw.*`` as the fallback) and keeps every attribute in
    span_attributes and eval_attributes, so none of them may keep a raw value."""

    INPUT = "Escalations go to jane.doe@example.com"
    OUTPUT = "Forwarded to jane.doe@example.com"
    SCRUBBED_INPUT = "Escalations go to <EMAIL_ADDRESS>"
    SCRUBBED_OUTPUT = "Forwarded to <EMAIL_ADDRESS>"

    @staticmethod
    def _kv(key, value):
        from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

        return KeyValue(key=key, value=AnyValue(string_value=value))

    def _parsed(self, input_key, output_key):
        """A protobuf OTLP export, read the way the ingestion task reads one."""
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
        from opentelemetry.proto.resource.v1.resource_pb2 import Resource
        from opentelemetry.proto.trace.v1.trace_pb2 import (
            ResourceSpans,
            ScopeSpans,
            Span,
        )

        from tracer.utils.parsers import deserialize_trace_payload
        from tracer.utils.trace_ingestion import _parse_otel_request

        span = Span(
            trace_id=b"\x01" * 16,
            span_id=b"\x02" * 8,
            name="chat",
            start_time_unix_nano=1792024600000000000,
            end_time_unix_nano=1792024601000000000,
            attributes=[
                self._kv("fi.span.kind", "LLM"),
                self._kv(input_key, self.INPUT),
                self._kv(output_key, self.OUTPUT),
            ],
        )
        resource = Resource(
            attributes=[
                self._kv("project_name", "proj"),
                self._kv("project_type", "observe"),
            ],
        )
        scope_spans = [ScopeSpans(spans=[span])]
        request = ExportTraceServiceRequest(
            resource_spans=[ResourceSpans(resource=resource, scope_spans=scope_spans)],
        )
        payload = request.SerializeToString()
        return _parse_otel_request(deserialize_trace_payload(payload, "protobuf"))

    @staticmethod
    def _converted(spans, *, enabled):
        """The observation span the ingestion task stores for the first span."""
        from types import SimpleNamespace

        from tracer.utils import otel
        from tracer.utils.adapters import normalize_span_attributes
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        # The ingestion task's order: parse, normalize, scrub, convert.
        normalize_span_attributes(spans)
        scrub_pii_in_span_batch(spans, {"proj": enabled})
        project = SimpleNamespace(id="project", trace_type="observe")
        projects = {("proj", "org", "observe"): project}
        with mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0):
            converted = otel._convert_single_span(spans[0], projects, {}, "org")
        return converted["observation_span"]

    @INPUT_OUTPUT_KEYS
    def test_the_converted_span_stores_only_tokens(self, input_key, output_key):
        spans = self._parsed(input_key, output_key)
        assert spans[0]["attributes"][input_key] == self.INPUT
        assert spans[0]["attributes"][output_key] == self.OUTPUT

        stored = self._converted(spans, enabled=True)

        assert stored["input"] == self.SCRUBBED_INPUT
        assert stored["output"] == self.SCRUBBED_OUTPUT
        for column in ("span_attributes", "eval_attributes"):
            assert stored[column][input_key] == self.SCRUBBED_INPUT
            assert stored[column][output_key] == self.SCRUBBED_OUTPUT
        assert "jane.doe@example.com" not in json.dumps(stored, default=str)

    @INPUT_OUTPUT_KEYS
    def test_a_disabled_project_stores_its_values(self, input_key, output_key):
        stored = self._converted(self._parsed(input_key, output_key), enabled=False)

        assert stored["input"] == self.INPUT
        assert stored["output"] == self.OUTPUT
        for column in ("span_attributes", "eval_attributes"):
            assert stored[column][input_key] == self.INPUT
            assert stored[column][output_key] == self.OUTPUT


# ---------------------------------------------------------------------------
# The adapters' copies of the input and output text, from the OTLP request to
# the converted span
# ---------------------------------------------------------------------------
class TestParsedAdapterCopyKeys:
    """The adapters copy the last user message to ``query`` and the first output
    message's content to ``response`` before the scrub runs, and conversion keeps
    both in span_attributes and eval_attributes."""

    INPUT = "Escalations go to jane.doe@example.com"
    OUTPUT = "Forwarded to jane.doe@example.com"
    SCRUBBED_INPUT = "Escalations go to <EMAIL_ADDRESS>"
    SCRUBBED_OUTPUT = "Forwarded to <EMAIL_ADDRESS>"
    ARGUMENTS = json.dumps({"to": "jane.doe@example.com"})

    @staticmethod
    def _kv(key, value):
        from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue

        return KeyValue(key=key, value=AnyValue(string_value=value))

    def _attributes(self, source):
        """Span attributes as each SDK exports a chat model call."""
        if source.startswith("langfuse"):
            user = {"role": "user", "content": self.INPUT}
            assistant = {"role": "assistant", "content": self.OUTPUT}
            if source == "langfuse_tool_call":
                # The model calls a tool with the address in its arguments.
                function = {"name": "send_email", "arguments": self.ARGUMENTS}
                call = {"id": "call_1", "type": "function", "function": function}
                assistant["tool_calls"] = [call]
            return {
                "langfuse.observation.type": "generation",
                "langfuse.observation.input": json.dumps([user]),
                "langfuse.observation.output": json.dumps(assistant),
            }
        indexed = {
            "gen_ai.operation.name": "chat",
            "gen_ai.prompt.0.role": "user",
            "gen_ai.prompt.0.content": self.INPUT,
            "gen_ai.completion.0.role": "assistant",
            "gen_ai.completion.0.content": self.OUTPUT,
        }
        if source == "openllmetry":
            # Any traceloop.* key marks an OpenLLMetry span.
            return {"traceloop.workflow.name": "support", **indexed}
        if source == "gen_ai_tool":
            # An OTel GenAI tool span; the adapter keeps gen_ai.* attributes.
            return {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": "send_email",
                "gen_ai.tool.call.arguments": self.ARGUMENTS,
                "gen_ai.tool.call.result": self.OUTPUT,
                "gen_ai.system_instructions": self.INPUT,
            }
        return indexed

    def _parsed(self, source):
        """A protobuf OTLP export, read the way the ingestion task reads one."""
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )
        from opentelemetry.proto.resource.v1.resource_pb2 import Resource
        from opentelemetry.proto.trace.v1.trace_pb2 import (
            ResourceSpans,
            ScopeSpans,
            Span,
        )

        from tracer.utils.parsers import deserialize_trace_payload
        from tracer.utils.trace_ingestion import _parse_otel_request

        attributes = self._attributes(source)
        span = Span(
            trace_id=b"\x01" * 16,
            span_id=b"\x02" * 8,
            name="chat",
            start_time_unix_nano=1792024600000000000,
            end_time_unix_nano=1792024601000000000,
            attributes=[self._kv(key, value) for key, value in attributes.items()],
        )
        resource = Resource(
            attributes=[
                self._kv("project_name", "proj"),
                self._kv("project_type", "observe"),
            ],
        )
        scope_spans = [ScopeSpans(spans=[span])]
        request = ExportTraceServiceRequest(
            resource_spans=[ResourceSpans(resource=resource, scope_spans=scope_spans)],
        )
        payload = request.SerializeToString()
        return _parse_otel_request(deserialize_trace_payload(payload, "protobuf"))

    @staticmethod
    def _converted(spans, *, enabled=True):
        """The observation span the ingestion task stores for the first span."""
        from types import SimpleNamespace

        from tracer.utils import otel
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        scrub_pii_in_span_batch(spans, {"proj": enabled})
        project = SimpleNamespace(id="project", trace_type="observe")
        projects = {("proj", "org", "observe"): project}
        with mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0):
            converted = otel._convert_single_span(spans[0], projects, {}, "org")
        return converted["observation_span"]

    @pytest.mark.parametrize("source", ["langfuse", "openllmetry", "otel_genai"])
    def test_the_converted_span_stores_only_tokens(self, source):
        from tracer.utils.adapters import normalize_span_attributes

        spans = self._parsed(source)
        # The ingestion task's order: parse, normalize, scrub, convert.
        normalize_span_attributes(spans)
        # The OTel GenAI adapter labels its spans "traceai".
        expected = "traceai" if source == "otel_genai" else source
        assert spans[0]["attributes"]["gen_ai.trace.source"] == expected
        assert spans[0]["attributes"]["query"] == self.INPUT
        assert spans[0]["attributes"]["response"] == self.OUTPUT

        stored = self._converted(spans)

        for column in ("span_attributes", "eval_attributes"):
            assert stored[column]["query"] == self.SCRUBBED_INPUT
            assert stored[column]["response"] == self.SCRUBBED_OUTPUT
        assert "jane.doe@example.com" not in json.dumps(stored, default=str)

    @pytest.mark.parametrize("source", ["langfuse", "openllmetry", "otel_genai"])
    def test_a_disabled_project_stores_query_and_response(self, source):
        from tracer.utils.adapters import normalize_span_attributes

        spans = self._parsed(source)
        normalize_span_attributes(spans)

        stored = self._converted(spans, enabled=False)

        for column in ("span_attributes", "eval_attributes"):
            assert stored[column]["query"] == self.INPUT
            assert stored[column]["response"] == self.OUTPUT

    def test_tool_call_arguments_are_stored_as_tokens(self):
        from tracer.utils.adapters import normalize_span_attributes

        key = "llm.output_messages.0.message.tool_calls.0.tool_call.function.arguments"
        spans = self._parsed("langfuse_tool_call")
        normalize_span_attributes(spans)
        assert spans[0]["attributes"][key] == self.ARGUMENTS

        stored = self._converted(spans)

        # Conversion parses JSON text, so the stored arguments are an object.
        for column in ("span_attributes", "eval_attributes"):
            assert stored[column][key] == {"to": "<EMAIL_ADDRESS>"}
        assert "jane.doe@example.com" not in json.dumps(stored, default=str)

    def test_gen_ai_tool_and_instruction_text_is_stored_as_tokens(self):
        from tracer.utils.adapters import normalize_span_attributes

        spans = self._parsed("gen_ai_tool")
        normalize_span_attributes(spans)
        attributes = spans[0]["attributes"]
        assert attributes["gen_ai.trace.source"] == "traceai"
        assert attributes["gen_ai.tool.call.arguments"] == self.ARGUMENTS

        stored = self._converted(spans)

        assert "jane.doe@example.com" not in json.dumps(stored, default=str)
        for column in ("span_attributes", "eval_attributes"):
            kept = stored[column]
            assert "<EMAIL_ADDRESS>" in json.dumps(kept["gen_ai.tool.call.arguments"])
            assert kept["gen_ai.tool.call.result"] == self.SCRUBBED_OUTPUT
            assert kept["gen_ai.system_instructions"] == self.SCRUBBED_INPUT
            assert kept["gen_ai.tool.name"] == "send_email"


class TestOfflineEmailRecognizer:
    @pytest.mark.parametrize(
        "email",
        [
            "john@example.com",
            "john@mail.example.com",
            "john@mail.example.co.uk",
            "john+alerts@dept.example.com.au",
        ],
    )
    def test_scrubbing_reaches_snapshot_only_extractor(self, email):
        import tldextract

        from tracer.utils import pii_scrubber

        extract = tldextract.TLDExtract
        with (
            mock.patch("tldextract.TLDExtract", wraps=extract) as constructor,
            mock.patch.object(
                extract, "__call__", autospec=True, side_effect=extract.__call__
            ) as reached,
        ):
            assert pii_scrubber.scrub_pii_in_string(f"Contact {email} for info") == (
                "Contact <EMAIL_ADDRESS> for info"
            )

        constructor.assert_called_once_with(suffix_list_urls=(), cache_dir=None)
        assert reached.call_count > 0
        for call in reached.call_args_list:
            extractor, candidate = call.args
            assert candidate == email
            assert extractor.suffix_list_urls == ()
            assert extractor.fallback_to_snapshot is True

    def test_validation_and_other_recognizers_are_unchanged(self):
        import tldextract
        from presidio_analyzer.predefined_recognizers import EmailRecognizer

        from tracer.utils import pii_scrubber

        original_extract = tldextract.extract
        original_validation = EmailRecognizer.validate_result
        assert pii_scrubber._ensure_engines() is True
        recognizers = pii_scrubber._analyzer.registry.get_recognizers(
            language="en", entities=["EMAIL_ADDRESS"]
        )
        assert len(recognizers) == 1
        offline = recognizers[0]
        ordinary = EmailRecognizer()
        assert isinstance(offline, EmailRecognizer)
        assert offline.patterns == ordinary.patterns
        assert offline.context == ordinary.context
        assert offline.supported_entities == ordinary.supported_entities
        assert offline.name == ordinary.name
        assert offline.global_regex_flags == ordinary.global_regex_flags
        assert offline.validate_result("john@mail.example.co.uk") is True
        assert offline.validate_result("john@example.invalid") is False
        assert offline.validate_result("john@localhost") is False
        assert tldextract.extract is original_extract
        assert EmailRecognizer.validate_result is original_validation
        assert type(ordinary) is EmailRecognizer


# ---------------------------------------------------------------------------
# bulk_create_observation_span_task — a batch whose scrub failed
# ---------------------------------------------------------------------------
class TestUnscrubbedBatchRetry:
    """The task runs once (max_retries=0) and deletes its payload on read, so it
    stores a rejected batch again and retries it, a bounded number of times."""

    RAW = "Email: a@b.com"

    def _run(self, *, attempt=0, store=None, enqueue=None):
        from tracer.utils import trace_ingestion
        from tracer.utils.pii_scrubber import PIIScrubError

        spans = [{"project_name": "proj", "attributes": {"fi.input.value": self.RAW}}]
        task = trace_ingestion.bulk_create_observation_span_task
        storage = trace_ingestion.payload_storage
        with (
            mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
            # The scrub runs before the first write; no database is needed.
            mock.patch.object(
                trace_ingestion.transaction, "atomic", contextlib.nullcontext
            ),
            mock.patch.object(storage, "retrieve", return_value=self.RAW.encode()),
            mock.patch.object(
                storage, "store", side_effect=store, return_value="payload:retry"
            ) as stored,
            mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
            mock.patch.object(
                trace_ingestion, "_parse_otel_request", return_value=spans
            ),
            mock.patch.object(trace_ingestion, "normalize_span_attributes"),
            mock.patch.object(
                trace_ingestion,
                "get_pii_settings_for_projects",
                return_value={"proj": True},
            ),
            mock.patch.object(
                trace_ingestion,
                "scrub_pii_in_span_batch",
                side_effect=PIIScrubError("PII redaction failed (MemoryError)."),
            ),
            mock.patch.object(
                trace_ingestion, "bulk_convert_otel_spans_to_observation_spans"
            ) as converted,
            mock.patch.object(task, "apply_async", side_effect=enqueue) as enqueued,
            mock.patch.object(trace_ingestion, "logger") as log,
        ):
            # The task body without its Temporal wrapper, whose connection cleanup
            # touches the database when an earlier test left a connection open.
            task._original_func(
                "payload:in", "org", "user", "ws", "protobuf", pii_scrub_attempt=attempt
            )

        converted.assert_not_called()
        assert self.RAW not in str(log.mock_calls)
        log.exception.assert_not_called()
        log.error.assert_not_called()
        return stored, enqueued, log

    def test_a_rejected_batch_is_stored_again_and_retried_later(self):
        from tracer.utils.trace_ingestion import PII_SCRUB_RETRY_DELAYS

        stored, enqueued, log = self._run(attempt=1)

        stored.assert_called_once_with(self.RAW.encode())
        enqueued.assert_called_once_with(
            args=["payload:retry", "org", "user", "ws", "protobuf"],
            kwargs={"pii_scrub_attempt": 2},
            task_id="payload:in-pii-retry",
            start_delay=PII_SCRUB_RETRY_DELAYS[1],
        )
        assert log.warning.call_args.args == ("pii_scrub_batch_retried",)

    def test_the_last_retry_drops_the_batch_and_says_so(self):
        from tracer.utils.trace_ingestion import PII_SCRUB_RETRY_DELAYS

        stored, enqueued, log = self._run(attempt=len(PII_SCRUB_RETRY_DELAYS))

        stored.assert_not_called()
        enqueued.assert_not_called()
        assert log.warning.call_args.args == ("pii_scrub_batch_dropped",)

    @pytest.mark.parametrize(
        "failure",
        [
            {"store": RuntimeError("Redis is not available")},
            {"enqueue": RuntimeError("Temporal is not reachable")},
        ],
        ids=["store", "enqueue"],
    )
    def test_a_retry_that_cannot_be_enqueued_drops_the_batch_and_says_so(self, failure):
        _stored, _enqueued, log = self._run(**failure)

        assert log.warning.call_args.args == ("pii_scrub_batch_dropped",)
        assert "RuntimeError" in log.warning.call_args.kwargs["error"]

    def test_a_retry_store_that_redis_refuses_sends_no_raw_byte_to_sentry(
        self, monkeypatch
    ):
        """Sentry attaches frame variables to error events; the re-store holds the batch."""
        import logging

        from redis.exceptions import RedisError
        from sentry_sdk.integrations.logging import LoggingIntegration

        from tfc.tests.sentry_capture import sentry_capture
        from tfc.utils.payload_storage import get_payload_storage
        from tracer.utils import trace_ingestion
        from tracer.utils.pii_scrubber import PIIScrubError

        sentinel = b"raw-batch-sentinel-5c1e jane@acme.com"
        redis = mock.Mock()
        redis.setex.side_effect = RedisError("OOM command not allowed")
        storage = get_payload_storage()
        monkeypatch.setattr(storage, "_redis_available", True)
        monkeypatch.setattr(storage, "_redis_client", redis)
        spans = [{"project_name": "proj", "attributes": {"fi.input.value": "x"}}]
        task = trace_ingestion.bulk_create_observation_span_task
        with sentry_capture(
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
            include_local_variables=True,
            attach_stacktrace=True,
        ) as transport:
            with (
                mock.patch(
                    "ee.usage.deployment.DeploymentMode.is_oss", return_value=True
                ),
                mock.patch.object(
                    trace_ingestion.transaction, "atomic", contextlib.nullcontext
                ),
                mock.patch.object(
                    trace_ingestion.payload_storage, "retrieve", return_value=sentinel
                ),
                mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
                mock.patch.object(
                    trace_ingestion, "_parse_otel_request", return_value=spans
                ),
                mock.patch.object(trace_ingestion, "normalize_span_attributes"),
                mock.patch.object(
                    trace_ingestion,
                    "get_pii_settings_for_projects",
                    return_value={"proj": True},
                ),
                mock.patch.object(
                    trace_ingestion,
                    "scrub_pii_in_span_batch",
                    side_effect=PIIScrubError("PII redaction failed (MemoryError)."),
                ),
                mock.patch.object(task, "apply_async") as enqueued,
            ):
                task._original_func("payload:in", "org", "user", "ws", "protobuf")
        redis.setex.assert_called_once()  # the re-store reached Redis and failed
        enqueued.assert_not_called()
        assert (
            b"raw-batch-sentinel"
            not in json.dumps(transport.events, default=str).encode()
        )


# ---------------------------------------------------------------------------
# OTel GenAI attributes that hold text or personal data
# ---------------------------------------------------------------------------
# The adapter keeps every ``gen_ai.*`` attribute; these groups hold model or
# user text.
GENAI_TEXT_KEY_GROUPS = {
    "transcripts": (
        "gen_ai.audio.transcript",
        "gen_ai.voice.transcript",
        "gen_ai.voice.summary",
    ),
    "retrieval": ("gen_ai.retrieval.query", "gen_ai.retrieval.documents"),
    "reranker": (
        "gen_ai.reranker.query",
        "gen_ai.reranker.input_documents",
        "gen_ai.reranker.output_documents",
    ),
    "computer_use": ("gen_ai.computer_use.text", "gen_ai.computer_use.result"),
    "evaluation_and_guardrail": (
        "gen_ai.evaluation.explanation",
        "gen_ai.guardrail.result",
        "gen_ai.guardrail.modified_output",
    ),
    "descriptions": (
        "gen_ai.agent.description",
        "gen_ai.tool.description",
        "gen_ai.tool.definitions",
    ),
}
# The phone numbers of the two ends of a voice call.
GENAI_PHONE_KEYS = ("gen_ai.voice.from_number", "gen_ai.voice.to_number")
# Structural attributes: ids, choice indexes and finish reasons, request
# settings and counts are never scanned, so they are stored as sent.
# (Model names are scrubbed whole, as their column is: TestColumnSourceKeys.)
GENAI_STRUCTURAL_KEYS = (
    "gen_ai.choice.index",
    "gen_ai.choice.finish_reason",
    "gen_ai.request.temperature",
    "gen_ai.usage.input_tokens",
    "gen_ai.response.id",
)
# Names other conventions use for text-bearing attributes covered above.
GENAI_TEXT_KEY_ALIASES = (
    "llm.tools",
    "audio.transcript",
    "retrieval.documents",
    "reranker.query",
    "reranker.input_documents",
    "reranker.output_documents",
)
# Caller ids the analyser does not recognise as a phone number.
UNRECOGNISED_CALLER_IDS = ("anonymous", "ext 42")


class TestGenAiTextKeys:
    """A project with redaction on stores each text-bearing ``gen_ai.*``
    attribute as its token, and its structural ones as sent."""

    RAW = "Escalations go to jane.doe@example.com"
    SCRUBBED = "Escalations go to <EMAIL_ADDRESS>"
    PHONE = "555-123-4567"

    @staticmethod
    def _scrubbed(attributes):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [{"project_name": "proj", "attributes": dict(attributes)}]
        scrub_pii_in_span_batch(spans, {"proj": True})
        return spans[0]["attributes"]

    @pytest.mark.parametrize(
        "keys",
        list(GENAI_TEXT_KEY_GROUPS.values()),
        ids=list(GENAI_TEXT_KEY_GROUPS),
    )
    def test_each_key_in_the_group_is_stored_as_its_token(self, keys):
        from tracer.utils.pii_scrubber import _is_content_key

        assert all(_is_content_key(key) for key in keys)
        stored = self._scrubbed(
            {**dict.fromkeys(keys, self.RAW), "gen_ai.operation.name": "chat"}
        )

        assert stored == {
            **dict.fromkeys(keys, self.SCRUBBED),
            "gen_ai.operation.name": "chat",
        }

    def test_choice_message_is_scrubbed_in_batch_and_single_spans(self):
        from tracer.utils.pii_scrubber import scrub_span_attributes

        key = "gen_ai.choice"
        message = {"role": "assistant", "content": self.RAW}
        attributes = {key: json.dumps(message)}
        expected = {**message, "content": self.SCRUBBED}

        stored = self._scrubbed(attributes)
        single = scrub_span_attributes(attributes, strict=True)

        assert json.loads(stored[key]) == expected
        assert json.loads(single[key]) == expected

    def test_document_lists_are_stored_as_tokens(self):
        keys = (
            "gen_ai.retrieval.documents",
            "gen_ai.reranker.input_documents",
            "gen_ai.reranker.output_documents",
        )
        documents = json.dumps([{"content": self.RAW, "score": 0.9}])
        stored = self._scrubbed(dict.fromkeys(keys, documents))

        for key in keys:
            assert "<EMAIL_ADDRESS>" in stored[key]
            assert "jane.doe@example.com" not in stored[key]

    @pytest.mark.parametrize("alias", GENAI_TEXT_KEY_ALIASES)
    def test_alias_names_are_stored_as_tokens(self, alias):
        from tracer.utils.pii_scrubber import _is_content_key

        assert _is_content_key(alias)
        stored = self._scrubbed({alias: self.RAW})

        assert stored == {alias: self.SCRUBBED}

    # A bare number with no separators or context is masked as well.
    @pytest.mark.parametrize("number", [PHONE, "5551234567"])
    def test_call_phone_numbers_are_stored_as_tokens(self, number):
        from tracer.utils.pii_scrubber import _is_content_key

        assert all(_is_content_key(key) for key in GENAI_PHONE_KEYS)
        stored = self._scrubbed(dict.fromkeys(GENAI_PHONE_KEYS, number))

        assert stored == dict.fromkeys(GENAI_PHONE_KEYS, "<PHONE_NUMBER>")

    @pytest.mark.parametrize("caller_id", UNRECOGNISED_CALLER_IDS)
    def test_unrecognised_caller_ids_are_stored_as_tokens(self, caller_id):
        from tracer.utils.pii_scrubber import scrub_pii_in_string

        # A scan leaves the value as sent, so only the phone-number rule masks it.
        assert scrub_pii_in_string(caller_id, strict=True) == caller_id
        stored = self._scrubbed(dict.fromkeys(GENAI_PHONE_KEYS, caller_id))

        assert stored == dict.fromkeys(GENAI_PHONE_KEYS, "<PHONE_NUMBER>")

    def test_structural_keys_are_stored_as_sent(self):
        from tracer.utils.pii_scrubber import _is_content_key

        assert not any(_is_content_key(key) for key in GENAI_STRUCTURAL_KEYS)
        # Values a scan would change, so an unchanged value shows it was skipped.
        attributes = dict.fromkeys(GENAI_STRUCTURAL_KEYS, self.RAW)
        stored = self._scrubbed({**attributes, "gen_ai.retrieval.query": self.RAW})

        assert stored == {**attributes, "gen_ai.retrieval.query": self.SCRUBBED}


# ---------------------------------------------------------------------------
# Exact content keys in any letter case
# ---------------------------------------------------------------------------
class TestExactContentKeysInAnyCase:
    RAW = "Escalations go to jane.doe@example.com"
    SCRUBBED = "Escalations go to <EMAIL_ADDRESS>"

    def test_every_exact_key_is_lower_case(self):
        from tracer.utils.pii_scrubber import _CONTENT_KEYS_EXACT

        assert all(key == key.lower() for key in _CONTENT_KEYS_EXACT)

    @pytest.mark.parametrize(
        "key",
        [
            "Query",
            "RESPONSE",
            "RAW.INPUT",
            "Raw.Output",
            "FI.LLM.INPUT",
            "Fi.Llm.Output",
            "GEN_AI.CHOICE",
            "GEN_AI.TOOL.CALL.ARGUMENTS",
            "Gen_AI.Tool.Call.Result",
            "GEN_AI.System_Instructions",
        ],
    )
    def test_mixed_case_exact_keys_are_scrubbed(self, key):
        from tracer.utils.pii_scrubber import _is_content_key, scrub_pii_in_span_batch

        assert _is_content_key(key) is True
        spans = [
            {
                "project_name": "proj",
                "attributes": {key: self.RAW, "fi.span.kind": "LLM"},
            }
        ]
        scrub_pii_in_span_batch(spans, {"proj": True})

        assert spans[0]["attributes"] == {key: self.SCRUBBED, "fi.span.kind": "LLM"}


# ---------------------------------------------------------------------------
# Integers that could be a phone or card number
# ---------------------------------------------------------------------------
class TestIntegerLeaves:
    KEY = "gen_ai.tool.call.arguments"
    CARD = 4111111111111111
    PHONE = 14155550134

    def _batch(self, arguments):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [{"project_name": "proj", "attributes": {self.KEY: arguments}}]
        scrub_pii_in_span_batch(spans, {"proj": True})
        return spans[0]["attributes"][self.KEY]

    @pytest.mark.parametrize(
        "number, scanned",
        [
            (4111111111111111, True),  # a test card number
            (14155550134, True),  # a phone number with its country code
            (98765432101234567, True),  # seventeen digits, outside every window
            (4155550134, False),  # ten digits: no country code, not scanned
            (9123456789, False),  # ten digits: an id
            (4102444800, False),  # ten digits: seconds after 2038
            (999999999, False),  # nine digits: an id
            (1767261600, False),  # epoch seconds
            (1767261600000, False),  # epoch milliseconds
            (1767261600000000, False),  # epoch microseconds
            (1767261600000000000, False),  # epoch nanoseconds
            (2147483647, False),  # the largest signed 32-bit time
            (-14155550134, False),
            (10**19, False),  # twenty digits
        ],
    )
    def test_which_integers_are_scanned(self, number, scanned):
        from tracer.utils.pii_scrubber import _may_be_pii_number

        assert _may_be_pii_number(number) is scanned

    def test_a_card_number_as_a_json_integer_is_tokenised(self):
        arguments = json.dumps({"card": self.CARD, "quantity": 2})

        stored = self._batch(arguments)

        assert json.loads(stored) == {"card": "<CREDIT_CARD>", "quantity": 2}
        assert str(self.CARD) not in stored

    def test_a_phone_number_as_a_json_integer_is_tokenised(self):
        from tracer.utils import pii_scrubber

        digits = str(self.PHONE)

        def scan(text, *, strict):
            assert strict
            return "<PHONE_NUMBER>" if text == digits else text

        arguments = json.dumps({"to": self.PHONE, "retries": 3})
        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scan),
        ):
            stored = self._batch(arguments)

        assert json.loads(stored) == {"to": "<PHONE_NUMBER>", "retries": 3}
        assert digits not in stored

    def test_timestamps_ids_counts_and_floats_stay_numbers(self):
        from tracer.utils import pii_scrubber

        values = {
            "sent_at": 1767261600,
            "sent_at_ms": 1767261600000,
            "sent_at_us": 1767261600000000,
            "sent_at_ns": 1767261600000000000,
            "expires_at": 2147483647,
            "order_id": 987654321,
            "account_id": 9123456789,
            "valid_until": 4102444800,
            "count": 42,
            "cost_usd": 0.0042,
            "score": 0.87,
            "amount": 4111111111111111.0,
            "done": True,
        }
        arguments = json.dumps(values)
        with mock.patch.object(
            pii_scrubber, "scrub_pii_in_string", wraps=pii_scrubber.scrub_pii_in_string
        ) as scanned:
            stored = self._batch(arguments)

        texts = {call.args[0] for call in scanned.call_args_list}
        assert not texts & {str(value) for value in values.values()}
        assert stored == arguments
        parsed = json.loads(stored)
        assert parsed == values
        assert {key: type(value) for key, value in parsed.items()} == {
            key: type(value) for key, value in values.items()
        }

    def test_a_scanned_integer_with_no_pii_stays_a_number(self):
        from tracer.utils import pii_scrubber

        number = 98765432101234567
        arguments = json.dumps({"ref": number, "note": "ok"}, separators=(",", ":"))
        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(
                pii_scrubber, "scrub_pii_in_string", side_effect=lambda t, **_: t
            ) as scanned,
        ):
            stored = self._batch(arguments)
            native = pii_scrubber.scrub_pii_in_value(number, strict=True)

        scans = Counter(call.args[0] for call in scanned.call_args_list)
        assert scans[str(number)] == 2  # once in the batch, once on its own
        assert stored == arguments
        assert type(json.loads(stored)["ref"]) is int
        assert native == number
        assert type(native) is int

    def test_a_native_integer_keeps_its_type(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        for number in (1767261600, 1767261600000, 987654321, 9123456789, 42):
            result = scrub_pii_in_value(number, strict=True)
            assert result == number
            assert type(result) is int


# ---------------------------------------------------------------------------
# JSON-encoded string values
# ---------------------------------------------------------------------------
class TestJsonStringValues:
    KEY = "fi.input.value"

    def _batch(self, value):
        from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

        spans = [{"project_name": "proj", "attributes": {self.KEY: value}}]
        scrub_pii_in_span_batch(spans, {"proj": True})
        return spans[0]["attributes"][self.KEY]

    def test_a_pii_free_json_string_comes_back_byte_identical(self):
        from tracer.utils.pii_scrubber import scrub_pii_in_value

        text = (
            '{"city":"Zürich",  "greeting" : "¡Hola! 你好",\n'
            ' "values": [1, 2.50, 1767261600000], "escaped": "caf\\u00e9"}'
        )

        assert self._batch(text) == text
        assert scrub_pii_in_value(text, strict=True) is text

    def test_redacted_json_keeps_non_ascii_text_unescaped(self):
        text = '{"to": "jane.doe@example.com", "greeting": "¡Hola, José! 你好"}'

        stored = self._batch(text)

        assert json.loads(stored) == {
            "to": "<EMAIL_ADDRESS>",
            "greeting": "¡Hola, José! 你好",
        }
        assert "¡Hola, José! 你好" in stored
        assert "\\u" not in stored

    def test_a_repeated_key_cannot_hide_a_value_from_the_scrub(self):
        # Parsing keeps the last value of a repeated key; the original text must
        # not come back with the earlier one.
        text = '{"note": "mail jane.doe@example.com", "note": "all good"}'

        stored = self._batch(text)

        assert "jane.doe@example.com" not in stored
        assert json.loads(stored) == {"note": "all good"}

    def test_a_lone_surrogate_is_escaped_when_redacted_json_is_encoded(self):
        from tracer.utils import pii_scrubber

        def scan(text, *, strict):
            return text.replace("jane.doe@example.com", "<EMAIL_ADDRESS>")

        text = '{"note": "\\ud800 mail jane.doe@example.com"}'
        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scan),
        ):
            stored = self._batch(text)

        stored.encode("utf-8")
        assert json.loads(stored) == {"note": "\ud800 mail <EMAIL_ADDRESS>"}

    REFUSED = {
        "integer-past-digit-limit": '{"n": ' + "7" * 5000 + ', "to": "%s"}',
        "nesting-past-recursion-limit": "[" * 5000 + '"%s"' + "]" * 5000,
    }
    # An address written with JSON escapes, as an encoder may write "@".
    ESCAPED = "jane.doe\\u0040example.com"

    @pytest.mark.parametrize("shape", sorted(REFUSED))
    @pytest.mark.parametrize(
        "address", ["jane.doe@example.com", ESCAPED], ids=["plain", "escaped"]
    )
    def test_json_the_parser_refuses_keeps_nothing_in_a_strict_scrub(
        self, shape, address
    ):
        from tracer.utils import pii_scrubber

        text = self.REFUSED[shape] % address
        scan = mock.Mock(side_effect=lambda text, *, strict: text)
        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(pii_scrubber, "scrub_pii_in_string", scan),
        ):
            stored = self._batch(text)

        assert stored == pii_scrubber.UNSCANNABLE_VALUE
        scan.assert_not_called()

    @pytest.mark.parametrize("shape", sorted(REFUSED))
    def test_json_the_parser_refuses_is_scanned_as_text_when_best_effort(self, shape):
        from tracer.utils import pii_scrubber

        text = self.REFUSED[shape] % "jane.doe@example.com"

        def scan(text, *, strict):
            return text.replace("jane.doe@example.com", "<EMAIL_ADDRESS>")

        with mock.patch.object(
            pii_scrubber, "scrub_pii_in_string", side_effect=scan
        ) as patched:
            stored = pii_scrubber.scrub_pii_in_value(text)

        patched.assert_called_once_with(text, strict=False)
        assert "jane.doe@example.com" not in stored

    def test_text_that_is_not_json_is_still_scanned_in_a_strict_scrub(self):
        from tracer.utils import pii_scrubber

        def scan(text, *, strict):
            return text.replace("jane.doe@example.com", "<EMAIL_ADDRESS>")

        text = '{"to": jane.doe@example.com'  # not JSON
        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scan),
        ):
            stored = self._batch(text)

        assert stored == '{"to": <EMAIL_ADDRESS>'


# ---------------------------------------------------------------------------
# scrub_pii_in_span_batch — results cached for one call only
# ---------------------------------------------------------------------------
class TestBatchScrubCache:
    REDACTED = "mail jane.doe@example.com"
    CLEAN = "mail jane.doe at example dot com"

    @staticmethod
    def _scan(text, *, strict):
        assert strict
        return text.replace("jane.doe@example.com", "<EMAIL_ADDRESS>")

    def _scrub(self, spans, settings):
        from tracer.utils import pii_scrubber

        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(
                pii_scrubber, "scrub_pii_in_string", side_effect=self._scan
            ) as scanned,
        ):
            pii_scrubber.scrub_pii_in_span_batch(spans, settings)
        return Counter(call.args[0] for call in scanned.call_args_list)

    def test_each_record_gets_the_result_for_its_own_text(self):
        spans = [
            {"project_name": "proj", "attributes": {"fi.input.value": text}}
            for text in (self.REDACTED, self.CLEAN, self.REDACTED, self.CLEAN)
        ]

        scans = self._scrub(spans, {"proj": True})

        assert [span["attributes"]["fi.input.value"] for span in spans] == [
            "mail <EMAIL_ADDRESS>",
            self.CLEAN,
            "mail <EMAIL_ADDRESS>",
            self.CLEAN,
        ]
        # Identical text is scanned once; different text gets its own scan.
        assert scans == Counter({self.REDACTED: 1, self.CLEAN: 1})

    def test_repeated_text_inside_json_is_scanned_once(self):
        value = json.dumps({"first": self.REDACTED, "second": self.REDACTED})
        spans = [{"project_name": "proj", "attributes": {"fi.input.value": value}}]

        scans = self._scrub(spans, {"proj": True})

        stored = json.loads(spans[0]["attributes"]["fi.input.value"])
        assert stored == {
            "first": "mail <EMAIL_ADDRESS>",
            "second": "mail <EMAIL_ADDRESS>",
        }
        assert scans[self.REDACTED] == 1

    def test_identical_event_text_is_scanned_once(self):
        text = self.REDACTED

        def exception():
            return {"name": "exception", "attributes": {"exception.message": text}}

        spans = [
            {
                "project_name": "proj",
                "attributes": {"fi.input.value": text},
                "events": [exception(), exception()],
            },
            {"project_name": "proj", "events": [exception()]},
        ]

        scans = self._scrub(spans, {"proj": True})

        stored = [event["attributes"] for span in spans for event in span["events"]]
        assert stored == [{"exception.message": "mail <EMAIL_ADDRESS>"}] * 3
        assert spans[0]["attributes"]["fi.input.value"] == "mail <EMAIL_ADDRESS>"
        # Span attributes and events of one project share the batch's results.
        assert scans == Counter({text: 1})

    def test_nothing_is_shared_across_projects_or_calls(self):
        def spans():
            return [
                {"project_name": name, "attributes": {"fi.input.value": self.REDACTED}}
                for name in ("proj-a", "proj-b")
            ]

        settings = {"proj-a": True, "proj-b": True}
        first, second = spans(), spans()

        assert self._scrub(first, settings) == Counter({self.REDACTED: 2})
        assert self._scrub(second, settings) == Counter({self.REDACTED: 2})
        for span in first + second:
            assert span["attributes"]["fi.input.value"] == "mail <EMAIL_ADDRESS>"


# ---------------------------------------------------------------------------
# Inline media: a whole base64 data URI whose content matches its declared type
# ---------------------------------------------------------------------------
def _b64(size: int, signature: bytes = b"") -> str:
    """Standard base64 of *size* bytes that start with *signature*: no padding
    when *size* is a multiple of 3, "==" when it leaves 1 over and "=" when it
    leaves 2."""
    filler = bytes(i % 256 for i in range(size - len(signature)))
    return base64.b64encode(signature + filler).decode("ascii")


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# A complete 1x1 PNG image (67 bytes).
ONE_PIXEL_PNG = bytes.fromhex(
    "89504e470d0a1a0a"  # signature
    "0000000d49484452 0000000100000001 0806000000 1f15c489"  # IHDR
    "0000000a49444154 789c6300010000050001 0d0a2db4"  # IDAT
    "0000000049454e44 ae426082"  # IEND
)
ONE_PIXEL_PNG_B64 = base64.b64encode(ONE_PIXEL_PNG).decode("ascii")

MEDIA_PAYLOAD = _b64(48, PNG_SIGNATURE)
# Long enough (256 characters) to be kept as media under a type with no
# signature checked.
LONG_MEDIA_PAYLOAD = _b64(192, PNG_SIGNATURE)

# Each payload starts with a genuine signature of its declared type or, for a
# type with no signature checked, has at least 256 characters.
MEDIA_DATA_URIS = [
    f"data:image/png;base64,{MEDIA_PAYLOAD}",
    f"data:image/png;base64,{ONE_PIXEL_PNG_B64}",
    f"data:image/PNG;base64,{MEDIA_PAYLOAD}",
    "data:image/jpeg;base64," + _b64(49, b"\xff\xd8\xff\xe0"),
    "data:image/gif;base64," + _b64(48, b"GIF89a"),
    "data:image/webp;base64," + _b64(48, b"RIFF\x28\x00\x00\x00WEBP"),
    "data:image/bmp;base64," + _b64(48, b"BM"),
    "data:audio/wav;base64," + _b64(50, b"RIFF\x2a\x00\x00\x00WAVE"),
    "data:audio/mpeg;base64," + _b64(48, b"ID3\x04"),
    "data:audio/mpeg;base64," + _b64(48, b"\xff\xfb\x90"),
    "data:audio/flac;base64," + _b64(48, b"fLaC"),
    "data:audio/x-m4a;base64," + _b64(48, b"\x00\x00\x00\x1cftypM4A "),
    "data:video/mp4;base64," + _b64(48, b"\x00\x00\x00\x18ftypmp42"),
    "data:video/quicktime;base64," + _b64(48, b"\x00\x00\x00\x14ftypqt  "),
    "data:video/quicktime;base64," + _b64(48, b"\x00\x00\x00\x08wide"),
    "data:video/quicktime;base64," + _b64(48, b"\x00\x00\x02\x00moov"),
    "data:video/webm;base64," + _b64(48, b"\x1a\x45\xdf\xa3"),
    "data:video/x-msvideo;base64," + _b64(48, b"RIFF\x28\x00\x00\x00AVI "),
    "data:application/octet-stream;base64," + _b64(192),
    "data:image/heic;base64," + _b64(192),
    "data:audio/ogg;codecs=opus;base64," + _b64(48, b"OggS"),
]


class TestMediaDataUris:
    EMAIL = "jane.doe@example.com"
    TOKEN = "<EMAIL_ADDRESS>"

    @classmethod
    def _scrub(cls, value, *, strict):
        """``scrub_pii_in_value`` over a stand-in scan that redacts ``EMAIL``.
        Returns the result and the scan mock."""
        from tracer.utils import pii_scrubber

        def scan(text, *, strict):
            return text.replace(cls.EMAIL, cls.TOKEN)

        with mock.patch.object(
            pii_scrubber, "scrub_pii_in_string", side_effect=scan
        ) as scanned:
            result = pii_scrubber.scrub_pii_in_value(value, strict=strict)
        return result, scanned

    @classmethod
    def _assert_kept_as_media(cls, uri, *, strict):
        """*uri* comes back as the same object and only the part before its
        payload is scanned."""
        from tracer.utils.pii_scrubber import _is_media_data_uri

        header = uri.split(",", 1)[0] + ","

        result, scanned = cls._scrub(uri, strict=strict)

        assert _is_media_data_uri(uri) is True
        assert result is uri
        assert [call.args[0] for call in scanned.call_args_list] == [header]

    @classmethod
    def _assert_scanned_as_text(cls, value, *, strict):
        """*value* is scanned whole, like any other text."""
        from tracer.utils.pii_scrubber import _is_media_data_uri

        result, scanned = cls._scrub(value, strict=strict)

        assert _is_media_data_uri(value) is False
        assert result == value
        scanned.assert_called_once_with(value, strict=strict)

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    @pytest.mark.parametrize("uri", MEDIA_DATA_URIS)
    def test_a_whole_data_uri_keeps_its_payload_unscanned(self, uri, strict):
        header = uri.split(",", 1)[0] + ","

        result, scanned = self._scrub(uri, strict=strict)

        assert result is uri
        assert [call.args[0] for call in scanned.call_args_list] == [header]

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    def test_a_real_png_image_is_kept_byte_for_byte(self, strict):
        assert len(ONE_PIXEL_PNG) == 67

        self._assert_kept_as_media(
            f"data:image/png;base64,{ONE_PIXEL_PNG_B64}", strict=strict
        )

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    def test_a_long_genuine_payload_is_kept_byte_for_byte(self, strict):
        payload = _b64(6 * 1024, PNG_SIGNATURE)
        assert len(payload) == 8 * 1024

        self._assert_kept_as_media(f"data:image/png;base64,{payload}", strict=strict)

    def test_only_the_start_of_the_payload_is_decoded(self):
        from tracer.utils import pii_scrubber

        uri = "data:image/png;base64," + _b64(6 * 1024, PNG_SIGNATURE)

        with mock.patch.object(
            pii_scrubber.base64, "b64decode", wraps=base64.b64decode
        ) as decode:
            assert pii_scrubber._is_media_data_uri(uri) is True

        assert [len(call.args[0]) for call in decode.call_args_list] == [64]

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    @pytest.mark.parametrize(
        "value",
        [
            "data:image/png;base64,4111111111111111",
            "data:image/jpeg;base64,4111111111111111",
            "data:image/gif;base64,4111111111111111",
            "data:audio/wav;base64,4111111111111111",
            "data:video/mp4;base64,4111111111111111",
            "data:image/png;base64,+14155550123",
        ],
        ids=["png", "jpeg", "gif", "wav", "mp4", "png-phone-number"],
    )
    def test_digits_declared_as_media_are_scanned_as_text(self, value, strict):
        self._assert_scanned_as_text(value, strict=strict)

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    @pytest.mark.parametrize(
        "mime",
        [
            "application/octet-stream",
            "image/heic",
            "image/avif",
            "image/x-icon",
            "video/x-unlisted",
        ],
    )
    def test_a_type_without_a_signature_is_media_only_when_long(self, mime, strict):
        long_payload, short_payload = _b64(192), _b64(189)
        assert (len(long_payload), len(short_payload)) == (256, 252)

        self._assert_kept_as_media(f"data:{mime};base64,{long_payload}", strict=strict)
        self._assert_scanned_as_text(
            f"data:{mime};base64,{short_payload}", strict=strict
        )

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    @pytest.mark.parametrize("mime", ["image/svg+xml", "image/SVG+XML"])
    def test_an_svg_image_is_scanned_as_text(self, mime, strict):
        svg = "<svg xmlns='http://www.w3.org/2000/svg'>" + "<rect/>" * 40 + "</svg>"
        payload = base64.b64encode(svg.encode()).decode("ascii")
        assert len(payload) >= 256

        self._assert_scanned_as_text(
            f"data:{mime};charset=utf-8;base64,{payload}", strict=strict
        )

    @pytest.mark.parametrize(
        "value",
        [
            "data:image/png;base64," + _b64(48, b"GIF89a"),
            "data:image/png;base64," + _b64(6 * 1024, b"GIF89a"),
            "data:image/jpeg;base64," + MEDIA_PAYLOAD,
            "data:image/webp;base64," + _b64(48, b"RIFF\x28\x00\x00\x00WAVE"),
            "data:audio/wav;base64," + _b64(48, b"RIFF\x28\x00\x00\x00WEBP"),
            "data:audio/mpeg;base64," + _b64(48, b"\xff\x1f"),
            "data:video/mp4;base64," + _b64(48, b"ftyp"),
            "data:video/webm;base64," + _b64(48, b"OggS"),
            "data:video/quicktime;base64," + _b64(48, b"\x00\x00\x00\x08zzzz"),
        ],
        ids=[
            "gif-declared-png",
            "long-gif-declared-png",
            "png-declared-jpeg",
            "wav-declared-webp",
            "webp-declared-wav",
            "mpeg-without-frame-sync",
            "ftyp-at-the-start",
            "ogg-declared-webm",
            "unknown-first-atom-declared-quicktime",
        ],
    )
    def test_a_payload_that_is_not_its_declared_type_is_scanned(self, value):
        self._assert_scanned_as_text(value, strict=True)

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    def test_a_number_in_the_data_uri_parameters_is_scanned(self, strict):
        from tracer.utils import pii_scrubber

        uri = f"data:image/png;tel=+1-415-555-0123;base64,{MEDIA_PAYLOAD}"

        def scan(text, *, strict):
            return text.replace("+1-415-555-0123", "<PHONE_NUMBER>")

        with mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scan):
            result = pii_scrubber.scrub_pii_in_value(uri, strict=strict)

        assert result == f"data:image/png;tel=<PHONE_NUMBER>;base64,{MEDIA_PAYLOAD}"

    @pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
    @pytest.mark.parametrize(
        "template",
        [
            "data:image/png,{email}",
            "data:image/png;base64,AAAA {email}",
            "data:image/png;base64,{email}",
            "data:text/plain,Write to {email}",
            f"data:image/png;base64,{MEDIA_PAYLOAD} {{email}}",
            f"data:image/png;x={{email}};base64,{MEDIA_PAYLOAD}",
            "data:image/ hello {email}",
        ],
        ids=[
            "no-base64",
            "payload-then-text",
            "invalid-characters",
            "text-plain",
            "valid-uri-then-text",
            "address-in-a-parameter",
            "prefix-only",
        ],
    )
    def test_text_after_a_data_uri_prefix_is_redacted(self, template, strict):
        value = template.format(email=self.EMAIL)

        result, scanned = self._scrub(value, strict=strict)

        assert result == value.replace(self.EMAIL, self.TOKEN)
        assert self.EMAIL not in result
        scanned.assert_called_once_with(value, strict=strict)

    # Each non-empty payload starts with a genuine PNG signature, and each type
    # outside the accepted list has a payload long enough to be kept as media
    # if the type were accepted, so only the shape of the value sends it to the
    # scan.
    @pytest.mark.parametrize(
        "value",
        [
            f"data:image/png;base64,{MEDIA_PAYLOAD[:-1]}",
            f"data:image/png;base64,{MEDIA_PAYLOAD}AAAAA",
            f"data:image/png;base64,{MEDIA_PAYLOAD}AA-_",
            f"data:image/png;base64,{MEDIA_PAYLOAD}A===",
            f"data:image/png;base64,{MEDIA_PAYLOAD}AA=A",
            "data:image/png;base64,",
            f"data:image/png;base64,{MEDIA_PAYLOAD}\n",
            f"data:image/png;base64,{MEDIA_PAYLOAD[:32]} {MEDIA_PAYLOAD[32:]}",
            f"data:image/png;base64,{MEDIA_PAYLOAD}data:image/png;base64,AAAA",
            f"data:application/pdf;base64,{LONG_MEDIA_PAYLOAD}",
            f"data:text/plain;base64,{LONG_MEDIA_PAYLOAD}",
            f"data:image/;base64,{LONG_MEDIA_PAYLOAD}",
            f"data:image/png;charset;base64,{MEDIA_PAYLOAD}",
            f"data:application/octet-streamx;base64,{LONG_MEDIA_PAYLOAD}",
        ],
        ids=[
            "length-not-a-multiple-of-4",
            "five-more-characters",
            "url-safe-alphabet",
            "three-padding-characters",
            "padding-inside",
            "empty-payload",
            "trailing-newline",
            "whitespace-inside",
            "two-data-uris",
            "application-pdf",
            "text-plain",
            "empty-subtype",
            "parameter-without-value",
            "longer-mime-type",
        ],
    )
    def test_anything_but_a_whole_data_uri_is_scanned(self, value):
        from tracer.utils.pii_scrubber import _is_media_data_uri

        result, scanned = self._scrub(value, strict=True)

        assert _is_media_data_uri(value) is False
        assert result == value
        scanned.assert_called_once_with(value, strict=True)

    @pytest.mark.parametrize("encoded", [True, False], ids=["json-text", "native"])
    @pytest.mark.parametrize("container", ["dict", "list"])
    def test_a_data_uri_inside_json_is_kept_and_its_sibling_redacted(
        self, container, encoded
    ):
        uri = MEDIA_DATA_URIS[0]
        note = f"mail {self.EMAIL}"
        if container == "dict":
            value = {"image": uri, "note": note}
            expected = {"image": uri, "note": f"mail {self.TOKEN}"}
        else:
            value = [uri, note]
            expected = [uri, f"mail {self.TOKEN}"]

        result, scanned = self._scrub(
            json.dumps(value) if encoded else value, strict=True
        )

        assert (json.loads(result) if encoded else result) == expected
        assert uri not in {call.args[0] for call in scanned.call_args_list}

    def test_the_batch_scrub_keeps_a_data_uri_and_redacts_its_sibling(self):
        from tracer.utils import pii_scrubber

        uri = MEDIA_DATA_URIS[-1]
        value = json.dumps({"image": uri, "note": f"mail {self.EMAIL}"})
        spans = [{"project_name": "proj", "attributes": {"fi.input.value": value}}]

        def scan(text, *, strict):
            assert strict
            return text.replace(self.EMAIL, self.TOKEN)

        with (
            mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            mock.patch.object(
                pii_scrubber, "scrub_pii_in_string", side_effect=scan
            ) as scanned,
        ):
            pii_scrubber.scrub_pii_in_span_batch(spans, {"proj": True})

        stored = json.loads(spans[0]["attributes"]["fi.input.value"])
        assert stored == {"image": uri, "note": f"mail {self.TOKEN}"}
        assert uri not in {call.args[0] for call in scanned.call_args_list}

    def test_a_multi_megabyte_value_is_matched_in_linear_time(self):
        from tracer.utils.pii_scrubber import _is_media_data_uri

        # A PNG signature, then 4 MiB of base64 (zero bytes).
        payload = _b64(12, PNG_SIGNATURE) + "A" * (4 * 1024 * 1024)
        started = time.perf_counter()

        assert _is_media_data_uri(f"data:image/png;base64,{payload}") is True
        assert _is_media_data_uri(f"data:image/png;base64,{payload}A") is False
        assert (
            _is_media_data_uri(f"data:image/png;base64,{payload} {self.EMAIL}") is False
        )
        # Many parameters and no payload: no ";base64," to find.
        params = ";a=b" * 20_000
        assert _is_media_data_uri(f"data:image/png{params};base64") is False
        with_params = f"data:image/png{params};base64,{MEDIA_PAYLOAD}"
        assert _is_media_data_uri(with_params) is True
        # A linear match takes milliseconds here; the bound is loose on purpose.
        elapsed = time.perf_counter() - started
        assert elapsed < 5.0, f"data URI matching took {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# The nested-key walk over JSON text under a key that is not a content key
# ---------------------------------------------------------------------------
class TestNestedWalkUnreadableJson:
    """JSON text under such a key is walked for nested content keys. Text that
    is not JSON is kept as sent; JSON the parser refuses cannot be walked, so a
    strict scrub keeps none of it, as for a content key's value."""

    KEY = "app.payload"
    EMAIL = "jane.doe@example.com"
    REFUSED = {
        "integer-past-digit-limit": '{"n": ' + "7" * 5000 + ', "query": "%s"}',
        "nesting-past-recursion-limit": "[" * 5000 + '{"query": "%s"}' + "]" * 5000,
    }

    def _scrub(self, text, *, strict):
        """*text* under ``KEY`` after the attribute walk, over a stand-in scan
        that redacts ``EMAIL``. Returns the result and the scan mock."""
        from tracer.utils import pii_scrubber

        def scan(text, *, strict):
            return text.replace(self.EMAIL, "<EMAIL_ADDRESS>")

        with mock.patch.object(
            pii_scrubber, "scrub_pii_in_string", side_effect=scan
        ) as scanned:
            result = pii_scrubber.scrub_span_attributes({self.KEY: text}, strict=strict)
        return result[self.KEY], scanned

    @pytest.mark.parametrize("shape", sorted(REFUSED))
    def test_json_the_parser_refuses_keeps_nothing_in_a_strict_scrub(self, shape):
        from tracer.utils.pii_scrubber import UNSCANNABLE_VALUE

        stored, scanned = self._scrub(self.REFUSED[shape] % self.EMAIL, strict=True)

        assert stored == UNSCANNABLE_VALUE
        scanned.assert_not_called()

    @pytest.mark.parametrize("shape", sorted(REFUSED))
    def test_json_the_parser_refuses_is_kept_when_best_effort(self, shape):
        text = self.REFUSED[shape] % self.EMAIL

        stored, _scanned = self._scrub(text, strict=False)

        assert stored is text

    @pytest.mark.parametrize("strict", [True, False], ids=["strict", "best-effort"])
    @pytest.mark.parametrize(
        "text",
        ['{"query": jane.doe@example.com', "[not json", "mail jane.doe@example.com"],
        ids=["broken-object", "broken-list", "plain-text"],
    )
    def test_text_that_is_not_json_is_kept_as_sent(self, text, strict):
        stored, scanned = self._scrub(text, strict=strict)

        assert stored is text
        scanned.assert_not_called()

    def test_readable_json_is_still_walked(self):
        text = json.dumps({"query": f"mail {self.EMAIL}", "note": self.EMAIL})

        stored, _scanned = self._scrub(text, strict=True)

        assert json.loads(stored) == {
            "query": "mail <EMAIL_ADDRESS>",
            "note": self.EMAIL,
        }


# ---------------------------------------------------------------------------
# The attributes the model, provider, operation, parameters and tags columns
# are read from
# ---------------------------------------------------------------------------
class TestColumnSourceKeys:
    """Their columns are scrubbed whole, so their values are too, by the same
    rule, and the attribute holds what its column holds."""

    EMAIL = "jane.doe@example.com"
    TOKEN = "<EMAIL_ADDRESS>"

    @classmethod
    def _scrub(cls, attributes):
        from tracer.utils import pii_scrubber

        def scan(text, *, strict):
            return text.replace(cls.EMAIL, cls.TOKEN)

        with mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scan):
            return pii_scrubber.scrub_span_attributes(attributes, strict=True)

    def test_every_key_conversion_reads_those_columns_from_is_listed(self):
        from tracer.utils.otel import SpanAttributes
        from tracer.utils.pii_scrubber import _COLUMN_SOURCE_KEYS, _is_content_key
        from tracer.utils.semantic_conventions import AttributeAliases

        read = {
            *AttributeAliases.MODEL_NAME,
            *AttributeAliases.PROVIDER,
            *AttributeAliases.OPERATION_NAME,
            SpanAttributes.PROVIDER_NAME,
            SpanAttributes.REQUEST_PARAMETERS,
            SpanAttributes.TAG_TAGS,
        }
        assert read <= _COLUMN_SOURCE_KEYS
        # Not content keys: without this rule their values would be kept.
        assert not any(_is_content_key(key) for key in read)

    @pytest.mark.parametrize(
        "value,expected",
        [
            (f"owner {EMAIL}", f"owner {TOKEN}"),
            ({"user": EMAIL, "temperature": 0.2}, {"user": TOKEN, "temperature": 0.2}),
            (["chat", f"owner {EMAIL}"], ["chat", f"owner {TOKEN}"]),
        ],
        ids=["text", "object", "list"],
    )
    def test_each_value_is_scrubbed_whole_in_any_letter_case(self, value, expected):
        from tracer.utils.pii_scrubber import _COLUMN_SOURCE_KEYS

        for key in sorted(_COLUMN_SOURCE_KEYS):
            for name in (key, key.upper()):
                assert self._scrub({name: value}) == {name: expected}, name

    def test_a_nested_path_conversion_reads_is_scrubbed_whole(self):
        attributes = {"gen_ai": {"request": {"model": f"model for {self.EMAIL}"}}}

        stored = self._scrub(attributes)

        assert stored == {"gen_ai": {"request": {"model": f"model for {self.TOKEN}"}}}

    def test_other_structural_keys_are_kept(self):
        attributes = {"gen_ai.response.id": self.EMAIL, "app.model": self.EMAIL}

        assert self._scrub(attributes) == attributes

    @pytest.mark.parametrize(
        "attributes",
        [
            {"langfuse.observation.model.name": f"gpt-4o {EMAIL}"},
            {"Langfuse.Observation.Model.Name": f"gpt-4o {EMAIL}"},
            {"langfuse.observation.model.parameters": json.dumps({"user": EMAIL})},
            {"langfuse.observation.model.parameters": {"user": EMAIL, "n": 1}},
            {"langfuse": {"observation": {"model": {"name": f"gpt-4o {EMAIL}"}}}},
            {"langfuse.observation.model": {"parameters": {"user": EMAIL}}},
        ],
        ids=[
            "name",
            "name-any-case",
            "parameters-json-text",
            "parameters-object",
            "nested-name",
            "nested-parameters",
        ],
    )
    def test_the_langfuse_model_attributes_are_scrubbed_whole(self, attributes):
        """The Langfuse adapter reads the model name and request parameters from
        these; ``user`` in the parameters is not a content key, so only the
        whole-value rule reaches it."""
        stored = self._scrub(attributes)

        assert self.EMAIL not in json.dumps(stored)
        assert self.TOKEN in json.dumps(stored)

    def test_column_source_values_are_scrubbed_again_and_others_kept(self):
        from tracer.utils import pii_scrubber

        attributes = {
            "llm.model_name": f"model for {self.EMAIL}",
            "llm.invocation_parameters": {"user": self.EMAIL},
            "langfuse.observation.model.name": f"model for {self.EMAIL}",
            "app.note": f"note for {self.EMAIL}",
        }

        def scan(text, *, strict):
            return text.replace(self.EMAIL, self.TOKEN)

        with mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scan):
            stored = pii_scrubber.scrub_column_source_values(attributes)

        assert stored == {
            "llm.model_name": f"model for {self.TOKEN}",
            "llm.invocation_parameters": {"user": self.TOKEN},
            "langfuse.observation.model.name": f"model for {self.TOKEN}",
            "app.note": f"note for {self.EMAIL}",
        }
        # The dict that was passed in is not edited.
        assert attributes["llm.model_name"] == f"model for {self.EMAIL}"
