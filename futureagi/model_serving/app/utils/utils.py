import ipaddress
import socket
import time
from io import BytesIO
from urllib.parse import urljoin, urlsplit

import av
import certifi
import structlog
import urllib3

logger = structlog.get_logger(__name__)

_MAX_REDIRECTS = 5
_MAX_AUDIO_BYTES = 100 * 1024 * 1024
MAX_SERVING_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_METADATA_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",
        "100.64.0.0/10",
        "100.100.100.200/32",
        "168.63.129.16/32",
        "169.254.0.0/16",
        "255.255.255.255/32",
        "64:ff9b:1::/48",
        "fd00:ec2::/32",
        "fd00:c1::a9fe:a9fe/128",
        "fd20:ce::254/128",
        "fec0::/10",
    )
)
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_IPV6_ZERO_BLOCK = ipaddress.ip_network("::/8")


class AudioFetchBlockedError(ValueError):
    """Permanent SSRF / non-public address rejection — never retriable."""


def _is_public_ip(raw_ip: str) -> bool:
    """Return True only when ``raw_ip`` resolves to a globally routable public IP."""
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False

    if ip.version == 6:
        if ip.teredo:
            return False
        if any(ip in net for net in _BLOCKED_NETWORKS):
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

    if any(ip in net for net in _BLOCKED_NETWORKS):
        return False
    return bool(ip.is_global) and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve_pinned_ip(hostname: str, port: int) -> str:
    """Resolve ``hostname`` once and verify every returned IP is public.

    Returns a single validated IP literal to pin the TCP connection to,
    eliminating DNS-rebinding TOCTOU windows.
    """
    normalized = hostname.rstrip(".").lower()
    if not normalized or normalized in _METADATA_HOSTNAMES:
        raise AudioFetchBlockedError("Blocked audio URL hostname")

    try:
        ipaddress.ip_address(normalized)
        addrs = [normalized]
    except ValueError:
        try:
            infos = socket.getaddrinfo(normalized, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise AudioFetchBlockedError(
                "Audio URL host could not be resolved"
            ) from exc
        addrs = []
        for info in infos:
            sockaddr = info[4]
            if sockaddr:
                addr_str = str(sockaddr[0])
                if addr_str not in addrs:
                    addrs.append(addr_str)
        if not addrs:
            raise AudioFetchBlockedError(
                "Audio URL host resolved to no addresses"
            ) from None

    for addr in addrs:
        if not _is_public_ip(addr):
            raise AudioFetchBlockedError(
                "Audio URL resolved to a non-public IP address"
            )

    for addr in addrs:
        if ":" not in addr:
            return addr
    return addrs[0]


def _fetch_pinned_once(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int = _MAX_AUDIO_BYTES,
) -> tuple[int, urllib3.HTTPHeaderDict, bytes]:
    """Perform a single HTTP(S) GET pinned to the validated IP, following safe redirects."""
    current_url = url
    for _hop in range(_MAX_REDIRECTS + 1):
        parsed = urlsplit(current_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise AudioFetchBlockedError(
                "Audio URL must use http or https with a valid host"
            )
        if parsed.username is not None or parsed.password is not None:
            raise AudioFetchBlockedError("Audio URL must not embed credentials")

        default_port = 443 if scheme == "https" else 80
        port = parsed.port or default_port
        hostname = parsed.hostname
        pinned_ip = _resolve_pinned_ip(hostname, port)

        host_header = f"[{hostname}]" if ":" in hostname else hostname
        if parsed.port is not None and parsed.port != default_port:
            host_header = f"{host_header}:{parsed.port}"

        request_headers = dict(headers)
        request_headers["Host"] = host_header

        target_path = parsed.path or "/"
        if parsed.query:
            target_path = f"{target_path}?{parsed.query}"

        pool: urllib3.HTTPConnectionPool
        if scheme == "https":
            pool = urllib3.HTTPSConnectionPool(
                host=pinned_ip,
                port=port,
                maxsize=1,
                retries=False,
                server_hostname=hostname,
                assert_hostname=hostname,
                cert_reqs="CERT_REQUIRED",
                ca_certs=certifi.where(),
            )
        else:
            pool = urllib3.HTTPConnectionPool(
                host=pinned_ip,
                port=port,
                maxsize=1,
                retries=False,
            )
        try:
            resp = pool.request(
                "GET",
                target_path,
                headers=request_headers,
                redirect=False,
                preload_content=False,
                timeout=urllib3.Timeout(connect=min(timeout, 30), read=timeout),
            )
            try:
                status = resp.status
                resp_headers = urllib3.HTTPHeaderDict(resp.headers)
                if status in _REDIRECT_STATUSES:
                    location = resp_headers.get("Location")
                    if not location:
                        raise AudioFetchBlockedError(
                            "Redirect response missing Location header"
                        )
                    current_url = urljoin(current_url, location)
                    continue

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.stream(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("Audio response exceeds maximum allowed size")
                    chunks.append(chunk)
                return status, resp_headers, b"".join(chunks)
            finally:
                resp.release_conn()
        finally:
            pool.close()

    raise AudioFetchBlockedError("Audio URL exceeded maximum redirects")


def safe_download_media_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: float = 15,
    headers: dict[str, str] | None = None,
) -> tuple[bytes, urllib3.HTTPHeaderDict]:
    """Download media bytes for a user-supplied URL, capped at ``max_bytes``.

    The fetch goes through ``_fetch_pinned_once``: public addresses only, the
    connection pinned to the checked IP, each redirect checked the same way.
    Any answer other than 200 is refused.
    """
    status, resp_headers, body = _fetch_pinned_once(
        url, headers=dict(headers or {}), timeout=timeout, max_bytes=max_bytes
    )
    if status != 200:
        raise ValueError(f"Media URL answered with status {status}")
    return body, resp_headers


def download_audio_from_url(audio_url, max_retries=5, timeout=200):
    # PYTHONWARNINGS="error::AssertionError"
    """
    Downloads an audio file from the provided URL with SSRF/DNS-rebinding
    protection, retries on transient errors, and converts to MP3 if needed.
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
            status_code, resp_headers, audio_data = _fetch_pinned_once(
                audio_url, headers=headers, timeout=timeout
            )
            if status_code == 200:
                # Check if the file is already in MP3 format
                is_mp3 = False
                try:
                    audio_input = BytesIO(audio_data)
                    if (
                        audio_url.lower().endswith(".mp3")
                        or resp_headers.get("Content-Type", "").lower() == "audio/mpeg"
                    ):
                        try:
                            audio_input.seek(0)
                            container = av.open(audio_input)
                            is_mp3 = container.format.name == "mp3" or (
                                container.streams.audio
                                and container.streams.audio[0].codec_context.name
                                in ["mp3", "mp3float"]
                            )
                            container.close()
                            audio_input.seek(0)
                            if is_mp3:
                                logger.debug(
                                    "Audio is already in MP3 format, no conversion needed"
                                )
                        except Exception:
                            is_mp3 = False
                except Exception as e:
                    logger.error(f"Error checking audio format: {e}")
                    is_mp3 = False

                if is_mp3:
                    return audio_data

                # Convert the audio to MP3 format
                try:
                    audio_input = BytesIO(audio_data)
                    audio_output = BytesIO()

                    input_container = av.open(audio_input)
                    output_container = av.open(audio_output, mode="w", format="mp3")

                    input_stream = input_container.streams.audio[0]
                    output_stream = output_container.add_stream(
                        "mp3", rate=input_stream.rate
                    )

                    for packet in input_container.demux(input_stream):
                        for frame in packet.decode():
                            for packet in output_stream.encode(frame):
                                output_container.mux(packet)

                    for packet in output_stream.encode():
                        output_container.mux(packet)

                    output_container.close()
                    input_container.close()

                    return audio_output.getvalue()
                except Exception as e:
                    logger.error(
                        f"Error converting audio (download_audio_from_url) : {e}"
                    )
                    return audio_data

            elif 500 <= status_code < 600:
                logger.error(
                    "audio_download_server_error",
                    status_code=status_code,
                    retry_seconds=2**attempt,
                )
                time.sleep(2**attempt)
            else:
                raise ValueError(
                    f"Failed to download audio. Status Code: {status_code}"
                )

        except AudioFetchBlockedError:
            raise
        except urllib3.exceptions.HTTPError as e:
            logger.exception(f"Attempt {attempt + 1} failed with error: {e}")
            time.sleep(2**attempt)

    raise ValueError("ERROR_DOWNLOADING_AUDIO: Max retries exceeded")


def safe_download_media_bytes(
    url: str,
    *,
    max_bytes: int = MAX_SERVING_IMAGE_BYTES,
    timeout: float = 10,
    headers: dict[str, str] | None = None,
) -> tuple[bytes, str]:
    """Download media bytes from a validated public URL with a strict byte cap."""
    status_code, resp_headers, body = _fetch_pinned_once(
        url,
        headers=dict(headers or {}),
        timeout=timeout,
        max_bytes=max_bytes,
    )
    if status_code >= 400:
        raise ValueError(f"Failed to download media. Status Code: {status_code}")
    return body, str(resp_headers.get("Content-Type", ""))
