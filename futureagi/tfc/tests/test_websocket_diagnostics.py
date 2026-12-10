"""Exercise the server, structured logging and SDK boundaries with synthetic URLs."""

import io
import json
import logging
import logging.handlers
from collections import OrderedDict, defaultdict, namedtuple
from collections.abc import ItemsView, Mapping
from copy import deepcopy
from types import MappingProxyType

import pytest
import sentry_sdk
import structlog

from tfc.logging import sentry
from tfc.logging.config import configure_structlog, get_logging_config
from tfc.tests.sentry_capture import sentry_capture

MARKER = "synthetic-socket-detail"
PATH = "/ws/room/"
URL = f"{PATH}?pad='&%6Fpaque={MARKER}#{MARKER}"
SAFE = PATH + "?[Filtered]"
NESTED = "https://example.test/login?next=wss%253A%252F%252Fexample.test%252Fchat"
CEILINGS = "tfc.logging.ws_privacy"
FRAME = b"wss://example.test/x?a=\xc3\xa0\x85\x1c&opaque=" + MARKER.encode()
SCOPE = {
    "type": "websocket",
    "path": PATH,
    "scheme": "wss",
    "query_string": f"token={MARKER}".encode(),
    "raw_path": PATH.encode(),
    "headers": [
        (b"cookie", f"session={MARKER}".encode()),
        (b"authorization", f"Bearer {MARKER}".encode()),
        (b"sec-websocket-protocol", f"fi.auth.v1, bearer.{MARKER}".encode()),
    ],
    "subprotocols": ["fi.auth.v1", f"bearer.{MARKER}"],
    "cookies": {"sessionid": MARKER},
}


@pytest.fixture(autouse=True)
def restore_logging():
    factory = logging.getLogRecordFactory()
    handle = logging.Logger.handle
    saved = structlog.get_config() if structlog.is_configured() else None
    try:
        yield
    finally:
        logging.setLogRecordFactory(factory)
        logging.Logger.handle = handle
        if saved is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**saved)


class Retain(logging.Handler):
    """A handler a server installs for itself; it keeps each record and line."""

    def __init__(self):
        super().__init__()
        self.records = []
        self.lines = []

    def emit(self, record):
        self.records.append(record)
        self.lines.append(self.format(record))


class Address:
    """A URL-like object that renders its current address each time it is asked."""

    def __init__(self, address):
        self.address = address
        self.renders = 0

    def __str__(self):
        self.renders += 1
        return self.address

    __repr__ = __str__


class Headers(Mapping):
    """A read-only header mapping of the kind a web framework provides."""

    def __init__(self, pairs):
        self.pairs = dict(pairs)

    def __getitem__(self, name):
        return self.pairs[name]

    def __iter__(self):
        return iter(self.pairs)

    def __len__(self):
        return len(self.pairs)

    def __repr__(self):
        return f"Headers({self.pairs!r})"


class Unreadable(Mapping):
    """A mapping that raises whenever one of its entries is read."""

    def __getitem__(self, name):
        raise RecursionError(name)

    def __iter__(self):
        return iter(["cookie"])

    def __len__(self):
        return 1


Header = namedtuple("Header", ["name", "value"])


