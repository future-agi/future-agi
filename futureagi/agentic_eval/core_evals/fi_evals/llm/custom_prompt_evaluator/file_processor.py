"""
File processor for eval inputs — handles images, audio, PDFs, and documents.

For image URLs: passed directly to vision-capable LLMs
For audio URLs: downloaded and transcribed (or passed to audio-capable models)
For PDF/doc URLs: text extracted and injected into the prompt
"""

import mimetypes
from typing import Optional
from urllib.parse import urlparse

import structlog

from tfc.utils.media_url_redaction import redact_media_error, redact_media_url
from tfc.utils.ssrf_guard import safe_fetch
from tfc.utils.storage_client import relink_saved_urls

logger = structlog.get_logger(__name__)

_MAX_FILE_FETCH_BYTES = 10 * 1024 * 1024


def classify_url(url: str) -> str:
    """Classify an HTTP(S) URL by content type: image, audio, pdf, document, or unknown."""
    if not url or not isinstance(url, str):
        return "unknown"

    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "unknown"

    url_lower = parsed.path.lower()

    if any(
        url_lower.endswith(ext)
        for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp")
    ):
        return "image"
    if any(
        url_lower.endswith(ext)
        for ext in (".mp3", ".wav", ".ogg", ".m4a", ".webm", ".flac", ".aac")
    ):
        return "audio"
    if url_lower.endswith(".pdf"):
        return "pdf"
    if any(url_lower.endswith(ext) for ext in (".doc", ".docx", ".txt", ".rtf", ".md")):
        return "document"

    # Try content-type header
    try:
        mime, _ = mimetypes.guess_type(url)
        if mime:
            if mime.startswith("image/"):
                return "image"
            if mime.startswith("audio/"):
                return "audio"
            if mime == "application/pdf":
                return "pdf"
    except Exception:
        pass

    return "unknown"


def process_file_urls(file_urls: list[str]) -> dict:
    """
    Process a list of file URLs into LLM-compatible content.

    Returns:
        {
            "image_blocks": [{"type": "image_url", "image_url": {"url": ...}}],
            "text_context": "Extracted text from PDFs/docs/audio transcriptions",
        }
    """
    image_blocks = []
    text_parts = []

    for url in file_urls:
        if not isinstance(url, str) or not url.strip():
            continue

        url = relink_saved_urls(url.strip())
        file_type = classify_url(url)

        if file_type == "image":
            image_blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": url},
                }
            )

        elif file_type == "audio":
            # For audio: note in context that audio URL is available
            # Full transcription would require a speech-to-text service
            text_parts.append(f"[Audio file: {url}]")
            # Try to describe the audio reference
            text_parts.append(
                "Note: An audio file was provided. If the evaluation requires "
                "listening to the audio, the audio content should be transcribed "
                "or described before evaluation."
            )

        elif file_type == "pdf":
            # Try to extract text from PDF
            pdf_text = _extract_pdf_text(url)
            if pdf_text:
                text_parts.append(f"[Content from PDF: {url}]\n{pdf_text}")
            else:
                text_parts.append(f"[PDF file: {url} — could not extract text]")

        elif file_type == "document":
            doc_text = _fetch_text_content(url)
            if doc_text:
                text_parts.append(f"[Content from document: {url}]\n{doc_text}")
            else:
                text_parts.append(f"[Document file: {url}]")

        else:
            # Unknown type — include as reference
            text_parts.append(f"[File: {url}]")

    return {
        "image_blocks": image_blocks,
        "text_context": "\n\n".join(text_parts) if text_parts else "",
    }


def _extract_pdf_text(url: str, max_chars: int = 10000) -> Optional[str]:
    """Extract text from a PDF URL (SSRF-guarded, size-capped)."""
    try:
        import io

        response = safe_fetch(
            url,
            method="GET",
            timeout=15,
            total_timeout=15,
            max_bytes=_MAX_FILE_FETCH_BYTES,
        )
        response.raise_for_status()
        pdf_bytes = response.content

        # Try PyPDF2/pypdf
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(pdf_bytes))
            text = ""
            for page in reader.pages[:20]:  # Max 20 pages
                text += page.extract_text() + "\n"
                if len(text) > max_chars:
                    break
            return text[:max_chars] if text.strip() else None
        except ImportError:
            pass

        # Fallback: try pdfminer
        try:
            from pdfminer.high_level import extract_text as pdfminer_extract

            text = pdfminer_extract(io.BytesIO(pdf_bytes), maxpages=20)
            return text[:max_chars] if text.strip() else None
        except ImportError:
            pass

        logger.warning("pdf_extraction_no_library", url=redact_media_url(url))
        return None

    except Exception as e:
        logger.warning(
            "pdf_extraction_failed",
            url=redact_media_url(url),
            error=redact_media_error(e, raw_url=url),
        )
        return None


def _fetch_text_content(url: str, max_chars: int = 10000) -> Optional[str]:
    """Fetch plain text content from an HTTP(S) URL (SSRF-guarded, size-capped)."""
    try:
        response = safe_fetch(
            url,
            method="GET",
            timeout=15,
            total_timeout=15,
            max_bytes=_MAX_FILE_FETCH_BYTES,
        )
        response.raise_for_status()
        content = response.content.decode("utf-8", errors="ignore")
        return content[:max_chars] if content.strip() else None
    except Exception as e:
        logger.warning(
            "text_fetch_failed",
            url=redact_media_url(url),
            error=redact_media_error(e, raw_url=url),
        )
        return None
