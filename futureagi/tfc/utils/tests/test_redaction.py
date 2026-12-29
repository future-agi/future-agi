import pytest

from tfc.utils.redaction import (
    get_http_client_span_url_scope,
    http_client_span_url_scope,
    redact_http_client_url,
    redact_http_client_url_for_current_scope,
    redact_secret,
    redact_url_credentials,
    redact_url_path_shape,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("redis://:s3cret@redis:6379/2", "redis://:***@redis:6379/2"),
        ("rediss://default:s3cret@redis:6380/0", "rediss://default:***@redis:6380/0"),
        ("amqp://user:p%40ss:w0rd@rabbitmq:5672//", "amqp://user:***@rabbitmq:5672//"),
        (
            "connected to redis://:a@redis:6379/2 and postgres://u:b@db/x",
            "connected to redis://:***@redis:6379/2 and postgres://u:***@db/x",
        ),
        # An unencoded "@" in the password: parsers split on the last "@".
        ("redis://:p@ss@futureagi-redis:6379/2", "redis://:***@futureagi-redis:6379/2"),
        ("redis://default:p@ss:w@rd@host:6379/0", "redis://default:***@host:6379/0"),
        # The password as a query parameter (redis-py and ClickHouse accept it).
        ("redis://redis:6379/2?password=s3cret", "redis://redis:6379/2?password=***"),
        (
            "http://clickhouse:8123/?user=default&password=s3cret&query=x",
            "http://clickhouse:8123/?user=default&password=***&query=x",
        ),
    ],
)
def test_masks_the_password(raw, expected):
    assert redact_url_credentials(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "redis://redis:6379/0",
        "amqp://guest@rabbitmq:5672//",
        "http://clickhouse:8123/?query=a@b",
        "https://example.com:443/users/someone@example.com",
        "no url here: user:pass@host",
    ],
)
def test_leaves_urls_without_a_password_alone(raw):
    assert redact_url_credentials(raw) == raw


def test_redact_secret_hides_the_raw_and_sql_escaped_forms():
    secret = "p'a\\ss\"word"
    escaped = "p\\'a\\\\ss\"word"  # inside a ClickHouse string literal
    text = f"failed near PASSWORD '{escaped}' (raw {secret})"
    redacted = redact_secret(text, secret)
    assert redacted == "failed near PASSWORD '[HIDDEN]' (raw [HIDDEN])"


def test_redact_secret_without_a_secret_changes_nothing():
    assert redact_secret("PASSWORD ''", "") == "PASSWORD ''"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://mcp.example/v1/sse?api_key=sk-live-999&mode=sse",
            "https://mcp.example/v1/sse?api_key=***&mode=sse",
        ),
        (
            "https://mcp.example/v1?API_KEY=sk-1;access_token=tok-2&page=3",
            "https://mcp.example/v1?API_KEY=***;access_token=***&page=3",
        ),
        (
            "https://mcp.example/v1?api%5Fkey=sk-enc&client_secret=s3cr3t&ok=1",
            "https://mcp.example/v1?api%5Fkey=***&client_secret=***&ok=1",
        ),
        (
            "https://cdn.example/f.mp3?X-Amz-Signature=s9&X-Amz-Credential=AKIA",
            "https://cdn.example/f.mp3?X-Amz-Signature=***&X-Amz-Credential=***",
        ),
        (
            "https://cdn.example/f.mp3?X-Amz-Security-Token=st9&sig=s9",
            "https://cdn.example/f.mp3?X-Amz-Security-Token=***&sig=***",
        ),
        (
            "https://mcp.example/cb?code=c1&jwt=eyJ.a.b&auth=x#access_token=f&t=1",
            "https://mcp.example/cb?code=***&jwt=***&auth=***#access_token=***&t=1",
        ),
    ],
)
def test_redact_url_credentials_masks_credential_query_params(raw, expected):
    assert redact_url_credentials(raw) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("", "/"),
        ("/", "/"),
        ("/secret-doc.html", "/{segment}"),
        ("/org/secret-doc.html", "/{segment}/{segment}"),
        ("/private-org/q4-plan/secret-doc.html", "/{segment}/{segment}/{segment}"),
        (
            "/tenant-acme/org-7/recordings/call-9f8e7d6c/ceo-call.mp3",
            "/{segment}/{segment}/{segment}/*",
        ),
        ("/a/b/c/d/", "/{segment}/{segment}/{segment}/*"),
    ],
)
def test_redact_url_path_shape(path, expected):
    shape = redact_url_path_shape(path)
    assert shape == expected
    assert redact_url_path_shape(shape) == expected


def test_redact_http_client_url_masks_userinfo_and_credentials():
    raw = (
        "https://alice:topsecret@mcp.partner.example/v1/tools"
        "?api_key=sk-live-999&mode=sse#access_token=frag"
    )
    expected = "https://***:***@mcp.partner.example/v1/tools?api_key=***&mode=sse"
    assert redact_http_client_url(raw) == expected
    token_only = redact_http_client_url("https://sk-only@mcp.partner.example/v1/mcp")
    assert token_only == "https://***@mcp.partner.example/v1/mcp"


def test_redact_http_client_url_path_mode_keeps_only_host_and_shape():
    raw = (
        "https://93.184.216.34/private-org/q4-plan/secret.html"
        "?token=tok123&draft=confidential#sec"
    )
    result = redact_http_client_url(
        raw, redact_path=True, host_override="docs.customer.example"
    )
    assert result == "https://docs.customer.example/{segment}/{segment}/{segment}"


def test_http_client_span_url_scope_nests_and_resets_on_error():
    assert get_http_client_span_url_scope() is None
    expected = "https://docs.customer.example:8443/{segment}/{segment}/{segment}/*"
    with pytest.raises(RuntimeError):
        with http_client_span_url_scope(redact_path=True):
            with http_client_span_url_scope(host_override="docs.customer.example:8443"):
                sanitized = redact_http_client_url_for_current_scope(
                    "https://93.184.216.34/a/b/c/d?token=secret"
                )
                assert sanitized == expected
                raise RuntimeError("boom")
    assert get_http_client_span_url_scope() is None
