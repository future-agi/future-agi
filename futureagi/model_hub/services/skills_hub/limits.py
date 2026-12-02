"""Skills v1 bounds shared by checks, packaging and persistence services."""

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
LABEL_RE = r"^[a-z0-9][a-z0-9-]{0,39}$"
RESERVED_LABELS = {"latest"}
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_TAGS = 20
MAX_LABELS = 20
MAX_FILES = 200
MAX_PATH = 255
MAX_PATH_SEGMENTS = 8
MAX_FILE_BYTES = 512 * 1024
MAX_VERSION_BYTES = 2 * 1024 * 1024
MAX_FRONTMATTER_BYTES = 16 * 1024
MAX_NOTE = 2000
MAX_ZIP_BYTES = 10 * 1024 * 1024
MAX_ZIP_ENTRIES = 1000
MAX_UNZIPPED_BYTES = 20 * 1024 * 1024
# Bound transport framing/fields too, not just decoded file payloads.
MAX_MULTIPART_BYTES = MAX_UNZIPPED_BYTES + 1024 * 1024
MAX_UPLOAD_FILES = MAX_ZIP_ENTRIES
MAX_ZIP_RATIO = 100
MAX_IMPORT_SKILLS = 50
MAX_LOOSE_FILES = 200
MAX_DOWNLOAD_SKILLS = 50
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
DEFAULT_CHUNK_BYTES = 32768
MAX_CHUNK_BYTES = 49152
MCP_CHUNK_BYTES = 24000
