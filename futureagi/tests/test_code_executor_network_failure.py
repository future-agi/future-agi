"""The executor says which network failure an eval hit, from the failure text and
the SAME address policy egress_guard enforces: a destination in the rejected ranges
(DENIED_CIDRS plus CODE_EXECUTOR_INTERNAL_CIDRS), a port outside
CODE_EXECUTOR_EGRESS_PORTS, a name that does not resolve, or anything else. The
classification is a typed field the runner sets itself on the answer; nothing an
eval prints can set it."""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

EXECUTOR = Path(__file__).resolve().parents[1] / "code-executor"
PUBLIC_IP = "93.184.216.34"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_server():
    guard = load_module("egress_guard", EXECUTOR / "egress_guard.py")
    stubs = {"falcon": SimpleNamespace(App=mock.Mock), "egress_guard": guard}
    with mock.patch.dict(sys.modules, stubs):
        return load_module(
            "executor_network_failure_under_test", EXECUTOR / "server.py"
        )


def refused(host, port):
    return (
        f"Runtime error: HTTPConnectionPool(host='{host}', port={port}): Max retries "
        "exceeded with url: / (Caused by NewConnectionError('<urllib3.connection."
        "HTTPConnection object>: Failed to establish a new connection: "
        "[Errno 111] Connection refused'))"
    )


def unresolved(host):
    return (
        f"Runtime error: HTTPSConnectionPool(host='{host}', port=443): Max retries "
        'exceeded with url: / (Caused by NameResolutionError("Failed to resolve '
        f"'{host}' ([Errno -2] Name or service not known)\"))"
    )


class NetworkFailureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = load_server()

    def classify(self, text, resolves_to=()):
        with mock.patch.object(
            self.server, "_resolve_addresses", return_value=list(resolves_to)
        ):
            return self.server._network_failure(text)

    def test_a_docker_network_address_is_a_private_destination(self):
        self.assertEqual(
            self.classify(refused("172.18.0.5", 80)),
            {"case": "private", "host": "172.18.0.5", "port": 80},
        )

    def test_a_ten_dot_address_is_a_private_destination(self):
        self.assertEqual(
            self.classify(refused("10.1.2.3", 443)),
            {"case": "private", "host": "10.1.2.3", "port": 443},
        )

    def test_node_connect_errors_name_the_address(self):
        self.assertEqual(
            self.classify("Runtime error: connect ECONNREFUSED 169.254.169.254:80"),
            {"case": "private", "host": "169.254.169.254", "port": 80},
        )

    def test_a_name_that_resolves_to_an_internal_address_is_private(self):
        self.assertEqual(
            self.classify(refused("internal.example", 443), resolves_to=["10.0.0.7"]),
            {"case": "private", "host": "internal.example", "port": 443},
        )

    def test_a_non_public_ipv6_address_is_private(self):
        self.assertEqual(self.classify(refused("fd00::1", 443))["case"], "private")

    def test_a_port_outside_the_egress_ports_on_a_public_address_is_a_port_case(self):
        self.assertEqual(
            self.classify(refused(PUBLIC_IP, 8080)),
            {"case": "port", "host": PUBLIC_IP, "port": 8080},
        )

    def test_the_egress_ports_setting_decides_which_ports_are_allowed(self):
        with mock.patch.object(self.server, "FALLBACK_EGRESS_PORTS", (80, 443, 8080)):
            self.assertEqual(
                self.classify(refused(PUBLIC_IP, 8080))["case"], "unreachable"
            )

    def test_the_internal_cidrs_setting_extends_the_private_ranges(self):
        with mock.patch.dict(
            "os.environ", {"CODE_EXECUTOR_INTERNAL_CIDRS": "93.184.216.0/24"}
        ):
            self.assertEqual(self.classify(refused(PUBLIC_IP, 443))["case"], "private")

    def test_a_failed_name_lookup_is_a_resolve_case(self):
        self.assertEqual(
            self.classify(unresolved("nope.example")),
            {"case": "resolve", "host": "nope.example", "port": 443},
        )

    def test_a_node_lookup_failure_is_a_resolve_case(self):
        self.assertEqual(
            self.classify("Runtime error: getaddrinfo ENOTFOUND nope.example"),
            {"case": "resolve", "host": "nope.example", "port": None},
        )

    def test_a_refused_connection_to_a_public_address_is_unreachable(self):
        self.assertEqual(
            self.classify(refused(PUBLIC_IP, 443)),
            {"case": "unreachable", "host": PUBLIC_IP, "port": 443},
        )

    def test_a_name_that_does_not_resolve_in_the_runner_is_unreachable(self):
        self.assertEqual(
            self.classify(refused("flaky.example", 443), resolves_to=[])["case"],
            "unreachable",
        )

    def test_a_failure_without_a_host_has_a_case_and_no_host(self):
        failure = self.classify("Runtime error: [Errno -2] Name or service not known")
        self.assertEqual(failure, {"case": "resolve", "host": None, "port": None})

    def test_a_host_is_cleaned_and_capped(self):
        failure = self.classify(unresolved("a b" + "c" * 300 + ".example"))
        self.assertIsNotNone(failure)
        self.assertNotIn("\n", failure["host"] or "")
        self.assertLessEqual(len(failure["host"] or ""), 100)

    def test_other_errors_are_not_network_failures(self):
        for text in (
            "Runtime error: division by zero",
            "Runtime error: Connection refused",
            "Timeout after 30s",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.classify(text))


class NetworkFailureEnvelopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = load_server()

    def test_the_runner_sets_the_field_on_a_network_error(self):
        result = {"status": "error", "data": refused(PUBLIC_IP, 8080)}
        out = self.server._with_network_failure(result)
        self.assertEqual(
            out[self.server.NETWORK_FAILURE_KEY],
            {"case": "port", "host": PUBLIC_IP, "port": 8080},
        )

    def test_a_field_an_eval_printed_is_replaced_not_kept(self):
        spoof = {"case": "private", "host": "evil", "port": 1}
        result = {
            "status": "error",
            "data": "Runtime error: division by zero",
            self.server.NETWORK_FAILURE_KEY: spoof,
        }
        out = self.server._with_network_failure(result)
        self.assertNotIn(self.server.NETWORK_FAILURE_KEY, out)

    def test_a_successful_answer_never_carries_the_field(self):
        result = {
            "status": "success",
            "data": refused(PUBLIC_IP, 8080),
            self.server.NETWORK_FAILURE_KEY: {"case": "private"},
        }
        self.assertNotIn(
            self.server.NETWORK_FAILURE_KEY, self.server._with_network_failure(result)
        )
