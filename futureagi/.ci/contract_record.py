"""pytest plugin for Backend CI: records the JSON responses tests receive.

The frontend validates every API response against the generated OpenAPI
contract, but only in the browser and only as a console warning. The backend
checks a response only when its view opts into strict validation, and it
checks the serializer input (``response.data``), not the bytes on the wire.
This plugin records what the Django test client actually returned, so the
"API response drift (report)" job can replay each body through the
frontend's own validator (frontend/scripts/contract-drift-replay.mjs).

One JSON line per response whose Content-Type is JSON:

    {"method": "GET", "path": "/model-hub/experiments/v2/{seg}/", "status": 200, "body": ...}

The records are uploaded as artifacts of a public repository, so no raw
value from a response or a request path is written (ruling
gilfoyle-1205-drift-artifacts-r2). Before anything is written:

- ``path`` has no query string, and each segment that is not a static
  route word of the committed contract (api_contracts/openapi/swagger.json)
  becomes ``{seg}``. The frontend matcher turns a ``{param}`` into
  ``[^/]+``, which ``{seg}`` (percent-encoded by URL parsing) still
  matches. When the contract cannot be read, nothing is recorded for the
  session (``no_contract``).
- ``body`` is ``json.loads(response.content)`` with its shape kept (keys,
  numbers, booleans, nulls, array lengths, nesting) and every string
  replaced: a UUID by REDACTED_UUID, an ISO date by REDACTED_DATE, an ISO
  date-time by a fixed instant in the same shape (separator, seconds,
  fraction length and offset form kept; see redact_datetime), anything
  else by ``"x" * min(len, 64)``. An enum-like identifier
  (KEEP_IDENTIFIER, ``^[a-z_]{1,32}$``) that matches no secret pattern is
  kept verbatim, and ``""`` stays ``""``.
- Object keys: only identifier-like field names (SCHEMA_KEY, and not
  hex or UUID-like) are kept; any other key is data and becomes ``k1``,
  ``k2``, ... numbered within its object (redact_keys).
- The original keys at every depth are scanned before redaction, and the
  method, templated path and redacted body after it, with SECRET_PATTERNS,
  the generic ``name=value`` credential check and an email pattern; any
  match drops the whole record (``dropped_secret``). Raw values are never
  scanned or written.

Known limits of the redaction (report-only, so they are accepted):
a string over 64 characters is capped, so a maxLength
above 64 can never be seen broken; and a pattern or enum that ``"x" * n``
or a placeholder does not satisfy (sha256, semver, numeric strings,
upper-case or hyphenated enums) shows as false drift.

Nothing about the request is recorded: no request body, header, cookie or
query string. A streaming response is never read (reading it would consume
the stream the test is about to read). A body over MAX_BODY_BYTES, a non-JSON
response and a body that does not decode are counted, not recorded. The
counts go to ``<path stem>.stats.json`` when pytest unconfigures.

The hook wraps ``django.test.Client.request`` and
``django.test.AsyncClient.request``. Every Django test client request goes
through one of them, including DRF's APIClient (its ``request`` calls
``super().request``) and each hop of ``follow=True``. A recording failure
is counted and never raised: the wrapper returns the response, or lets the
test's own exception propagate, exactly as the original call did.

Under pytest-xdist each worker appends to its own file (``.gw0`` etc. before
the suffix), so lines never interleave.

    PYTHONPATH=.ci pytest -p contract_record --ci-contract-record=responses.jsonl ...

This module imports neither pytest nor Django at import time, so its unit
tests (test_contract_record.py) run in the plan job's bare python3.
"""

import functools
import json
import math
import os
import re
import threading
from collections import Counter

# A larger body is counted, not recorded: the artifact stays small and one
# huge export response cannot slow a shard.
MAX_BODY_BYTES = 256 * 1024
# Per process. Past this the recorder counts and drops further responses.
MAX_FILE_BYTES = 256 * 1024 * 1024
# The frontend's own test (openapi-contract.js JSON_CONTENT_TYPE_RE).
JSON_CONTENT_TYPE = re.compile(r"application/json|\+json", re.IGNORECASE)
WRAPPED_MARK = "_ci_contract_record_original"
STAT_KEYS = (
    "recorded",
    "not_json",
    "streaming",
    "too_large",
    "decode_errors",
    "unserializable",
    "file_cap",
    "errors",
    "no_contract",
    "dropped_secret",
)

