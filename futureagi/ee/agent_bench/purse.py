"""A limit in dollars for everything here that asks a model: the runs, the probe, the
readers, and the check of the readers.

A request goes out only if the sum holds even when it costs the most that it can. It is
booked at that price before it goes out, and set right when it is back. The bookings are
a file, the ledger, so a restart, a hard kill and another process at the same time all
count. What has no price that is known stops everything.
"""

from __future__ import annotations

import base64
import fcntl
import json
import math
import os
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from ee.agent_bench.recorder import (
    DATA_URL,
    MODEL,
    Call,
    Recorder,
    cost_usd,
    price_of,
)
from ee.agent_bench.scripted import PDF_PAGE

# Tokens of one image at the highest resolution that Claude Opus 5.6 reads. A page of a
# PDF is read as text and as an image. Gemini 3 reads less, GPT-6 Astra far more.
MOST_IMAGE = 4_784
MOST_IMAGE_OF = {"gpt-6.3-astra": 36_001}


class BadLedger(ValueError):
    """What was spent cannot be known."""


def ledger_beside(results: Path, what: str = "") -> Path:
    return results.with_name(f"{results.stem}{what}.spent.jsonl")


class Purse:
    """The ledger and its limit, for any number of threads and processes."""

    def __init__(self, dollars: float, ledger: Path):
        if not dollars > 0:  # also refuses what is no number
            raise ValueError(f"A limit of {dollars} dollars is none.")
        self.dollars, self.ledger = dollars, ledger
        self._lock = threading.Lock()
        self._sum = 0.0
        self._read_to = 0
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with self._open():
            pass

    @property
    def spent(self) -> float:
        """What is under way counts at its highest price."""
        with self._open():
            return self._sum

    def book(self, most: float) -> bool:
        """Put the highest price of a request aside. False when that is too much."""
        with self._open() as file:
            if not self._sum + most <= self.dollars:
                return False
            self._write(file, {"usd": most})
            return True

    def settle(self, most: float, usd: float, **more: Any) -> None:
        """It is back and has cost ``usd``."""
        with self._open() as file:
            self._write(file, {"usd": usd - most, **more})

    @contextmanager
    def _open(self) -> Iterator[IO[bytes]]:
        """The ledger, closed to all others and read to its end."""
        with self._lock, self.ledger.open("a+b") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            self._read(file)
            yield file

    def _read(self, file: IO[bytes]) -> None:
        if file.seek(0, os.SEEK_END) < self._read_to:
            raise BadLedger(f"{self.ledger} is shorter than it was.")
        file.seek(self._read_to)
        body = file.read()
        whole = body.rfind(b"\n") + 1
        for text in body[:whole].splitlines():
            try:
                usd = json.loads(text)["usd"]
                if isinstance(usd, bool) or not math.isfinite(usd):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                raise BadLedger(f"{self.ledger} has a line without a price.") from None
            self._sum += usd
        self._read_to += whole
        if whole < len(body):
            # Its writer was killed inside the line. A booking is written before its
            # request goes out, so that one never went. And without the line that sets
            # a price right, the highest one stays.
            file.truncate(self._read_to)

    def _write(self, file: IO[bytes], entry: dict[str, Any]) -> None:
        line = json.dumps(entry, sort_keys=True).encode() + b"\n"
        file.write(line)
        file.flush()
        # Not only a process can be killed: these machines can be taken away.
        os.fsync(file.fileno())
        self._sum += entry["usd"]
        self._read_to += len(line)


class CappedRecorder(Recorder):
    """The recorder of everything that costs money. It stops with ``dollar_limit`` before
    the request that could take the sum over ``dollars``, with ``price_unknown`` when a
    request or a reply has no price that is known, and with ``bad_ledger``."""

    def __init__(self, *, dollars: float, ledger: Path, **options: Any):
        super().__init__(**options)
        self.purse = Purse(dollars, ledger)
        self.seconds: list[float] = []
        self._most: dict[int, float] = {}
        self._under_way = 0
        self._back = threading.Condition()

    @property
    def dollars(self) -> float:
        return self.purse.dollars

    @property
    def spent(self) -> float:
        return self.purse.spent

    def begin(self, run_id: str, body: dict[str, Any]) -> Call | None:
        if self.halted:
            return super().begin(run_id, body)
        most = most_usd(body, self.model)
        booked = False
        try:
            if most is None:
                self.halt("price_unknown")
            elif not (booked := self._book(most)):
                self.halt("dollar_limit")
        except BadLedger:
            self.halt("bad_ledger")
        call = super().begin(run_id, body)
        if booked and most is not None:
            if call is None:
                self._settle(most, 0.0)
            else:
                self._most[id(call)] = most
        return call

    def _book(self, most: float) -> bool:
        """Others that are under way need less than was put aside for them, so it is too
        much only when none is. They are never stopped for it."""
        with self._back:
            while not self.purse.book(most):
                if not self._under_way or self.halted:
                    return False
                self._back.wait()
            self._under_way += 1
            return True

    def finish(self, run_id: str, call: Call) -> None:
        most = self._most.pop(id(call))
        usd = paid_usd(call, self.model)
        if usd is None and call.error is None:
            # The arm has its reply, but the run may not count: its cost is not known,
            # and that of all others would not be either.
            call.error = "price_unknown"
            self.halt("price_unknown")
        self.seconds.append(call.seconds)
        self._settle(most, most if usd is None else usd, seconds=round(call.seconds, 3))
        super().finish(run_id, call)

    def _settle(self, most: float, usd: float, **more: Any) -> None:
        try:
            self.purse.settle(most, usd, **more)
        except BadLedger:
            self.halt("bad_ledger")
        finally:
            with self._back:
                self._under_way -= 1
                self._back.notify_all()


def paid_usd(call: Call, model: str = MODEL) -> float | None:
    """What a call has cost. None: nobody knows, so it counts at its highest price."""
    if call.error == "wrong_model":
        return None  # that one has another price
    if call.usage.get("input_tokens") and (
        call.usage.get("output_tokens") or not (call.text or call.tool_calls)
    ):
        return cost_usd(call.usage, model)
    if call.status >= 400 or call.error in ("halted", "run_over", "no_connection"):
        return 0.0
    # Lost on its way, or a route that does not say what it has used.
    return None


def most_usd(body: dict[str, Any], model: str = MODEL) -> float | None:
    """No token is shorter than a byte, no image takes more than ``MOST_IMAGE``, and no
    reply is longer than its limit. None when the request sets no limit, or holds a PDF
    whose pages cannot be counted."""
    reply = body.get("max_tokens") or body.get("max_completion_tokens")
    if not isinstance(reply, int) or reply < 1:
        return None
    images = pages = 0
    uncounted = False

    def media(match: re.Match[str]) -> str:
        nonlocal images, pages, uncounted
        if match[1].startswith("image/"):
            images += 1
            return ""
        if match[1] == "application/pdf":
            found = len(PDF_PAGE.findall(base64.b64decode(match[2])))
            uncounted = uncounted or not found
            pages += found
        return match[0]

    text = DATA_URL.sub(media, json.dumps(body, ensure_ascii=False))
    if uncounted:
        return None
    # An image can also be a link, which is short and says nothing about its size.
    images = max(images, text.count('"type": "image'))
    tokens = len(text.encode()) + (images + pages) * MOST_IMAGE_OF.get(
        model, MOST_IMAGE
    )
    price = price_of(model)
    return (tokens * price["cache_write"] + reply * price["output"]) / 1_000_000
