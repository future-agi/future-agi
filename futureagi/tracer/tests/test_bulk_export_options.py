"""Network-free writer tests; run with --noconftest -c /dev/null.

Load the actual writer functions without importing the Django application graph.
API/ORM coverage lives in test_bulk_export_options_api.py.
"""

import ast
import csv
import gzip
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pyarrow.parquet as pq
import pytest


@pytest.fixture
def writer():
    root = Path(__file__).parents[1]
    spec = importlib.util.spec_from_file_location(
        "bounded_csv", root / "utils/bounded_csv.py"
    )
    cells = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cells)
    namespace = {
        "csv": csv,
        "json": json,
        "gzip": gzip,
        "PARQUET_ROW_GROUP_SIZE": 2,
        "_format_csv_cell": cells._format_csv_cell,
    }
    for path, names in [
        (
            root / "services/bulk_export.py",
            {"_text", "_write_file", "export_extension"},
        ),
    ]:
        tree = ast.parse(path.read_text())
        nodes = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in names
        ]
        exec(
            compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"),
            namespace,
        )
    return namespace


@pytest.mark.parametrize("file_format", ["csv", "parquet"])
@pytest.mark.parametrize("compression", ["none", "gzip"])
def test_order_subset_compression_and_suffix(
    writer, tmp_path, file_format, compression
):
    spool = tmp_path / "rows.jsonl"
    spool.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in [
                {"trace_id": "1", "trace_name": "first", "output": "omit"},
                {"trace_id": "2"},
                {"trace_id": "3", "trace_name": "last"},
            ]
        )
    )
    output = tmp_path / "result"
    writer["_write_file"](
        spool, output, ["trace_name", "trace_id"], file_format, compression
    )
    suffix = writer["export_extension"](file_format, compression)
    assert suffix == file_format + (".gz" if compression == "gzip" else "")
    if compression == "gzip":
        assert output.read_bytes()[:2] == b"\x1f\x8b"
        unpacked = tmp_path / "unpacked"
        unpacked.write_bytes(gzip.decompress(output.read_bytes()))
        output = unpacked
    if file_format == "csv":
        with output.open() as stream:
            rows = list(csv.reader(stream))
        assert rows == [
            ["trace_name", "trace_id"],
            ["first", "1"],
            ["", "2"],
            ["last", "3"],
        ]
    else:
        table = pq.read_table(output)
        assert table.column_names == ["trace_name", "trace_id"]
        assert table.to_pylist() == [
            {"trace_name": "first", "trace_id": "1"},
            {"trace_name": None, "trace_id": "2"},
            {"trace_name": "last", "trace_id": "3"},
        ]


@pytest.mark.parametrize("file_format", ["csv", "parquet"])
def test_default_remains_legacy_file(writer, tmp_path, file_format):
    spool = tmp_path / "rows.jsonl"
    spool.write_text('{"trace_id": "1"}\n')
    output = tmp_path / "result"
    writer["_write_file"](spool, output, ["trace_id"], file_format)
    assert not output.read_bytes().startswith(b"\x1f\x8b")
    if file_format == "parquet":
        assert (
            pq.ParquetFile(output).metadata.row_group(0).column(0).compression
            == "SNAPPY"
        )
    else:
        assert output.read_text().splitlines() == ["trace_id", "1"]


@pytest.mark.parametrize(
    "row_type, extra",
    [
        ("traces", {"project_id", "created_at", "node_type"}),
        (
            "spans",
            {
                "project_id",
                "created_at",
                "node_type",
                "observation_type",
                "service_name",
                "_version",
            },
        ),
        ("sessions", {"project_id", "session_name", "created_at", "user_id"}),
    ],
)
def test_catalog_preserves_projected_keys_and_choice_identity(
    monkeypatch, row_type, extra
):
    """Exercise the real catalog function with only its ORM/helper imports stubbed."""

    def module(name, **attributes):
        stub = ModuleType(name)
        stub.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, stub)

    class Query(list):
        def select_related(self, *_):
            return self

        def values_list(self, *_, **__):
            return self

        def first(self):
            return [{"id": "session_id", "name": "Saved session"}]

    def manager(*_, **__):
        return Query()

    def evaluation_columns(columns, configs, *, skip_choices=False, count_mode=False):
        # Mirrors helper.py's choice-column naming contract: only the bare UUID
        # exists in Observe list row projections.
        assert skip_choices is True
        assert count_mode is True
        return [
            *columns,
            {"id": "eval-uuid" if skip_choices else "eval-uuid**yes", "name": "Choice"},
        ]

    module(
        "tracer.models.custom_eval_config",
        CustomEvalConfig=SimpleNamespace(objects=SimpleNamespace(filter=manager)),
    )
    module(
        "tracer.models.project",
        Project=SimpleNamespace(objects=SimpleNamespace(filter=manager)),
    )
    module(
        "model_hub.models.develop_annotations",
        AnnotationsLabels=SimpleNamespace(objects=SimpleNamespace(filter=manager)),
    )
    module(
        "tracer.utils.helper",
        get_default_trace_config=lambda: [{"id": "trace_id", "name": "Trace"}],
        get_default_span_config=lambda **_: [{"id": "span_id", "name": "Span"}],
        get_default_project_session_config=lambda: [
            {"id": "session_id", "name": "Session"},
            {"id": "user_id", "name": "User"},
        ],
        get_annotation_labels_for_project=lambda _: [],
        update_column_config_based_on_eval_config=evaluation_columns,
        update_span_column_config_based_on_annotations=lambda columns, _: columns,
    )
    path = Path(__file__).parents[1] / "serializers/bulk_export.py"
    tree = ast.parse(path.read_text())
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "get_export_columns"
        or isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "EXPORT_ROW_FIELDS"
            for target in node.targets
        )
    ]
    namespace = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    columns = namespace["get_export_columns"](row_type, "project")
    ids = [column["id"] for column in columns]
    assert extra <= set(ids)
    assert len(ids) == len(set(ids))
    if row_type == "sessions":
        assert columns[0] == {"id": "session_id", "name": "Saved session"}
    else:
        assert "eval-uuid" in ids
        assert "eval-uuid**yes" not in ids