def server_logger(tmp_path):
    """A server's logger, with its own handler added before logging is set up."""
    handler = Retain()
    logger = logging.Logger("uvicorn.error", logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    get_logging_config(str(tmp_path))
    return logger, handler


def production_stream(tmp_path, monkeypatch):
    """A logger whose handler has the configured production formatter and filters."""
    monkeypatch.setenv("ENV_TYPE", "production")
    config = get_logging_config(str(tmp_path))
    structured = config["formatters"]["structured"]
    stream = io.StringIO()
    output = logging.StreamHandler(stream)
    output.setFormatter(
        structured["()"](
            processor=structured["processor"],
            foreign_pre_chain=structured["foreign_pre_chain"],
        )
    )
    for name in config["handlers"]["console"]["filters"]:
        output.addFilter(config["filters"][name]["()"]())
    logger = logging.Logger("socket.worker", logging.INFO)
    logger.addHandler(output)
    configure_structlog(cache_logger_on_first_use=False)
    return logger, stream


def _nested(levels, leaf):
    tree = leaf
    for level in range(levels):
        tree = {f"level{level}": tree}
    return tree


def _compact(value):
    """JSON with no whitespace between fields, as some workers write it."""
    return json.dumps(value, separators=(",", ":"))


def test_server_owned_handler_receives_detached_filtered_arguments(tmp_path):
    logger, handler = server_logger(tmp_path)
    installed = logging.getLogRecordFactory()
    get_logging_config(str(tmp_path))
    assert logging.getLogRecordFactory() is installed
    template = "ordinary count=%d %s"

    logger.info('%s - "WebSocket %s" [accepted]', "client", URL)
    logger.info(template, 3, "ok")

    socket, ordinary = handler.records
    assert MARKER not in repr((socket.msg, socket.args))
    assert socket.args == ("client", SAFE)
    assert handler.lines == [
        f'client - "WebSocket {SAFE}" [accepted]',
        "ordinary count=3 ok",
    ]
    assert ordinary.msg is template
    assert ordinary.args == (3, "ok")


def test_url_like_object_renders_once_at_log_time(tmp_path):
    logger, handler = server_logger(tmp_path)
    first, second = Address(URL), Address(URL)

    logger.info("connect %s nested %s", first, [second])
    first.address = second.address = "wss://example.test/later?opaque=" + MARKER

    [record] = handler.records
    assert record.getMessage() == f"connect {SAFE} nested [{SAFE}]"
    assert handler.lines == [f"connect {SAFE} nested [{SAFE}]"]
    assert (first.renders, second.renders) == (1, 1)


@pytest.mark.parametrize("message", [503, 2.5, True, None])
def test_number_boolean_and_none_messages_keep_their_value(tmp_path, message):
    logger, handler = server_logger(tmp_path)

    logger.error(message)

    [record] = handler.records
    assert (record.msg, record.args) == (message, ())
    assert type(record.msg) is type(message)
    assert handler.lines == [str(message)]


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (PATH + "%3Fopaque%3D" + MARKER, PATH + "%3F[Filtered]"),
        (
            "wss%3A%2F%2Fexample.test%2Fchat%3fopaque%3D" + MARKER,
            "wss%3A%2F%2Fexample.test%2Fchat%3f[Filtered]",
        ),
        (NESTED + "%253Fopaque%253D" + MARKER, NESTED + "%253F[Filtered]"),
        ("/%77s/room/%3Fopaque=" + MARKER, "/%77s/room/%3F[Filtered]"),
        (
            "WSS://EXAMPLE.TEST/CHAT?OPAQUE=" + MARKER,
            "WSS://EXAMPLE.TEST/CHAT?[Filtered]",
        ),
    ],
)
def test_percent_encoded_socket_query_is_filtered(tmp_path, address, expected):
    logger, handler = server_logger(tmp_path)

    logger.info("redirect %s", address)

    assert handler.lines == ["redirect " + expected]


def test_bytes_are_scanned_byte_for_byte(tmp_path):
    logger, handler = server_logger(tmp_path)
    frame = b"\xff\xfe caf\xc3\xa9 " + URL.encode() + b" \x80tail"

    logger.info("frame %r", frame)

    [record] = handler.records
    assert record.args == (b"\xff\xfe caf\xc3\xa9 " + SAFE.encode() + b" \x80tail",)
    assert MARKER not in handler.lines[0]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (FRAME + b" end", b"wss://example.test/x?[Filtered] end"),
        (
            "wss://example.test/x?a=\xa0\x85\x1c&opaque=" + MARKER + " end",
            "wss://example.test/x?[Filtered] end",
        ),
    ],
)
def test_query_runs_to_the_next_ascii_whitespace(tmp_path, value, expected):
    logger, handler = server_logger(tmp_path)

    logger.info("frame %r", value)

    [record] = handler.records
    assert record.args == (expected,)
    assert MARKER not in handler.lines[0]


def test_server_owned_handler_receives_filtered_extra_attributes(tmp_path):
    logger, handler = server_logger(tmp_path)
    handler.setFormatter(logging.Formatter("%(message)s %(ws_url)s %(peer)s"))
    peer = Address(URL)

    logger.info("created", extra={"ws_url": URL, "peer": peer, "attempt": 3})
    peer.address = "wss://example.test/later?opaque=" + MARKER

    [record] = handler.records
    expected = f"created {SAFE} {SAFE}"
    assert handler.lines == [expected]
    assert handler.format(record) == expected
    assert (record.attempt, peer.renders) == (3, 1)


