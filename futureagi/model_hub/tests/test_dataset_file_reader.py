import io

import pytest

from model_hub.utils.csv_text import CsvTextError, csv_rows
from model_hub.utils.file_reader import FileProcessor


def _make_csv_file(content: str) -> io.BytesIO:
    """Create a file-like object from string content."""
    f = io.BytesIO(content.encode("utf-8"))
    f.name = "test.csv"
    return f


# Test cases for the smart-quote parametrized suite below.
# Each case: (csv_content, expected_columns, expected_row_count,
#             cell_checks: list of (row_idx, column, expected, mode))
# mode: "eq" — equality; "in" — substring; "starts" — startswith
_SMART_QUOTE_CASES = [
    (
        "straight_quotes",
        "user_message,bot_response\n"
        'Hello,"I hear you, friend."\n'
        'How are you?,"I am fine, thanks."\n',
        ["user_message", "bot_response"],
        2,
        [(0, "bot_response", "I hear you, friend.", "eq")],
    ),
    (
        "smart_quotes",
        "user_message,bot_response\n"
        "Hello,\u201cI hear you, friend.\u201d\n"
        "How are you?,\u201cI am fine, thanks.\u201d\n",
        ["user_message", "bot_response"],
        2,
        # Smart quotes normalised to straight quotes in content
        [(0, "bot_response", "I hear you, friend.", "eq")],
    ),
    (
        "low9_quotes",
        "col_a,col_b\nfoo,\u201ebar, baz\u201d\n",
        ["col_a", "col_b"],
        1,
        [(0, "col_b", "bar, baz", "eq")],
    ),
    (
        "no_commas_in_values",
        "user_message,bot_response\nHello,World\nFoo,Bar\n",
        ["user_message", "bot_response"],
        2,
        [],
    ),
    (
        "mixed_quoted_unquoted",
        "user_message,bot_response\n"
        "Hello,No commas here\n"
        'Question?,"Answer with, commas"\n',
        ["user_message", "bot_response"],
        2,
        [
            (0, "bot_response", "No commas here", "eq"),
            (1, "bot_response", "Answer with, commas", "eq"),
        ],
    ),
    (
        "smart_quotes_multi_column",
        "a,b,c\n\u201cfoo, bar\u201d,\u201cbaz, qux\u201d,plain\n",
        ["a", "b", "c"],
        1,
        [
            (0, "a", "foo, bar", "eq"),
            (0, "b", "baz, qux", "eq"),
            (0, "c", "plain", "eq"),
        ],
    ),
    (
        # Underscore headers + smart quotes must not confuse the Sniffer
        # (TH-3546): character-frequency heuristics can otherwise pick 'o' as
        # delimiter when smart quotes break normal quoting recognition.
        "underscore_headers_with_smart_quotes",
        "user_message,bot_response\n"
        "I've been feeling stressed at work lately. How do I manage it?,"
        "\u201cI hear you, Suhani. Want to share a bit more about what's been going on?\u201d\n"
        "What is anxiety?,"
        "Anxiety is a feeling of worry or fear. It can come up when we face stress.\n"
        "What are some breathing exercises I can do when I feel overwhelmed?,"
        "\u201cI can't share specific exercises, but I can support you.\u201d\n",
        ["user_message", "bot_response"],
        3,
        [(0, "bot_response", "Suhani", "in")],
    ),
    (
        "underscore_headers_without_smart_quotes",
        "user_message,bot_response\n"
        'Hello world?,"I hear you, friend. How are you doing?"\n'
        "Simple question,Simple answer with no commas\n",
        ["user_message", "bot_response"],
        2,
        [(0, "bot_response", "I hear you, friend. How are you doing?", "eq")],
    ),
    (
        # Realistic ticket-shaped data with straight quotes \u2014 ensures
        # underscore headers + comma-containing quoted values yield exactly
        # two columns.
        "underscore_headers_straight_quotes_realistic",
        "user_message,bot_response\n"
        "I've been feeling stressed at work lately. How do I manage it?,"
        '"I hear you, Suhani. Want to share a bit more about what\'s been going on?"\n'
        "What is anxiety?,"
        "Anxiety is a feeling of worry or fear. It can come up when we face stress.\n"
        "What are some breathing exercises I can do when I feel overwhelmed?,"
        '"I can\'t share specific exercises, but I can support you in finding a calming way to breathe."\n'
        "How does cognitive behavioral therapy work?,"
        '"I\'m not a therapist, but I can offer some gentle support. CBT focuses on how our thoughts affect our feelings and actions."\n'
        "I've been feeling a bit low lately. Any tips to boost my mood?,"
        '"It sounds like you\'ve been going through a tough time. One small thing we could try is making a gratitude list."\n',
        ["user_message", "bot_response"],
        5,
        [
            (0, "bot_response", "Suhani", "in"),
            (1, "bot_response", "Anxiety is a feeling", "starts"),
        ],
    ),
    (
        "many_underscore_headers_straight_quotes",
        "first_name,last_name,user_message,bot_response,created_at\n"
        'John,Doe,Hello,"I hear you, friend.",2024-01-01\n'
        'Jane,Smith,Hi,"Sure, I can help.",2024-01-02\n',
        ["first_name", "last_name", "user_message", "bot_response", "created_at"],
        2,
        [
            (0, "bot_response", "I hear you, friend.", "eq"),
            (1, "bot_response", "Sure, I can help.", "eq"),
        ],
    ),
    (
        "many_underscore_headers_with_smart_quotes",
        "first_name,last_name,user_message,bot_response\n"
        "John,Doe,Hi there,"
        "\u201cHello, John. How can I help you today?\u201d\n"
        "Jane,Smith,Question?,"
        "\u201cSure, I can help with that.\u201d\n",
        ["first_name", "last_name", "user_message", "bot_response"],
        2,
        [
            (0, "first_name", "John", "eq"),
            (0, "bot_response", "Hello, John. How can I help you today?", "eq"),
        ],
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(
    "csv,expected_columns,expected_rows,cell_checks",
    [case[1:] for case in _SMART_QUOTE_CASES],
    ids=[case[0] for case in _SMART_QUOTE_CASES],
)
def test_read_csv_smart_quotes(csv, expected_columns, expected_rows, cell_checks):
    """CSV parser handles straight/smart/low-9 quotes across header shapes (TH-3546)."""
    df, err = FileProcessor.process_file(_make_csv_file(csv))
    assert err is None
    assert list(df.columns) == expected_columns
    assert len(df) == expected_rows
    for row_idx, column, expected, mode in cell_checks:
        actual = df.iloc[row_idx][column]
        if mode == "in":
            assert expected in actual, f"expected {expected!r} in {actual!r}"
        elif mode == "starts":
            assert actual.startswith(expected), (
                f"expected {actual!r} to start with {expected!r}"
            )
        else:  # "eq"
            assert actual == expected


@pytest.mark.unit
class TestReadCsvCurlyQuotesAsContent:
    """Curly quotes as literal *content* inside properly-quoted fields.

    The smart-quote normalization (TH-3546) used to run unconditionally
    before parsing. That rescues files whose field *wrappers* are curly
    quotes, but corrupts files where curly quotes are ordinary text inside
    straight-quoted fields: the rewrite injects unescaped '"' mid-field,
    desyncing the reader's quoting state until every delimiter yields
    inconsistent column counts and the upload fails. The parser now reads
    the file as-is and only falls back to the normalized text where that gives
    no table.
    """

    def _make_file(self, content: str) -> io.BytesIO:
        f = io.BytesIO(content.encode("utf-8"))
        f.name = "test.csv"
        return f

    def test_curly_quotes_inside_straight_quoted_fields(self):
        """The regression: curly quotes as content must not break parsing."""
        csv = (
            "id,transcript\n"
            '1,"The agent said \u201cplease hold, sir\u201d and hung up."\n'
            '2,"She replied \u201cno, thanks\u201d twice."\n'
        )
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert err is None
        assert list(df.columns) == ["id", "transcript"]
        assert len(df) == 2
        # Content is preserved verbatim — the normalization candidate must
        # not win and rewrite the curly quotes.
        assert df.iloc[0]["transcript"] == (
            "The agent said \u201cplease hold, sir\u201d and hung up."
        )

    def test_quoted_json_cells_with_colons_newlines_and_curly_quotes(self):
        """Mimics the failing production dataset: JSON blobs in quoted cells.

        Covers three old failure modes at once: the unrestricted Sniffer
        picking ':' from the JSON as delimiter, embedded newlines inside
        quoted fields, and curly quotes as literal content.
        """
        json_cell = (
            '"{""role"": ""system"", ""content"": ""Say \u201chi\u201d to the\n'
            'customer, then stop.""}"'
        )
        csv = f"id,assistant,score\na1,{json_cell},0.9\na2,{json_cell},0.7\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert err is None
        assert list(df.columns) == ["id", "assistant", "score"]
        assert len(df) == 2
        assert df.iloc[0]["assistant"].startswith('{"role": "system"')
        assert "\u201chi\u201d" in df.iloc[0]["assistant"]

    def test_semicolons_in_the_header_separate_the_columns(self):
        csv = "a;b;c\n1;2;3\n4;5;6\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert err is None
        assert list(df.columns) == ["a", "b", "c"]
        assert len(df) == 2

    def test_single_column_csv_still_parses(self):
        """Genuine single-column files remain accepted."""
        csv = "only_column\nvalue one\nvalue two\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert err is None
        assert list(df.columns) == ["only_column"]
        assert len(df) == 2


@pytest.mark.unit
class TestReadCsvDelimiterSelection:
    """The header alone decides the delimiter; every row has to fit it."""

    def _make_file(self, content: str) -> io.BytesIO:
        f = io.BytesIO(content.encode("utf-8"))
        f.name = "test.csv"
        return f

    def test_malformed_multicolumn_csv_errors_instead_of_one_column(self):
        """A file with ragged rows must raise, not silently import each raw
        line as a single-column DataFrame."""
        csv = "id,name,age\n1,a,b,c\n2,d\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert df is None
        assert "inconsistent column counts" in err

    def test_other_signs_separate_no_columns(self):
        csv = "a:b:c\n1:2:3\n4:5:6\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert err is None
        assert df.to_dict("list") == {"a:b:c": ["1:2:3", "4:5:6"]}

    def test_header_only_file_raises_specific_error(self):
        """A file with just a header row keeps its dedicated error message."""
        csv = "col_a,col_b,col_c\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert df is None
        assert "only a header row" in err

    @pytest.mark.parametrize("separator", [",", ";"])
    def test_rows_without_the_separator_of_the_header_are_refused(self, separator):
        """Else every row of a damaged file would become one cell."""
        csv = f"first{separator}second\nhello\nworld\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert df is None
        assert err.endswith("Line 2: Expected 2 values, found 1.")

    def test_delimiter_in_some_data_rows_still_rejected(self):
        """A single short row is enough to refuse the file."""
        csv = "id,name\n1,a\nlonely\n2,b\n"
        df, err = FileProcessor.process_file(self._make_file(csv))
        assert df is None
        assert "inconsistent column counts" in err


@pytest.mark.unit
@pytest.mark.parametrize(
    "header,expected",
    [
        ("id,name,id", ["id", "name", "id_1"]),
        ("a,a,a_1", ["a", "a_2", "a_1"]),
        ("a,a_1,a", ["a", "a_1", "a_2"]),
        ("a, a", ["a", " a_1"]),
        ("a,a,a", ["a", "a_1", "a_2"]),
        ("a_1,a,a", ["a_1", "a", "a_2"]),
    ],
    ids=[
        "simple_repeat",
        "generated_name_collides_with_later_header",
        "generated_name_collides_with_earlier_header",
        "whitespace_variant",
        "triple_repeat",
        "reserved_name_before_repeat",
    ],
)
def test_duplicate_csv_headers_get_unique_names(header, expected):
    """Repeated CSV headers get names that stay unique after stripping."""
    width = len(expected)
    row = ",".join(f"v{i}" for i in range(width))
    df, err = FileProcessor.process_file(_make_csv_file(f"{header}\n{row}\n"))
    assert err is None
    assert list(df.columns) == expected
    assert df.columns.str.strip().is_unique
    assert list(df.iloc[0]) == [f"v{i}" for i in range(width)]


# The browser reads the same cases: csv-dialect-preview.test.js.
_TABLES = {
    "comma": ("a,b\n1;2,3\n", [["a", "b"], ["1;2", "3"]]),
    "semicolon": ("a;b\n1,5;2,5\n", [["a", "b"], ["1,5", "2,5"]]),
    "tab": ("a\tb\n1,5\t2;5\n", [["a", "b"], ["1,5", "2;5"]]),
    "pipe": ("a|b\n1,5|2;5\n", [["a", "b"], ["1,5", "2;5"]]),
    "the most frequent one": ("a,b;c;d\n1;2;3\n", [["a,b", "c", "d"], ["1", "2", "3"]]),
    "a tie: a tab first": (
        "question\tanswer; expected\nhi\tyes\n",
        [["question", "answer; expected"], ["hi", "yes"]],
    ),
    "a tie: a tab before a pipe": (
        "question\tlabel (yes|no)\nIs it?\tyes\n",
        [["question", "label (yes|no)"], ["Is it?", "yes"]],
    ),
    "a tie: a semicolon before a pipe": (
        "Frage;Label (ja|nein)\nIst es?;ja\n",
        [["Frage", "Label (ja|nein)"], ["Ist es?", "ja"]],
    ),
    "a tie: a semicolon before a comma": (
        'Artikel;Preis (netto, EUR)\nStuhl;"49,90"\n',
        [["Artikel", "Preis (netto, EUR)"], ["Stuhl", "49,90"]],
    ),
    "a tie: a comma before a pipe": ("a,b|c\n1,2\n", [["a", "b|c"], ["1", "2"]]),
    "one column of numbers": ("Preis\n49,90\n", [["Preis"], ["49,90"]]),
    "one column of sentences": (
        "question\nWhat is it, and why?\n",
        [["question"], ["What is it, and why?"]],
    ),
    "a separator in quotes": ('"a;b;c",d\n1,2\n', [["a;b;c", "d"], ["1", "2"]]),
    "a quote inside a name": ('5" a;b\n1;2\n', [['5" a', "b"], ["1", "2"]]),
    "a blank separates nothing": ("a b\nc d\n", [["a b"], ["c d"]]),
    "blank lines": ("\na;b\n\n1;2\n\n", [["a", "b"], ["1", "2"]]),
    "a break in the header": ('"a\nb";c\n1;2\n', [["a\nb", "c"], ["1", "2"]]),
    "curly quotes as text": ("a,b\n“hi,1\n", [["a", "b"], ["“hi", "1"]]),
    "curly quotes around a cell": ("a,b\n“x, y”,1\n", [["a", "b"], ["x, y", "1"]]),
}
_REFUSED = {
    "a comma file with as many semicolons in the header": (
        "question,answer; expected\nhi,yes\n",
        "Line 2: Expected 2 values, found 1.",
    ),
    "a value too few": ("input,output\n A\n", "Line 2: Expected 2 values, found 1."),
    "too many after a break": (
        'a,b\n"x\ny",2\n1,2,3\n',
        "Line 4: Expected 2 values, found 3.",
    ),
    "a line with a blank": ("a,b\n \n1,2\n", "Line 2: Expected 2 values, found 1."),
    "a quote never closed": (
        'a,b\n1,2\n3,"4\n5,6\n',
        "Line 3: This quote is never closed.",
    ),
    "text after a quote": ('a,b\n1,"2" x\n', "Line 2: Text after a closing quote."),
    "the first of two": (
        'a,b\n1\n2,"x" y\n',
        "Line 2: Expected 2 values, found 1.",
    ),
    "only a header": ("a,b\n", "only a header row with no data."),
    "nothing": ("\n\n", "The file contains no data"),
}


@pytest.mark.parametrize(("text", "rows"), _TABLES.values(), ids=_TABLES)
def test_the_header_decides_the_separator(text, rows):
    assert csv_rows(text) == rows


@pytest.mark.parametrize(("text", "reason"), _REFUSED.values(), ids=_REFUSED)
def test_a_file_that_is_no_table_is_refused_with_its_line(text, reason):
    with pytest.raises(CsvTextError) as refused:
        csv_rows(text)
    assert str(refused.value).endswith(reason)


def test_the_limit_counts_rows_without_the_header():
    assert len(csv_rows("a;b\n" + "1;2\n\n" * 100_000)) == 100_001
    with pytest.raises(CsvTextError, match="exceeds 100,000 rows"):
        csv_rows("a;b\n" + "1;2\n" * 100_001)


def test_a_header_is_no_longer_than_a_million_characters():
    """A file without line breaks is refused before all of it is read as a header."""
    names = "x" * 1_000_000
    assert csv_rows(f"{names}\n1\n") == [[names], ["1"]]
    for text in (names + "xx", f"\n\n{names}xx\n1\n", f'"{names}",b\n1,2\n'):
        with pytest.raises(CsvTextError, match="first line has more than 1,000,000"):
            csv_rows(text)


@pytest.mark.parametrize("front", ["", "\n\n", "1,2\n", '"1\n",2\r\n'])
def test_the_line_of_an_open_quote_in_a_long_row(front):
    text = f"a,b\n{front}" + '"x\ny",' * 3 + 'z"z,"open\n\n'
    line = text[: text.rindex('"')].count("\n") + 1
    with pytest.raises(CsvTextError, match=f"Line {line}: This quote is never closed"):
        csv_rows(text)


def test_a_cell_can_be_longer_than_the_default_limit_of_the_csv_module():
    assert csv_rows(f"a,b\n{'x' * 200_000},1\n")[1] == ["x" * 200_000, "1"]