# The committed contract, relative to the repository root. Its static path
# segments are the only path words a record keeps.
CONTRACT_PARTS = ("api_contracts", "openapi", "swagger.json")
PATH_PLACEHOLDER = "{seg}"

# Shape-preserving redaction (ruling gilfoyle-1205-drift-artifacts-r2).
# The frontend validator (openapi-contract.js schemaToZod) enforces format
# "uuid", so the placeholder is a valid version-4 UUID. It ignores the
# "date" and "date-time" formats but does apply pattern, minLength and
# maxLength, and many date-time fields carry
# ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ with length 20.
# So a date-time keeps its shape (separator, seconds, fraction length,
# offset form) and only its digits become a fixed instant.
REDACTED_UUID = "00000000-0000-4000-8000-000000000000"
REDACTED_DATE = "2000-01-01"
REDACTED_DATETIME = "2000-01-01T00:00:00Z"  # the shape of "...T10:11:12Z"
# Also caps the redaction of a long value, so a contract maxLength above
# 64 cannot be seen broken (a known limit of the ruling).
MAX_REDACTED_LENGTH = 64
UUID_SHAPE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
DATE_SHAPE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
DATETIME_SHAPE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?P<sep>[Tt ])[0-9]{2}:[0-9]{2}"
    r"(?P<seconds>:[0-9]{2}(?P<fraction>[.,][0-9]+)?)?"
    r"(?P<offset>[Zz]|[+-][0-9]{2}(?::?[0-9]{2})?)?"
)
# Enum-like identifiers ("active", "eval_mapping") are kept so enum and
# pattern checks still see real values.
KEEP_IDENTIFIER = re.compile(r"[a-z_]{1,32}")

# Belt and braces after redaction. Taken from the repo's skill secret scan
# (futureagi/model_hub/services/skills_hub/checks.py _SECRET_PATTERNS; its
# "provider API key" and "Stripe key" widened to any sk/pk/rk key with - or
# _, which also covers tracer/utils/pii_scrubber.py's API_KEY pattern), plus
# bearer tokens, long base64 runs, its generic credential check
# (GENERIC_SECRET) and pii_scrubber.py's email pattern. Kept local: this
# module imports nothing from the app.
SECRET_PATTERNS = (
    ("bearer token", re.compile(r"\bbearer\s+\S{8,}", re.IGNORECASE)),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")),
    ("sk/pk/rk key", re.compile(r"(?<![A-Za-z0-9])[spr]k[-_][A-Za-z0-9_-]{16,}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{16,}")),
    ("Google API key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}")),
    # tracer/utils/pii_scrubber.py EMAIL_ADDRESS. Not a secret, but a raw
    # value all the same; a key or route word holding one drops the record.
    ("email address", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
)
# checks.py _GENERIC_SECRET and its entropy threshold (_secret_matches): a
# credential-named assignment whose value has 3.5+ bits per character.
GENERIC_SECRET = re.compile(
    r"\b(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?"
    r"(?P<value>[A-Za-z0-9/+_\-]{16,})",
    re.I,
)
GENERIC_SECRET_MIN_ENTROPY = 3.5
# A base64 (or base64url) run of 40+ characters mixing upper case, lower
# case and digits. Contract route words are lower case, so they never match.
LONG_BASE64_RUN = re.compile(r"[A-Za-z0-9+/_-]{40,}={0,2}")
_UPPER = re.compile(r"[A-Z]")
_LOWER = re.compile(r"[a-z]")
_DIGIT = re.compile(r"[0-9]")


def find_contract(start=None):
    """The committed swagger.json above this file, or None.

    Walks up from the plugin's own directory (futureagi/.ci), not the
    working directory (shards run in futureagi/), and stops at the first
    directory holding the contract or a .git entry.
    """
    here = os.path.dirname(os.path.realpath(start or __file__))
    while True:
        candidate = os.path.join(here, *CONTRACT_PARTS)
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(here)
        if parent == here or os.path.exists(os.path.join(here, ".git")):
            return None
        here = parent


