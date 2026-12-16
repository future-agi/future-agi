"""Isolated source-method coverage; NOT Django/DB/ACL integration evidence.

Run directly with python3 to avoid the unavailable application conftest stack.
The actual model/serializer/view/migration methods run against in-process stubs.
"""

import ast
import hashlib
import secrets
import unittest
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def source_node(path, name):
    return next(
        n
        for n in ast.parse((ROOT / path).read_text()).body
        if getattr(n, "name", None) == name
    )


def load_node(node, namespace):
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
            "<isolated-source>",
            "exec",
        ),
        namespace,
    )
    return namespace[node.name]


class StoredModel:
    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields") or [
            "token",
            "token_hash",
            "is_active",
            "revoked_at",
        ]
        for field in fields:
            self.stored[field] = getattr(self, field)


class Q:
    def __init__(self, **kwargs):
        self.matches = lambda row: all(row.get(k) == v for k, v in kwargs.items())

    def combine(self, predicate):
        result = Q()
        result.matches = predicate
        return result

    def __and__(self, other):
        return self.combine(lambda row: self.matches(row) and other.matches(row))

    def __or__(self, other):
        return self.combine(lambda row: self.matches(row) or other.matches(row))

    def __invert__(self):
        return self.combine(lambda row: not self.matches(row))


class MemoryRows:
    def __init__(self, rows):
        self.rows = rows

    def using(self, alias):
        return self

    def filter(self, **kwargs):
        return MemoryRows(
            [
                row
                for row in self.rows
                if all(row.get(k) == v for k, v in kwargs.items())
            ]
        )

    def iterator(self, **kwargs):
        return iter(SimpleNamespace(**row) for row in self.rows)

    def update(self, **kwargs):
        for row in self.rows:
            row.update(kwargs)

    def get(self, predicate, **kwargs):
        rows = [row for row in self.filter(**kwargs).rows if predicate.matches(row)]
        if len(rows) != 1:
            raise LookupError("No matching link")
        return rows[0]


