"""The JSON response recorder (contract_record.py) and its workflow wiring.

Everything but PluginProtocolTest runs in the plan job's bare python3 (no
pytest, no Django). PluginProtocolTest drives a real Django test client
through pytest and runs with the shard environment (backend-ci.yml, main
shard 1):

    uv run --no-sync python -I .ci/test_contract_record.py PluginProtocolTest
"""

import asyncio
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
CI = ROOT / "futureagi/.ci"
WORKFLOW = (ROOT / ".github/workflows/backend-ci.yml").read_text(encoding="utf-8")


def load(name):
    spec = importlib.util.spec_from_file_location(name, CI / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


record = load("contract_record")


def importable(name):
    return importlib.util.find_spec(name) is not None


class FakeResponse:
    def __init__(
        self,
        content=b"{}",
        content_type="application/json",
        status=200,
        streaming=False,
    ):
        self._content = content
        self.headers = {} if content_type is None else {"Content-Type": content_type}
        self.status_code = status
        self.streaming = streaming
        self.content_reads = 0

    @property
    def content(self):
        if self.streaming:
            raise AssertionError("a streaming body was read")
        self.content_reads += 1
        return self._content


def wsgi(path="/widgets/7/", method="GET", **extra):
    return {"PATH_INFO": path, "REQUEST_METHOD": method, **extra}


# Fake credentials, assembled at run time so no literal sits in the source.
BEARER = "Bearer " + "a1B2c3D4" * 3
JWT = "eyJ" + "hbGciOiJub25lIn0" + "." + "eyJzdWIiOiJ4In0" + "." + "c2lnbmF0dXJl"
SK_KEY = "sk-" + "proj-" + "Ab1" * 8
PK_KEY = "pk_" + "live_" + "Zx9" * 8
RK_KEY = "rk-" + "Q7w" * 7
BASE64_RUN = "aGVsbG8gd29ybGQ1" * 3
SECRETS = (BEARER, JWT, SK_KEY, PK_KEY, RK_KEY, BASE64_RUN)
# 16 distinct characters: 4 bits each, over checks.py's 3.5 threshold.
CREDENTIAL = "api_key=" + "k3j4h5g6" + "f7d8s9a0"
EMAIL = "jane" + "@" + "example.com"
# Fit the keep-rule shape (^[a-z_]{1,32}$) yet match a secret pattern.
KEEP_SHAPED_SECRETS = (
    "sk_" + "abcdefgh" * 2,
    "pk_live_" + "abcdefgh" * 2,
    "rk_" + "q" * 29,
)

FIXTURE_CONTRACT = {
    "swagger": "2.0",
    "paths": {
        "/widgets/": {},
        "/widgets/{id}/": {},
        "/widgets/{id}/runs/{run_id}/": {},
        "/files/report.{ext}/": {},
        "/items/": {},
        "/ok/": {},
        "/api/": {},
        "/a/": {},
        "/b/": {},
    },
}


def write_contract(directory, contract=FIXTURE_CONTRACT):
    path = pathlib.Path(directory) / "swagger.json"
    path.write_text(json.dumps(contract), encoding="utf-8")
    return path


class RecorderCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.path = self.dir / "out" / "contract-responses-main-1.jsonl"
        self.contract = write_contract(self.dir)
        self.recorder = self.make()

    def make(self, path=None, **limits):
        limits.setdefault("max_body_bytes", 64)
        limits.setdefault("contract_path", str(self.contract))
        return record.Recorder(str(path or self.path), **limits)

    def records(self):
        self.recorder.close()
        if not self.path.exists():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="ascii").splitlines()
        ]

    def stats(self):
        self.recorder.close()
        stats = self.dir / "out" / "contract-responses-main-1.stats.json"
        return json.loads(stats.read_text(encoding="utf-8"))


