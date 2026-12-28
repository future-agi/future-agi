"""Patterns that look right and that the gateway still cannot compile.

``go_pattern_error`` refuses a pattern on some ways of saving, also one that is stored,
so it stays as it is. ``pattern_mistake`` sees more, and is only asked where a stored
pattern is never refused: for the notes about saved checks and for new checks
(services/guardrail_mistakes.py).

It takes the steps of Go's parser (regexp/syntax/parse.go) for the parts it knows. Where
it cannot follow, it says nothing. Both sides read the same cases, from
agentcc-gateway/internal/guardrails/expression/testdata/go_patterns.json.
"""

from __future__ import annotations

import re

from agentcc.guardrail_config_validation import (
    _GO_MAX_REPETITION,
    _QUANTIFIER,
    go_pattern_error,
)

# The names of \p{...} that Unicode has, as Go compares them: without "_", "-" and
# spaces, the first letter large and the others small.
UNICODE_CLASSES = frozenset(
    """
    Adlam Ahom Anatolianhieroglyphs Any Arabic Armenian Ascii Assigned Avestan
    Balinese Bamum Bassavah Batak Bengali Bhaiksuki Bopomofo Brahmi Braille Buginese
    Buhid C Canadianaboriginal Carian Casedletter Caucasianalbanian Cc Cf Chakma
    Cham Cherokee Chorasmian Closepunctuation Cn Cntrl Co Combiningmark Common
    Connectorpunctuation Control Coptic Cs Cuneiform Currencysymbol Cypriot
    Cyprominoan Cyrillic Dashpunctuation Decimalnumber Deseret Devanagari Digit
    Divesakuru Dogra Duployan Egyptianhieroglyphs Elbasan Elymaic Enclosingmark
    Ethiopic Finalpunctuation Format Georgian Glagolitic Gothic Grantha Greek
    Gujarati Gunjalagondi Gurmukhi Han Hangul Hanifirohingya Hanunoo Hatran Hebrew
    Hiragana Imperialaramaic Inherited Initialpunctuation Inscriptionalpahlavi
    Inscriptionalparthian Javanese Kaithi Kannada Katakana Kawi Kayahli Kharoshthi
    Khitansmallscript Khmer Khojki Khudawadi L Lao Latin Lc Lepcha Letter
    Letternumber Limbu Lineara Linearb Lineseparator Lisu Ll Lm Lo Lowercaseletter
    Lt Lu Lycian Lydian M Mahajani Makasar Malayalam Mandaic Manichaean Marchen Mark
    Masaramgondi Mathsymbol Mc Me Medefaidrin Meeteimayek Mendekikakui
    Meroiticcursive Meroitichieroglyphs Miao Mn Modi Modifierletter Modifiersymbol
    Mongolian Mro Multani Myanmar N Nabataean Nagmundari Nandinagari Nd Newa
    Newtailue Nko Nl No Nonspacingmark Number Nushu Nyiakengpuachuehmong Ogham
    Olchiki Oldhungarian Olditalic Oldnortharabian Oldpermic Oldpersian Oldsogdian
    Oldsoutharabian Oldturkic Olduyghur Openpunctuation Oriya Osage Osmanya Other
    Otherletter Othernumber Otherpunctuation Othersymbol P Pahawhhmong Palmyrene
    Paragraphseparator Paucinhau Pc Pd Pe Pf Phagspa Phoenician Pi Po Privateuse Ps
    Psalterpahlavi Punct Punctuation Rejang Runic S Samaritan Saurashtra Sc
    Separator Sharada Shavian Siddham Signwriting Sinhala Sk Sm So Sogdian
    Sorasompeng Soyombo Spaceseparator Spacingmark Sundanese Surrogate Sylotinagri
    Symbol Syriac Tagalog Tagbanwa Taile Taitham Taiviet Takri Tamil Tangsa Tangut
    Telugu Thaana Thai Tibetan Tifinagh Tirhuta Titlecaseletter Toto Ugaritic
    Unassigned Uppercaseletter Vai Vithkuqi Wancho Warangciti Yezidi Yi Z
    Zanabazarsquare Zl Zp Zs
    """.split()
)
# Those of them that the gateway's version of Go refuses, in whatever way they are
# written. Its own test says which ones a newer Go takes, to be taken out here.
REFUSED_CLASSES = frozenset(
    """
    Anatolianhieroglyphs Bassavah Canadianaboriginal Caucasianalbanian Cyprominoan
    Divesakuru Egyptianhieroglyphs Gunjalagondi Hanifirohingya Imperialaramaic
    Inscriptionalpahlavi Inscriptionalparthian Kayahli Khitansmallscript Lineara
    Linearb Masaramgondi Meeteimayek Mendekikakui Meroiticcursive
    Meroitichieroglyphs Nagmundari Newtailue Nyiakengpuachuehmong Olchiki
    Oldhungarian Olditalic Oldnortharabian Oldpermic Oldpersian Oldsogdian
    Oldsoutharabian Oldturkic Olduyghur Pahawhhmong Paucinhau Phagspa Psalterpahlavi
    Signwriting Sorasompeng Sylotinagri Taile Taitham Taiviet Warangciti
    Zanabazarsquare
    """.split()
)
NAMED_CLASSES = frozenset(
    "alnum alpha ascii blank cntrl digit graph lower print punct space upper word xdigit".split()
)
_CONTROLS = {"a": 7, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11}
_LONG_HEX = re.compile(r"\{([0-9A-Fa-f]+)\}")
_SHORT_HEX = re.compile(r"[0-9A-Fa-f]{2}")
_OCTAL = re.compile(r"[0-7]{1,3}")


