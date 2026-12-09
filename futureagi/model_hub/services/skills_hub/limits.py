"""Skills v1 bounds shared by checks, packaging and persistence services.

The operator-tunable bounds come from the SKILLS_MAX_* settings, which
tfc/settings/settings.py validates at load; they are fixed for the process.
Writes and imports check the configured bounds. Reads of stored skills check
the STORED_MAX_* bounds, the larger of each configured bound and its default,
so lowering a setting does not hide skills stored under the defaults.
"""

import unicodedata

from django.conf import settings

_KIB = 1024
_MIB = 1024 * 1024
# The setting each tunable bound reads, and its default.
_SETTINGS = {
    "SKILLS_MAX_FILES": 200,
    "SKILLS_MAX_FILE_BYTES": 512 * _KIB,
    "SKILLS_MAX_VERSION_BYTES": 2 * _MIB,
    "SKILLS_MAX_ZIP_BYTES": 10 * _MIB,
    "SKILLS_MAX_IMPORT_SKILLS": 50,
    "SKILLS_MAX_TAGS": 20,
}


def derive(source: object) -> dict[str, int]:
    """The tunable bounds read from ``source`` and the bounds derived from them."""
    value = {
        name: getattr(source, name, default) for name, default in _SETTINGS.items()
    }
    unzipped = 2 * value["SKILLS_MAX_ZIP_BYTES"]

    def stored(name: str) -> int:
        return int(max(value[name], _SETTINGS[name]))

    return {
        "MAX_TAGS": value["SKILLS_MAX_TAGS"],
        "MAX_FILES": value["SKILLS_MAX_FILES"],
        "MAX_FILE_BYTES": value["SKILLS_MAX_FILE_BYTES"],
        "MAX_VERSION_BYTES": value["SKILLS_MAX_VERSION_BYTES"],
        "MAX_ZIP_BYTES": value["SKILLS_MAX_ZIP_BYTES"],
        "MAX_UNZIPPED_BYTES": unzipped,
        # Bound transport framing/fields too, not just decoded file payloads.
        "MAX_MULTIPART_BYTES": unzipped + _MIB,
        "MAX_IMPORT_SKILLS": value["SKILLS_MAX_IMPORT_SKILLS"],
        "MAX_LOOSE_FILES": value["SKILLS_MAX_FILES"],
        "STORED_MAX_FILES": stored("SKILLS_MAX_FILES"),
        "STORED_MAX_FILE_BYTES": stored("SKILLS_MAX_FILE_BYTES"),
        "STORED_MAX_VERSION_BYTES": stored("SKILLS_MAX_VERSION_BYTES"),
    }


def format_bytes(size: int) -> str:
    """``size`` as messages state it: "512 KiB", "2 MiB", else "1,500 bytes"."""
    for unit, scale in (("MiB", _MIB), ("KiB", _KIB)):
        if size >= scale and size % scale == 0:
            return f"{size // scale:,} {unit}"
    return f"{size:,} bytes"


_configured = derive(settings)

NAME_RE = r"^[a-z0-9]+(-[a-z0-9]+)*$"
TAG_RE = r"^[a-z0-9][a-z0-9._-]{0,39}$"
# Dots separate up to four nested keys. A segment that int() parses (such as 1,
# -1 or 1_0) is rejected because Django's Postgres KeyTransform reads such a key
# name as an array index.
FRONTMATTER_KEY_RE = (
    r"^(?!-?[0-9]+(?:_[0-9]+)*(?:\.|$))[A-Za-z0-9_-]{1,64}"
    r"(?:\.(?!-?[0-9]+(?:_[0-9]+)*(?:\.|$))[A-Za-z0-9_-]{1,64}){0,3}$"
)
MAX_FRONTMATTER_KEY = 128
MAX_FRONTMATTER_VALUE = 200
MAX_FRONTMATTER_TERMS = 5
MIN_CONTENT_QUERY = 3
MAX_CONTENT_QUERY = 128
MAX_CONTENT_HEADS = 1000
MAX_CONTENT_FILES = 2048
MAX_CONTENT_BYTES = 16 * _MIB
MAX_CONTENT_SNIPPET = 160
LABEL_RE = r"^[a-z0-9][a-z0-9-]{0,39}$"
RESERVED_LABELS = {"latest"}
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_TAGS = _configured["MAX_TAGS"]
MAX_LABELS = 20
MAX_FILES = _configured["MAX_FILES"]
MAX_PATH = 255
MAX_PATH_SEGMENTS = 8
MAX_FILE_BYTES = _configured["MAX_FILE_BYTES"]
MAX_VERSION_BYTES = _configured["MAX_VERSION_BYTES"]
MAX_FRONTMATTER_BYTES = 16 * 1024
MAX_NOTE = 2000
MAX_ZIP_BYTES = _configured["MAX_ZIP_BYTES"]
MAX_ZIP_ENTRIES = 1000
MAX_UNZIPPED_BYTES = _configured["MAX_UNZIPPED_BYTES"]
MAX_MULTIPART_BYTES = _configured["MAX_MULTIPART_BYTES"]
MAX_UPLOAD_FILES = MAX_ZIP_ENTRIES
MAX_ZIP_RATIO = 100
MAX_IMPORT_SKILLS = _configured["MAX_IMPORT_SKILLS"]
MAX_LOOSE_FILES = _configured["MAX_LOOSE_FILES"]
STORED_MAX_FILES = _configured["STORED_MAX_FILES"]
STORED_MAX_FILE_BYTES = _configured["STORED_MAX_FILE_BYTES"]
STORED_MAX_VERSION_BYTES = _configured["STORED_MAX_VERSION_BYTES"]
# Fixed, not tunable: one download holds every file in memory at once, and 100
# MiB is 50 skills at the default 2 MiB version bound.
MAX_DOWNLOAD_SKILLS = 50
MAX_DOWNLOAD_BYTES = 100 * _MIB
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
DEFAULT_CHUNK_BYTES = 32768
MAX_CHUNK_BYTES = 49152
MCP_CHUNK_BYTES = 24000


def clean_content_query(text: str) -> str:
    if not isinstance(text, str) or any(unicodedata.category(c) == "Cc" for c in text):
        raise ValueError("Enter text without control characters.")
    text = text.strip()
    if not MIN_CONTENT_QUERY <= len(text) <= MAX_CONTENT_QUERY:
        raise ValueError(f"Enter {MIN_CONTENT_QUERY}–{MAX_CONTENT_QUERY} characters.")
    return text