class RecorderTest(RecorderCase):
    def test_records_the_redacted_wire_body_and_nothing_about_the_request(self):
        response = FakeResponse(
            b'{"price":"9.50","count":1}', "application/json; charset=utf-8"
        )
        # What the view handed DRF; the replay must see the rendered bytes.
        response.data = {"price": 9.5, "count": 1}
        request = wsgi(
            "/widgets/7/",
            "get",
            QUERY_STRING="token=secret-query",
            HTTP_AUTHORIZATION="Bearer secret-token",
            HTTP_COOKIE="sessionid=secret-cookie",
            **{"wsgi.input": b'{"password": "secret-body"}'},
        )
        self.recorder.observe(request, response)
        self.assertEqual(
            self.records(),
            [
                {
                    "method": "GET",
                    "path": "/widgets/{seg}/",
                    "status": 200,
                    "body": {"price": "xxxx", "count": 1},
                }
            ],
        )
        text = self.path.read_text(encoding="ascii")
        self.assertNotIn("secret", text)
        self.assertNotIn("9.50", text)
        self.assertEqual(self.stats()["recorded"], 1)

    def test_async_scope_keys_and_vendor_json_types_are_recorded(self):
        self.recorder.observe(
            {"method": "POST", "path": "/items/?page=2", "query_string": b"page=2"},
            FakeResponse(b'{"detail":"x"}', "application/problem+json", 400),
        )
        self.assertEqual(
            self.records(),
            [
                {
                    "method": "POST",
                    "path": "/items/",
                    "status": 400,
                    "body": {"detail": "x"},
                }
            ],
        )

    def test_other_responses_are_counted_not_recorded(self):
        streaming = FakeResponse(streaming=True)
        cases = [
            FakeResponse(b"<p>hi</p>", "text/html; charset=utf-8"),
            FakeResponse(b"{}", None),
            streaming,
            FakeResponse(b'{"a":"' + b"x" * 100 + b'"}'),
            FakeResponse(b'{"a":'),
            FakeResponse(b"not json"),
            FakeResponse(b'{"a":NaN}'),
        ]
        for response in cases:
            self.recorder.observe(wsgi(), response)
        self.assertEqual(self.records(), [])
        self.assertEqual(streaming.content_reads, 0)
        stats = self.stats()
        self.assertEqual(
            {key: stats[key] for key in record.STAT_KEYS},
            {
                "recorded": 0,
                "not_json": 2,
                "streaming": 1,
                "too_large": 1,
                "decode_errors": 2,
                "unserializable": 1,
                "file_cap": 0,
                "errors": 0,
                "no_contract": 0,
                "dropped_secret": 0,
            },
        )
        self.assertEqual(stats["max_body_bytes"], 64)
        self.assertEqual(stats["records"], "contract-responses-main-1.jsonl")

    def test_a_response_that_raises_is_counted_and_never_raised(self):
        class Broken:
            streaming = False

            @property
            def headers(self):
                raise RuntimeError("broken response")

        self.recorder.observe(wsgi(), Broken())
        self.recorder.observe(wsgi(), object())
        self.recorder.observe({}, FakeResponse())  # no method or path
        self.assertEqual(self.records(), [])
        self.assertEqual(self.stats()["errors"], 3)

    def test_an_unwritable_destination_stops_recording_without_raising(self):
        blocker = self.dir / "blocker"
        blocker.write_text("a file where the directory should be")
        self.recorder = self.make(blocker / "responses.jsonl")
        self.recorder.observe(wsgi(), FakeResponse())
        self.recorder.observe(wsgi(), FakeResponse())
        self.recorder.close()  # its counts cannot be written either
        self.assertTrue(self.recorder.disabled)
        self.assertEqual(self.recorder.stats["errors"], 1)
        self.assertEqual(self.recorder.stats["recorded"], 0)

    def test_the_file_cap_drops_later_responses(self):
        self.recorder = self.make(max_file_bytes=100)
        for _ in range(3):
            self.recorder.observe(wsgi(), FakeResponse(b'{"a":1}'))
        self.assertEqual(len(self.records()), 1)
        self.assertLessEqual(self.path.stat().st_size, 100)
        stats = self.stats()
        self.assertEqual((stats["recorded"], stats["file_cap"]), (1, 2))

    def test_close_is_final_and_idempotent(self):
        self.recorder.observe(wsgi(), FakeResponse(b"[1]"))
        self.recorder.flush()
        self.recorder.close()
        self.recorder.observe(wsgi(), FakeResponse(b"[2]"))
        self.recorder.close()
        self.assertEqual([r["body"] for r in self.records()], [[1]])
        self.assertEqual(self.stats()["recorded"], 1)

    def test_records_append_to_an_existing_file(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"method":"GET","path":"/a/","status":200,"body":0}\n')
        self.recorder.observe(wsgi("/b/"), FakeResponse(b"1"))
        self.assertEqual([r["path"] for r in self.records()], ["/a/", "/b/"])


