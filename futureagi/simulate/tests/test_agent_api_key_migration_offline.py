"""Algorithm-only M2 and M3 tests with a fake historical manager, NOT database proof.

Run directly with python -I. Real Fernet and alias scope; mocked transactions.
The PostgreSQL two-connection suite remains mandatory and NOT_RUN locally.
"""
# ruff: noqa: E402

import copy
import importlib
import io
import sys
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from django.db.migrations import AddField, RemoveField, RunPython
from django.db.migrations.exceptions import IrreversibleError
from django.test import override_settings

from simulate.services.agent_api_key_storage import decrypt_api_key, encrypt_api_key
from simulate.tests._agent_api_key_offline import settings
from tfc.migration_database import delegated_database_alias

M2 = importlib.import_module(
    "simulate.migrations.0103_encrypt_agent_definition_api_key"
)
M3 = importlib.import_module("simulate.migrations.0104_remove_agent_definition_api_key")
STOP_OLD_VERSION = (
    "An agent definition still has an API key that is not stored encrypted. Stop "
    "every process of the old version, restore the database from the backup taken "
    "before this upgrade, and run the upgrade again."
)
KEY_REFUSAL = (
    "INTEGRATION_ENCRYPTION_KEY {problem}. "
    "simulate.0104_remove_agent_definition_api_key decrypts every stored agent API key "
    "with it before it drops the api_key column, so it changed nothing. Set the stable "
    "key that encrypted them and run the upgrade again; if that key is lost, restore "
    "the database from the backup taken before this upgrade, with the key it was "
    "encrypted with, fix the key or the data, and run the upgrade again."
)
UNREADABLE_REFUSAL = (
    "An agent definition's stored API key does not decrypt with this deployment's "
    "INTEGRATION_ENCRYPTION_KEY, so simulate.0104_remove_agent_definition_api_key did "
    "not drop the api_key column and changed nothing. Restore the database from the "
    "backup taken before this upgrade, with the key it was encrypted with, fix the key "
    "or the data, and run the upgrade again."
)
LOCK_WRITES = 'LOCK TABLE "simulate_agent_definition" IN SHARE ROW EXCLUSIVE MODE'


class _State:
    """A migration state stand-in whose historical apps are the fake registry."""

    def __init__(self, apps):
        self.apps = apps

    def clone(self):
        return self

    def clear_delayed_apps_cache(self):
        pass


class Rows:
    def __init__(self, store, selected=None):
        self.store = store
        self.selected = list(store.records) if selected is None else selected

    def using(self, alias):
        assert alias == self.store.alias == delegated_database_alias()
        return self

    def order_by(self, field):
        assert field == "pk"
        return Rows(self.store, sorted(self.selected))

    def filter(self, **kwargs):
        if "pk__gt" in kwargs:
            return Rows(
                self.store, [pk for pk in self.selected if pk > kwargs["pk__gt"]]
            )
        return Rows(self.store, [kwargs["pk"]])

    def exclude(self, **kwargs):
        ((lookup, value),) = kwargs.items()
        field, _, isnull = lookup.partition("__")
        column = {"api_key": 0, "encrypted_api_key": 1}[field]
        records = self.store.records
        if isnull:
            assert isnull == "isnull" and value is True
            return Rows(
                self.store,
                [pk for pk in self.selected if records[pk][column] is not None],
            )
        return Rows(
            self.store, [pk for pk in self.selected if records[pk][column] != value]
        )

    def exists(self):
        self.store.steps.append("exists")
        return bool(self.selected)

    def select_for_update(self):
        assert self.store.in_atomic
        assert delegated_database_alias() == self.store.alias
        return self

    def __getitem__(self, item):
        return [
            SimpleNamespace(
                pk=pk,
                api_key=self.store.records[pk][0],
                encrypted_api_key=self.store.records[pk][1],
            )
            for pk in self.selected[item]
        ]

    def update(self, **kwargs):
        assert self.store.in_atomic
        assert set(kwargs) == {"api_key", "encrypted_api_key"}
        assert kwargs["api_key"] is None
        for pk in self.selected:
            self.store.records[pk] = (kwargs["api_key"], kwargs["encrypted_api_key"])

    def values_list(self, field, *, flat):
        assert field == "encrypted_api_key" and flat is True

        def iterator(*, chunk_size):
            assert delegated_database_alias() == self.store.alias
            assert chunk_size == 250
            assert self.selected == sorted(self.selected)
            self.store.steps.append("decrypt")
            for pk in self.selected:
                value = self.store.records[pk][1]
                assert value not in (None, "")
                yield value

        return SimpleNamespace(iterator=iterator)

    def iterator(self, chunk_size):
        assert delegated_database_alias() == self.store.alias
        return iter(self[:])


