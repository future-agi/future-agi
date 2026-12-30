"""The `shared_files` witness: one span that only the collector's dead-letter file holds.

fi-collector keeps a span it cannot write to TrajectDB in ``/data/collector/dead_letter.jsonl``, on the
app-data volume, until an operator replays it (fi-dead-letter-replay). A resource attribute that is not a
number JSON can carry (NaN) puts one span there through the ordinary ingestion API: the collector accepts
the request, leaves the row out of its insert, and appends it with that value as null and the reason.
Nothing is paused, stopped, revoked or written by this module, and it needs no database privilege.

That record is evidence for the volume and nothing else, because no other store has the span:

* it survives the update when the target's collector keeps the file it finds;
* it survives a restore only when app-data came back;
* a target-only record must be gone after the restore.

Integration API::

    witness = DeadLetterWitness(driver)
    # Caller posts undeliverable_spans(...) to the collector with the witness tenant's own key.
    witness.capture(label, namespace, trace_id, span_id, project_id)
    before = witness.read(label)      # the same shared_files/collector_dead_letter witness each time
    witness.assert_absent(target_only_label)

The one program below runs in the app container and is fixed here. Errors carry fixed text only: a record
holds the tenant's attributes, so neither it nor a product error ever reaches a message.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import time
import uuid

DEAD_LETTER_FILE = "/data/collector/dead_letter.jsonl"
NAMESPACE_KEY = "qualification.namespace"
UNENCODABLE_KEY = "qualification.unencodable"
REASON_PREFIX = "unencodable: "
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_RECORD_BYTES = 512 * 1024
MAX_RECORDS = 8
# The collector writes a batch at most batch_max_age (5 s) after the request.
CAPTURE_SECONDS = 60

# It takes the trace as data and no path, and returns whole lines, bounded, for the host to judge.
SCAN_PROGRAM = r"""
import base64,json,os,stat,sys
needle=json.load(sys.stdin)['trace_id'].encode('ascii')
path='/data/collector/dead_letter.jsonl'
rows=[]
try:
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
except FileNotFoundError:
    fd=None
if fd is not None:
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode&0o077 or info.st_size>67108864:
            raise RuntimeError('unsupported dead-letter file')
        for line in stream:
            if needle in line:
                if len(line)>524288 or len(rows)>=8 or not line.endswith(b'\n'):
                    raise RuntimeError('dead-letter witness bound exceeded')
                rows.append(base64.b64encode(line).decode('ascii'))