class PathTest(unittest.TestCase):
    def test_each_xdist_worker_writes_its_own_file(self):
        self.assertEqual(record.worker_path("d/r.jsonl", ""), "d/r.jsonl")
        self.assertEqual(record.worker_path("d/r.jsonl", "gw3"), "d/r.gw3.jsonl")
        self.assertEqual(record.stats_path("d/r.jsonl"), "d/r.stats.json")
        self.assertEqual(record.stats_path("d/r.gw3.jsonl"), "d/r.gw3.stats.json")


class RedactionTest(unittest.TestCase):
    def test_data_keys_become_distinct_placeholders_and_schema_keys_stay(self):
        uuid_key = "0b8a6c1e-2f3d-4a5b-9c8d-7e6f5a4b3c2d"
        body = {
            "table": [
                {
                    uuid_key: {"value": "A1"},
                    "1c9b7d2f-3e4a-4b6c-8d9e-8f7a6b5c4d3e": {"value": "B2"},
                    "12345": 1,
                    "deadbeefcafe": 2,
                    "Jane Doe": 3,
                    "jane@example.com": 4,
                    "k1": 5,
                    "field_name": 6,
                    "camelCase2": 7,
                }
            ]
        }
        row = record.redact(body)["table"][0]
        self.assertEqual(len(row), 9)
        # Schema keys, including one that looks like a placeholder, are kept.
        for key in ("k1", "field_name", "camelCase2"):
            self.assertIn(key, row)
        self.assertEqual(row["k1"], 5)
        placeholders = [
            key for key in row if key not in ("k1", "field_name", "camelCase2")
        ]
        self.assertEqual(len(placeholders), 6)
        self.assertEqual(len(set(placeholders)), 6)
        for key in placeholders:
            self.assertRegex(key, r"^k\d+$")
        text = json.dumps(row)
        for raw in (uuid_key, "12345", "deadbeefcafe", "Jane Doe", "jane@example.com"):
            self.assertNotIn(raw, text)
        # Values under replaced keys are still redacted, not dropped.
        self.assertEqual(
            sorted(v["value"] for v in row.values() if isinstance(v, dict)),
            ["xx", "xx"],
        )
        self.assertEqual(record.redact({"table": []}), {"table": []})

    def test_each_string_shape_is_redacted(self):
        redact = record.redact_string
        for value in (
            "0b8a6c1e-2f3d-4a5b-9c8d-7e6f5a4b3c2d",
            "0B8A6C1E-2F3D-4A5B-9C8D-7E6F5A4B3C2D",
        ):
            self.assertEqual(redact(value), record.REDACTED_UUID)
        self.assertEqual(redact("2024-03-05"), "2000-01-01")
        # A date-time keeps its shape; only the digits are fixed.
        self.assertEqual(redact("2024-03-05T10:11:12Z"), record.REDACTED_DATETIME)
        for value, redacted in (
            ("2024-03-05T10:11:12Z", "2000-01-01T00:00:00Z"),
            ("2024-03-05t10:11:12z", "2000-01-01t00:00:00z"),
            ("2024-03-05T10:11:12.123456Z", "2000-01-01T00:00:00.000000Z"),
            ("2024-03-05T10:11:12,5Z", "2000-01-01T00:00:00,0Z"),
            ("2024-03-05T10:11:12+05:30", "2000-01-01T00:00:00+00:00"),
            ("2024-03-05T10:11:12-0800", "2000-01-01T00:00:00+0000"),
            ("2024-03-05T10:11:12+05", "2000-01-01T00:00:00+00"),
            ("2024-03-05 10:11:12", "2000-01-01 00:00:00"),
            ("2024-03-05T10:11", "2000-01-01T00:00"),
        ):
            with self.subTest(value=value):
                self.assertEqual(redact(value), redacted)
        # Past the cap a date-time is x-filled like any long text.
        self.assertEqual(redact("2024-03-05T10:11:12." + "1" * 50 + "Z"), "x" * 64)
        self.assertEqual(redact("Hello"), "xxxxx")
        self.assertEqual(redact("9.50"), "xxxx")
        self.assertEqual(redact("Jane Doe <jane@example.com> " * 10), "x" * 64)
        self.assertEqual(redact(""), "")
        # The placeholders are what the frontend's checks accept.
        self.assertRegex(
            record.REDACTED_UUID,
            r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        )

    def test_date_time_drift_survives_redaction(self):
        # The string checks openapi-contract.js applies (RegExp.test, min and
        # max length), with the constraints of a contract date-time field
        # (HostUpdateStatusResponseResultSnapshotVersions.observed_at).
        pattern = "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"

        def passes(value):
            return bool(re.search(pattern, value)) and 20 <= len(value) <= 20

        self.assertTrue(passes(record.redact_string("2024-03-05T10:11:12Z")))
        for value in (
            "2024-03-05T10:11:12.123456Z",
            "2024-03-05T10:11:12+00:00",
            "2024-03-05 10:11:12Z",
            "2024-03-05T10:11Z",
        ):
            with self.subTest(value=value):
                self.assertFalse(passes(value))
                self.assertFalse(passes(record.redact_string(value)))

    def test_enum_like_identifiers_are_kept(self):
        for value in ("active", "eval_mapping", "x", "_", "a" * 32, "bearer"):
            with self.subTest(value=value):
                self.assertEqual(record.redact_string(value), value)
        # Outside the keep shape: redacted like any other text.
        for value in ("a" * 33, "Active", "in-progress", "gpt4", "two words"):
            with self.subTest(value=value):
                self.assertEqual(record.redact_string(value), "x" * len(value))

    def test_token_looking_strings_are_redacted(self):
        for value in SECRETS:
            with self.subTest(value=value[:6]):
                self.assertIsNotNone(record.secret_kind(value))
                self.assertEqual(record.redact_string(value), "x" * min(len(value), 64))

    def test_the_keep_rule_never_keeps_a_secret_pattern_string(self):
        for value in KEEP_SHAPED_SECRETS:
            with self.subTest(value=value[:6]):
                self.assertTrue(record.KEEP_IDENTIFIER.fullmatch(value))
                self.assertIsNotNone(record.secret_kind(value))
                self.assertEqual(record.redact_string(value), "x" * len(value))
        # Whatever the keep rule does keep, the secret scan passes.
        for value in ("active", "a" * 32, "bearer", "sk_short", "eval_mapping"):
            with self.subTest(value=value):
                self.assertEqual(record.redact_string(value), value)
                self.assertIsNone(record.secret_kind(value))

    def test_credential_assignments_and_emails_are_secrets(self):
        self.assertEqual(record.secret_kind(CREDENTIAL), "credential")
        self.assertEqual(
            record.secret_kind("password: " + "Zq8Wx7Vy" + "6Ut5Rs4P"), "credential"
        )
        # The source's entropy threshold: a repeated value is not flagged.
        self.assertIsNone(record.secret_kind("token=" + "a" * 16))
        self.assertEqual(record.secret_kind(EMAIL), "email address")
        for value in (CREDENTIAL, EMAIL):
            with self.subTest(value=value[:4]):
                self.assertEqual(record.redact_string(value), "x" * len(value))

    def test_the_shape_is_preserved(self):
        body = {
            "count": 3,
            "ratio": 2.5,
            "ok": True,
            "off": False,
            "none": None,
            "status": "active",
            "results": [
                {"id": "0b8a6c1e-2f3d-4a5b-9c8d-7e6f5a4b3c2d", "name": "Widget"},
                {"id": "1c9b7d2f-3a4e-4b6c-8d9e-8f7a6b5c4d3e", "name": ""},
            ],
            "empty_list": [],
            "empty_object": {},
            "nested": [[1, "Ab"], []],
        }
        self.assertEqual(
            record.redact(body),
            {
                "count": 3,
                "ratio": 2.5,
                "ok": True,
                "off": False,
                "none": None,
                "status": "active",
                "results": [
                    {"id": record.REDACTED_UUID, "name": "xxxxxx"},
                    {"id": record.REDACTED_UUID, "name": ""},
                ],
                "empty_list": [],
                "empty_object": {},
                "nested": [[1, "xx"], []],
            },
        )
        self.assertEqual(record.redact(7), 7)
        self.assertIsNone(record.redact(None))
        self.assertEqual(record.redact("Top"), "xxx")


class TemplatePathTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.words = record.load_route_words(str(write_contract(tmp.name)))

    def test_route_words_are_the_static_segments(self):
        self.assertEqual(
            self.words,
            {"widgets", "runs", "items", "ok", "api", "a", "b", "files"},
        )

    def test_tokens_become_seg_and_route_words_stay(self):
        template = record.template_path
        self.assertEqual(
            template("/widgets/7/runs/Jane-Doe/", self.words),
            "/widgets/{seg}/runs/{seg}/",
        )
        self.assertEqual(template("/widgets/", self.words), "/widgets/")
        self.assertEqual(
            template("/nowhere/" + SK_KEY + "/", self.words), "/{seg}/{seg}/"
        )
        # A value that equals a route word is a public word; it stays.
        self.assertEqual(template("/widgets/runs/", self.words), "/widgets/runs/")
        self.assertEqual(template("/files/report.csv/", self.words), "/files/{seg}/")

    def test_the_committed_contract_is_found_from_the_plugin_file(self):
        found = record.find_contract()
        self.assertEqual(
            os.path.realpath(found),
            os.path.realpath(ROOT / "api_contracts/openapi/swagger.json"),
        )
        words = record.load_route_words(found)
        self.assertIn("accounts", words)
        self.assertFalse(any("{" in word for word in words))

    def test_the_search_stops_at_the_repository_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / ".git").mkdir()
            plugin = root / "futureagi" / ".ci" / "contract_record.py"
            plugin.parent.mkdir(parents=True)
            plugin.write_text("")
            self.assertIsNone(record.find_contract(str(plugin)))
            contract = root / "api_contracts" / "openapi" / "swagger.json"
            contract.parent.mkdir(parents=True)
            contract.write_text("{}")
            self.assertEqual(
                os.path.realpath(record.find_contract(str(plugin))),
                os.path.realpath(contract),
            )