def test_over_budget_mapping_with_bytes_key_is_bounded_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(CEILINGS + "._MAX_ITEMS", 64)
    logger, handler = server_logger(tmp_path)
    endpoints = {URL.encode(): 1, **{index: index for index in range(2, 101)}}

    logger.info("endpoints %s", endpoints)

    [record] = handler.records
    kept = {index: index for index in range(2, 65)}
    assert record.args is not endpoints
    assert record.args == {SAFE.encode(): 1, **kept, "[more items]": 36}
    assert MARKER not in handler.lines[0]
    assert handler.lines[0].endswith(", 63: 63, 64: 64, '[more items]': 36}")
    assert len(endpoints) == 100


def test_over_budget_list_and_tree_are_bounded_copies(tmp_path, monkeypatch):
    monkeypatch.setattr(CEILINGS + "._MAX_ITEMS", 64)
    monkeypatch.setattr(CEILINGS + "._MAX_DEPTH", 4)
    logger, stream = production_stream(tmp_path, monkeypatch)
    ids = list(range(100))
    bound = structlog.wrap_logger(logger)

    bound.info("batch", ids=ids)
    bound.info("tree", tree=_nested(6, URL))
    logger.info("batch %s", ids)

    rendered = stream.getvalue()
    batch, tree, plain = map(json.loads, rendered.splitlines())
    assert MARKER not in rendered
    assert batch["ids"] == [*range(64), "[36 more items]"]
    assert tree["tree"] == {"level5": {"level4": {"level3": {"level2": "[Too deep]"}}}}
    assert plain["event"] == f"batch {[*range(63), '[37 more items]']}"
    assert ids == list(range(100))


def test_nested_containers_are_filtered_at_every_level(tmp_path, monkeypatch):
    logger, stream = production_stream(tmp_path, monkeypatch)
    state = {"rooms": [("primary", {"target": URL, URL: "key"})], "count": 2}
    before = deepcopy(state)

    structlog.wrap_logger(logger).info("state", state=state)
    logger.info("state %s", state)

    rendered = stream.getvalue()
    event, plain = map(json.loads, rendered.splitlines())
    projected = {"rooms": [("primary", {"target": SAFE, SAFE: "key"})], "count": 2}
    assert MARKER not in rendered
    assert event["state"] == {
        "rooms": [["primary", {"target": SAFE, SAFE: "key"}]],
        "count": 2,
    }
    assert plain["event"] == f"state {projected}"
    assert state == before


def test_buffered_record_renders_values_from_log_time(tmp_path):
    stream = io.StringIO()
    target = logging.StreamHandler(stream)
    buffered = logging.handlers.MemoryHandler(10, target=target)
    logger = logging.Logger("uvicorn.access", logging.INFO)
    logger.propagate = False
    logger.addHandler(buffered)
    get_logging_config(str(tmp_path))
    rooms = ["lobby"]

    logger.info("rooms %s", rooms)
    rooms.append(URL)
    buffered.flush()

    assert stream.getvalue() == "rooms ['lobby']\n"


def test_buffered_exception_renders_as_it_was_at_log_time(tmp_path):
    stream = io.StringIO()
    target = logging.StreamHandler(stream)
    buffered = logging.handlers.MemoryHandler(
        10, flushLevel=logging.CRITICAL, target=target
    )
    logger = logging.Logger("uvicorn.error", logging.ERROR)
    logger.propagate = False
    logger.addHandler(buffered)
    dispatched = []
    logger.addFilter(lambda record: dispatched.append(record.exc_info[1]) or True)
    get_logging_config(str(tmp_path))
    peer = Address("ordinary")

    try:
        raise ValueError("closed", peer)
    except ValueError as error:
        logger.exception("socket closed")
        error.args = (URL,)
        peer.address = URL
        [record] = buffered.buffer
        [seen] = dispatched
        assert seen is error
        assert record.exc_info[1] is not error
    buffered.flush()

    rendered = stream.getvalue()
    assert MARKER not in rendered
    assert rendered.endswith("\nValueError: ('closed', ordinary)\n")
    assert MARKER not in logging.Formatter().formatException(record.exc_info)


