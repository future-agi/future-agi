"""The JSON response recorder (contract_record.py) and its workflow wiring.

Everything but PluginProtocolTest runs in the plan job's bare python3 (no
pytest, no Django). PluginProtocolTest drives a real Django test client
through pytest and runs with the shard environment:

    uv run --no-sync python -I .ci/test_contract_record.py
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


class RecorderCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.path = self.dir / "out" / "contract-responses-main-1.jsonl"
        self.recorder = self.make()

    def make(self, path=None, **limits):
        limits.setdefault("max_body_bytes", 64)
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
    def test_records_the_wire_body_and_nothing_about_the_request(self):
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
                    "path": "/widgets/7/",
                    "status": 200,
                    "body": {"price": "9.50", "count": 1},
                }
            ],
        )
        self.assertNotIn("secret", self.path.read_text(encoding="ascii"))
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


                    urlpatterns = [
                        path("widgets/<int:pk>/", widget),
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
                        response = client.get("/widgets/7/", {"q": "secret-query"})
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
                        "path": "/widgets/7/",
                        "status": 200,
                        "body": {"id": 7, "price": "9.50"},
                    }
                ],
            )
            self.assertNotIn("secret", text)
            stats = json.loads((root / "out/responses.stats.json").read_text())
            self.assertEqual((stats["streaming"], stats["not_json"]), (1, 1))
            self.assertEqual(stats["errors"], 0)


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
            "retention-days: 3\n",
            "if-no-files-found: ignore\n",
        ):
            self.assertIn(line, upload)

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
        self.assertIn("retention-days: 7\n", drift)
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
