"""The text of an uploaded CSV file."""

import codecs
import re

_BYTE_ORDER_MARKS = {
    codecs.BOM_UTF8: "utf-8",
    codecs.BOM_UTF16_LE: "utf-16-le",
    codecs.BOM_UTF16_BE: "utf-16-be",
}
LINE_END = re.compile(r"\r\n|\r|\n")
_SAVE_AGAIN = (
    'Save the file again as UTF-8 (in Excel: "CSV UTF-8") and upload it again.'
)

# What tells that a text was no Windows-1252. Each of these is something that no text in
# a western language has. ``NOT_WINDOWS_1252`` in the csvText.js of the frontend is the
# same list.
_UPPER, _LOWER = "A-ZÀ-ÖØ-Þ", "a-zà-öø-ÿ"
_LETTER = f"{_UPPER}{_LOWER}ß"
# The signs of Windows-1252 that UTF-8 uses behind the first byte of a character: those
# that can stand behind a letter, as in "é »", "ß“" and "É™", and those that never do.
_CLOSING = "\u00a0\u00ad…‘’“”•–—™›«»©®°²³¹´·"
_STRANGE = "€‚ƒ„†‡ˆ‰Š‹ŒŽ˜šœžŸ¡¢£¤¥¦§¨ª¬¯±µ¶¸º¼½¾¿"
_ANY = _CLOSING + _STRANGE
_NOT_WINDOWS_1252 = re.compile(
    "|".join(
        (
            # Characters of two bytes: "MÃ¼ller", "20Â°", "bÄ™dzie", "Ð¿".
            f"[Â-ÖØ-Û][{_STRANGE}]",
            "×[€‚ƒ„†‡ˆ‰Š‹ŒŽ˜šœžŸ¡¢£¤¥¦§¨ª¬¯±µ¶¸º¿]",
            f"[{_LOWER}][Â-ÖØ-Û][{_ANY}]",
            f"[Â-ÖØ-Û][“”•™›»©®°][{_LETTER}]",
            # "Ã" is a letter of Portuguese in capitals, "AMANHÃ", and "Â" begins a
            # word or stands inside of one. Anywhere else they are half a character.
            f"(?:^|[^{_UPPER}])Ã|Ã[{_LOWER}ß‘“•–™›«©®°²³¹´·\u00ad]",
            f"Ã[\u00a0…’”»—][{_LETTER}]",
            f"Â[{_ANY}]|(?:^|[^{_UPPER}])Â(?:[^{_LETTER}]|$)|[{_LETTER}]Â[a-z]",
            # Of three and four bytes: "â€œ", "â‚¬", "æ±äº¬", "ðŸ™‚", and a mark.
            f"[à-ï](?:[{_STRANGE}][{_ANY}]|[{_ANY}][{_STRANGE}])|â[€‚„†‡]|ðŸ|ï»¿",
            # A sign inside of a word: the rest of a character, or the encoding of a
            # Mac, of DOS or of Poland, "MŸller", "M„rz", "by³a", "£ódŸ".
            "[A-Za-z][¼½¾¶¸¨¯ˆ‰˜ƒ‡‹ŠŸŽ„‚][a-z]",
            f"[{_LOWER}][¹³][{_LOWER}¿]|£[à-öø-ÿ]",
        )
    )
)
# Words without one plain letter. A few can be a test of umlauts, many are Russian or Greek.
_WORD_OF_ACCENTS = re.compile(f"(?:^|[^{_LETTER}])[À-ÖØ-öø-ÿ]{{3,}}(?=[^{_LETTER}]|$)")
_MANY_WORDS = 10
# Characters of UTF-8 that hardly any text has and that are two or three signs of
# Windows-1252 each, as the two of "ß“".
_RARE = re.compile(
    "[\u0180-\u02af\u0300-\u036f\u0460-\u05cf\u0600-\u061f\u064b-\u08ff]"
)


class CsvTextError(ValueError):
    """The file cannot be read as text; the message is safe to show."""


def _unreadable(before: str) -> CsvTextError:
    line = len(LINE_END.findall(before)) + 1
    return CsvTextError(
        f"Line {line} of the file has a character that can't be read. {_SAVE_AGAIN}"
    )


def _is_windows_1252(text: str) -> bool:
    return not (
        _NOT_WINDOWS_1252.search(text)
        or len(_WORD_OF_ACCENTS.findall(text)) >= _MANY_WORDS
    )


def _decoded(data: bytes) -> str:
    mark = next((mark for mark in _BYTE_ORDER_MARKS if data.startswith(mark)), b"")
    encoding = _BYTE_ORDER_MARKS.get(mark, "utf-8")
    try:
        text = data[len(mark) :].decode(encoding)
    except UnicodeDecodeError as exc:
        if mark:
            raise _unreadable(exc.object[: exc.start].decode(encoding)) from exc
        other = data.decode("cp1252", errors="replace")
        if not _is_windows_1252(other):
            raise _unreadable(exc.object[: exc.start].decode(encoding)) from exc
        unknown = other.find("\N{REPLACEMENT CHARACTER}")
        if unknown >= 0:
            raise _unreadable(other[:unknown]) from exc
        return other
    if not mark and _RARE.search(text):
        # Every byte fits UTF-8, and yet "Maß 1" can be the better reading.
        other = data.decode("cp1252", errors="replace")
        if "\N{REPLACEMENT CHARACTER}" not in other and _is_windows_1252(other):
            return other
    return text


def csv_text(data: bytes) -> str:
    """The text of ``data``, without its byte order mark, or marks.

    Read by its byte order mark, else as UTF-8, else as Windows-1252, in which Excel
    saves a CSV in western countries. Where neither is without doubt, the file is
    refused: nothing is replaced and nothing is guessed. ``csvText`` in frontend/src/
    sections/develop/AddDatasetDrawer/csvText.js reads the preview by the same rules.
    """
    text = _decoded(data).lstrip("\ufeff")
    at = text.find("\x00")
    if at >= 0:
        line = len(LINE_END.findall(text[:at])) + 1
        raise CsvTextError(
            f"Line {line} of the file has an empty (NUL) character, as in a file in "
            f"UTF-16 without a byte order mark. {_SAVE_AGAIN}"
        )
    return text
