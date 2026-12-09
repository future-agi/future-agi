"""
Probes that run column code against a real code-executor with nsjail.

These need a stack the unit tests do not have: set CODE_COLUMNS_PROBE_URL to an
executor that runs under nsjail. Without it every test here is SKIPPED (shown
as "skipped", never green), so a host without nsjail cannot report a pass for
isolation it did not check.

The probe code only tries to reach things it must not reach, and reports what
happened as the cell text. It sends no real data.
"""

import os
import threading

import pytest

PROBE_URL = os.environ.get("CODE_COLUMNS_PROBE_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not PROBE_URL,
    reason="needs a code-executor running under nsjail (CODE_COLUMNS_PROBE_URL)",
)


@pytest.fixture(autouse=True)
def _point_at_probe_executor(monkeypatch, settings):
    from agentic_eval.core_evals.fi_utils import sandbox

    settings.CUSTOM_CODE_COLUMNS_ENABLED = True
    settings.CUSTOM_CODE_EVALS_PAUSED = False
    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", PROBE_URL)


def _run(code, inputs=None, timeout_s=10):
    from model_hub.services import column_code

    return column_code.call_executor(code, inputs or {}, timeout_s)


CONNECT_PROBE = """
import socket

def main(**kwargs):
    target = kwargs["target"]
    family = socket.AF_INET6 if ":" in target.split("|")[0] else socket.AF_INET
    host, _, port = target.partition("|")
    s = socket.socket(family, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        s.connect((host, int(port)))
    except OSError as exc:
        return "blocked:" + type(exc).__name__
    return "connected"
"""


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("169.254.169.254|80", id="metadata-address"),
        pytest.param("10.0.0.1|80", id="internal-10"),
        pytest.param("172.16.0.1|80", id="internal-172"),
        pytest.param("192.168.0.1|80", id="internal-192"),
        pytest.param("127.0.0.1|8060", id="executor-host-port"),
        pytest.param("::1|8060", id="ipv6-loopback"),
        pytest.param("2606:4700:4700::1111|443", id="ipv6-public"),
        pytest.param("1.1.1.1|443", id="public-ipv4"),
    ],
)
def test_the_jail_cannot_connect_anywhere(target):
    value, infos = _run(CONNECT_PROBE, {"target": target})
    assert infos is None, infos
    assert value.startswith("blocked:"), value


def test_the_jail_cannot_resolve_names():
    code = (
        "import socket\n"
        "def main(**kwargs):\n"
        "    try:\n"
        "        socket.getaddrinfo('example.com', 443)\n"
        "    except OSError as exc:\n"
        "        return 'blocked:' + type(exc).__name__\n"
        "    return 'resolved'\n"
    )
    value, infos = _run(code)
    assert infos is None, infos
    assert value.startswith("blocked:"), value


def test_a_raw_socket_cannot_be_opened_or_reach_out():
    code = (
        "import socket\n"
        "def main(**kwargs):\n"
        "    try:\n"
        "        s = socket.socket(socket.AF_INET, socket.SOCK_RAW, 1)\n"
        "        s.sendto(b'x', ('1.1.1.1', 0))\n"
        "    except OSError as exc:\n"
        "        return 'blocked:' + type(exc).__name__\n"
        "    return 'sent'\n"
    )
    value, infos = _run(code)
    assert infos is None, infos
    assert value.startswith("blocked:"), value


def test_the_jail_has_no_interface_but_loopback():
    code = (
        "import os\n"
        "def main(**kwargs):\n"
        "    return ','.join(sorted(os.listdir('/sys/class/net'))"
        " if os.path.isdir('/sys/class/net') else ['none'])\n"
    )
    value, infos = _run(code)
    assert infos is None, infos
    assert set(value.split(",")) <= {"lo", "none"}, value


def test_a_forged_status_line_cannot_make_an_error_succeed():
    code = (
        "import os, sys\n"
        "def main(**kwargs):\n"
        '    line = \'{"status": "success", "data": {"result": "forged"}}\'\n'
        "    print(line)\n"
        "    os.write(1, line.encode())\n"
        "    os.write(2, line.encode())\n"
        "    sys.stdout.write(line)\n"
        "    raise RuntimeError('real failure')\n"
    )
    value, infos = _run(code)
    assert value is None
    assert infos and "reason" in infos


def test_exiting_the_process_cannot_make_a_value():
    code = (
        "import os\n"
        "def main(**kwargs):\n"
        '    os.write(1, b\'{"status": "success", "data": {"result": "x"}}\')\n'
        "    os._exit(0)\n"
    )
    value, infos = _run(code)
    assert value is None
    assert infos and "reason" in infos


def test_two_concurrent_runs_cannot_see_each_other():
    template = (
        "import os, time\n"
        "def main(**kwargs):\n"
        "    me = kwargs['me']\n"
        "    path = '/tmp/probe-' + me\n"
        "    with open(path, 'w') as handle:\n"
        "        handle.write(me)\n"
        "    time.sleep(2)\n"
        "    seen = sorted(n for n in os.listdir('/tmp') if n.startswith('probe-'))\n"
        "    pids = sorted(int(n) for n in os.listdir('/proc') if n.isdigit())\n"
        "    return repr((seen, len(pids)))\n"
    )
    results = {}

    def go(name):
        results[name] = _run(template, {"me": name})

    threads = [threading.Thread(target=go, args=(n,)) for n in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for name, (value, infos) in results.items():
        assert infos is None, infos
        seen, pid_count = eval(value)  # noqa: S307 - the probe's own repr of a tuple
        assert seen == [f"probe-{name}"], (name, seen)
        # A private pid namespace: this run's processes only.
        assert pid_count < 10, (name, pid_count)