class SafetyTest(RecorderCase):
    def test_secret_values_never_reach_the_records(self):
        self.recorder = self.make(max_body_bytes=4096)
        body = {"token": BEARER, "items": list(SECRETS), "kind": "api_key"}
        self.recorder.observe(
            wsgi("/widgets/" + JWT + "/"),
            FakeResponse(json.dumps(body).encode(), status=201),
        )
        records = self.records()
        text = self.path.read_text(encoding="ascii")
        self.assertEqual(self.stats()["recorded"], 1)
        self.assertEqual(
            records,
            [
                {
                    "method": "GET",
                    "path": "/widgets/{seg}/",
                    "status": 201,
                    "body": {
                        "token": "x" * len(BEARER),
                        "items": ["x" * min(len(value), 64) for value in SECRETS],
                        "kind": "api_key",
                    },
                }
            ],
        )
        for value in SECRETS:
            self.assertNotIn(value, text)
        self.assertNotIn("eyJ", text)

    def test_a_secret_in_a_kept_string_drops_the_record(self):
        # Original keys are scanned before they are replaced by placeholders.
        self.recorder.observe(wsgi(), FakeResponse(b'{"' + SK_KEY.encode() + b'":1}'))
        self.assertEqual(self.records(), [])
        stats = self.stats()
        self.assertEqual((stats["dropped_secret"], stats["recorded"]), (1, 0))

    def test_a_credential_or_email_key_drops_the_record(self):
        for key in (CREDENTIAL, EMAIL):
            self.recorder.observe(wsgi(), FakeResponse(b'{"' + key.encode() + b'":1}'))
        self.assertEqual(self.records(), [])
        stats = self.stats()
        self.assertEqual((stats["dropped_secret"], stats["recorded"]), (2, 0))

    def test_a_secret_key_nested_in_a_list_drops_the_record(self):
        body = json.dumps({"items": [{"ok": 1}, {EMAIL: 1}]}).encode()
        self.recorder.observe(wsgi(), FakeResponse(body))
        self.assertEqual(self.records(), [])
        stats = self.stats()
        self.assertEqual((stats["dropped_secret"], stats["recorded"]), (1, 0))

    def test_replaced_keys_are_written_as_numbered_placeholders(self):
        first = "0b8a6c1e-2f3d-4a5b-9c8d-7e6f5a4b3c2d"
        second = "1c9b7d2f-3e4a-4b6c-8d9e-8f7a6b5c4d3e"
        body = {"rows": [{first: {"n": 1}, second: {"n": 2}, "name": "Ab"}]}
        # This body is over the default 64-byte test cap.
        self.recorder.close()
        self.recorder = self.make(max_body_bytes=4096)
        for _ in range(2):
            self.recorder.observe(wsgi(), FakeResponse(json.dumps(body).encode()))
        written = self.records()
        self.assertEqual(len(written), 2)
        # Deterministic: the same input gives the same placeholders.
        self.assertEqual(written[0]["body"], written[1]["body"])
        row = written[0]["body"]["rows"][0]
        self.assertEqual(set(row), {"k1", "k2", "name"})
        self.assertEqual((row["k1"], row["k2"]), ({"n": 1}, {"n": 2}))
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn(first, text)
        self.assertNotIn(second, text)

    def test_a_token_shaped_route_word_drops_the_record(self):
        # Templating keeps route words; the scan still covers the path.
        word = "gh" + "p_" + "abcdefgh" * 3
        directory = self.dir / "token-route"
        directory.mkdir()
        contract = write_contract(directory, {"paths": {f"/{word}/": {}}})
        path = self.dir / "token-route.jsonl"
        recorder = self.make(path, contract_path=str(contract))
        recorder.observe(wsgi(f"/{word}/"), FakeResponse(b"{}"))
        recorder.close()
        self.assertFalse(path.exists())
        self.assertEqual(recorder.stats["dropped_secret"], 1)
        self.assertEqual(recorder.stats["recorded"], 0)

    def test_an_unreadable_contract_records_nothing_for_the_session(self):
        broken = self.dir / "broken.json"
        broken.write_text("{not json")
        directory = self.dir / "no-paths"
        directory.mkdir()
        no_paths = write_contract(directory, {"swagger": "2.0", "paths": {}})
        for contract in (self.dir / "absent.json", broken, no_paths):
            with self.subTest(contract=contract.name):
                path = self.dir / f"{contract.stem}.jsonl"
                recorder = self.make(path, contract_path=str(contract))
                for _ in range(2):
                    recorder.observe(wsgi(), FakeResponse(b'{"a":1}'))
                recorder.observe(wsgi(), FakeResponse(b"<p>", "text/html"))
                recorder.close()
                self.assertFalse(path.exists())
                self.assertEqual(recorder.stats["no_contract"], 2)
                self.assertEqual(recorder.stats["not_json"], 1)
                self.assertEqual(recorder.stats["recorded"], 0)
                self.assertEqual(recorder.stats["errors"], 0)
                stats = json.loads(
                    (self.dir / f"{contract.stem}.stats.json").read_text()
                )
                self.assertEqual(stats["no_contract"], 2)

    def test_a_contract_that_cannot_be_found_records_nothing(self):
        recorder = self.make(contract_path=None)
        original = record.find_contract
        record.find_contract = lambda start=None: None
        try:
            recorder.observe(wsgi(), FakeResponse(b'{"a":1}'))
        finally:
            record.find_contract = original
        recorder.close()
        self.assertFalse(self.path.exists())
        self.assertEqual(recorder.stats["no_contract"], 1)