# At most about 125 characters: the pages show no server text over 240, and a refusal
# has up to 115 of its own before this one (new_check_error).
class _Mistake(Exception):
    pass


def _canonical(name: str) -> str:
    letters = re.sub(r"[-_ ]", "", name)
    # Go changes the case of ASCII letters only, and no name has another one.
    return letters[:1].upper() + letters[1:].lower() if letters.isascii() else ""


def _unicode_class(pattern: str, i: int) -> int:
    """The place after the \\p or \\P at i."""
    if i + 2 == len(pattern):
        raise _Mistake("pattern ends in a \\p without a name")
    if pattern[i + 2] == "{":
        end = pattern.find("}", i)
        if end < 0:
            raise _Mistake("pattern has a \\p{ without its closing brace")
        name = pattern[i + 3 : end]
    else:
        end = i + 2
        name = pattern[end]
    wanted = _canonical(name.removeprefix("^"))
    if wanted not in UNICODE_CLASSES:
        raise _Mistake(
            "pattern names a Unicode class that Go does not have. "
            "A script is written as \\p{Greek}, a category as \\p{Lu}"
        )
    if wanted in REFUSED_CLASSES:
        raise _Mistake(
            f"pattern names the script {name.removeprefix('^')[:24]}, which the gateway "
            "cannot read by name. Write its characters as a range"
        )
    return end + 1


def _escaped(pattern: str, i: int) -> tuple[int, int]:
    """The character that the escape at i stands for, and the place after it."""
    sign = pattern[i + 1]
    if sign == "x":
        if long := _LONG_HEX.match(pattern, i + 2):
            digits = long[1].lstrip("0") or "0"
            if len(digits) > 6 or int(digits, 16) > 0x10FFFF:
                raise _Mistake("pattern has a character code that does not exist")
            return int(digits, 16), long.end()
        if short := _SHORT_HEX.match(pattern, i + 2):
            return int(short[0], 16), short.end()
        raise _Mistake(
            "pattern has a \\x without two hex digits, or without \\x{...} around others"
        )
    if octal := _OCTAL.match(pattern, i + 1):
        return int(octal[0], 8), octal.end()
    return _CONTROLS.get(sign, ord(sign)), i + 2


