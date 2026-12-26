"""Bounded role planning shared by upload admission and atomic publication.

Only the existing create-from-file route uses this plan: an ID is a value in
this new dataset, never a database Row identifier or permission to update a
row in another dataset. No new endpoint or schema migration is needed.
"""

import re
from dataclasses import dataclass

import pandas as pd

from model_hub.services.dataset_split_names import SPLIT_NAME_PATTERN
from model_hub.services.file_import_limits import (
    MAX_IMPORT_COLUMNS,
    check_import_shape,
)

COLUMN_ROLES = frozenset({"input", "expected", "metadata", "id"})
IMPORT_ROLES = COLUMN_ROLES | {"tags", "split", "ignore"}
SINGLE_ROLES = ("id", "tags", "split")
MAX_TAGS = 100
MAX_SPLITS = 100


class ColumnRolesMappingError(ValueError):
    """The column mapping does not fit the file's columns (an input refusal)."""


def validate_column_roles(value):
    if not isinstance(value, dict) or len(value) > MAX_IMPORT_COLUMNS:
        raise ValueError("column_roles must be an object with at most 1,000 columns.")
    for name, role in value.items():
        if (
            not isinstance(name, str)
            or not name
            or name != name.strip()
            or len(name) > 2000
        ):
            raise ValueError("Role column names must be nonempty trimmed strings.")
        if not isinstance(role, str) or role not in IMPORT_ROLES:
            raise ValueError("Unknown column role.")
    for role in SINGLE_ROLES:
        if sum(selected == role for selected in value.values()) > 1:
            label = "ID" if role == "id" else role.title()
            raise ValueError(f"Choose only one {label} column.")
    return dict(value)


def _empty(value):
    return value is None or (
        not isinstance(value, (dict, list)) and bool(pd.isna(value))
    )


def _identifier(value):
    if isinstance(value, (dict, list)):
        raise ValueError("ID values must be text or scalar values.")
    text = None if _empty(value) else str(value).strip()
    if text and len(text) > 2000:
        raise ValueError("ID values must be at most 2,000 characters.")
    return text or None


def _tags(value):
    if _empty(value):
        return []
    if isinstance(value, str):
        values = re.split(r"[,;|]", value)
    elif isinstance(value, list):
        values = value
    else:
        raise ValueError("Tags must be text or an array of tag names.")
    tags = []
    seen = set()
    for item in values:
        if not isinstance(item, str):
            raise ValueError("Tag names must be text.")
        name = item.strip()
        if len(name) > 64:
            raise ValueError("Tag names must be at most 64 characters.")
        if name and name not in seen:
            tags.append(name)
            seen.add(name)
        if len(tags) > MAX_TAGS:
            raise ValueError("Each row may have at most 100 tags.")
    return tags


def _split(value):
    if _empty(value):
        return None
    if not isinstance(value, str):
        raise ValueError("Split names must be text.")
    name = value.strip()
    if name and not re.fullmatch(SPLIT_NAME_PATTERN, name):
        raise ValueError(
            "Split names must use 1–30 lowercase letters, digits, dots, underscores "
            "or hyphens, start with a letter or digit, and cannot be 'none'."
        )
    return name or None


@dataclass
class RolePlan:
    frame: pd.DataFrame
    row_metadata: list[dict]
    split_names: list[str | None]


def plan_column_roles(data, roles):
    """Validate before side effects, then remove ignored/side-channel columns.

    Blank IDs are independent rows. A repeated nonblank ID retains the last
    record (including its tags/split); it never affects another dataset.
    """
    roles = validate_column_roles(roles)
    check_import_shape(data)
    if set(roles) - set(data.columns):
        raise ColumnRolesMappingError(
            "column_roles refers to a column not present in the file."
        )
    kept = [
        name for name in data.columns if roles.get(name, "metadata") in COLUMN_ROLES
    ]
    if not kept:
        raise ColumnRolesMappingError(
            "Keep at least one Input, Expected, Metadata or ID column."
        )
    special = {role: name for name, role in roles.items() if role in SINGLE_ROLES}
    frame = data.reset_index(drop=True)
    if "id" in special:
        ids = frame[special["id"]].map(_identifier)
        frame = frame.loc[ids.isna() | ~ids.duplicated(keep="last")]
    metadata = []
    splits = []
    for record in frame.to_dict("records"):
        metadata.append(
            {"tags": _tags(record[special["tags"]])} if "tags" in special else {}
        )
        splits.append(_split(record[special["split"]]) if "split" in special else None)
    if len({name for name in splits if name is not None}) > MAX_SPLITS:
        raise ValueError("A file may create at most 100 splits.")
    return RolePlan(frame[kept].reset_index(drop=True), metadata, splits)


def publish_import_splits(dataset, row_mapping, split_names):
    """Called inside the worker's dataset-locked publication transaction."""
    from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership

    names = list(dict.fromkeys(name for name in split_names if name is not None))
    if not names:
        return
    splits = [DatasetSplit(dataset=dataset, name=name) for name in names]
    DatasetSplit.objects.bulk_create(splits, batch_size=100)
    by_name = {split.name: split for split in splits}
    # Bound live membership instances as well as each SQL insert batch.
    batch = []
    for index, name in enumerate(split_names):
        if name is not None:
            batch.append(
                DatasetSplitMembership(split=by_name[name], row_id=row_mapping[index])
            )
        if len(batch) == 1000:
            DatasetSplitMembership.objects.bulk_create(batch, batch_size=1000)
            batch.clear()
    if batch:
        DatasetSplitMembership.objects.bulk_create(batch, batch_size=1000)