class WrapTest(RecorderCase):
    def test_the_sync_wrapper_is_transparent_to_the_test(self):
        response = FakeResponse(b'{"ok":true}')
        opaque = object()

        class Client:
            def request(self, **request):
                if request["PATH_INFO"] == "/boom/":
                    raise LookupError("the view raised")
                if request["PATH_INFO"] == "/opaque/":
                    return opaque
                return response

        class APIClient(Client):
            def request(self, **kwargs):
                kwargs.update(HTTP_AUTHORIZATION="Bearer secret-token")
                return super().request(**kwargs)

        original = Client.__dict__["request"]
        restore = record.wrap_sync(Client, self.recorder)
        try:
            self.assertIs(Client().request(**wsgi("/ok/")), response)
            self.assertIs(APIClient().request(**wsgi("/api/", "PATCH")), response)
            self.assertIs(Client().request(**wsgi("/opaque/")), opaque)
            with self.assertRaises(LookupError):
                Client().request(**wsgi("/boom/"))
        finally:
            restore()
        self.assertIs(Client.__dict__["request"], original)
        self.assertEqual(
            [(r["method"], r["path"]) for r in self.records()],
            [("GET", "/ok/"), ("PATCH", "/api/")],
        )
        self.assertNotIn("secret", self.path.read_text(encoding="ascii"))
        self.assertEqual(self.stats()["errors"], 1)  # the opaque response

    def test_the_async_wrapper_awaits_and_records(self):
        response = FakeResponse(b"[1,2]", status=201)

        class AsyncClient:
            async def request(self, **request):
                return response

        restore = record.wrap_async(AsyncClient, self.recorder)
        try:
            result = asyncio.run(
                AsyncClient().request(method="POST", path="/items/", query_string="")
            )
        finally:
            restore()
        self.assertIs(result, response)
        self.assertEqual(
            self.records(),
            [{"method": "POST", "path": "/items/", "status": 201, "body": [1, 2]}],
        )