class MigrationAlgorithmTests(unittest.TestCase):
    def setUp(self):
        synthetic_key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
        self.enterContext(
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=synthetic_key,
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
            )
        )
        for name in ("socket.socket", "socket.create_connection"):
            guard = patch(name, side_effect=AssertionError("network forbidden"))
            guard.start()
            self.addCleanup(guard.stop)

    @contextmanager
    def migration(self, records, alias="default_direct", vendor="postgresql"):
        store = SimpleNamespace(
            records=copy.deepcopy(records), alias=alias, in_atomic=False, steps=[]
        )
        model = SimpleNamespace(
            _base_manager=Rows(store),
            _meta=SimpleNamespace(db_table="simulate_agent_definition"),
        )
        apps = SimpleNamespace(get_model=lambda app, name: model)

        def execute(sql, params=()):
            assert delegated_database_alias() == alias
            store.steps.append(sql)

        editor = SimpleNamespace(
            connection=SimpleNamespace(alias=alias, vendor=vendor),
            quote_name=lambda name: f'"{name}"',
            execute=execute,
        )

        @contextmanager
        def atomic(*, using):
            assert using == alias == delegated_database_alias()
            before = copy.deepcopy(store.records)
            store.in_atomic = True
            try:
                yield
            except Exception:
                store.records = before
                raise
            finally:
                store.in_atomic = False

        with (
            patch.object(M2.transaction, "atomic", atomic),
            redirect_stdout(io.StringIO()),
        ):
            yield store, apps, editor
        self.assertIsNone(delegated_database_alias())

    def test_exact_raw_prefix_empty_and_idempotent_on_both_aliases(self):
        for alias in ["default_direct", "default"]:
            raw = {
                1: (" raw 雪 ", None),
                2: ("enc::literal", None),
                3: ("", None),
                4: (None, None),
            }
            with self.migration(raw, alias) as (store, apps, editor):
                M2.forwards(apps, editor)
                for pk in [1, 2]:
                    self.assertIsNone(store.records[pk][0])
                    self.assertEqual(
                        M2.decrypt_api_key(store.records[pk][1]), raw[pk][0]
                    )
                self.assertEqual(store.records[3], (None, None))
                before = copy.deepcopy(store.records)
                M2.forwards(apps, editor)
                self.assertEqual(store.records, before)

    def test_existing_ciphertext_is_authenticated_and_conflicts_preserved(self):
        blob = M2.encrypt_api_key("same-raw")
        with self.migration({1: ("same-raw", blob)}) as (store, apps, editor):
            M2.forwards(apps, editor)
            self.assertEqual(store.records[1], (None, blob))
        for legacy, stored in [("disagrees", blob), (None, "enc::corrupt")]:
            original = {1: (legacy, stored)}
            with self.migration(original) as (store, apps, editor):
                with self.assertRaises(ValueError):
                    M2.forwards(apps, editor)
                self.assertEqual(store.records, original)
                self.assertIsNone(delegated_database_alias())

    def test_completed_batch_survives_failure_then_rerun_resumes(self):
        original = {1: ("first", None), 2: ("second", "enc::corrupt")}
        with (
            self.migration(original) as (store, apps, editor),
            patch.object(M2, "BATCH_SIZE", 1),
        ):
            with self.assertRaises(ValueError):
                M2.forwards(apps, editor)
            self.assertIsNone(store.records[1][0])
            self.assertEqual(store.records[2], original[2])
            first = store.records[1]
            store.records[2] = ("second", None)
            M2.forwards(apps, editor)
            self.assertEqual(store.records[1], first)
            self.assertEqual(M2.decrypt_api_key(store.records[2][1]), "second")

    def test_missing_key_rolls_back_current_batch(self):
        original = {1: ("preserved", None)}
        settings.INTEGRATION_ENCRYPTION_KEY = ""
        with self.migration(original) as (store, apps, editor):
            with self.assertRaisesRegex(
                # The preflight refuses before any batch without a persistent key.
                ValueError,
                r"^Agent credential migration requires a valid persistent "
                r"INTEGRATION_ENCRYPTION_KEY shared by all processes and restarts; "
                r"configure it before retrying \(not an ephemeral key\)$",
            ):
                M2.forwards(apps, editor)
            self.assertEqual(store.records, original)

    def test_reverse_refuses_every_nonempty_ciphertext_including_corrupt(self):
        for blob in [M2.encrypt_api_key("retained"), "enc::corrupt"]:
            with self.migration({1: (None, blob)}) as (store, apps, editor):
                with self.assertRaises(IrreversibleError):
                    M2.backwards(apps, editor)
                self.assertEqual(store.records[1], (None, blob))
        with self.migration({1: (None, None)}) as (_, apps, editor):
            M2.backwards(apps, editor)

    def test_fenced_schema_graph_has_one_nonatomic_data_step(self):
        from tfc.migration_bridge import (
            LEGACY_APPLIED_NAMES,
            SkipDatabaseIfLegacyApplied,
        )

        m1 = importlib.import_module(
            "simulate.migrations.0102_agent_definition_encrypted_api_key"
        ).Migration
        m3 = importlib.import_module(
            "simulate.migrations.0104_remove_agent_definition_api_key"
        ).Migration
        for name, migration in (
            ("0102_agent_definition_encrypted_api_key", m1),
            ("0103_encrypt_agent_definition_api_key", M2.Migration),
            ("0104_remove_agent_definition_api_key", m3),
        ):
            self.assertEqual(len(migration.operations), 1)
            envelope = migration.operations[0]
            self.assertIsInstance(envelope, SkipDatabaseIfLegacyApplied)
            self.assertEqual(envelope.legacy, LEGACY_APPLIED_NAMES[("simulate", name)])

        m1_operations = m1.operations[0].operations
        m2_operations = M2.Migration.operations[0].operations
        m3_operations = m3.operations[0].operations
        self.assertIsInstance(m1_operations[0], AddField)
        self.assertEqual(m1_operations[0].name, "encrypted_api_key")
        self.assertFalse(m1_operations[0].field.editable)
        self.assertEqual(len(m3_operations), 2)
        self.assertIsInstance(m3_operations[0], RunPython)
        self.assertIs(m3_operations[0].reverse_code, RunPython.noop)
        self.assertIsInstance(m3_operations[1], RemoveField)
        self.assertEqual(m3_operations[1].name, "api_key")
        self.assertEqual(len(m2_operations), 1)
        self.assertIsInstance(m2_operations[0], RunPython)
        self.assertIs(m2_operations[0].reverse_code, M2.backwards)
        self.assertFalse(M2.Migration.atomic)
        self.assertFalse(m2_operations[0].atomic)
        # Batched encryption must not run inside one transaction.
        self.assertIsNot(M2.Migration.operations[0].atomic, True)

    def remove_key_column(self, records, vendor="postgresql"):
        """Run 0104's envelope over fake rows, with the column drop itself mocked.

        Returns the rows afterwards, how many times the drop ran, the ValueError
        raised, if any, and the lock, check, decrypt and drop steps in order.
        """
        from tfc.migration_bridge import SkipDatabaseIfLegacyApplied

        (envelope,) = M3.Migration.operations
        drop = envelope.operations[-1]
        error = None
        with (
            self.migration(records, vendor=vendor) as (store, apps, editor),
            patch.object(
                SkipDatabaseIfLegacyApplied, "_legacy_applied", return_value=False
            ),
            patch.object(drop, "state_forwards"),
            patch.object(
                drop,
                "database_forwards",
                side_effect=lambda *args: store.steps.append("drop"),
            ) as dropped,
        ):
            state = _State(apps)
            try:
                envelope.database_forwards("simulate", editor, state, state)
            except ValueError as exc:
                error = exc
        return store.records, dropped.call_count, error, store.steps

    def test_0104_refuses_when_one_ciphertext_is_corrupted(self):
        blob = encrypt_api_key("to-be-damaged")
        replacement = "BBB" if blob[25:28] == "AAA" else "AAA"
        for damage, damaged in (
            ("overwritten", blob[:25] + replacement + blob[28:]),
            ("wrong-prefix", "not-an-encrypted-value"),
            ("truncated", blob[:-12]),
        ):
            with self.subTest(damage=damage):
                records = {
                    1: (None, encrypt_api_key("first")),
                    2: (None, encrypt_api_key("second")),
                    3: ("", damaged),
                }
                after, drops, error, steps = self.remove_key_column(records)
                self.assertIsInstance(error, ValueError)
                self.assertEqual(str(error), UNREADABLE_REFUSAL)
                self.assertEqual(drops, 0)
                self.assertEqual(after, records)
                self.assertEqual(steps, [LOCK_WRITES, "exists", "decrypt"])

    def test_0104_refuses_invalid_key_before_any_step(self):
        records = {
            1: (None, encrypt_api_key("written-by-0103")),
            2: ("written-after-0103", None),
        }
        original_key = settings.INTEGRATION_ENCRYPTION_KEY
        for shape, key, ephemeral, problem in (
            ("unset", "", False, "is not set"),
            ("ephemeral", original_key, True, "is made up for this process"),
            (
                "malformed",
                "not-a-fernet-key",
                False,
                "is not a valid Fernet key (32 url-safe base64-encoded bytes)",
            ),
        ):
            with override_settings(
                INTEGRATION_ENCRYPTION_KEY=key,
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=ephemeral,
            ):
                for original in (records, {}):
                    with self.subTest(shape=shape, empty=not original):
                        after, drops, error, steps = self.remove_key_column(original)
                        self.assertEqual(steps, [])
                        self.assertIsInstance(error, ValueError)
                        self.assertEqual(
                            str(error), KEY_REFUSAL.format(problem=problem)
                        )
                        self.assertEqual(drops, 0)
                        self.assertEqual(after, original)

    def test_0104_drops_the_column_and_keeps_every_readable_value(self):
        records = {
            4: (None, encrypt_api_key(" 雪 ")),
            3: ("", ""),
            2: (None, None),
            1: (None, encrypt_api_key("first")),
        }
        after, drops, error, _ = self.remove_key_column(records)
        self.assertIsNone(error)
        self.assertEqual(drops, 1)
        self.assertEqual(after, records)
        self.assertEqual(
            {pk: decrypt_api_key(blob) for pk, (_, blob) in after.items()},
            {4: " 雪 ", 3: "", 2: "", 1: "first"},
        )

    def test_0104_checks_plaintext_then_reads_ciphertext_before_drop(self):
        records = {1: (None, encrypt_api_key("readable"))}
        _, _, error, steps = self.remove_key_column(records)
        self.assertIsNone(error)
        self.assertEqual(steps, [LOCK_WRITES, "exists", "decrypt", "drop"])

    def test_key_column_removal_refuses_while_a_key_is_not_stored_encrypted(self):
        records = {
            1: (None, M2.encrypt_api_key("moved")),
            2: ("written-after-the-move", None),
        }
        after, drops, error, steps = self.remove_key_column(records)
        self.assertEqual(str(error), STOP_OLD_VERSION)
        self.assertEqual(drops, 0)
        self.assertEqual(after, records)
        self.assertEqual(steps, [LOCK_WRITES, "exists"])

    def test_key_column_removal_drops_the_column_when_every_key_is_empty(self):
        records = {
            1: (None, M2.encrypt_api_key("moved")),
            2: ("", None),
            3: (None, None),
        }
        after, drops, error, _ = self.remove_key_column(records)
        self.assertIsNone(error)
        self.assertEqual(drops, 1)
        self.assertEqual(after, records)

    def test_key_column_check_holds_writes_first_on_postgresql_only(self):
        records = {1: (None, M2.encrypt_api_key("moved")), 2: ("", None)}
        for vendor, expected_prefix in (
            ("postgresql", [LOCK_WRITES, "exists"]),
            ("sqlite", ["exists"]),
        ):
            with self.subTest(vendor=vendor):
                after, _, error, steps = self.remove_key_column(records, vendor)
                self.assertIsNone(error)
                self.assertEqual(steps[: len(expected_prefix)], expected_prefix)
                self.assertEqual(steps.count(LOCK_WRITES), int(vendor == "postgresql"))
                self.assertEqual(steps[-1], "drop")
                self.assertEqual(after, records)

    def test_key_column_lock_check_and_drop_share_one_transaction(self):
        # Django runs every operation of an atomic migration in one transaction
        # on PostgreSQL, so the lock lasts from the check until the drop commits.
        self.assertIs(M3.Migration.atomic, True)

    def test_key_column_declaration_states_the_refusal_and_the_lock(self):
        mitigation = M3.UPDATE_SAFETY["mitigation"]
        self.assertIn(STOP_OLD_VERSION, mitigation)
        self.assertIn("IN SHARE ROW EXCLUSIVE MODE", mitigation)

    def test_key_column_removal_is_skipped_where_the_earlier_name_is_recorded(self):
        from tfc.migration_bridge import SkipDatabaseIfLegacyApplied

        (envelope,) = M3.Migration.operations
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    SkipDatabaseIfLegacyApplied, "_legacy_applied", return_value=True
                )
            )
            steps = [
                stack.enter_context(patch.object(operation, "database_forwards"))
                for operation in envelope.operations
            ]
            envelope.database_forwards("simulate", None, None, None)
        for step in steps:
            step.assert_not_called()


if __name__ == "__main__":
    unittest.main()
