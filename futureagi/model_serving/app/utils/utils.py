import ipaddress
import os
import re
import socket
import time
from io import BytesIO
from typing import Any
from urllib.parse import SplitResult, urljoin, urlparse, urlsplit

import certifi
import structlog
import urllib3

logger = structlog.get_logger(__name__)

_MAX_REDIRECTS = 5
_MAX_AUDIO_FILE_SIZE = 50 * 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})

_METADATA_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
    }
)

_NEVER_ALLOWED_V4 = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("255.255.255.255/32"),
    ipaddress.IPv4Network("100.100.100.200/32"),
    ipaddress.IPv4Network("168.63.129.16/32"),
)
_NEVER_ALLOWED_V6 = (
    ipaddress.IPv6Network("fd00:ec2::/32"),
    ipaddress.IPv6Network("fd00:c1::a9fe:a9fe/128"),
    ipaddress.IPv6Network("fd20:ce::254/128"),
)
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_IPV6_SITE_LOCAL_NETWORK = ipaddress.IPv6Network("fec0::/10")
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV6_ZERO_BLOCK = ipaddress.IPv6Network("::/8")

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+")
_PORT_PARSE_ERR_RE = re.compile(r"Port could not be cast to integer value as '[^']*'")
_LOCATION_PARSE_ERR_RE = re.compile(r"Failed to parse:\s*[^\r\n]+")
_URLLIB3_PATH_RE = re.compile(r"(with url:\s*)\S+", re.IGNORECASE)


class _AudioFetchBlocked(ValueError):
    """Permanent URL or destination refusal — never retriable."""


class _AudioFetchError(ValueError):
    """Transient transport error during guarded audio download."""


class _AudioResponse:
    __slots__ = ("status_code", "headers", "content")

    def __init__(
        self,
        status_code: int,
        headers: Any,
        content: bytes,
    ) -> None:
        self.status_code = status_code
        self.headers = (
            urllib3.HTTPHeaderDict(headers)
            if headers is not None
            else urllib3.HTTPHeaderDict()
        )
        self.content = content


def _redact_url_for_log(raw_url: str) -> str:
    text = raw_url.strip()
    if not text or "://" not in text:
        return "[redacted-url]"
    try:
        parsed = urlsplit(text)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "[redacted-url]"
    if scheme not in ("http", "https") or not host:
        return "[redacted-url]"
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    if parsed.path and parsed.path != "/":
        return f"{scheme}://{authority}/[redacted]"
    return f"{scheme}://{authority}"


def _redact_error_for_log(exc: object, raw_url: str = "") -> str:
    text = str(exc)
    if not text:
        return ""
    text = _LOCATION_PARSE_ERR_RE.sub("Invalid URL", text)
    text = _PORT_PARSE_ERR_RE.sub("Invalid URL port", text)
    text = _URL_RE.sub(lambda m: _redact_url_for_log(m.group(0)), text)
    text = _URLLIB3_PATH_RE.sub(r"\1/[redacted]", text)
    stripped = raw_url.strip()
    if stripped:
        redacted = _redact_url_for_log(stripped)
        text = text.replace(raw_url, redacted).replace(stripped, redacted)
        parsed: SplitResult | None = None
        try:
            parsed = urlsplit(stripped)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.path and parsed.query:
                text = text.replace(f"{parsed.path}?{parsed.query}", "/[redacted]")
            if parsed.query:
                text = text.replace(f"?{parsed.query}", "?[redacted]")
                if len(parsed.query) >= 4:
                    text = text.replace(parsed.query, "[redacted]")
            if parsed.path and parsed.path != "/" and len(parsed.path) >= 2:
                text = text.replace(parsed.path, "/[redacted]")
        if "://" in stripped:
            remainder = stripped.split("://", 1)[1]
            if remainder and len(remainder) >= 4:
                text = text.replace(remainder, "[redacted]")
    return text


def _is_public_ip(ip_str: str) -> bool:
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.teredo or ip in _NAT64_LOCAL_USE:
            return False
        if (
            ip in _IPV6_ZERO_BLOCK
            and ip.ipv4_mapped is None
            and ip not in _NAT64_WELL_KNOWN
        ):
            return False
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip in _NAT64_WELL_KNOWN:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)

    if isinstance(ip, ipaddress.IPv4Address):
        return not (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_private
            or ip.is_reserved
            or ip in _CGNAT_NETWORK
            or any(ip in net for net in _NEVER_ALLOWED_V4)
        )
    return not (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_private
        or ip.is_reserved
        or ip in _IPV6_SITE_LOCAL_NETWORK
        or any(ip in net for net in _NEVER_ALLOWED_V6)
    )