@unittest.skipUnless(
    importable("django") and importable("pytest"), "run with the shard environment"
)
class PluginProtocolTest(unittest.TestCase):
    def test_a_real_test_client_response_is_recorded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            (root / "record_urls.py").write_text(
                textwrap.dedent(
                    """
                    from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
                    from django.urls import path


                    def widget(request, pk):
                        return JsonResponse({"id": pk, "price": "9.50"})


                    def page(request):
                        return HttpResponse("<p>hi</p>")


                    def stream(request):
                        return StreamingHttpResponse(
                            iter([b'{"a":', b"1}"]), content_type="application/json"
                        )


                    # "accounts" is a route word of the committed contract;
                    # the id segment is not.
                    urlpatterns = [
                        path("accounts/<int:pk>/", widget),
                        path("page/", page),
                        path("stream/", stream),
                    ]
                    """
                )
            )
            (root / "conftest.py").write_text(
                textwrap.dedent(
                    """
                    import django
                    from django.conf import settings

                    settings.configure(
                        ALLOWED_HOSTS=["testserver"],
                        ROOT_URLCONF="record_urls",
                        SECRET_KEY="contract-record-self-test",
                        MIDDLEWARE=[],
                        INSTALLED_APPS=[],
                    )
                    django.setup()
                    """
                )
            )
            (root / "test_client.py").write_text(
                textwrap.dedent(
                    """
                    from django.test import Client


                    def test_requests():
                        client = Client(HTTP_AUTHORIZATION="Bearer secret-token")
                        response = client.get("/accounts/7/", {"q": "secret-query"})
                        assert response.json()["id"] == 7
                        assert client.get("/page/").status_code == 200
                        response = client.get("/stream/")
                        assert b"".join(response.streaming_content) == b'{"a":1}'
                    """
                )
            )
            out = root / "out" / "responses.jsonl"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "contract_record",
                    f"--ci-contract-record={out}",
                    "test_client.py",
                ],
                cwd=root,
                env={
                    **os.environ,
                    "PYTHONPATH": str(CI),
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                    "PYTEST_ADDOPTS": "",
                    "PYTEST_XDIST_WORKER": "",
                },
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            text = out.read_text(encoding="ascii")
            self.assertEqual(
                [json.loads(line) for line in text.splitlines()],
                [
                    {
                        "method": "GET",
                        "path": "/accounts/{seg}/",
                        "status": 200,
                        "body": {"id": 7, "price": "xxxx"},
                    }
                ],
            )
            self.assertNotIn("secret", text)
            self.assertNotIn("9.50", text)
            stats = json.loads((root / "out/responses.stats.json").read_text())
            self.assertEqual((stats["streaming"], stats["not_json"]), (1, 1))
            self.assertEqual(
                (stats["errors"], stats["no_contract"], stats["dropped_secret"]),
                (0, 0, 0),
            )


def job(name):
    rest = WORKFLOW.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [a-z0-9-]+:\n", rest, maxsplit=1)[0]