def test_cyclic_field_renders_with_the_other_fields(tmp_path, monkeypatch):
    logger, stream = production_stream(tmp_path, monkeypatch)
    loop = ["ordinary"]
    loop.append(loop)

    structlog.wrap_logger(logger).info("cyclic", loop=loop, detail="kept")

    [event] = map(json.loads, stream.getvalue().splitlines())
    assert event["event"] == "cyclic"
    assert event["loop"] == ["ordinary", "[Cycle]"]
    assert event["detail"] == "kept"


def test_ordinary_large_and_deep_fields_render_unchanged(tmp_path, monkeypatch):
    logger, stream = production_stream(tmp_path, monkeypatch)
    ids, tree = list(range(3000)), _nested(10, {"leaf": "ok"})
    scope = {"type": "websocket", "query_string": MARKER.encode()}

    structlog.wrap_logger(logger).info(
        "batch",
        ids=ids,
        tree=tree,
        marked=[*ids, URL],
        scoped=_nested(10, [scope]),
    )
    logger.info("batch %s tree %s", ids, tree)

    rendered = stream.getvalue()
    assert MARKER not in rendered
    event, plain = map(json.loads, rendered.splitlines())
    assert event["ids"] == ids
    assert event["tree"] == tree
    assert event["marked"] == [*ids, SAFE]
    assert event["scoped"] == _nested(10, [{"type": "websocket"}])
    assert plain["event"] == f"batch {ids} tree {tree}"


@pytest.mark.parametrize("handler", ["console", "file"])
@pytest.mark.parametrize(
    ("template", "args", "expected"),
    [
        ("socket %s count=%d", (URL, 7), f"socket {SAFE} count=7"),
        (
            "target %s",
            ("https://example.test" + URL,),
            "target https://example.test" + SAFE,
        ),
        ("target %s", ("/health?detail=ok",), "target /health?detail=ok"),
        (PATH + "?opaque=%*s count=%d", (32, MARKER, 7), SAFE + " count=7"),
        (PATH + "%s count=%d", ("?opaque=" + MARKER, 7), SAFE + " count=7"),
        (
            PATH + "?opaque=%(detail)30s count=%(count)d",
            ({"detail": MARKER, "count": 7},),
            SAFE + " count=7",
        ),
        ("%s?opaque=%s count=%d", (PATH, MARKER, 7), SAFE + " count=7"),
        ("%s?opaque=%*s count=%d", (PATH, 32, MARKER, 7), "[Filtered]"),
        ("ordinary %(count)d", ({"count": 7},), "ordinary 7"),
    ],
)
def test_configured_handler_projects_unfiltered_record(
    tmp_path,
    handler,
    template,
    args,
    expected,
):
    config = get_logging_config(str(tmp_path))
    before = deepcopy(args)
    stream = io.StringIO()
    output = logging.StreamHandler(stream)
    for name in config["handlers"][handler]["filters"]:
        output.addFilter(config["filters"][name]["()"]())
    # A record supplied directly to a handler is checked by its filter.
    record = logging.LogRecord(
        "server", logging.INFO, __file__, 1, template, args, None
    )

    output.handle(record)

    assert MARKER not in repr((record.msg, record.args))
    assert stream.getvalue().splitlines() == [expected]
    assert args == before


def test_structured_scope_and_exception_are_projected_before_rendering():
    stream = io.StringIO()
    output = logging.StreamHandler(stream)
    output.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            processor=structlog.processors.JSONRenderer(),
        )
    )
    logger = logging.Logger("socket.worker", logging.INFO)
    logger.addHandler(output)
    scope = {
        "type": "websocket",
        "path": PATH,
        "scheme": "wss",
        "query_string": ("opaque=" + MARKER).encode(),
        "headers": [(b"x-example", MARKER.encode())],
    }
    before = deepcopy(scope)
    configure_structlog(cache_logger_on_first_use=False)
    bound = structlog.wrap_logger(logger)
    try:
        raise ValueError(URL)
    except ValueError as error:
        bound.exception(
            PATH + "?q=%(detail)s count=%(count)d",
            {"detail": MARKER, "count": 7},
            connection=scope,
        )
        assert str(error) == URL
    rendered = stream.getvalue()
    event = json.loads(rendered)
    assert MARKER not in rendered
    assert event["event"] == SAFE + " count=7"
    assert event["connection"] == {"type": "websocket", "path": PATH, "scheme": "wss"}
    assert "ValueError: " + SAFE in event["exception"]
    assert scope == before