print(json.dumps(rows))
"""


class DeadLetterWitnessError(RuntimeError):
    """Carries one of WITNESS_DIAGNOSTIC_DETAILS and nothing of a record or product response."""
    refusal_code = "witness_operation_unavailable"

    def __init__(self, detail):
        known = type(detail) is str and detail in WITNESS_DIAGNOSTIC_DETAILS
        self.safe_detail = detail if known else "dead-letter witness failed"
        super().__init__(self.safe_detail)


WITNESS_DIAGNOSTIC_DETAILS = frozenset((
    "dead-letter witness requires an owned disposable rehearsal project",
    "dead-letter witness requires fixed product operations",
    "invalid dead-letter witness label",
    "duplicate dead-letter witness label",
    "unknown dead-letter witness label",
    "invalid dead-letter witness identity",
    "dead-letter file is unavailable or unsupported",
    "dead-letter record is not the collector's",
    "dead-letter record of the witness span is missing",
    "dead-letter record of the witness span is ambiguous",
    "dead-letter record changed",
    "witness span also reached TrajectDB",
    "TrajectDB could not be asked for the witness span",
))


def _fail(detail):
    raise DeadLetterWitnessError(detail)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail("dead-letter record is not the collector's")
        result[key] = value
    return result


def undeliverable_spans(namespace: str, trace_hex: str, span_hex: str, start_ns: int) -> dict:
    """An OTLP/JSON request for one span the collector accepts and cannot write to TrajectDB."""
    def text(key, value):
        return {"key": key, "value": {"stringValue": value}}
    return {"resourceSpans": [{
        "resource": {"attributes": [
            text("project_name", namespace), text("service.name", namespace), text("project_type", "observe"),
            {"key": UNENCODABLE_KEY, "value": {"doubleValue": "NaN"}}]},
        "scopeSpans": [{"scope": {"name": "update-qualification"}, "spans": [{
            "traceId": trace_hex, "spanId": span_hex, "name": namespace, "kind": 1,
            "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(start_ns + 50000000),
            "attributes": [text(NAMESPACE_KEY, namespace)], "status": {"code": 1}}]}]}]}


class DeadLetterWitness:
    """Reads the collector's own durable record of a span. Never writes, replays or rotates the file."""

    def __init__(self, driver):
        self.driver = driver
        self._captures = {}
        project = getattr(driver, "project", None)
        if type(project) is not str or re.fullmatch(
                r"fagi-upd-e2e-(?:driver-m1|release)-[a-f0-9]{8,32}", project) is None:
            _fail("dead-letter witness requires an owned disposable rehearsal project")
        if not callable(getattr(driver, "app_python", None)) or not callable(getattr(driver, "trajectdb", None)):
            _fail("dead-letter witness requires fixed product operations")

    def _lines(self, trace_id):
        try:
            rows = self.driver.app_python(SCAN_PROGRAM, {"trace_id": trace_id})
        except Exception:
            _fail("dead-letter file is unavailable or unsupported")
        if type(rows) is not list or len(rows) > MAX_RECORDS or any(type(row) is not str for row in rows):
            _fail("dead-letter file is unavailable or unsupported")
        try:
            return [base64.b64decode(row, validate=True) for row in rows]
        except (binascii.Error, ValueError):
            _fail("dead-letter file is unavailable or unsupported")

    @staticmethod
    def _validate(raw, namespace, trace_id, span_id, project_id):
        """The record is this span, refused for the reason this witness gave the collector."""
        if not 0 < len(raw) <= MAX_RECORD_BYTES:
            _fail("dead-letter record is not the collector's")
        try:
            row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeDecodeError, ValueError):
            _fail("dead-letter record is not the collector's")
        attributes = row.get("attrs_string") if type(row) is dict else None
        reason = row.get("_dead_letter_reason") if type(row) is dict else None
        if not (type(attributes) is dict and attributes.get(NAMESPACE_KEY) == namespace
                and type(reason) is str and reason.startswith(REASON_PREFIX)
                and (row.get("trace_id"), row.get("id"), row.get("project_id")) == (trace_id, span_id, project_id)):
            _fail("dead-letter record is not the collector's")

    def _in_trajectdb(self, trace_id):
        try:
            rows = self.driver.trajectdb("SELECT count() AS spans FROM spans WHERE trace_id = {trace:String}",
                                         params={"trace": trace_id})
            count = int(rows[0]["spans"]) if len(rows) == 1 else None
        except Exception:
            count = None
        if count is None:
            _fail("TrajectDB could not be asked for the witness span")
        return count

    def capture(self, label: str, namespace: str, trace_id: str, span_id: str, project_id: str):
        if type(label) is not str or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", label) is None:
            _fail("invalid dead-letter witness label")
        if label in self._captures:
            _fail("duplicate dead-letter witness label")
        try:
            canonical = str(uuid.UUID(trace_id)) == trace_id and str(uuid.UUID(project_id)) == project_id
        except (AttributeError, TypeError, ValueError):
            canonical = False
        if (not canonical or type(namespace) is not str or not namespace or len(namespace) > 255
                or type(span_id) is not str or re.fullmatch(r"[a-f0-9]{16}", span_id) is None):
            _fail("invalid dead-letter witness identity")
        deadline = time.monotonic() + CAPTURE_SECONDS
        while not (lines := self._lines(trace_id)):
            if time.monotonic() >= deadline:
                _fail("dead-letter record of the witness span is missing")
            time.sleep(.5)
        if len(lines) != 1:
            _fail("dead-letter record of the witness span is ambiguous")
        self._validate(lines[0], namespace, trace_id, span_id, project_id)
        self._captures[label] = {"trace_id": trace_id, "span_id": span_id, "raw": lines[0]}
        return self.read(label)

    def _capture(self, label):
        if label not in self._captures:
            _fail("unknown dead-letter witness label")
        return self._captures[label]

    def read(self, label: str):
        capture = self._capture(label)
        lines = self._lines(capture["trace_id"])
        if not lines:
            _fail("dead-letter record of the witness span is missing")
        if len(lines) != 1:
            _fail("dead-letter record of the witness span is ambiguous")
        if lines[0] != capture["raw"]:
            _fail("dead-letter record changed")
        # In TrajectDB as well, the span would survive the loss of app-data.
        if self._in_trajectdb(capture["trace_id"]):
            _fail("witness span also reached TrajectDB")
        return {"domain": "shared_files", "origin": "collector_dead_letter",
                "identity": DEAD_LETTER_FILE + "#" + capture["trace_id"] + "/" + capture["span_id"],
                "payload_sha256": hashlib.sha256(capture["raw"]).hexdigest()}

    def assert_absent(self, label: str) -> bool:
        """Whether nothing of the label is left. False means the record or the span survived."""
        capture = self._capture(label)
        return not self._lines(capture["trace_id"]) and not self._in_trajectdb(capture["trace_id"])