def _is_refused_hostname(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    return (
        normalized in _METADATA_HOSTNAMES
        or normalized == "localhost"
        or normalized.endswith(".localhost")
    )


def _resolve_public_ip(host: str) -> str:
    if _is_refused_hostname(host):
        raise _AudioFetchBlocked("URL host resolves to a private/internal address.")
    try:
        infos = socket.getaddrinfo(host, None)
    except UnicodeError:
        raise _AudioFetchBlocked("Cannot encode the URL host for lookup.") from None
    except socket.gaierror:
        raise _AudioFetchBlocked("Cannot resolve URL host.") from None
    resolved_ips = sorted({str(info[4][0]) for info in infos})
    if not resolved_ips:
        raise _AudioFetchBlocked("Cannot resolve URL host.")
    for ip_str in resolved_ips:
        if not _is_public_ip(ip_str):
            raise _AudioFetchBlocked("URL host resolves to a private/internal address.")
    return resolved_ips[0]


def _configured_ca_locations() -> tuple[str | None, str | None]:
    if cafile := os.environ.get("SSL_CERT_FILE"):
        return cafile, None
    if capath := os.environ.get("SSL_CERT_DIR"):
        return None, capath
    return certifi.where(), None


def _open_pinned_pool(
    scheme: str,
    pinned_ip: str,
    host: str,
    port: int,
    timeout: float,
) -> urllib3.HTTPConnectionPool:
    if scheme == "https":
        ca_certs, ca_cert_dir = _configured_ca_locations()
        tls_host = host.rstrip(".")
        return urllib3.HTTPSConnectionPool(
            pinned_ip,
            port=port,
            timeout=timeout,
            retries=False,
            assert_hostname=tls_host,
            server_hostname=tls_host,
            cert_reqs="CERT_REQUIRED",
            ca_certs=ca_certs,
            ca_cert_dir=ca_cert_dir,
        )
    return urllib3.HTTPConnectionPool(
        pinned_ip,
        port=port,
        timeout=timeout,
        retries=False,
    )


def _parse_audio_url(raw_url: str) -> tuple[str, str, int, str]:
    if (
        not raw_url
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url)
        or "\\" in raw_url
    ):
        raise _AudioFetchBlocked("Invalid URL.")
    try:
        parsed = urlparse(raw_url)
        host = parsed.hostname
        raw_port = parsed.port
        path = urlsplit(raw_url).path or "/"
    except ValueError:
        raise _AudioFetchBlocked("Invalid URL.") from None
    if parsed.username is not None or parsed.password is not None:
        raise _AudioFetchBlocked("URL credentials are not allowed.")
    if parsed.scheme not in ("http", "https"):
        raise _AudioFetchBlocked("Unsupported URL scheme.")
    if not host:
        raise _AudioFetchBlocked("Invalid URL: missing host.")
    port = raw_port or (443 if parsed.scheme == "https" else 80)
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return parsed.scheme, host, port, path


def _guarded_audio_get(
    audio_url: object,
    *,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int = _MAX_AUDIO_FILE_SIZE,
) -> _AudioResponse:
    if not isinstance(audio_url, str):
        raise _AudioFetchBlocked("Invalid URL.")
    current_url = audio_url
    _, origin_host, _, _ = _parse_audio_url(current_url)
    for _ in range(_MAX_REDIRECTS):
        scheme, host, port, path = _parse_audio_url(current_url)
        pinned_ip = _resolve_public_ip(host)

        default_port = 443 if scheme == "https" else 80
        authority_host = f"[{host}]" if ":" in host else host
        host_header = (
            authority_host if port == default_port else f"{authority_host}:{port}"
        )

        hop_headers = dict(headers)
        if host != origin_host:
            hop_headers = {
                k: v
                for k, v in hop_headers.items()
                if k.lower() not in _SENSITIVE_HEADERS
            }

        pool = _open_pinned_pool(scheme, pinned_ip, host, port, timeout)
        response = None
        try:
            response = pool.request(
                "GET",
                path,
                headers={"Host": host_header, **hop_headers},
                redirect=False,
                preload_content=False,
            )
            content = b""
            if 200 <= response.status < 300:
                buffer = bytearray()
                for chunk in response.stream(64 * 1024):
                    buffer.extend(chunk)
                    if len(buffer) > max_bytes:
                        raise _AudioFetchBlocked(
                            f"Audio file exceeds {max_bytes} byte limit."
                        )
                content = bytes(buffer)
            answer = _AudioResponse(response.status, response.headers, content)
        except urllib3.exceptions.HTTPError as exc:
            raise _AudioFetchError(
                f"Cannot access audio URL: {_redact_error_for_log(exc, current_url)}"
            ) from None
        finally:
            if response is not None:
                response.close()
                response.release_conn()
            pool.close()

        if answer.status_code in _REDIRECT_STATUSES:
            location = answer.headers.get("Location")
            if not location:
                raise _AudioFetchError("Redirect with no Location header.")
            current_url = urljoin(current_url, location)
            continue
        return answer

    raise _AudioFetchError("Too many redirects.")


