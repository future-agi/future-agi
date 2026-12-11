import ipaddress
import socket
import time
from io import BytesIO
from urllib.parse import urlparse

import av
import requests
import structlog

logger = structlog.get_logger(__name__)

MAX_SERVING_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB
MAX_SERVING_AUDIO_BYTES = 25 * 1024 * 1024  # 25 MiB


def _validate_public_media_url(url: str) -> None:
    """Reject non-http(s) schemes and private/loopback/link-local/reserved IPs."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported media URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("Media URL is missing a hostname")
    if parsed.username or parsed.password:
        raise ValueError("Media URL must not contain userinfo")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve media URL host: {exc}") from exc
    if not infos:
        raise ValueError("Media URL host resolved to no addresses")
    for info in infos:
        addr = info[4][0]
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or not ip.is_global
        ):
            raise ValueError(f"Refused media URL resolving to non-public IP: {ip}")


def safe_download_media_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: float = 15,
    headers: dict | None = None,
) -> tuple[bytes, dict]:
    """Download media bytes with SSRF address checks, no redirects, and a hard byte cap."""
    _validate_public_media_url(url)
    with requests.get(
        url,
        timeout=timeout,
        headers=headers,
        allow_redirects=False,
        stream=True,
    ) as response:
        if 300 <= response.status_code < 400:
            raise ValueError(
                f"Refused redirect ({response.status_code}) while fetching media URL"
            )
        response.raise_for_status()
        cl = response.headers.get("Content-Length")
        if cl is not None:
            try:
                if int(cl) > max_bytes:
                    raise ValueError(
                        f"Media payload exceeds {max_bytes} byte limit"
                    )
            except ValueError as exc:
                if "exceeds" in str(exc):
                    raise
        buf = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError(f"Media payload exceeds {max_bytes} byte limit")
        return bytes(buf), dict(response.headers)


def download_audio_from_url(
    audio_url, max_retries=5, timeout=30, max_bytes=MAX_SERVING_AUDIO_BYTES
):
    # PYTHONWARNINGS="error::AssertionError"
    """
    Downloads an audio file from the provided URL with SSRF validation,
    no redirects, bounded size, retries, and error handling.
    Processes audio data in memory and converts to MP3 format if needed.
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        )
    }

    bounded_timeout = min(float(timeout), 30.0)
    for attempt in range(max_retries):
        try:
            audio_data, resp_headers = safe_download_media_bytes(
                audio_url,
                max_bytes=max_bytes,
                timeout=bounded_timeout,
                headers=headers,
            )
            if audio_data is not None:
                # Check if the file is already in MP3 format
                is_mp3 = False
                try:
                    # Create a temporary file-like object in memory
                    audio_input = BytesIO(audio_data)
                    # Check if it's already an MP3 file
                    if (
                        audio_url.lower().endswith(".mp3")
                        or resp_headers.get("Content-Type", "").lower()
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

        except ValueError:
            # SSRF refusal, unsupported scheme, redirect, or payload over max_bytes: fail fast.
            raise
        except requests.exceptions.HTTPError as e:
            status_code = getattr(getattr(e, "response", None), "status_code", 0)
            if 500 <= status_code < 600:
                logger.error(
                    f"Server error (status {status_code}). Retrying in {2**attempt} seconds..."
                )
                time.sleep(2**attempt)
            else:
                raise ValueError(
                    f"Failed to download audio. Status Code: {status_code}"
                ) from e
        except requests.exceptions.RequestException as e:
            logger.exception(f"Attempt {attempt + 1} failed with error: {e}")
            time.sleep(2**attempt)

    raise ValueError("ERROR_DOWNLOADING_AUDIO: Max retries exceeded")