def load_route_words(contract_path):
    """The static segments of every contract path, or None.

    An unreadable file, bad JSON or encoding, a document that is not an
    object, a path of the wrong type or nesting too deep to parse gives
    None. Anything else still fails closed: the caller has already set
    route_words to None, and observe counts the error.
    """
    try:
        if not contract_path:
            return None
        with open(contract_path, encoding="utf-8") as handle:
            paths = json.load(handle).get("paths")
        if not isinstance(paths, dict) or not paths:
            return None
        words = frozenset(
            segment
            for template in paths
            if isinstance(template, str)
            for segment in template.split("/")
            if segment and "{" not in segment and "}" not in segment
        )
        return words or None
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return None


def template_path(path, route_words):
    """Each segment that is not a contract route word becomes {seg}."""
    return "/".join(
        segment if segment == "" or segment in route_words else PATH_PLACEHOLDER
        for segment in path.split("/")
    )


def _entropy(value):
    """Shannon entropy in bits per character (checks.py _secret_matches)."""
    counts = Counter(value)
    return -sum(
        (count / len(value)) * math.log2(count / len(value))
        for count in counts.values()
    )


def secret_kind(text):
    """The name of the first secret pattern text matches, or None."""
    for kind, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            return kind
    for match in GENERIC_SECRET.finditer(text):
        if _entropy(match.group("value")) >= GENERIC_SECRET_MIN_ENTROPY:
            return "credential"
    for match in LONG_BASE64_RUN.finditer(text):
        run = match.group()
        if _UPPER.search(run) and _LOWER.search(run) and _DIGIT.search(run):
            return "long base64 run"
    return None


def redact_datetime(match):
    """A fixed instant in the shape of the matched date-time.

    The separator, the presence of seconds, the fraction separator and
    length, and the offset form are kept; every digit is fixed. An offset
    becomes +00:00, +0000 or +00 (its sign is not kept).
    """
    out = REDACTED_DATE + match.group("sep") + "00:00"
    if match.group("seconds"):
        out += ":00"
        fraction = match.group("fraction")
        if fraction:
            out += fraction[0] + "0" * (len(fraction) - 1)
    offset = match.group("offset")
    if offset in ("Z", "z"):
        out += offset
    elif offset:
        out += "+" + re.sub(r"[0-9]", "0", offset[1:])
    return out


def redact_string(value):
    if value == "":
        return ""
    if UUID_SHAPE.fullmatch(value):
        return REDACTED_UUID
    # A long fraction could push a date-time past the cap; it then falls
    # through to the x fill like any other long text.
    instant = DATETIME_SHAPE.fullmatch(value)
    if instant and len(value) <= MAX_REDACTED_LENGTH:
        return redact_datetime(instant)
    if DATE_SHAPE.fullmatch(value):
        return REDACTED_DATE
    if KEEP_IDENTIFIER.fullmatch(value) and secret_kind(value) is None:
        return value
    return "x" * min(len(value), MAX_REDACTED_LENGTH)


# A key matching this is a field name (schema) and is kept; any other key
# (all digits, hex or UUID-like, spaces or other characters) is data, for
# example a map keyed by id, and is replaced (ruling gilfoyle-1205-r28-drift-
# policy). The contract checks only the values of such maps.
SCHEMA_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
# Hex or UUID-like keys are ids even when they look like identifiers.
HEX_KEY = re.compile(r"[0-9a-fA-F-]{8,}")


def redact_keys(keys):
    """Each key mapped to itself if it is a schema key, else k1, k2, ...

    Placeholders are numbered within the object, so they stay distinct and
    the object keeps its size; a placeholder never collides with a kept key.
    """
    kept = {
        key
        for key in keys
        if isinstance(key, str)
        and SCHEMA_KEY.fullmatch(key)
        and not HEX_KEY.fullmatch(key)
    }
    mapping, number = {}, 0
    for key in keys:
        if key in kept:
            mapping[key] = key
            continue
        number += 1
        while f"k{number}" in kept:
            number += 1
        mapping[key] = f"k{number}"
    return mapping