def download_audio_from_url(audio_url, max_retries=5, timeout=200):
    # PYTHONWARNINGS="error::AssertionError"
    """
    Downloads an audio file from the provided URL with retries and error handling.
    Processes audio data in memory and converts to MP3 format if needed.
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        )
    }

    for attempt in range(max_retries):
        try:
            response = _guarded_audio_get(
                audio_url,
                headers=headers,
                timeout=timeout,
            )
            if response.status_code == 200:
                import av

                # Get the content directly
                audio_data = response.content

                # Check if the file is already in MP3 format
                is_mp3 = False
                try:
                    # Create a temporary file-like object in memory
                    audio_input = BytesIO(audio_data)
                    # Check if it's already an MP3 file
                    if (
                        urlsplit(audio_url).path.lower().endswith(".mp3")
                        or response.headers.get("Content-Type", "").lower()
                        == "audio/mpeg"
                    ):
                        # Verify it's a valid MP3 file
                        try:
                            audio_input.seek(0)  # Reset position

                            # Use PyAV to check format
                            container = av.open(audio_input)

                            # Check if format is MP3
                            is_mp3 = container.format.name == "mp3" or (
                                container.streams.audio
                                and container.streams.audio[0].codec_context.name
                                in ["mp3", "mp3float"]
                            )

                            container.close()
                            audio_input.seek(0)  # Reset for later use

                            if is_mp3:
                                logger.debug(
                                    "Audio is already in MP3 format, no conversion needed"
                                )

                        except Exception:
                            is_mp3 = False
                except Exception as e:
                    logger.error(f"Error checking audio format: {e}")
                    is_mp3 = False

                # If it's already MP3, return the original

                if is_mp3:
                    return audio_data

                # Convert the audio to MP3 format
                try:
                    # Reset the file pointer
                    # with gsub.patch():
                    # Use PyAV to convert to MP3
                    audio_input = BytesIO(audio_data)
                    audio_output = BytesIO()

                    # PyAV replacement for pydub
                    input_container = av.open(audio_input)
                    output_container = av.open(audio_output, mode="w", format="mp3")

                    # Get the first audio stream
                    input_stream = input_container.streams.audio[0]

                    # Create output stream - let PyAV handle the codec configuration
                    output_stream = output_container.add_stream(
                        "mp3", rate=input_stream.rate
                    )

                    # Decode and re-encode
                    for packet in input_container.demux(input_stream):
                        for frame in packet.decode():
                            for packet in output_stream.encode(frame):
                                output_container.mux(packet)

                    # Flush encoder
                    for packet in output_stream.encode():
                        output_container.mux(packet)

                    # Close containers
                    output_container.close()
                    input_container.close()

                    # Get the converted data
                    converted_data = audio_output.getvalue()
                    return converted_data
                except Exception as e:
                    logger.error(
                        f"Error converting audio (download_audio_from_url) : {e}"
                    )
                    # If conversion fails, return the original data
                    return audio_data

            elif 500 <= response.status_code < 600:
                logger.error(
                    "audio_download_server_error",
                    status_code=response.status_code,
                    retry_delay_seconds=2**attempt,
                )
                time.sleep(2**attempt)
            else:
                raise ValueError(
                    f"Failed to download audio. Status Code: {response.status_code}"
                )

        except _AudioFetchBlocked:
            raise
        except (_AudioFetchError, TimeoutError) as e:
            logger.error(
                "audio_download_attempt_failed",
                attempt=attempt + 1,
                error=_redact_error_for_log(e, str(audio_url)),
            )
            if attempt < max_retries - 1:
                time.sleep(2**attempt)

    raise ValueError("ERROR_DOWNLOADING_AUDIO: Max retries exceeded")