def _class_character(pattern: str, i: int) -> tuple[int, int]:
    if pattern[i] != "\\":
        return ord(pattern[i]), i + 1
    if pattern[i + 1] in "dDsSwWpP":
        raise _Mistake("pattern has a character range that ends in a class")
    return _escaped(pattern, i)


def _character_class(pattern: str, i: int) -> int:
    """The place after the [...] at i."""
    i += 2 if pattern[i + 1] == "^" else 1
    first = True
    while first or pattern[i] != "]":
        first = False
        if pattern.startswith("[:", i) and (end := pattern.find(":]", i + 2)) >= 0:
            if pattern[i + 2 : end].removeprefix("^") not in NAMED_CLASSES:
                raise _Mistake(
                    "pattern has an unknown [:class:]. Go has "
                    + " ".join(sorted(NAMED_CLASSES))
                )
            i = end + 2
            continue
        if pattern[i] == "\\" and pattern[i + 1] in "pP":
            i = _unicode_class(pattern, i)
            continue
        if pattern[i] == "\\" and pattern[i + 1] in "dDsSwW":
            i += 2
            continue
        low, i = _class_character(pattern, i)
        if pattern[i] == "-" and pattern[i + 1] != "]":
            high, i = _class_character(pattern, i + 1)
            if high < low:
                raise _Mistake("pattern has a character range in the wrong order")
    return i + 1


def _look(pattern: str) -> None:
    """Goes through the pattern once. ``times`` is how often the last part may repeat
    what it holds, ``most`` the largest of its group, ``around`` those of the groups
    that are open."""
    i, times, most = 0, 1, 1
    around: list[int] = []
    while i < len(pattern):
        if repeated := _QUANTIFIER.match(pattern, i):
            low, high = repeated.groups()
            # x{0,} counts as x* here: it hands on what x repeats, and x{0} does not.
            if low is not None and repeated[0].rstrip("?") != "{0,}":
                bound = int(high or low)
                if bound * times > _GO_MAX_REPETITION:
                    raise _Mistake(
                        "pattern repeats a repetition, together more than "
                        f"{_GO_MAX_REPETITION} times"
                    )
                times = max(bound * times, 1)
            i = repeated.end()
            continue
        if flags := re.compile(r"\(\?[imsU-]+\)").match(pattern, i):
            i = flags.end()  # sets flags for what follows, and is no part itself
            continue
        most = max(most, times)
        char = pattern[i]
        if char == ")":
            times, most = most, around.pop()
            i += 1
            continue
        times = 1
        if char == "\\":
            sign = pattern[i + 1]
            if sign == "Q":
                end = pattern.find("\\E", i + 2)
                i = len(pattern) if end < 0 else end + 2
            elif sign in "pP":
                i = _unicode_class(pattern, i)
            elif sign in "AbBzdDsSwW":
                i += 2
            else:
                i = _escaped(pattern, i)[1]
        elif char == "[":
            i = _character_class(pattern, i)
        elif char == "(":
            around.append(most)
            most = 1
            if named := re.compile(r"\(\?P?<([^>]*)>").match(pattern, i):
                if not re.fullmatch(r"[A-Za-z0-9_]+", named[1]):
                    raise _Mistake(
                        "pattern names a group with another sign than letters, digits and _"
                    )
                i = named.end()
            elif pattern.startswith(("(?P<", "(?<"), i):
                raise _Mistake("pattern has a group name without its closing >")
            else:
                other = re.compile(r"\(\?[imsU-]*:").match(pattern, i)
                i = other.end() if other else i + 1
        else:
            i += 1


def pattern_mistake(pattern: str) -> str | None:
    """Why the gateway cannot compile this pattern, or None."""
    if reason := go_pattern_error(pattern):
        return str(reason)
    try:
        _look(pattern)
    except _Mistake as mistake:
        return str(mistake)
    except IndexError:
        return None  # read otherwise than above, so nothing is known
    return None