class TraceShareHashIsolatedTests(unittest.TestCase):
    def setUp(self):
        node = source_node("models/shared_link.py", "SharedLink")
        node.body = [n for n in node.body if isinstance(n, ast.FunctionDef)]
        self.model = load_node(
            node,
            {
                "BaseModel": StoredModel,
                "ResourceType": SimpleNamespace(TRACE="trace"),
                "hashlib": hashlib,
                "generate_share_token": lambda: secrets.token_urlsafe(32),
                "timezone": SimpleNamespace(now=lambda: NOW),
            },
        )
        self.link = self.model()
        self.link.__dict__.update(
            resource_type="trace",
            token="synthetic-issued",
            token_hash=None,
            token_revision=1,
            is_active=True,
            revoked_at=None,
            expires_at=None,
            deleted=False,
            stored={},
        )

    def serializer(self, context):
        node = source_node("serializers/shared_link.py", "SharedLinkTokenSerializer")
        node.body = [n for n in node.body if isinstance(n, ast.FunctionDef)]
        cls = load_node(
            node,
            {
                "serializers": SimpleNamespace(ModelSerializer=object),
                "ResourceType": SimpleNamespace(TRACE="trace"),
            },
        )
        serializer = cls()
        serializer.context = context
        return serializer

    def resolve(self, rows, token):
        return load_node(
            source_node("views/shared_link.py", "_get_shared_link_by_token"),
            {
                "SharedLink": SimpleNamespace(
                    _base_manager=MemoryRows(rows), DoesNotExist=LookupError
                ),
                "models": SimpleNamespace(Q=Q),
                "ResourceType": SimpleNamespace(TRACE="trace"),
                "hashlib": hashlib,
                "force_primary": nullcontext,
            },
        )(token)

    def test_trace_save_persists_hash_only_and_issuance_is_transient(self):
        self.link.save()
        self.assertIsNone(self.link.stored["token"])
        self.assertEqual(
            self.link.stored["token_hash"],
            hashlib.sha256(b"synthetic-issued").hexdigest(),
        )
        self.assertEqual(self.link.token, "synthetic-issued")
        self.assertIsNone(self.link.share_url_path)
        self.link.token = None  # Simulate a database refresh.
        self.link.save()
        self.assertIsNone(self.link.token)

    def test_rotation_changes_digest_and_keeps_only_new_bearer_resolvable(self):
        self.link.save()
        old_hash = self.link.token_hash
        new = self.link.rotate_trace_token()
        self.assertEqual(len(new), 43)
        self.assertNotEqual(self.link.token_hash, old_hash)
        self.assertEqual(self.link.stored["token_revision"], 2)
        row = dict(self.link.stored, resource_type="trace", deleted=False)
        self.assertIs(self.resolve([row], new), row)
        for invalid in ("synthetic-issued", self.link.token_hash):
            with self.assertRaises(LookupError):
                self.resolve([row], invalid)

    def test_trace_serializer_requires_explicit_issuance_context(self):
        self.link.save()
        regular = self.serializer({})
        self.assertIsNone(regular.get_token(self.link))
        self.assertIsNone(regular.get_share_url(self.link))
        issued = self.serializer({"issued_token": self.link._issued_token})
        self.assertEqual(issued.get_token(self.link), "synthetic-issued")
        self.assertEqual(issued.get_share_url(self.link), "/shared/synthetic-issued")
        for name in ("SharedLinkListSerializer", "SharedLinkDetailSerializer"):
            node = source_node("serializers/shared_link.py", name)
            self.assertEqual(node.bases[0].id, "SharedLinkTokenSerializer")

    def test_nontrace_save_resolve_and_serialization_unchanged(self):
        self.link.resource_type = "project"
        self.link.save()
        self.assertEqual(self.link.stored["token"], "synthetic-issued")
        self.assertIsNone(self.link.stored["token_hash"])
        self.assertEqual(self.serializer({}).get_token(self.link), "synthetic-issued")
        row = dict(self.link.stored, resource_type="project", deleted=False)
        self.assertIs(self.resolve([row], "synthetic-issued"), row)

    def test_migration_keeps_old_urls_and_nontrace_rows(self):
        rows = [
            {
                "pk": 1,
                "resource_type": "trace",
                "token": "synthetic-old",
                "is_active": True,
            },
            {
                "pk": 2,
                "resource_type": "project",
                "token": "synthetic-project",
                "is_active": True,
            },
            {
                "pk": 3,
                "resource_type": "trace",
                "token": "synthetic-revoked",
                "is_active": False,
                "updated_at": NOW,
            },
        ]
        manager = MemoryRows(rows)
        migrate = load_node(
            source_node(
                "migrations/0144_trace_share_token_hash.py",
                "hash_existing_trace_tokens",
            ),
            {"hashlib": hashlib},
        )
        migrate(
            SimpleNamespace(
                get_model=lambda *args: SimpleNamespace(_base_manager=manager)
            ),
            SimpleNamespace(connection=SimpleNamespace(alias="fixture")),
        )
        self.assertIsNone(rows[0]["token"])
        self.assertEqual(rows[1]["token"], "synthetic-project")
        self.assertNotIn("token_hash", rows[1])
        self.assertEqual(rows[2]["revoked_at"], NOW)
        self.assertIs(
            self.resolve([dict(rows[0], deleted=False)], "synthetic-old")["token"], None
        )
        with self.assertRaises(LookupError):
            self.resolve([dict(rows[0], deleted=False)], rows[0]["token_hash"])

    def test_revoked_timestamp_alone_blocks_access(self):
        self.link.revoked_at = NOW
        self.assertFalse(self.link.is_accessible)

    def view(self):
        node = source_node("views/shared_link.py", "SharedLinkViewSet")
        node.bases = []
        node.body = [
            n
            for n in node.body
            if isinstance(n, ast.FunctionDef)
            and n.name in {"rotate", "destroy", "partial_update"}
        ]
        for method in node.body:
            method.decorator_list = []
        serializer = lambda **kwargs: SimpleNamespace(  # noqa: E731
            validated_data=kwargs["data"], is_valid=lambda **kw: None
        )
        cls = load_node(
            node,
            {
                "ResourceType": SimpleNamespace(TRACE="trace"),
                "timezone": SimpleNamespace(now=lambda: NOW),
                "SharedLinkUpdateSerializer": serializer,
                "SharedLinkDetailSerializer": lambda *args, **kw: SimpleNamespace(
                    data={}
                ),
            },
        )
        view = cls()
        view.get_object = Mock(return_value=self.link)
        view._gm = SimpleNamespace(
            success_response=lambda data: ("ok", data),
            bad_request=lambda message: ("bad", message),
        )
        return view

    def test_revoke_is_irreversible_and_rotation_fails_closed(self):
        self.link.save()
        view = self.view()
        self.assertEqual(view.destroy(None)[0], "ok")
        self.assertEqual(self.link.revoked_at, NOW)
        self.assertFalse(self.link.is_active)
        self.assertEqual(
            view.partial_update(SimpleNamespace(data={"is_active": True}))[0], "bad"
        )
        self.assertEqual(view.rotate(None)[0], "bad")
        self.assertFalse(self.link.is_accessible)
        self.assertEqual(view.get_object.call_count, 3)

    def test_rotation_rejects_expired_and_nontrace(self):
        view = self.view()
        self.link.expires_at = datetime(2020, 1, 1, tzinfo=UTC)
        self.assertEqual(view.rotate(None)[0], "bad")
        self.link.expires_at = None
        self.link.resource_type = "project"
        self.assertEqual(view.rotate(None)[0], "bad")


if __name__ == "__main__":
    unittest.main()
