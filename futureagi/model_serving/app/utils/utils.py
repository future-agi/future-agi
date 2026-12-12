import ipaddress
import math
import time
from io import BytesIO

import av
import structlog
import urllib3

from app.utils import outbound_guard
from app.utils.outbound_guard import (
    AUDIO_FETCH_TIMEOUT_SECONDS,
    AUDIO_FETCH_TOTAL_TIMEOUT_SECONDS,
    MAX_AUDIO_FILE_SIZE,
    BodyTooLarge,
    FetchError,
    SsrfBlocked,
    safe_fetch,
    storage_endpoint_address,
)

logger = structlog.get_logger(__name__)

_MAX_AUDIO_BYTES = 100 * 1024 * 1024
MAX_SERVING_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB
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


class AudioFetchBlockedError(SsrfBlocked):
    """Permanent outbound / non-public address rejection — never retriable."""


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


def _fetch_pinned_once(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int = _MAX_AUDIO_BYTES,
    deadline: float | None = None,
) -> tuple[int, urllib3.HTTPHeaderDict, bytes]:
    """Perform a single HTTP(S) GET through the outbound guard.

    ``outbound_guard.safe_fetch`` accepts public addresses only, refuses
    configured storage endpoints, pins each connection to the checked IP,
    re-checks every redirect hop, declines any ``Content-Encoding`` other than
    ``identity``, caps the body at ``max_bytes``, and bounds the whole fetch
    (DNS, connect, redirects, body) by one monotonic deadline. ``deadline`` is
    an absolute ``outbound_guard._monotonic()`` value; without it the guard's
    default total budget applies.
    """
    try:
        response = safe_fetch(
            url,
            method="GET",
            timeout=timeout,
            deadline=deadline,
            max_bytes=max_bytes,
            headers=headers,
            refuse_address=storage_endpoint_address,
        )
    except AudioFetchBlockedError:
        raise
    except SsrfBlocked as exc:
        raise AudioFetchBlockedError(str(exc)) from exc
    return response.status_code, response.headers, response.content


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


def _remaining_budget(deadline: float) -> float:
    remaining = deadline - outbound_guard._monotonic()
    if remaining <= 0:
        raise TimeoutError("Audio download time budget exceeded.")
    return remaining


def _sleep_within_budget(delay: float, deadline: float) -> None:
    remaining = _remaining_budget(deadline)
    if delay >= remaining:
        raise TimeoutError("Audio download time budget exceeded.")
    time.sleep(delay)


def download_audio_from_url(
    audio_url: str,
    max_retries: int = 5,
    timeout: float = AUDIO_FETCH_TIMEOUT_SECONDS,
    total_timeout: float = AUDIO_FETCH_TOTAL_TIMEOUT_SECONDS,
) -> bytes:
    # PYTHONWARNINGS="error::AssertionError"
    """
    Downloads an audio file from the provided URL through the outbound guard
    (public addresses only, IP-pinned, one total time budget), retries on
    transient errors, and converts to MP3 if needed.
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive.")
    if not math.isfinite(total_timeout) or total_timeout <= 0:
        raise ValueError("total_timeout must be finite and positive.")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        )
    }

    deadline = outbound_guard._monotonic() + total_timeout

    for attempt in range(max_retries):
        remaining = _remaining_budget(deadline)
        try:
            status_code, resp_headers, audio_data = _fetch_pinned_once(
                audio_url,
                headers=headers,
                timeout=min(timeout, remaining),
                max_bytes=MAX_AUDIO_FILE_SIZE,
                deadline=deadline,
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
                    attempt=attempt + 1,
                    max_retries=max_retries,
                )
                _remaining_budget(deadline)
                if attempt + 1 < max_retries:
                    _sleep_within_budget(2**attempt, deadline)
            else:
                raise ValueError(
                    f"Failed to download audio. Status Code: {status_code}"
                )

        except (SsrfBlocked, BodyTooLarge):
            raise
        except (FetchError, TimeoutError, urllib3.exceptions.HTTPError) as e:
            logger.exception(
                "audio_download_attempt_failed",
                attempt=attempt + 1,
                error=str(e),
            )
            _remaining_budget(deadline)
            if attempt + 1 < max_retries:
                _sleep_within_budget(2**attempt, deadline)

    raise ValueError("ERROR_DOWNLOADING_AUDIO: Max retries exceeded")