def test_worker_json_remains_parseable_after_server_record_projection(monkeypatch):
    from tfc.logging.temporal import configure_temporal_logging

    stream = io.StringIO()
    logger = logging.Logger("socket.worker", logging.INFO)
    logger.addHandler(logging.StreamHandler(stream))
    monkeypatch.setenv("ENV_TYPE", "production")
    configure_temporal_logging()

    structlog.wrap_logger(logger).info("closed", detail=URL + "\nnext line")

    rendered = stream.getvalue()
    assert MARKER not in rendered
    event = json.loads(rendered)
    assert event["event"] == "closed"
    assert event["detail"] == SAFE + "\nnext line"


def test_scope_logged_as_the_message_keeps_only_its_path(tmp_path):
    logger, handler = server_logger(tmp_path)
    before = deepcopy(SCOPE)

    logger.info(SCOPE)

    [record] = handler.records
    assert record.msg == {"type": "websocket", "path": PATH, "scheme": "wss"}
    assert MARKER not in repr((record.msg, record.args))
    assert MARKER not in handler.lines[0]
    assert SCOPE == before


def test_scope_spread_into_fields_leaves_out_its_credentials(tmp_path, monkeypatch):
    logger, stream = production_stream(tmp_path, monkeypatch)
    dropped = {"query_string", "raw_path", "headers", "subprotocols", "cookies"}

    structlog.wrap_logger(logger).info("ws_connect", **SCOPE)

    rendered = stream.getvalue()
    [event] = map(json.loads, rendered.splitlines())
    assert MARKER not in rendered
    assert event["type"] == "websocket"
    assert (event["path"], event["scheme"]) == (PATH, "wss")
    assert event.keys().isdisjoint(dropped)


@pytest.mark.parametrize(
    ("template", "kept", "line"),
    [
        ("ws %(path)s", {"path": PATH}, f"ws {PATH}"),
        (
            "ws %(path)s %(query_string)s %(headers)s",
            {"path": PATH, "query_string": "[Filtered]", "headers": "[Filtered]"},
            f"ws {PATH} [Filtered] [Filtered]",
        ),
    ],
)
def test_scope_as_named_mapping_keeps_named_entries(tmp_path, template, kept, line):
    logger, handler = server_logger(tmp_path)

    logger.info(template, SCOPE)

    [record] = handler.records
    assert record.args == kept
    assert MARKER not in repr((record.msg, record.args))
    assert handler.lines == [line]


def test_detached_values_are_filtered_by_name(tmp_path, monkeypatch):
    logger, stream = production_stream(tmp_path, monkeypatch)
    named = {
        "Cookie": f"session={MARKER}",
        "AUTHORIZATION": f"Bearer {MARKER}",
        "Sec-WebSocket-Protocol": f"fi.auth.v1, bearer.{MARKER}",
    }

    structlog.wrap_logger(logger).info(
        "ws_handshake",
        query_string=SCOPE["query_string"],
        offered=SCOPE["subprotocols"],
        **named,
    )

    rendered = stream.getvalue()
    [event] = map(json.loads, rendered.splitlines())
    assert MARKER not in rendered
    assert [event[name] for name in ("query_string", *named)] == ["[Filtered]"] * 4
    assert event["offered"] == ["fi.auth.v1", "bearer.[Filtered]"]


def test_stdlib_values_are_filtered_by_name(tmp_path):
    logger, handler = server_logger(tmp_path)
    cookies = {b"Cookie": f"session={MARKER}".encode(), b"x-trace": b"ok"}
    named = {"Cookie": f"session={MARKER}", "trace": "ok"}
    query = {"query_string": f"token={MARKER}".encode()}

    logger.info("handshake %s", cookies, extra=query)
    logger.info("peer %s", SCOPE["headers"])
    logger.info("cookie %(Cookie)s trace %(trace)s", named)

    keyed, paired, mapped = handler.records
    assert keyed.args == {b"Cookie": "[Filtered]", b"x-trace": b"ok"}
    assert keyed.query_string == "[Filtered]"
    assert [value for _, value in paired.args[0]] == ["[Filtered]"] * 3
    assert mapped.args == {"Cookie": "[Filtered]", "trace": "ok"}
    assert MARKER not in repr([vars(record) for record in handler.records])
    assert not [line for line in handler.lines if MARKER in line]


