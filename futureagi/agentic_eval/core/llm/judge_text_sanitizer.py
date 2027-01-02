"""Single choke-point sanitizer for judge text paths.

Withholds own-storage URLs (S3, GCS, configured MinIO/S3-compatible endpoints)
and non-HTTP URI references (e.g. ``s3://``, ``gs://``, ``file://``, ``ftp://``,
``data:...``) from all judge message text before dispatch to any model backend.

Wired into every judge completion boundary:
- ``agentic_eval.core.llm.llm.LLM`` (``_prepare_completion_payload``,
  ``_try_gateway_completion``, ``_try_gateway_completion_async`` — covers Protect,
  Protect Flash, and direct/gateway evaluator calls)
- ``ee.evals.llm.agent_evaluator.context.client.EvalLLMClient.stream_completion``
  (covers AgentEvaluator, serialized ``few_shots``, ground truth, and list inputs)
- ``agentic_eval.core_evals.llm_services.openai_api.OpenAiService`` and
  ``agentic_eval.core_evals.llm_services.litellm_api.LitellmService``
  (covers retrieval/groundedness and ``LlmEvaluator`` paths)
"""

from __future__ import annotations

import contextlib
import hmac
import os
import re
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import urlparse

WITHHELD_REFERENCE_PLACEHOLDER = "[withheld-reference]"

# Matches any URI with a scheme and authority/path separator (e.g. s3://, gs://,
# file://, ftp://, http://, https://).
_SCHEME_URI_RE = re.compile(r"""(?i)\b([a-z][a-z0-9+.-]{1,31})://[^\s<>"'`)\]}]+""")

# Matches single-slash file:/... references without double slashes.
_FILE_SINGLE_SLASH_RE = re.compile(r"""(?i)\bfile:/[^\s<>"'`)\]}]+""")

# Inline data:<mime>,... URIs embedded in text: a run of their signs, and in it the
# beginning of one. In one pattern the parameters between the two could be split in
# any way, and a text of 200 characters with ";a;a;a" kept a worker busy for ever.
_DATA_URI_RUN_RE = re.compile(r"""[^\s<>"'`)\]}]+""")
_DATA_URI_START_RE = re.compile(
    r"\bdata:[a-z0-9.+-]+/[a-z0-9.+-]+(?=,|;[^,])", re.IGNORECASE
)

# The content of a file, encoded from its first to its last character. No address can
# be read in it: base64 has no dot and no colon.
_ENCODED_FILE_RE = re.compile(
    r"\s*data:[\w.+-]+/[\w.+-]+(?:;[\w.+-]+=[\w.+-]+)*;base64,[A-Za-z0-9+/=_\s-]+",
    re.IGNORECASE,
)

_TRAILING_PUNCTUATION = ".,;:!?"