def redact(value):
    """value with its shape kept, every string and data key redacted."""
    if isinstance(value, str):
        return redact_string(value)
    if isinstance(value, dict):
        names = redact_keys(list(value))
        return {names[key]: redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value  # number, boolean or null


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _keys(value):
    """Every object key in value, at any depth (objects inside lists too)."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def key_secret(body):
    """The secret pattern any ORIGINAL object key matches, or None.

    Run before redaction: data keys become k1, k2, ... and the scan of the
    written record would no longer see a secret or email used as a key.
    Only keys are scanned here, never raw values.
    """
    for key in _keys(body):
        kind = secret_kind(key)
        if kind:
            return kind
    return None


def record_secret(method, path, body):
    """The secret pattern any written string matches, or None."""
    for text in (method, path):
        kind = secret_kind(text)
        if kind:
            return kind
    for text in _strings(body):
        kind = secret_kind(text)
        if kind:
            return kind
    return None


def worker_path(path, worker):
    """The file this process appends to: one per pytest-xdist worker."""
    if not worker:
        return path
    root, ext = os.path.splitext(path)
    return f"{root}.{worker}{ext}"


def stats_path(path):
    root, _ = os.path.splitext(path)
    return root + ".stats.json"


def request_line(request, response):
    """(METHOD, path without query) of a test client call, or (None, None).

    The sync client passes WSGI keys (REQUEST_METHOD, PATH_INFO), the async
    client ASGI scope keys (method, path). Both clients also attach the
    request they built to the response; it is the fallback.
    """
    method = request.get("REQUEST_METHOD") or request.get("method")
    path = request.get("PATH_INFO") or request.get("path")
    if not method or not path:
        built = getattr(response, "wsgi_request", None) or getattr(
            response, "asgi_request", None
        )
        if built is not None:
            method = method or getattr(built, "method", None)
            path = path or getattr(built, "path", None)
    if not method or not path:
        return None, None
    if isinstance(method, bytes):
        method = method.decode("latin-1")
    if isinstance(path, bytes):
        path = path.decode("latin-1")
    return str(method).upper(), str(path).split("?", 1)[0]


def content_type(response):
    headers = getattr(response, "headers", None)
    if headers is not None:
        return headers.get("Content-Type") or ""
    return response.get("Content-Type") or ""


_UNLOADED = object()


class Recorder:
    def __init__(
        self,
        path,
        *,
        max_body_bytes=MAX_BODY_BYTES,
        max_file_bytes=MAX_FILE_BYTES,
        contract_path=None,
    ):
        self.path = path
        self.max_body_bytes = max_body_bytes
        self.max_file_bytes = max_file_bytes
        # None: the committed contract found from this file (find_contract).
        self.contract_path = contract_path
        self.route_words = _UNLOADED
        self.stats = dict.fromkeys(STAT_KEYS, 0)
        self.lock = threading.Lock()
        self.file = None
        self.written = 0
        self.disabled = False
        self.closed = False

    def _route_words(self):
        """Loaded once, on the first response to record; None fails closed."""
        if self.route_words is _UNLOADED:
            self.route_words = None
            self.route_words = load_route_words(self.contract_path or find_contract())
        return self.route_words

    def observe(self, request, response):
        """Record one response if it is JSON. Never raises."""
        try:
            with self.lock:
                self._observe(request, response)
        except Exception:  # noqa: BLE001 - any test response object; never raise into the test
            self.stats["errors"] += 1

    def _observe(self, request, response):
        if self.closed or self.disabled:
            return
        # Before any other attribute: StreamingHttpResponse.content raises,
        # and its iterator belongs to the test.
        if getattr(response, "streaming", False):
            self.stats["streaming"] += 1
            return
        if not JSON_CONTENT_TYPE.search(content_type(response)):
            self.stats["not_json"] += 1
            return
        content = response.content
        if len(content) > self.max_body_bytes:
            self.stats["too_large"] += 1
            return
        try:
            body = json.loads(content)
        except ValueError:  # JSONDecodeError and UnicodeDecodeError
            self.stats["decode_errors"] += 1
            return
        method, path = request_line(request, response)
        if method is None:
            self.stats["errors"] += 1
            return
        # Fail closed: without the contract no path can be templated, so
        # nothing is recorded for the whole session.
        route_words = self._route_words()
        if route_words is None:
            self.stats["no_contract"] += 1
            return
        path = template_path(path, route_words)
        if key_secret(body) is not None:
            self.stats["dropped_secret"] += 1
            return
        body = redact(body)
        if record_secret(method, path, body) is not None:
            self.stats["dropped_secret"] += 1
            return
        try:
            line = json.dumps(
                {
                    "method": method,
                    "path": path,
                    "status": int(response.status_code),
                    "body": body,
                },
                allow_nan=False,
                separators=(",", ":"),
            )
        except ValueError:  # NaN/Infinity: JSON.parse in the browser rejects it
            self.stats["unserializable"] += 1
            return
        data = (line + "\n").encode("ascii")
        if self.written + len(data) > self.max_file_bytes:
            self.stats["file_cap"] += 1
            return
        if self.file is None:
            try:
                directory = os.path.dirname(self.path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                self.file = open(self.path, "ab")
            except OSError:
                self.disabled = True
                self.stats["errors"] += 1
                return
        try:
            self.file.write(data)
        except OSError:
            self.disabled = True
            self.stats["errors"] += 1
            return
        self.written += len(data)
        self.stats["recorded"] += 1

    def flush(self):
        try:
            with self.lock:
                if self.file is not None:
                    self.file.flush()
        except Exception:  # noqa: BLE001 - teardown flush; never raise into pytest
            self.stats["errors"] += 1

    def close(self):
        """Close the records and write the counts once. Never raises."""
        try:
            with self.lock:
                if self.closed:
                    return
                self.closed = True
                if self.file is not None:
                    try:
                        self.file.close()
                    except OSError:
                        self.stats["errors"] += 1
                    self.file = None
                directory = os.path.dirname(self.path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                with open(stats_path(self.path), "w", encoding="utf-8") as out:
                    json.dump(
                        {
                            "records": os.path.basename(self.path),
                            "max_body_bytes": self.max_body_bytes,
                            "max_file_bytes": self.max_file_bytes,
                            **self.stats,
                        },
                        out,
                        sort_keys=True,
                    )
                    out.write("\n")
        except Exception:  # noqa: BLE001, S110 - counts are best effort; never raise at teardown
            pass


def wrap_sync(cls, recorder):
    """Wrap cls.request so every response passes through recorder.observe."""
    original = cls.__dict__["request"]

    @functools.wraps(original)
    def request(self, *args, **kwargs):
        response = original(self, *args, **kwargs)
        recorder.observe(kwargs, response)
        return response

    setattr(request, WRAPPED_MARK, original)
    cls.request = request
    return lambda: setattr(cls, "request", original)


def wrap_async(cls, recorder):
    original = cls.__dict__["request"]

    @functools.wraps(original)
    async def request(self, *args, **kwargs):
        response = await original(self, *args, **kwargs)
        recorder.observe(kwargs, response)
        return response

    setattr(request, WRAPPED_MARK, original)
    cls.request = request
    return lambda: setattr(cls, "request", original)


def install(recorder):
    """Wrap Django's test clients; returns the restore callables."""
    from django.test import client

    restores = []
    for cls, wrap in ((client.Client, wrap_sync), (client.AsyncClient, wrap_async)):
        current = cls.__dict__.get("request")
        if current is None or hasattr(current, WRAPPED_MARK):
            continue
        restores.append(wrap(cls, recorder))
    return restores


class RecordingSession:
    def __init__(self, recorder):
        self.recorder = recorder
        self.restores = []

    def pytest_sessionstart(self, session):
        # After pytest-django has configured Django (it does so while the
        # initial conftests load), before any test runs.
        try:
            self.restores = install(self.recorder)
        except Exception:  # noqa: BLE001 - Django absent or misconfigured; never stop the session
            self.recorder.stats["errors"] += 1

    def pytest_sessionfinish(self, session, exitstatus):
        self.recorder.flush()

    def pytest_unconfigure(self, config):
        for restore in reversed(self.restores):
            try:
                restore()
            except Exception:  # noqa: BLE001 - one failed restore must not skip the rest or the counts
                self.recorder.stats["errors"] += 1
        self.restores = []
        self.recorder.close()


def pytest_addoption(parser):
    # Belongs to this invocation, not to child pytest processes a test starts.
    parser.addoption(
        "--ci-contract-record",
        metavar="PATH",
        help="append each JSON test-client response to PATH (JSON lines)",
    )


def pytest_configure(config):
    path = config.getoption("--ci-contract-record")
    if not path:
        return
    recorder = Recorder(worker_path(path, os.environ.get("PYTEST_XDIST_WORKER", "")))
    config.pluginmanager.register(RecordingSession(recorder), "ci-contract-record")
