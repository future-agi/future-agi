"""Apply the TrajectDB schema pack when an endpoint is explicitly configured.

This migration keeps the historical graph node while remaining safe in PG-only
installs. ClickHouse is intentionally not imported or required.
"""
from __future__ import annotations

import os
from pathlib import Path

from django.db import migrations


def forwards(apps, schema_editor):
    if os.getenv("FI_SKIP_TRAJECTDB_MIGRATION", "").lower() in {"1", "true", "yes"}:
        return
    url = os.getenv("TRAJECTDB_URL", "").strip()
    if not url:
        return
    from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP

    schema_dir = Path(__file__).resolve().parents[1] / "services" / "trajectdb" / "schema"
    result = SchemaApplier(
        TrajectDBHTTP(url, api_key=os.getenv("TRAJECTDB_API_KEY", "")), schema_dir
    ).apply()
    if any(row.get("status") == "failed" for row in result):
        raise RuntimeError("TrajectDB schema application failed")


def backwards(apps, schema_editor):
    # Schema and customer data are retained on reverse migration.
    return None


class Migration(migrations.Migration):
    dependencies = [("tracer", "0077_merge_20260514_1559")]
    operations = [migrations.RunPython(forwards, backwards)]
