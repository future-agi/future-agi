"""VM load-test entry point for timing the REST authenticator without view work."""

import logging
import os
from time import perf_counter_ns

import django
from django.core.handlers.wsgi import WSGIRequest
from django.db import close_old_connections

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
django.setup()

from rest_framework.exceptions import APIException  # noqa: E402
from rest_framework.request import Request  # noqa: E402

from accounts.authentication import APIKeyAuthentication  # noqa: E402
from tfc.middleware.workspace_context import clear_workspace_context  # noqa: E402


def application(environ, start_response):
    close_old_connections()
    clear_workspace_context()
    try:
        request = Request(WSGIRequest(environ))
        start = perf_counter_ns()
        try:
            result = APIKeyAuthentication().authenticate(request)
        except APIException:
            result = None
        elapsed_us = (perf_counter_ns() - start) // 1000
        status = "200 OK" if result is not None else "403 Forbidden"
        start_response(status, [("X-Auth-Time-Us", str(elapsed_us))])
        return [b""]
    finally:
        clear_workspace_context()
        close_old_connections()


def run_load(token_file, rate=2000, seconds=900, workers=128):
    import http.client
    import sys
    import time
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    tokens = Path(token_file).read_text().splitlines()
    if not tokens or any(not token.strip() for token in tokens):
        raise ValueError("Expected one VM bearer token per line")

    starts_at = time.monotonic() + 2
    total = rate * seconds

    def worker(index):
        connection = http.client.HTTPConnection("127.0.0.1", 8765, timeout=5)
        timings: Counter[int] = Counter()
        failures = 0
        missed = 0
        try:
            for seq in range(index, total, workers):
                delay = starts_at + seq / rate - time.monotonic()
                if delay < -workers / rate:
                    missed += 1
                    continue
                if delay > 0:
                    time.sleep(delay)
                try:
                    connection.request(
                        "GET",
                        "/simulate/run-tests/",
                        headers={
                            "Authorization": "Bearer " + tokens[seq % len(tokens)]
                        },
                    )
                    response = connection.getresponse()
                    response.read()
                    duration = response.getheader("X-Auth-Time-Us")
                    if response.status == 200 and duration and duration.isdecimal():
                        timings[int(duration)] += 1
                    else:
                        failures += 1
                except (OSError, http.client.HTTPException):
                    failures += 1
                    connection.close()
        finally:
            connection.close()
        return timings, failures, missed

    timings: Counter[int] = Counter()
    failures = missed = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for counts, failed, skipped in executor.map(worker, range(workers)):
            timings.update(counts)
            failures += failed
            missed += skipped
    count = sum(timings.values())
    seen = 0
    p50 = p95 = None
    for duration in sorted(timings):
        seen += timings[duration]
        if p50 is None and seen * 2 >= count:
            p50 = duration
        if seen * 100 >= count * 95:
            p95 = duration
            break
    assert not count or (p50 is not None and p95 is not None and p50 <= p95)
    logging.getLogger(__name__).info(
        "successful=%s failed=%s missed=%s auth_p50_us=%s auth_p95_us=%s",
        count,
        failures,
        missed,
        p50,
        p95,
    )
    sys.exit(0 if count == total and p95 is not None and p95 < 5000 else 1)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(message)s", force=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("token_file", help="One VM bearer token per line")
    run_load(parser.parse_args().token_file)
