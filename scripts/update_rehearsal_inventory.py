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
newest stable release tags and with this checkout.
"""

from __future__ import annotations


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


# Program text (runs inside the source app). `shapes` maps label -> field names.
SHAPE_CHECK = """
def inventory_shape(model,shapes,family):
    actual={f.name for f in model._meta.concrete_fields}
    labels=[label for label,names in shapes.items() if actual==set(names)]
    assert labels, family+'_reference: field inventory drift '+model.__name__
    common=set.intersection(*(set(names) for names in shapes.values()))
    for field in model._meta.concrete_fields:
        if field.name in common: continue
        defaulted=(field.null or field.has_default()
            or getattr(field,'auto_now',False) or getattr(field,'auto_now_add',False))
        assert defaulted, family+'_reference: unwritten field without default '+model.__name__+'.'+field.name
    return labels[0]
"""
