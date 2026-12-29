import pytest

from integrations.services.outbound import url_destination_key


@pytest.mark.parametrize(
    "a,b",
    [
        ("https://h.example.com/v1/traces", "https://h.example.com/v1/traces/"),
        ("https://h.example.com/v1", "HTTPS://H.Example.COM:443/v1"),
        ("http://h.example.com", "http://h.example.com:80/"),
    ],
)
def test_same_destination(a: str, b: str) -> None:
    assert url_destination_key(a) == url_destination_key(b)


@pytest.mark.parametrize(
    "a,b",
    [
        ("https://h.example.com/v1", "https://other.example.com/v1"),
        ("https://h.example.com/v1", "https://h.example.com/v2"),
        ("https://h.example.com/v1", "http://h.example.com/v1"),
        ("https://h.example.com/v1", "https://h.example.com:8443/v1"),
        ("https://h.example.com/v1", "https://h.example.com/v1?x=1"),
        ("https://h.example.com/v1", "https://u@h.example.com/v1"),
        ("https://h.example.com/V1", "https://h.example.com/v1"),
    ],
)
def test_different_destination(a: str, b: str) -> None:
    assert url_destination_key(a) != url_destination_key(b)
