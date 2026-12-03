"""Message-free error fields and exception rendering."""

import pytest

from tfc.logging.error_fields import (
    error_location_fields,
    format_exception_without_messages,
)

pytestmark = pytest.mark.unit

ADDRESS = "person-e4b7@example.test"


class _DatabaseError(Exception):
    pgcode = "23505"


def _raise_chained():
    try:
        raise _DatabaseError(f"Key (email)=({ADDRESS}) already exists.")
    except _DatabaseError as exc:
        raise RuntimeError(f"cannot continue for {ADDRESS}") from exc


def _caught():
    try:
        _raise_chained()
    except RuntimeError as exc:
        return exc
    raise AssertionError("not raised")


def test_location_fields_name_the_classes_and_frame_without_the_message():
    fields = error_location_fields(_caught())

    assert fields == {
        "error_type": "RuntimeError",
        "cause_type": "_DatabaseError",
        "sqlstate": "23505",
        "source_module": __name__,
        "source_function": "_raise_chained",
        "source_line": fields["source_line"],
    }
    assert isinstance(fields["source_line"], int)
    assert ADDRESS not in repr(fields)


def test_location_fields_of_an_exception_never_raised():
    fields = error_location_fields(ValueError(ADDRESS))

    assert fields["error_type"] == "ValueError"
    assert fields["cause_type"] is None
    assert fields["source_module"] is None
    assert ADDRESS not in repr(fields)


def test_rendered_exception_keeps_frames_and_class_names_only():
    exc = _caught()

    rendered = format_exception_without_messages((type(exc), exc, exc.__traceback__))

    assert rendered.startswith("Traceback (most recent call last):")
    assert "_raise_chained" in rendered
    assert f"{__name__}._DatabaseError" in rendered
    assert "The above exception led to the following exception:" in rendered
    assert rendered.endswith("RuntimeError")
    # Source lines are kept (they hold code, not values); messages are not.
    assert ADDRESS not in rendered
    assert format_exception_without_messages(None) == ""
