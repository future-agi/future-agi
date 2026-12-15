import base64
import traceback
from urllib.parse import urlparse

from tfc.utils.error_codes import get_error_message
from tfc.utils.ssrf_guard import safe_fetch


# Function to check if URL is valid
def is_valid_url(url):
    # SSRF-guarded reachability check — safe_fetch resolves + pins IP, blocks
    # private/link-local hosts (including 169.254.169.254 cloud metadata),
    # and re-validates each redirect hop.
    try:
        response = safe_fetch(url, method="HEAD", timeout=5)
        return response.status_code == 200
    except ValueError:
        return False


# Function to download image from URL
def download_image_from_url(url):
    response = safe_fetch(url, method="GET", timeout=30)
    return response.content


# Main function to handle URL or Base64 input
def check_image(img_base64_str, size_limit=5 * 1024 * 1024):
    # Check if the input is a URL
    parsed_url = urlparse(img_base64_str)
    if parsed_url.scheme in ("http", "https"):
        # Check if URL is valid and download image
        if is_valid_url(img_base64_str):
            img_bytes = download_image_from_url(img_base64_str)
        else:
            raise ValueError(get_error_message("INVALID_URL"))
    else:
        # Supported image formats in base64
        supported_formats = {
            "jpeg": "image/jpeg",
            "jpg": "image/jpeg",
            "png": "image/png",
            "gif": "image/gif",
        }

        # Check if input is a Base64 image with a data URI scheme
        if img_base64_str.startswith("data:"):
            format_detected = img_base64_str.split(";")[0].split("/")[1]

            # Ensure format is supported
            if format_detected in supported_formats:
                img_base64_str = img_base64_str.split(",")[1]  # Remove data URI header
            else:
                raise ValueError(
                    get_error_message(f"UNSUPPORTED_IMAGE_FORMAT: {format_detected}")
                )

        # Try to decode the base64 string into bytes
        try:
            img_bytes = base64.b64decode(img_base64_str)
        except Exception:
            traceback.print_exc()
            raise ValueError(get_error_message("INVALID_BASE64_IMAGE"))  # noqa: B904

    # Check if the image size exceeds the limit
    if len(img_bytes) > size_limit:
        raise ValueError(
            f"Image size exceeds 5MB limit: {len(img_bytes) / (1024 * 1024):.2f} MB"
        )

    return True