class WorkflowTest(unittest.TestCase):
    def test_every_shard_records_responses_beside_its_receipt(self):
        shard = WORKFLOW.split("      - name: Run shard\n", 1)[1].split(
            "  saml-multiworker:\n", 1
        )[0]
        command = shard.split("      - name:", 1)[0]
        self.assertIn(" -p contract_record ", command)
        # Dev pushes only: PRs, the merge queue and Retarget proof neither
        # upload nor read the records, so their shards must not write them.
        self.assertIn(
            "${{ github.workflow == 'Backend CI' && github.event_name == 'push'"
            " && github.ref == 'refs/heads/dev' && "
            "'--ci-contract-record=\"$RUNNER_TEMP/contract-record/"
            "contract-responses-$SUITE-$GROUP.jsonl\"' || '' }} \\\n",
            command,
        )
        self.assertEqual(command.count("--ci-contract-record"), 1)
        # Not in shard-receipt: the required collection and terminal-parity
        # jobs download that artifact whole.
        upload = shard.split("      - name: Upload the recorded API responses", 1)[1]
        upload = upload.split("      - name:", 1)[0]
        self.assertRegex(upload, r"uses: actions/upload-artifact@[0-9a-f]{40} ")
        # The required shard job carries no continue-on-error anywhere
        # (test_db_dump.py); a missing record file is ignored instead.
        self.assertNotIn("continue-on-error", shard)
        for line in (
            "github.workflow == 'Backend CI' && github.event_name == 'push'"
            " && github.ref == 'refs/heads/dev'",
            "name: contract-responses-${{ matrix.suite }}-${{ matrix.group }}\n",
            "path: ${{ runner.temp }}/contract-record\n",
            # Public artifact (ruling gilfoyle-1205-drift-artifacts-r2).
            "retention-days: 1\n",
            "if-no-files-found: ignore\n",
        ):
            self.assertIn(line, upload)

    def test_the_plugin_protocol_test_runs_in_the_shard_environment(self):
        step = (
            job("test")
            .split(
                "      - name: Exercise API response recording with the installed"
                " shard pytest\n",
                1,
            )[1]
            .split("\n      - ", 1)[0]
        )
        self.assertIn("        if: matrix.group == 1 && matrix.suite == 'main'\n", step)
        self.assertIn("        timeout-minutes: 3\n", step)
        self.assertIn(
            "        run: uv run --no-sync python -I"
            " .ci/test_contract_record.py PluginProtocolTest\n",
            step,
        )
        self.assertNotIn("continue-on-error", step)

    def test_the_drift_report_never_gates_the_merge(self):
        drift = job("contract-drift")
        self.assertIn("    name: API response drift (report)\n", drift)
        self.assertIn("    needs: [changes, test]\n", drift)
        # Not job-level: that leaves the job's check run failed, which the
        # batch train (statusCheckRollup) and the base-health breaker read as
        # red. Every step instead carries its own, with a timeout, under a
        # job timeout above their sum, so the job itself ends success.
        self.assertNotRegex(drift, r"(?m)^    continue-on-error:")
        job_timeout = int(re.search(r"(?m)^    timeout-minutes: (\d+)$", drift)[1])
        steps = drift.split("\n      - ")[1:]
        self.assertGreaterEqual(len(steps), 6)
        step_timeouts = 0
        for step in steps:
            with self.subTest(step=step.split("\n", 1)[0]):
                self.assertIn("\n        continue-on-error: true\n", step)
                minutes = re.search(r"(?m)^        timeout-minutes: (\d+)$", step)
                self.assertTrue(minutes)
                step_timeouts += int(minutes[1])
        self.assertGreater(job_timeout, step_timeouts)
        self.assertIn(
            "    if: ${{ !cancelled() && github.workflow == 'Backend CI'"
            " && github.event_name == 'push' && github.ref == 'refs/heads/dev'"
            " && needs.test.result != 'skipped' }}\n",
            drift,
        )
        self.assertIn("pattern: contract-responses-*\n", drift)
        self.assertIn("node scripts/contract-drift-replay.mjs", drift)
        self.assertIn("retention-days: 1\n", drift)
        self.assertNotIn("retention-days: 7", drift)
        for action in ("upload-artifact", "download-artifact", "setup-node"):
            refs = re.findall(rf"uses: actions/{action}@(\S+)", drift)
            self.assertTrue(refs, action)
            for ref in refs:
                self.assertRegex(ref, r"^[0-9a-f]{40}$")
        self.assertNotIn("secrets.", drift)
        self.assertNotIn("permissions:", drift)
        gate = WORKFLOW.split("\n  backend-tests:\n", 1)[1]
        self.assertNotIn("contract-drift", gate)
        self.assertNotIn("contract-drift", job("candidate-receipt"))


if __name__ == "__main__":
    unittest.main()