def test_bearer_subprotocol_token_is_filtered(tmp_path):
    logger, handler = server_logger(tmp_path)
    offer = f"offered fi.auth.v1, bearer.{MARKER}"

    logger.info(offer)
    logger.info("offered %s", SCOPE["subprotocols"])

    text, listed = handler.records
    assert text.msg == "offered fi.auth.v1, bearer.[Filtered]"
    assert listed.args == (["fi.auth.v1", "bearer.[Filtered]"],)
    assert not [line for line in handler.lines if MARKER in line]


@pytest.mark.parametrize(
    ("serialized", "expected"),
    [
        (
            _compact({"path": "/ws/connect/", "q": "?token=" + MARKER}),
            '{"path":"/ws/connect/","q":"?[Filtered]',
        ),
        (
            _compact({"path": "/ws/connect/", "q": "?[Filtered]&token=" + MARKER}),
            '{"path":"/ws/connect/","q":"?[Filtered]',
        ),
        (
            _compact({"Query_String": "token=" + MARKER, "cookie": MARKER}),
            '{"Query_String": "[Filtered]", "cookie": "[Filtered]"}',
        ),
        (
            _compact([["Cookie", "session=" + MARKER], ["x-trace", "ok"]]),
            '[["Cookie", "[Filtered]"], ["x-trace", "ok"]]',
        ),
    ],
)
def test_compact_json_carrying_detached_values_is_filtered(
    tmp_path, serialized, expected
):
    logger, handler = server_logger(tmp_path)

    logger.info(serialized)

    [record] = handler.records
    assert record.msg == expected
    assert handler.lines == [expected]
    assert MARKER not in handler.lines[0]


def test_compact_json_adjacent_query_keeps_credentials_filtered(tmp_path):
    logger, handler = server_logger(tmp_path)
    serialized = _compact(
        {"cookie": f"session={MARKER}", "path": "/ws/connect/", "n": "?"}
    )

    logger.info(serialized)

    [record] = handler.records
    expected = '{"cookie":"[Filtered]","path":"/ws/connect/","n":"?[Filtered]'
    assert record.msg == expected
    assert handler.lines == [expected]


def test_json_spelling_a_name_with_escapes_is_decoded(tmp_path):
    logger, handler = server_logger(tmp_path)
    serialized = r'{"\u0063ookie":"' + MARKER + '"}'

    logger.info(serialized)

    [record] = handler.records
    assert record.msg == '{"cookie": "[Filtered]"}'
    assert MARKER not in handler.lines[0]


