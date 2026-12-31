"""Wait until every pod of an earlier release is gone (templates/post-upgrade-job.yaml).

    wait_for_rollout.py SECONDS CURRENT COMPONENT=SERVICE...

CURRENT and each SERVICE are headless Services of templates/post-upgrade-gate.yaml:
SERVICE resolves to every pod of its component, ready or not, and CURRENT to the
pods of all components that carry this release's label. The rollout is over when
every component has pods and each of them is in CURRENT, in several checks in a
row (a DNS answer may be cached). A name that does not resolve counts as not yet.
Exits 0 then, and 1 when SECONDS pass first. Standard library only.
"""

import socket
import sys
import time

CHECKS = 6
INTERVAL = 10.0


def addresses(name):
    try:
        found = socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except OSError:
        return set()
    return {row[4][0] for row in found}


def unfinished(current, components):
    """The components with no pod yet or with a pod of an earlier release."""
    ready = addresses(current)
    waiting = []
    for component, service in components:
        pods = addresses(service)
        if not pods or pods - ready:
            waiting.append(component)
    return waiting


def main(arguments):
    seconds, current = float(arguments[0]), arguments[1]
    components = [item.split("=", 1) for item in arguments[2:]]
    deadline = time.monotonic() + seconds
    passed, reported = 0, None
    while True:
        waiting = unfinished(current, components)
        passed = 0 if waiting else passed + 1
        if passed == CHECKS:
            print("Every pod runs this release.", flush=True)
            return 0
        if waiting and waiting != reported:
            print("Waiting for the rollout of: " + ", ".join(waiting), flush=True)
            reported = waiting
        if time.monotonic() + INTERVAL > deadline:
            names = ", ".join(waiting) or "the checks did not finish"
            print("Still not rolled out: " + names, flush=True)
            return 1
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
