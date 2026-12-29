"""Reviewed field shapes for the update rehearsal's reference seeds.

A seed runs on more than one source release: the Real legs seed on the latest
stable release or the one before it, and the release proof on up to three.
Their models differ, so one exact field list per model cannot fit them all.

Each seeded model therefore keeps the exact field shapes of the seedable
releases and of dev, one entry per distinct shape, labelled by the first
release that has it (or 'dev' while it is unreleased). The seed accepts an
exact match with any one shape, so a field nobody reviewed still stops it. It
writes only the fields every shape shares; every other field must be nullable
or have a Python-side default, because every family inserts through the ORM and
compares the model's own values with what it reads back (a db_default alone
leaves the instance holding an expression, so it never compares equal).

A shape that a release matches is never edited: a dev change adds a new shape.
deploy/tests/reference_inventory_sources.py compares every shape list with the
newest stable release tags, main and this checkout.

A shape none of those has, but an older release at or above the upgrade floor
still has, is retired: it never fails the comparison and the test log names it.
Whoever next adds or removes a shape for that model removes the model's retired
shapes in the same change, and the change that raises deploy/update/upgrade-floor
removes every shape that falls below it. Nobody removes a shape when a tag is cut.
"""

from __future__ import annotations

import re


def common_fields(shapes):
    """The fields every shape of one model has: the only ones a seed may write."""
    values = [frozenset(names) for names in shapes.values()]
    if not values:
        raise ValueError("a model needs at least one reviewed shape")
    return frozenset.intersection(*values)


def check_shapes(inventory):
    """Refuse a malformed inventory before it is embedded in a program."""
    for model, shapes in inventory.items():
        if not isinstance(shapes, dict) or not shapes:
            raise ValueError("no reviewed shape for " + model)
        seen = set()
        for label, names in shapes.items():
            if (
                not isinstance(label, str)
                or not label
                or not isinstance(names, tuple)
                or not names
            ):
                raise ValueError("malformed shape for " + model)
            if len(set(names)) != len(names) or frozenset(names) in seen:
                raise ValueError("duplicate field or shape for " + model)
            seen.add(frozenset(names))
    return inventory


def check_written(inventory, written):
    """Refuse a seed's written fields unless every shape of each model has them.

    `written` maps each inventory model to the fields every row the seed
    inserts carries; every other field must be nullable or defaulted.
    """
    if set(written) != set(inventory):
        raise ValueError("written fields must name every inventory model")
    for model, names in written.items():
        if not isinstance(names, tuple) or not names or len(set(names)) != len(names):
            raise ValueError("malformed written fields for " + model)
        for name in names:
            lacking = [
                label for label, shape in inventory[model].items() if name not in shape
            ]
            if lacking:
                raise ValueError(
                    f"{model} writes {name}, which shape {', '.join(lacking)} lacks; "
                    "delete that shape if it is retired, else leave the field unwritten"
                )
    return written


# Program text (runs inside the source app). `shapes` maps label -> field names;
# `written`, the fields every inserted row carries (default: the shared ones).
_SHAPE_CHECK = """
def inventory_shape(model,shapes,written=None):
    actual={f.name for f in model._meta.concrete_fields}
    labels=[label for label,names in shapes.items() if actual==set(names)]
    assert labels, 'FAMILY_reference: field inventory drift '+model.__name__
    common=set.intersection(*(set(names) for names in shapes.values()))
    outside=sorted(set(written or ())-common)
    assert not outside, 'FAMILY_reference: written field outside the shared set '+model.__name__+'.'+''.join(outside[:1])
    for field in model._meta.concrete_fields:
        if field.name in (common if written is None else written): continue
        defaulted=(field.null or field.has_default()
            or getattr(field,'auto_now',False) or getattr(field,'auto_now_add',False))
        assert defaulted, 'FAMILY_reference: unwritten field without default '+model.__name__+'.'+field.name
    return labels[0]
"""


# Django fills every field a row was not built with ('' for a text field with no
# default), so the insert succeeds without a declared field and bulk_create
# always sends every column: neither the insert nor its columns can show that a
# declared written field went unwritten. The check reads the keyword arguments
# each row is built with instead; it needs nothing from Django.
_INSERT_CHECK = """
def build(model,**fields):
    # A row of a model with a written list is built with every declared field.
    declared=WRITTEN_LIST.get(getattr(model,'__name__',None),())
    missing=[name for name in declared if name not in fields and name+'_id' not in fields]
    assert not missing, 'FAMILY_reference: declared written field not inserted '+model.__name__+'.'+''.join(missing[:1])
    return model(**fields)
"""


def insert_check(family, written):
    """The insert check as program text: `build(model, **fields)` refuses a row
    of a model in `written` without each field declared for it (by name, or by
    its `_id` column for a relation), and returns `model(**fields)`.

    Its assert messages are literal for `family`, as in shape_check.
    """
    if not isinstance(family, str) or not re.fullmatch(r"[a-z][a-z_]*", family):
        raise ValueError("malformed family name")
    # The list sits inside build, since a test may keep only a program's functions.
    return _INSERT_CHECK.replace("WRITTEN_LIST", repr(written)).replace(
        "'FAMILY_reference: ", "'" + family + "_reference: "
    )


def shape_check(family):
    """The shape check as program text, its assert messages literal for `family`.

    A failed seed program's diagnostics record its assert only when the
    '<family>_reference: ...' message is a literal of that program, so the
    family name is written into the text rather than passed at run time.
    """
    if not isinstance(family, str) or not re.fullmatch(r"[a-z][a-z_]*", family):
        raise ValueError("malformed family name")
    return _SHAPE_CHECK.replace("'FAMILY_reference: ", "'" + family + "_reference: ")