def test_json_too_long_to_decode_is_filtered_when_it_names_a_credential(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(CEILINGS + "._MAX_JSON", 32)
    logger, handler = server_logger(tmp_path)
    padding = "x" * 64

    logger.info('{"cookie": "' + MARKER + '", "pad": "' + padding + '"}')
    logger.info('{"Set-Cookie": "' + MARKER + '", "pad": "' + padding + '"}')
    logger.info('{"cookies": "' + MARKER + '", "pad": "' + padding + '"}')
    logger.info(r'{"\u0063ookie": "' + MARKER + '", "pad": "' + padding + '"}')
    logger.info('[["Cookie", "' + MARKER + '"], ["pad", "' + padding + '"]]')
    nested = '{\\"authorization\\": \\"' + MARKER + '\\"}'
    logger.info('{"body": "' + nested + '", "pad": "' + padding + '"}')
    logger.info("{'cookie': '" + MARKER + "', 'pad': '" + padding + "'}")
    twice = '{\\\\\\"cookie\\\\\\": \\\\\\"' + MARKER + '\\\\\\"}'
    logger.info('{"body": "' + twice + '", "pad": "' + padding + '"}')
    logger.info(r'{\u0022cookie\u0022: "' + MARKER + '", "pad": "' + padding + '"}')
    logger.info("{'h': 'Cookie: " + MARKER + "', 'pad': '" + padding + "'}")
    logger.info('{"note": "headers ok", "pad": "' + padding + '"}')
    logger.info('{"note": "all good", "pad": "' + padding + '"}')

    *named, plain = handler.records
    assert [record.msg for record in named] == ["[Filtered]"] * 11
    assert plain.msg == '{"note": "all good", "pad": "' + padding + '"}'
    assert not [line for line in handler.lines if MARKER in line]


def test_json_keyed_by_an_api_key_header_is_decoded(tmp_path):
    logger, handler = server_logger(tmp_path)

    logger.info('{"X-Api-Key": "' + MARKER + '"}')

    [record] = handler.records
    assert record.msg == '{"X-Api-Key": "[Filtered]"}'
    assert MARKER not in handler.lines[0]


def test_more_header_names_are_filtered_by_name(tmp_path):
    logger, handler = server_logger(tmp_path)
    pairs = {
        "Proxy-Authorization": f"Basic {MARKER}",
        "Set-Cookie": f"session={MARKER}",
        "X-Api-Key": MARKER,
        "Accept": "text/plain",
    }

    logger.info("upstream %s", Headers(pairs))

    [record] = handler.records
    assert record.args == {
        "Proxy-Authorization": "[Filtered]",
        "Set-Cookie": "[Filtered]",
        "X-Api-Key": "[Filtered]",
        "Accept": "text/plain",
    }
    assert MARKER not in handler.lines[0]


def test_scope_rendered_as_pairs_is_filtered_whole(tmp_path):
    logger, handler = server_logger(tmp_path)
    message = f"connect {list(SCOPE.items())}"

    logger.info("connect %s", str(SCOPE.items()))
    logger.info(message)

    rendered, formatted = handler.records
    assert rendered.args == ("[Filtered]",)
    assert formatted.msg == "[Filtered]"
    assert handler.lines == ["connect [Filtered]", "[Filtered]"]


def test_mapping_views_are_copied_with_entries_filtered_by_name(tmp_path):
    logger, handler = server_logger(tmp_path)
    headers = {"Cookie": f"session={MARKER}", "x-trace": "ok"}
    pairs = [("Cookie", "[Filtered]"), ("x-trace", "ok")]

    logger.info("items %s", headers.items())
    logger.info("values %s", headers.values())
    logger.info("items %s", ItemsView(headers))
    logger.info("scope %s", SCOPE.items())

    items, values, generic, scope = handler.records
    assert items.args == generic.args == (pairs,)
    assert values.args == (["[Filtered]", "ok"],)
    assert scope.args == ([("type", "websocket"), ("path", PATH), ("scheme", "wss")],)
    assert not [line for line in handler.lines if MARKER in line]


def test_mappings_of_any_type_are_filtered_by_name(tmp_path):
    logger, handler = server_logger(tmp_path)
    pairs = {"Cookie": f"session={MARKER}", "x-trace": "ok"}
    projected = {"Cookie": "[Filtered]", "x-trace": "ok"}

    logger.info("ordered %s", OrderedDict(pairs))
    logger.info("default %s", defaultdict(str, pairs))
    logger.info("read-only %s %s", MappingProxyType(pairs), Headers(pairs))
    logger.info("nested %s", [Headers(pairs)])
    logger.info("pair %s", Header("cookie", f"session={MARKER}"))
    logger.info(MappingProxyType(pairs))

    ordered, default, mapped, nested, pair, message = handler.records
    assert ordered.args == default.args == projected
    assert mapped.args == (projected, projected)
    assert nested.args == ([projected],)
    assert pair.args == (("cookie", "[Filtered]"),)
    assert message.msg == projected
    assert not [line for line in handler.lines if MARKER in line]


def test_text_naming_a_credential_that_does_not_decode_is_filtered(tmp_path):
    logger, handler = server_logger(tmp_path)
    rendered = str({"Cookie": f"session={MARKER}", "x-trace": "ok"})
    paired = str(SCOPE["headers"])

    logger.info("headers %s", rendered)
    logger.info(paired)

    argument, message = handler.records
    assert argument.args == ("[Filtered]",)
    assert message.msg == "[Filtered]"
    assert handler.lines == ["headers [Filtered]", "[Filtered]"]


def test_json_inside_text_shares_the_record_depth_ceiling(tmp_path, monkeypatch):
    monkeypatch.setattr(CEILINGS + "._MAX_DEPTH", 4)
    logger, handler = server_logger(tmp_path)
    inner = json.dumps({"cookie": MARKER, "a": {"b": {"c": {"d": 1}}}})

    logger.info("state %s", {"detail": inner})

    [record] = handler.records
    projected = {"cookie": "[Filtered]", "a": {"b": {"c": "[Too deep]"}}}
    assert record.args == {"detail": json.dumps(projected)}


def test_json_inside_text_is_decoded_to_a_bounded_level(tmp_path, monkeypatch):
    monkeypatch.setattr(CEILINGS + "._MAX_JSON_LEVELS", 2)
    logger, handler = server_logger(tmp_path)
    text = json.dumps({"cookie": MARKER})
    for _ in range(2):
        text = json.dumps({"inner": text})

    logger.info("state %s", text)

    [record] = handler.records
    expected = json.dumps({"inner": json.dumps({"inner": "[Filtered]"})})
    assert record.args == (expected,)


def test_structlog_processors_filter_fields_when_a_value_raises(tmp_path, monkeypatch):
    logger, stream = production_stream(tmp_path, monkeypatch)
    bound = structlog.wrap_logger(logger)

    bound.info("state", detail=URL, state=Unreadable())
    bound.info("state %s", Unreadable(), detail=URL)

    rendered = stream.getvalue()
    field, argument = map(json.loads, rendered.splitlines())
    assert MARKER not in rendered
    assert (field["event"], field["detail"], field["state"]) == ("[Filtered]",) * 3
    assert (argument["event"], argument["detail"]) == ("[Filtered]", SAFE)


def test_server_exception_keeps_grouping_without_changing_live_error(tmp_path):
    get_logging_config(str(tmp_path))
    logger = logging.Logger("uvicorn.error", logging.ERROR)
    stream = io.StringIO()
    logger.addHandler(logging.StreamHandler(stream))
    records = []
    logger.addFilter(lambda record: records.append(record) or True)
    try:
        raise ValueError(URL)
    except ValueError as error:
        logger.exception("socket closed")
        [record] = records
        kind, projected, tb = record.exc_info
        assert kind is type(projected) is ValueError
        assert tb is error.__traceback__
        assert str(projected) == SAFE
        assert str(error) == URL
    assert MARKER not in stream.getvalue()
    assert "ValueError: " + SAFE in record.exc_text


def test_sentry_does_not_export_arguments_for_a_socket_query():
    template = "closed %s?opaque=%d"
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.capture_event(
            {
                "logentry": {
                    "message": template,
                    "formatted": template % (PATH, 734895),
                    "params": [PATH, 734895],
                }
            }
        )
        [event] = transport.events
        assert event["logentry"] == {"message": "[Filtered]"}
        assert b"opaque=734895" not in transport.envelopes[0].serialize()


def test_sentry_template_with_a_socket_query_keeps_only_its_path():
    template = PATH + "?opaque=%s"
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.capture_event(
            {
                "logentry": {
                    "message": template,
                    "formatted": template % MARKER,
                    "params": [MARKER],
                }
            }
        )
        [event] = transport.events
        assert event["logentry"] == {"message": SAFE}
        assert MARKER.encode() not in transport.envelopes[0].serialize()


def test_sentry_stack_labels_and_frames_keep_only_the_socket_path():
    target = "wss://example.test/x?opaque=" + MARKER
    expected = "wss://example.test/x?[Filtered]"
    frame = {"filename": "app.py", "abs_path": "/srv" + URL, "function": target}
    with sentry_capture(include_local_variables=False) as transport:
        sentry_sdk.capture_event(
            {
                "threads": {"values": [{"id": 1, "name": target}]},
                "exception": {
                    "values": [
                        {
                            "type": "ValueError",
                            "module": target,
                            "value": "closed",
                            "stacktrace": {"frames": [frame]},
                        }
                    ]
                },
            }
        )
        [event] = transport.events
        assert MARKER.encode() not in transport.envelopes[0].serialize()
        [thread] = event["threads"]["values"]
        [error] = event["exception"]["values"]
        [projected] = error["stacktrace"]["frames"]
        assert thread["name"] == expected
        assert error["module"] == expected
        assert projected["function"] == expected
        assert projected["abs_path"] == "/srv" + SAFE


def test_socket_transaction_name_keeps_only_its_path():
    named = {"transaction": "wss://example.test/connect?opaque=" + MARKER}
    unnamed = {"transaction": None}

    sentry._scrub_request(named)
    sentry._scrub_request(unnamed)

    assert named == {"transaction": "wss://example.test/connect?[Filtered]"}
    assert unnamed == {"transaction": None}
