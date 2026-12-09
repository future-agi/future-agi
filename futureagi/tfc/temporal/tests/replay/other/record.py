"""Re-record histories: ``cd futureagi && PYTHONPATH=. python tfc/temporal/tests/replay/other/record.py [case-id ...]`` (run on the OLD SDK;
run as a script so Django is set up before the ``tfc.temporal`` package is imported)."""

import asyncio
import os
import sys

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django  # noqa: E402

django.setup()

from tfc.temporal.tests.replay.other import harness  # noqa: E402


async def main(only: list[str]) -> None:

    print(
        "recording with temporalio",
        __import__("importlib.metadata").metadata.version("temporalio"),
    )
    for case in harness.all_cases():
        if only and case.id not in only:
            continue
        for legacy in [False, True] if case.legacy else [False]:
            p = await harness.record_one(case, legacy)
            print("recorded", p.name)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
