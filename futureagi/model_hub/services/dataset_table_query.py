"""Filter errors and sort keys shared by the live dataset table and its row drawer.

Both reads must walk the same rows in the same order, so neither may skip a
filter it cannot answer or fail on a cell that does not parse. The grid's own
filters (``system:*`` and nested paths) are applied in ``dataset_grid_rows``.
"""

from django.db.models import Case, F, FloatField, Func, TextField, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Left, NullIf

from model_hub.models.choices import DataTypeChoices

ROW_ORDER_SORT = "system:order"


class DatasetFilterError(ValueError):
    """A filter the read cannot answer. The request is refused, never widened."""


def filter_error_message(exc):
    """The first readable message of a filter failure."""
    detail = getattr(exc, "detail", None)
    while isinstance(detail, (dict, list)) and detail:
        detail = next(iter(detail.values())) if isinstance(detail, dict) else detail[0]
    return str(detail or exc) or "Invalid dataset filter."


# Bounded so that no accepted text can overflow or underflow a double, either
# of which is an error in PostgreSQL. ASCII digits only: ``\d`` also matches
# digits that a cast refuses.
NUMBER_PATTERN = (
    r"^[ \t]*[+-]?([0-9]{1,100}(\.[0-9]{0,100})?|\.[0-9]{1,100})"
    r"([eE][+-]?[0-9]{1,2})?[ \t]*$"
)


class DateSortKey(Func):
    """UTC epoch seconds of a date written as text, or NULL if it is not one.

    Uploaded dates are stored as written, and PostgreSQL raises on a direct
    cast of ``21/03/2024``. The parts are matched and range-checked first, so
    no text can raise. The formats are those of ``DateTimeFormatChoices`` plus
    ISO 8601. As there, ``D/M/YYYY`` is read before ``M/D/YYYY``.
    """

    output_field = FloatField()
    _PATTERN = (
        "^[[:space:]]*(?:"
        "([0-9]{4})[-/]([0-9]{1,2})[-/]([0-9]{1,2})"  # 1 y, 2 m, 3 d
        "|([0-9]{1,2})[-/]([0-9]{1,2})[-/]([0-9]{4})"  # 4 d or m, 5 m or d, 6 y
        "|([0-9]{4})([0-9]{2})([0-9]{2})"  # 7 y, 8 m, 9 d
        "(?:([01][0-9]|2[0-3])([0-5][0-9])([0-5][0-9]))?"  # 10 h, 11 min, 12 s
        "|(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
        "|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        "[[:space:]]+([0-9]{1,2}),?[[:space:]]+([0-9]{4})"  # 13 month, 14 d, 15 y
        ")(?:(?:T|[[:space:]]+)"
        "([01]?[0-9]|2[0-3]):([0-5][0-9])"  # 16 h, 17 min
        "(?::([0-5][0-9](?:[.][0-9]{1,9})?))?"  # 18 s
        "[[:space:]]*(am|pm)?"  # 19
        "[[:space:]]*(?:z|utc|gmt|([+-])([0-9]{2}):?([0-9]{2})?)?"  # 20-22 offset
        ")?[[:space:]]*$"
    )
    template = f"""(
        SELECT CASE
            WHEN ds_y >= 1 AND ds_mo BETWEEN 1 AND 12 AND ds_d BETWEEN 1 AND
                CASE
                    WHEN ds_mo IN (4, 6, 9, 11) THEN 30
                    WHEN ds_mo <> 2 THEN 31
                    WHEN mod(ds_y, 400) = 0
                        OR (mod(ds_y, 4) = 0 AND mod(ds_y, 100) <> 0) THEN 29
                    ELSE 28
                END
            THEN (make_date(ds_y, ds_mo, ds_d) - DATE '1970-01-01')
                    ::double precision * 86400
                + CASE
                    WHEN ds_ampm IS NULL THEN ds_h
                    WHEN ds_ampm = 'pm' THEN mod(ds_h, 12) + 12
                    ELSE mod(ds_h, 12)
                END * 3600 + ds_mi * 60 + ds_s - ds_offset
        END
        FROM (
            SELECT
                COALESCE(m[1], m[6], m[7], m[15])::int AS ds_y,
                COALESCE(
                    m[2], m[8], CASE WHEN m[5]::int > 12 THEN m[4] ELSE m[5] END,
                    ((strpos(
                        'janfebmaraprmayjunjulaugsepoctnovdec',
                        lower(left(m[13], 3))
                    ) + 2) / 3)::text
                )::int AS ds_mo,
                COALESCE(
                    m[3], m[9], m[14],
                    CASE WHEN m[5]::int > 12 THEN m[5] ELSE m[4] END
                )::int AS ds_d,
                COALESCE(m[10], m[16], '0')::int AS ds_h,
                COALESCE(m[11], m[17], '0')::int AS ds_mi,
                COALESCE(m[12], m[18], '0')::double precision AS ds_s,
                lower(m[19]) AS ds_ampm,
                COALESCE(
                    (m[20] || '1')::int
                    * (m[21]::int * 3600 + COALESCE(m[22], '0')::int * 60),
                    0
                ) AS ds_offset
            FROM (
                SELECT regexp_match(%(expressions)s, '{_PATTERN}', 'i') AS m
                OFFSET 0
            ) ds_match
        ) ds_parts
    )"""


def _number(name):
    return Case(
        When(
            **{f"{name}__regex": NUMBER_PATTERN},
            then=Cast(F(name), FloatField()),
        ),
        default=Value(None),
        output_field=FloatField(),
    )


def sort_key_values(cells, data_type):
    """``cells`` as a one-column queryset of keys that sort as ``data_type``.

    A cell with no usable value gets NULL, which both reads put last. It is
    never dropped, or the grid would show fewer rows than Select all acts on.
    """
    if data_type in (DataTypeChoices.TEXT.value, DataTypeChoices.BOOLEAN.value):
        return cells.values("value")
    if data_type in (DataTypeChoices.INTEGER.value, DataTypeChoices.FLOAT.value):
        key = _number("value")
    elif data_type == DataTypeChoices.AUDIO.value:
        cells = cells.annotate(
            _audio_seconds=KeyTextTransform("audio_duration_seconds", "column_metadata")
        )
        key = _number("_audio_seconds")
    elif data_type == DataTypeChoices.DATETIME.value:
        key = DateSortKey(F("value"))
    else:
        # JSON, arrays, media and the rest have no natural order. A bounded
        # text prefix is stable, and ties fall back to the row id.
        key = NullIf(Left("value", 512), Value(""), output_field=TextField())
    return cells.annotate(_sort_key=key).values("_sort_key")