# What opens the place a link leads to: a name and password in front of the host, and
# the values of these parameters, in the query, behind "#" or in a link inside of it.
_LINK_RE = re.compile(r"""(?i)\b[a-z][a-z0-9+.-]{1,31}:(?:\\*/){2}[^\s<>"`]+""")
# Chinese and Japanese texts set no blank behind a link: these signs end it as well. The
# Kelvin sign (U+212A) is left out, as it would be every "K" where case does not count.
_WIDE = r"\u00a0-\u00bf\u0300-\u2129\u212b-\U0010ffff"
_LINK_LOGIN_RE = re.compile(rf"""(:(?:\\*/){{2}})([^\s/\\?#,;|)\]}}'"{_WIDE}]+)(?=@)""")
_ENCODED_LINK_LOGIN_RE = re.compile(
    r"""(?i)(%3a%2f%2f)((?:(?!%2f|%3f|%23|%40)[^\s/?#&|)\]}'"])+)(?=%40)"""
)
# One parameter of a link: what stands before it, its name, "=" and its value. In the
# second form it stands in a link inside of the link, encoded once or more often.
_LINK_PARAMETER_RE = re.compile(
    r"""(?i)([?&;#]|(?<!\\)\\+u0026)([\w.~$-]{1,60})(=|\\+u003d)"""
    rf"""([^&;#,\s\\)\]}}'"<>`|{_WIDE}]+)"""
)
_ENCODED_PARAMETER_RE = re.compile(
    r"""(?i)(%(?:25){0,3}(?:3f|26|23))([\w.~$-]{1,60})(%(?:25){0,3}3d|=)"""
    rf"""((?:(?!%(?:25){{0,3}}(?:26|23))[^&;#,\s\\)\]}}'"<>`|{_WIDE}])+)"""
)
# Names of secrets, without the signs between their words. The first may stand at the
# end of a longer name: "x-amz-signature", "client_secret", "oauth_token".
_SECRET_ENDINGS = (
    "signature token secret password passwd passcode passphrase credential credentials "
    "apikey secretkey privatekey accesskey authkey signingkey subscriptionkey "
    "sharedkey masterkey accesskeyid"
).split()
_SECRET_NAMES = frozenset(
    "sig jwt pass pwd authorization bearer tokenv2 googleaccessid tempauth rlkey "
    "resourcekey zak hdnts hdnea hdntl oobcode tokenhash xvercelprotectionbypass".split()
)
# These are names of ordinary parameters too ("?key=blue", "?auth=required"), so what
# they hold must look like a secret.
_SECRET_IF_RANDOM = frozenset(
    "auth sign code hmac ticket otp sid session sessionid verify verification invite oh "
    "tk nonce cookie appid".split()
)
# These tokens turn a page and open nothing.
_PAGE_TOKEN_RE = re.compile(
    r"(?:page|next|prev|previous|continuation|pagination|sync|cursor|max|num|total)"
)
_COIN_RE = re.compile(r"(?:in|input|out|output|from|to|base|quote|buy|sell|pay)token")
# What is a secret by its own form, whatever its parameter is called: Slack, GitHub,
# GitLab, OpenAI, Google, Stripe, Shopify, SendGrid, AWS, Hugging Face, npm, and a JWT.
_SECRET_FORM_RE = re.compile(
    r"xox[a-z]-|gh[pousr]_\w{20}|github_pat_|glpat-|sk-(?=[\w-]*[0-9A-Z])[\w-]{16}"
    r"|[srp]k_(?:live|test)_|AIza[\w-]{20}|ya29\.|shp(?:at|ca|pa|ss)_|SG\.[\w-]{16}|A[KS]IA[0-9A-Z]{12}"
    r"|hf_\w{20}|npm_\w{20}|eyJ[\w-]{8,}\.[\w-]+"
)
# "refunds", "API", "2027", "iso27001", "1password"
_WORD_RE = re.compile(r"\d{0,6}(?:[A-Za-z][a-z]*|[A-Z]+)\d{0,6}|\d+")
_UUID_RE = re.compile(r"(?i)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# No secret, but the place for one: "${getToken()}", "{api_key}", "YOUR_API_KEY".
_PLACEHOLDER_RE = re.compile(
    r"(?i)\$[a-z_{(]|\{|%\(|%7b|x{3,}$|\*+$|\.{3}$"
    r"|(?:[a-z]{1,20}[-_]){1,6}(?:token|key|secret|password|here)$"
)
# Addresses that are the secret: who has one can write into the channel.
_SECRET_PATH_RE = re.compile(
    r"""(?i)(hooks\.slack(?:-gov)?\.com\\*/(?:services|workflows|triggers)(?:\\*/\w+){2}\\*/"""
    r"""|discord(?:app)?\.com\\*/api\\*/(?:v\d+\\*/)?webhooks\\*/\d+\\*/"""
    r"""|api\.telegram\.org\\*/(?:file\\*/)?bot\d+(?::|%3a)"""
    r"""|\.webhook\.office\.com\\*/webhookb2\\*/"""
    r"""|hooks\.zapier\.com\\*/hooks\\*/catch\\*/\d+\\*/"""
    r"""|join\.slack\.com\\*/t\\*/[\w-]+\\*/shared_invite\\*/"""
    r"""|calendar\.google\.com\\*/calendar\\*/ical\\*/[^\s/\\]+\\*/private-"""
    r"""|\.(?:infura\.io\\*/v3|g\.alchemy\.com\\*/v2)\\*/)"""
    rf"""([^\s?#/,\\)\]}}'"<>`|{_WIDE}]+)"""
)
# A link that lets in who opens it: ".../reset-password/4f9d...".
_ENTRY_PATH_RE = re.compile(
    r"""(?i)(/(?:reset|password|recover|magic|verify|invit|confirm|activat)"""
    r"""[\w-]{0,30}\\*/)([\w.~-]{16,})"""
)
# An address that somebody wrote without "https://", or its path alone.
_BARE_LINK_RE = re.compile(
    r"""(?i)(?:^|[^\w@./-])(?:[a-z0-9-]{1,63}\.){1,8}[a-z]{2,24}(?::\d{1,5})?\\*/"""
)
_RUN_RE = re.compile(r"""[^\s<>"`]+""")
_HIDDEN_VALUE = "hidden-by-platform-"


def _looks_random(value: str) -> bool:
    """Whether ``value`` can be a key: long, and not words with signs between them."""
    if _UUID_RE.fullmatch(value):
        return True
    return len(value) >= 16 and not all(
        not part or _WORD_RE.fullmatch(part)
        for part in re.split(r"[-_+.~,:/]|%20|%2B|%2C", value)
    )


def _is_secret(name: str, value: str) -> bool:
    if value.lower() in ("true", "false", "yes", "no") or _PLACEHOLDER_RE.match(value):
        return False
    if _SECRET_FORM_RE.match(value):
        return True
    name = re.sub(r"[-_.~$]", "", name.lower())
    # "?pass=12&fail=3", "?outputToken=USDC"
    if (name == "pass" and value.isdigit()) or (
        value.isalpha() and len(value) <= 10 and _COIN_RE.fullmatch(name)
    ):
        return False
    if name in _SECRET_NAMES or name.endswith(tuple(_SECRET_ENDINGS)):
        return not (name.endswith("token") and _PAGE_TOKEN_RE.match(name))
    return (name in _SECRET_IF_RANDOM or name.endswith("key")) and _looks_random(value)


def _hidden(before: str, value: str) -> str:
    """``before``, and words in place of its secret. Two values give different words, as
    a judge may have to say whether two links are the same."""
    # "**https://a.com/?token=b**" is bold.
    secret = value.rstrip("*_")
    if not secret or secret.startswith(_HIDDEN_VALUE):
        return before + value
    salt = os.getenv("SECRET_KEY", "").encode()
    mark = hmac.new(salt, secret.encode("utf-8", "surrogatepass"), "sha256")
    return f"{before}{_HIDDEN_VALUE}{mark.hexdigest()[:6]}{value[len(secret) :]}"


def _hide_parameters(link: str) -> str:
    def without(match: re.Match[str]) -> str:
        sign, name, equals, value = match.groups()
        if not _is_secret(name, value.rstrip("*_")):
            return match[0]
        return _hidden(f"{sign}{name}{equals}", value)

    def entry(match: re.Match[str]) -> str:
        value = match[2].rstrip(_TRAILING_PUNCTUATION)
        # A file under such a name is none: ".../verify/tokenV2Handler.test.ts".
        if re.search(r"\.[a-z]{1,5}$", value) or not _looks_random(value):
            return match[0]
        return _hidden(match[1], value) + match[2][len(value) :]

    link = _ENTRY_PATH_RE.sub(entry, link)
    # "?sig=ab,https://..." is the next link, and the point ends the sentence.
    parts = re.split(r"(?i)(,(?=https?:))", link)
    for number in range(0, len(parts), 2):
        part, end = _split_trailing_punctuation(parts[number])
        part = _LINK_PARAMETER_RE.sub(without, part)
        parts[number] = _ENCODED_PARAMETER_RE.sub(without, part) + end
    return "".join(parts)


def hide_link_credentials(text: str) -> str:
    """``text`` without what opens the links in it. A judge can judge a link without
    its signature, and the signature opens a private file for who reads it. The rest of
    the link, and every text without such a link, stays as it is."""

    def login(match: re.Match[str]) -> str:
        return _hidden(match[1], match[2])

    def in_link(match: re.Match[str]) -> str:
        link = match[0]
        if "@" in link:
            link = _LINK_LOGIN_RE.sub(login, link)
        if "%40" in link:
            link = _ENCODED_LINK_LOGIN_RE.sub(login, link)
        return _hide_parameters(link)

    def in_run(match: re.Match[str]) -> str:
        run = match[0]
        before, mark, _ = run.partition("?")
        if not mark or _LINK_RE.search(run):
            return run
        is_link = re.search(r"(?:^|[(\[=])\\*/", before) or _BARE_LINK_RE.search(before)
        return _hide_parameters(run) if is_link else run

    text = _LINK_RE.sub(in_link, text)
    if "?" in text:
        text = _RUN_RE.sub(in_run, text)
    return _SECRET_PATH_RE.sub(login, text)


def _configured_own_buckets() -> tuple[str, ...]:
    """Return deduplicated configured own-storage bucket names."""
    candidates: list[str] = []
    with contextlib.suppress(Exception):
        from tfc.settings.settings import UPLOAD_BUCKET_NAME

        if UPLOAD_BUCKET_NAME:
            candidates.append(str(UPLOAD_BUCKET_NAME).strip())
    for env_name in ("UPLOAD_BUCKET_NAME", "S3_BUCKET_NAME"):
        val = os.getenv(env_name, "").strip()
        if val:
            candidates.append(val)
    return tuple(dict.fromkeys(b for b in candidates if b))


def _strip_glued_own_bucket_hosts(text: str, buckets: tuple[str, ...]) -> str:
    r"""Withhold bare or dot/escape-glued own-bucket S3/GCS host spellings.

    Passes over only a hyphen or alphanumeric character immediately preceding
    the bucket name when not preceded by a backslash (so distinct bucket names
    like ``other-bucket.s3...`` are left untouched, while ``Listen.<bucket>.s3...``
    and ``\x<bucket>.s3...`` are withheld).
    """
    if not buckets:
        return text
    escaped_buckets = "|".join(re.escape(b) for b in buckets)
    s3_re = re.compile(
        rf"""(?i)(?:(?<![A-Za-z0-9-])|(?<=\\[A-Za-z0-9]))(?:{escaped_buckets})\.s3(?:\.[a-z0-9-]+)?\.amazonaws\.com(?:/[^\s<>"'`)\]}}]*)?"""
    )
    gcs_re = re.compile(
        rf"""(?i)(?:(?<![A-Za-z0-9-])|(?<=\\[A-Za-z0-9]))storage\.googleapis\.com/(?:{escaped_buckets})(?:/[^\s<>"'`)\]}}]*)?"""
    )

    def _replace_bare(match: re.Match[str]) -> str:
        raw = match.group(0)
        core, suffix = _split_trailing_punctuation(raw)
        if not core:
            return raw
        return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"

    result = s3_re.sub(_replace_bare, text)
    result = gcs_re.sub(_replace_bare, result)
    return result


def is_withheld_judge_media_reference(
    url: Any,
    *,
    own_storage_predicate: Callable[[str], bool] | None = None,
) -> bool:
    """Return True if *url* is own-storage or non-HTTP(S) and must be withheld."""
    if not isinstance(url, str):
        return False
    trimmed = url.strip()
    if not trimmed:
        return False
    try:
        scheme = urlparse(trimmed).scheme.lower()
    except ValueError:
        # "https://a.test：" ends in a sign that no host can hold. It leads nowhere.
        return False
    if scheme and scheme not in ("http", "https"):
        return True
    predicate = own_storage_predicate or _default_own_storage_predicate()
    if scheme in ("http", "https"):
        return bool(predicate(trimmed))
    buckets = _configured_own_buckets()
    if buckets and _strip_glued_own_bucket_hosts(trimmed, buckets) != trimmed:
        return True
    return False


def _default_own_storage_predicate() -> Callable[[str], bool]:
    """Return a predicate matching configured own-storage HTTP(S) URLs."""
    with contextlib.suppress(Exception):
        from tfc.settings.settings import UPLOAD_BUCKET_NAME
        from tfc.utils.storage import is_own_storage_url

        buckets = tuple(
            b
            for b in (
                UPLOAD_BUCKET_NAME,
                os.getenv("UPLOAD_BUCKET_NAME", ""),
                os.getenv("S3_BUCKET_NAME", ""),
            )
            if b
        )
        # Deduplicate while preserving order.
        unique_buckets = tuple(dict.fromkeys(buckets))
        if unique_buckets:
            return lambda url: any(
                is_own_storage_url(url, bucket) for bucket in unique_buckets
            )

    # Standalone fallback when Django settings are not configured: still check
    # env-configured bucket and MinIO/S3 endpoint shapes.
    env_buckets = tuple(
        dict.fromkeys(
            b.lower()
            for b in (
                os.getenv("UPLOAD_BUCKET_NAME", ""),
                os.getenv("S3_BUCKET_NAME", ""),
            )
            if b
        )
    )
    env_hosts = set()
    for env_name in ("MINIO_URL", "S3_ENDPOINT_URL", "S3_ENDPOINT"):
        raw = os.getenv(env_name, "").strip()
        if not raw:
            continue
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        if parsed.hostname:
            env_hosts.add(parsed.hostname.lower())

    def _fallback_predicate(url: str) -> bool:
        if not env_buckets:
            return False
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        for bucket in env_buckets:
            bucket_path = f"/{bucket}"
            if host == f"{bucket}.s3.amazonaws.com" or (
                host.startswith(f"{bucket}.s3.") and host.endswith(".amazonaws.com")
            ):
                return True
            if host == "storage.googleapis.com" and (
                path == bucket_path or path.startswith(f"{bucket_path}/")
            ):
                return True
            if host in env_hosts and (
                path == bucket_path or path.startswith(f"{bucket_path}/")
            ):
                return True
        return False

    return _fallback_predicate


def whole_characters(text: str) -> str:
    """``text`` with U+FFFD for half an emoji, as a server leaves it that cuts texts at
    a fixed length. It cannot be written as UTF-8, so no request could hold it."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # Two halves side by side are one character again.
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


def _withhold_data_uris(text: str) -> str:
    """``text`` without its data URIs, in one pass."""

    def in_run(match: re.Match[str]) -> str:
        run = match[0]
        start = _DATA_URI_START_RE.search(run) if "," in run else None
        # Its data stand behind the first comma.
        if start is None or not 0 < run.find(",", start.end()) < len(run) - 1:
            return run
        return (
            f"{run[: start.start()]}{WITHHELD_REFERENCE_PLACEHOLDER}"
            f"{_split_trailing_punctuation(run)[1]}"
        )

    if "data:" not in text.lower():
        return text
    return _DATA_URI_RUN_RE.sub(in_run, text)


def _split_trailing_punctuation(token: str) -> tuple[str, str]:
    core = token.rstrip(_TRAILING_PUNCTUATION)
    return core, token[len(core) :]


def withhold_judge_text_references(
    text: str,
    *,
    own_storage_predicate: Callable[[str], bool] | None = None,
    say_what: bool = False,
) -> str:
    """Withhold own-storage and non-HTTP references from a judge text string.

    ``say_what``: an address such as ``s3://`` or ``myapp://`` gives way to words that
    say so. The bare placeholder reads as if the judged agent had written it.
    """
    if not isinstance(text, str) or not text:
        return text
    text = whole_characters(text)

    predicate = own_storage_predicate or _default_own_storage_predicate()

    def _replace_scheme_uri(match: re.Match[str]) -> str:
        raw = match.group(0)
        scheme = match.group(1).lower()
        core, suffix = _split_trailing_punctuation(raw)
        if not core:
            return raw
        if scheme not in ("http", "https"):
            if say_what and scheme != "file":
                return f"[{scheme}:// address, hidden from you by the platform]{suffix}"
            return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"
        if predicate(core):
            return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"
        return raw

    def _replace_non_http_token(match: re.Match[str]) -> str:
        raw = match.group(0)
        core, suffix = _split_trailing_punctuation(raw)
        if not core:
            return raw
        return f"{WITHHELD_REFERENCE_PLACEHOLDER}{suffix}"

    result = _SCHEME_URI_RE.sub(_replace_scheme_uri, text)
    result = _FILE_SINGLE_SLASH_RE.sub(_replace_non_http_token, result)
    result = _withhold_data_uris(result)
    if own_storage_predicate is None:
        result = _strip_glued_own_bucket_hosts(result, _configured_own_buckets())
    return hide_link_credentials(result)


def _sanitize_file(file: dict[str, Any], clean: Callable[[str], str]) -> dict[str, Any]:
    """A PDF reaches the judge as an encoded data URI in ``file_data``. That is the
    document itself, not a reference, so it stays. A ``file_id`` can be a link by which
    the document is fetched: it goes whole or not at all. A name or a data URI in plain
    text can point into our own storage and is treated like any other text."""

    def cleaned(key: str, value: Any) -> Any:
        if not isinstance(value, str):
            return _sanitize_content_value(value, clean)
        if key == "file_data" and _ENCODED_FILE_RE.fullmatch(value):
            return value
        text = clean(value)
        if key == "file_id" and text == hide_link_credentials(value):
            return value
        return text

    return {key: cleaned(key, value) for key, value in file.items()}


def _sanitize_content_value(value: Any, clean: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return [_sanitize_content_value(item, clean) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_content_value(item, clean) for item in value)
    if isinstance(value, dict):
        # Preserve structured multimodal image/audio/media blocks without
        # corrupting base64 data URIs; sanitize all text fields.
        block_type = value.get("type")
        if block_type == "text" and isinstance(value.get("text"), str):
            return {**value, "text": clean(value["text"])}
        if block_type in ("image_url", "image", "input_audio", "video_url"):
            return dict(value)
        if block_type == "file" and isinstance(value.get("file"), dict):
            return {**value, "file": _sanitize_file(value["file"], clean)}
        return {key: _sanitize_content_value(val, clean) for key, val in value.items()}
    return value


def sanitize_judge_messages(
    messages: Any,
    *,
    own_storage_predicate: Callable[[str], bool] | None = None,
    say_what: bool = False,
) -> Any:
    """Return a sanitized copy of a judge messages list without mutating input."""
    predicate = own_storage_predicate or _default_own_storage_predicate()
    return _clean_messages(
        messages,
        partial(
            withhold_judge_text_references,
            own_storage_predicate=predicate,
            say_what=say_what,
        ),
    )


def hide_credentials_in_messages(messages: Any) -> Any:
    """A copy of ``messages`` whose links open nothing. The rest stays."""
    return _clean_messages(messages, hide_link_credentials)


def _clean_messages(messages: Any, clean: Callable[[str], str]) -> Any:
    if not isinstance(messages, list):
        return messages
    sanitized: list[Any] = []
    for message in messages:
        if not isinstance(message, dict):
            sanitized.append(_sanitize_content_value(message, clean))
            continue
        updated = dict(message)
        if "content" in updated:
            updated["content"] = _sanitize_content_value(updated["content"], clean)
        sanitized.append(updated)
    return sanitized
