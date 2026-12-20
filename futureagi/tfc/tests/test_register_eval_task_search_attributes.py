import asyncio
from io import StringIO
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from django.core.management.base import CommandError
from temporalio.service import RPCError, RPCStatusCode

from tfc.management.commands import register_eval_task_search_attributes as registrar


def rpc_error(status):
    return RPCError(status.name, status, b"")


class OneShotRegistrationTests(TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict("os.environ", SERVICE_TYPE="temporal-search-attributes")
        )
        self.connect = self.enterContext(
            patch.object(registrar, "get_client", new_callable=AsyncMock)
        )
        self.register = self.enterContext(
            patch.object(
                registrar, "register_search_attributes", new_callable=AsyncMock
            )
        )
        self.sleep = self.enterContext(
            patch.object(asyncio, "sleep", new_callable=AsyncMock)
        )
        self.output = StringIO()
        self.command = registrar.Command(stdout=self.output)

    def test_transient_errors_then_success(self):
        self.connect.side_effect = [TimeoutError(), object(), object()]
        self.register.side_effect = [rpc_error(RPCStatusCode.DEADLINE_EXCEEDED), True]
        self.command.handle()
        self.assertIn("Registered search attributes:", self.output.getvalue())
        self.assertEqual(self.connect.await_count, 3)
        self.assertEqual(self.register.await_count, 2)
        self.assertEqual(self.sleep.await_count, 2)

    def test_connect_runtime_error_twice_then_success(self):
        client = object()
        self.connect.side_effect = [
            RuntimeError("Failed client connect"),
            RuntimeError("Failed client connect"),
            client,
        ]
        self.register.return_value = True

        self.command.handle()

        self.assertEqual(self.connect.await_count, 3)
        self.assertEqual(self.sleep.await_count, 2)
        self.register.assert_awaited_once_with(client, registrar.TEMPORAL_NAMESPACE)
        self.assertIn("Registered search attributes:", self.output.getvalue())

    def test_connect_runtime_error_exhausts_budget(self):
        self.connect.side_effect = RuntimeError("Failed client connect")
        with self.assertRaisesRegex(CommandError, f"{registrar.MAX_ATTEMPTS} attempts"):
            self.command.handle()
        self.assertEqual(self.connect.await_count, registrar.MAX_ATTEMPTS)
        self.assertEqual(self.sleep.await_count, registrar.MAX_ATTEMPTS - 1)
        self.register.assert_not_awaited()

    def test_connect_value_error_is_final(self):
        self.connect.side_effect = ValueError("invalid target URL")
        with self.assertRaisesRegex(ValueError, "invalid target URL"):
            self.command.handle()
        self.connect.assert_awaited_once()
        self.sleep.assert_not_awaited()
        self.register.assert_not_awaited()

    def test_connect_timeout_on_last_attempt_is_command_error(self):
        self.connect.side_effect = TimeoutError()
        with self.assertRaisesRegex(
            CommandError, rf"{registrar.MAX_ATTEMPTS} attempts.*TimeoutError"
        ):
            self.command.handle()
        self.assertEqual(self.connect.await_count, registrar.MAX_ATTEMPTS)
        self.assertEqual(self.sleep.await_count, registrar.MAX_ATTEMPTS - 1)
        self.register.assert_not_awaited()

    def test_mismatch_after_connect_retry_is_final(self):
        client = object()
        self.connect.side_effect = [RuntimeError("Failed client connect"), client]
        self.register.side_effect = RuntimeError("expected Keyword, found Text")
        with self.assertRaisesRegex(RuntimeError, "expected Keyword, found Text"):
            self.command.handle()
        self.assertEqual(self.connect.await_count, 2)
        self.register.assert_awaited_once_with(client, registrar.TEMPORAL_NAMESPACE)
        self.sleep.assert_awaited_once()

    def test_unavailable_exhausts_budget(self):
        self.register.side_effect = rpc_error(RPCStatusCode.UNAVAILABLE)
        with self.assertRaisesRegex(CommandError, "12 attempts"):
            self.command.handle()
        self.assertEqual(self.register.await_count, 12)
        self.assertEqual(self.sleep.await_count, 11)

    def test_hung_connection_and_registration_have_deadlines(self):
        missing_deadlines = []

        async def stall(operation):
            # Record a missing deadline outside the command's exception handlers.
            try:
                async with asyncio.timeout(1):
                    await asyncio.Future()
            except TimeoutError:
                missing_deadlines.append(operation)

        async def connect():
            if self.connect.await_count == 1:
                await stall("connect")
            return object()

        async def register(client, namespace):
            if self.register.await_count == 1:
                await stall("register")
            return False

        self.connect.side_effect = connect
        self.register.side_effect = register
        with patch.object(registrar, "ATTEMPT_TIMEOUT_SECONDS", 0.01):
            self.command.handle()
        self.assertEqual(missing_deadlines, [], "Temporal call exceeded its deadline")
        self.assertEqual(self.connect.await_count, 3)
        self.assertEqual(self.register.await_count, 2)
        self.assertIn("already registered", self.output.getvalue())

    def test_register_type_mismatch_is_final(self):
        self.register.side_effect = RuntimeError("expected Keyword, found Text")
        with self.assertRaisesRegex(RuntimeError, "expected Keyword, found Text"):
            self.command.handle()
        self.connect.assert_awaited_once()
        self.register.assert_awaited_once()
        self.sleep.assert_not_awaited()

    def test_refusal_after_transient_is_final(self):
        refusal = rpc_error(RPCStatusCode.PERMISSION_DENIED)
        self.register.side_effect = [rpc_error(RPCStatusCode.UNAVAILABLE), refusal]
        with self.assertRaises(RPCError) as cm:
            self.command.handle()
        self.assertIs(cm.exception, refusal)
        self.assertEqual(self.register.await_count, 2)
