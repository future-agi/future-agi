"""The links to files in the inputs of a judge, and which of them it was sent.

A link is only an address. A judge that is not told so describes the picture behind it,
and one that is told of a picture it does have is sent away from its evidence.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Iterator
from typing import Any, NamedTuple
from urllib.parse import quote, unquote

from agentic_eval.core.llm.judge_text_sanitizer import (
    is_withheld_judge_media_reference,
)

_LINK = re.compile(r"https?://[^\s\"'<>()\[\]{}|\\]+", re.IGNORECASE)
# A file behind a link, by the end of its address.
_LINKED_FILE_ENDS = tuple(
    ".png .jpg .jpeg .gif .webp .bmp .svg .tif .tiff .heic .avif "
    ".mp4 .m4v .mov .avi .webm .mkv .mpg .mpeg "
    ".mp3 .wav .m4a .ogg .flac .aac .wma .pdf".split()
)


# Documents that no judge can read. They count where they are given as a value.
_LINKED_DOCUMENT_ENDS = tuple(
    ".doc .docx .xls .xlsx .ppt .pptx .odt .rtf .csv .txt".split()
)


_FILE_ENDS = _LINKED_FILE_ENDS + _LINKED_DOCUMENT_ENDS + (".json", ".xml", ".md")


def names_a_file(value: str) -> bool:
    """Whether ``value`` ends like a file, in front of a query or as a whole: "call
    12.mp3?sig=1", "Invoice #12.pdf". "https://point.md" is a site, and a link with
    sentences behind it is a text, also when that ends in "config.json"."""
    if len(value.split()) > 5 and re.search(r"[.?!]\s", value):
        return False
    value = re.sub(r"^https?://[^/?#\s]*", "", value.strip().lower())
    if value.endswith(_FILE_ENDS):
        return True
    # No query holds a blank: "https://a.com/b.png? Is it red" is a text.
    cuts = (value.partition("?"), value.rpartition("?"), value.partition("#"))
    return any(
        name.endswith(_FILE_ENDS) and len(rest.split()) < 2 and rest[:1] != " "
        for name, _, rest in cuts
    )


def _links_as_words(value: str) -> list[bool]:
    """For each word of ``value``, whether a link begins with it."""
    return [_LINK_START.match(word) is not None for word in value.split()]


def is_link_to_a_file(value: str) -> bool:
    """Whether ``value``, which begins with a link, is that link and nothing else. The
    name of a file can hold blanks: "https://a.com/calls/call 12.mp3" is a recording,
    "https://a.com/x is our site." is a text."""
    links = _links_as_words(value)
    return (
        bool(links)
        and links[0]
        and (all(links) or (sum(links) == 1 and names_a_file(value)))
    )


def _written_out(link: str) -> str:
    """``link`` without the signs at which a link in a text ends: a blank, bracket or
    apostrophe in the name of a file becomes "%20", as a browser sends it."""
    safe = "/:?&=%+,;@!$*~-._"
    if not names_a_file(link.split("#")[0]) and names_a_file(link):
        return quote(link, safe=safe)  # "Invoice #12.pdf"
    return quote(link, safe=f"{safe}#")


# The ends of links to what a judge can be sent. A "?" can follow.
IMAGE_ENDS = re.compile(r"\.(?:png|jpe?g|gif|webp|svg)(?=\?|$)", re.IGNORECASE)
AUDIO_ENDS = re.compile(r"\.(?:mp3|wav|m4a|flac|ogg|aac|wma)(?=\?|$)", re.IGNORECASE)
PDF_ENDS = re.compile(r"\.pdf(?=\?|$)", re.IGNORECASE)
_LINK_START = re.compile(r"https?://", re.IGNORECASE)


def leads_to(ends: re.Pattern[str], value: str) -> bool:
    """Whether ``value`` is nothing but a link with one of these ``ends``. The signs are
    asked one after the other: one pattern for all of it took seconds for a text of
    20,000 characters with many ".png?" and a blank."""
    link = value.strip()
    start = _LINK_START.match(link)
    return (
        start is not None
        and len(link.split(None, 1)) == 1
        and ends.search(link, start.end() + 1) is not None
    )


def mentions_link_to(ends: re.Pattern[str], text: str) -> bool:
    """Whether ``text`` ends in such a link, or holds one with a "?" behind its end."""
    words = text.split()
    for number, word in enumerate(words, start=1):
        start = _LINK_START.search(word)
        end = ends.search(word, start.end() + 1) if start else None
        if end is not None and (
            end.end() < len(word)
            or (number == len(words) and text.removesuffix("\n").endswith(word))
        ):
            return True
    return False


# What picks one of the versions that a storage keeps under one address: S3, Google,
# Azure. Other parameters sign the link, or ask for a size.
_VERSION = re.compile(r"(?:^|&)((?:versionid|generation|snapshot)=[^&]+)", re.I)


def _address(link: str) -> str:
    """What two links to one file have in common, however they are written. Only the
    host may be written in small or capital letters: "A.png" and "a.png" are two."""
    # An upload has no ending, and a new signature is no new file.
    ours = "?" in link and in_our_storage(link)
    link = unquote(link.split("#")[0].rstrip(".,;:!").partition("://")[2])
    host = re.split(r"[/?]", link, maxsplit=1)[0]
    link = host.lower() + link[len(host) :]
    path, _, query = link.partition("?")
    # "car.png?w=1" is car.png, but "get?file=a.png" and "get?file=b.png" are two.
    if ours or path.lower().endswith(_LINKED_FILE_ENDS + _LINKED_DOCUMENT_ENDS):
        return " ".join([*_VERSION.findall(query), path])
    return link


def _plain_links(text: str) -> str:
    """``text`` with its links as a browser reads them: JSON writes "https:\\/\\/" and
    HTML "&amp;"."""
    for written, sign in (("\\/", "/"), ("&amp;", "&"), ("&quot;", '"')):
        text = text.replace(written, sign)
    return text


def _links_in(text: str) -> Iterator[str]:
    """ "a.png,https://b.png" is two links."""
    for run in _LINK.findall(text):
        yield from re.split(r"[,;](?=https?://)", run, flags=re.IGNORECASE)


def in_our_storage(url: str) -> bool:
    """Whether ``url`` leads to a file that the platform stores. Such an address has no
    ending, so only its place says that it is a file."""
    from tfc.utils.storage_client import on_own_storage_host

    return any(on_own_storage_host(url, bucket) for bucket in _our_buckets_in(url))


def _our_buckets_in(text: str) -> list[str]:
    """Those of our buckets that ``text`` names. To read each address takes its time."""
    from tfc.settings.settings import UPLOAD_BUCKET_NAME

    written = unquote(text).lower()
    return [
        bucket
        for bucket in (UPLOAD_BUCKET_NAME, os.getenv("S3_FOR_DATA"))
        if bucket and bucket.lower() in written
    ]


class _SentLinks:
    """The links that are sent as files beside the text. A link is compared as a whole:
    an image service gets the address of the picture behind its own."""

    def __init__(self, attached: Iterable[Any]) -> None:
        # Only what begins with a link is sent: "See https://.../a.png" is a text.
        self._whole = {
            _plain_links(url.strip())
            for url in attached
            if isinstance(url, str) and url.strip().lower().startswith("http")
        }
        self._addresses: set[str] = set()
        for url in self._whole:
            # Of "a.png?v=1,https://b.png" or "a.png?v=1 https://b.png" the first is
            # sent. A comma inside of one address looks the same: it counts as written.
            several = sum(_links_as_words(url)) > 1
            link = _written_out(url.split()[0] if several else url)
            self._addresses.add(_address(next(_links_in(link), "")))
            if "?" not in link.partition("://")[2].partition("://")[0]:
                self._addresses.add(_address(link))

    def __contains__(self, link: str) -> bool:
        return link in self._whole or _address(link) in self._addresses

    def take_out(self, text: str) -> tuple[str, bool]:
        """``text`` without the links that are sent, and whether it held one."""
        held = False
        for url in self._whole:
            parts = [*_links_in(url)]
            several = len(parts) > 1 and "?" in parts[0]
            if url not in text or several or re.search(r"\shttps?://", url, re.I):
                continue
            if not _LINK.fullmatch(url) or len(parts) > 1:
                # It holds a sign at which a link in a text ends, or where two part.
                text, held = text.replace(url, " "), True
        return text, held


class LinkedFiles(NamedTuple):
    """The links to files in the inputs."""

    unseen: dict[str, set[str]]  # per input, the addresses that are not attached
    attached: set[str]  # the inputs that hold an attached file


def given_links(value: Any) -> list[str]:
    """The links that are a value of their own in ``value``: the whole input, or an
    item of a list or a field of an object. A link that a text mentions is none."""
    found, left = [], [value]
    while left:
        one = left.pop()
        if isinstance(one, dict):
            left += one.values()
        elif isinstance(one, (list, tuple)):
            left += one
        elif isinstance(one, str) and "http" in one.lower():
            text = one.strip()
            if text[0] in "[{":
                try:
                    left.append(json.loads(text))
                    continue
                except (ValueError, RecursionError):
                    pass
            if is_link_to_a_file(text):
                several = sum(_links_as_words(text)) > 1
                found += text.split() if several else [_written_out(text)]
    return found


def links_to_files(
    inputs: dict[str, Any], attached: Iterable[str], *, mentioned: bool = False
) -> LinkedFiles:
    """The links to files that are not sent beside the text. ``mentioned``: also those
    that a text only mentions."""
    sent = _SentLinks(attached)
    unseen: dict[str, set[str]] = {}
    holds_attached: set[str] = set()
    for name, value in inputs.items():
        given = "\n".join(given_links(value))
        searched = [(given, _LINKED_FILE_ENDS + _LINKED_DOCUMENT_ENDS)]
        if mentioned:
            searched.append((str(value), _LINKED_FILE_ENDS))
        links = set()
        for text, ends in searched:
            text, held = sent.take_out(_plain_links(text))
            if held:
                holds_attached.add(name)
            ours = bool(_our_buckets_in(text))
            for link in _links_in(text):
                if link in sent:
                    holds_attached.add(name)
                elif _address(link).lower().endswith(ends) or (
                    ours and in_our_storage(link)
                ):
                    links.add(_address(link))
        if links:
            unseen[name] = links
    return LinkedFiles(unseen, holds_attached)


def hides_a_link(value: Any) -> bool:
    """Whether ``value`` holds a link whose address no judge gets to read."""
    return any(
        is_withheld_judge_media_reference(link)
        for link in _links_in(_plain_links(str(value)))
    )


def all_attached(value: Any, attached: Iterable[str]) -> bool:
    """Whether every link that ``value`` gives is sent as a file."""
    sent = _SentLinks(attached)
    text, held = sent.take_out(_plain_links("\n".join(given_links(value))))
    links = [*_links_in(text)]
    return (held or bool(links)) and all(link in sent for link in links)
