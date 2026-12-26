"""Per-row bounds shared by expression previews, writes and filter predicates."""

import json
import time

from model_hub.services.expression_syntax import ExpressionError

MAX_VALUE_BYTES = 1024 * 1024
MAX_LIVE_BYTES = 8 * MAX_VALUE_BYTES
MAX_WORK = 32 * MAX_VALUE_BYTES
MAX_SECONDS = 1.0
# Steps, or characters of a text, between two looks at the clocks.
CLOCK_SLICE = 1024


class EvaluationBudget:
    def __init__(self, checkpoint=None):
        self.work = 0
        self.clock_at = 0
        self.expires_at = time.monotonic() + MAX_SECONDS
        self.checkpoint = checkpoint

    def spend(self, units=1):
        self.work += units
        if self.work > MAX_WORK:
            raise ExpressionError("Expression evaluation work limit exceeded.")
        # The first step reads the clocks, then one step in every slice of work:
        # a filter over a large dataset spends most of its time here otherwise.
        if self.work < self.clock_at:
            return
        self.clock_at = self.work + CLOCK_SLICE
        if time.monotonic() >= self.expires_at:
            raise ExpressionError("Expression evaluation deadline exceeded.")
        if self.checkpoint is not None:
            self.checkpoint()

    def allocation(self, size):
        # Check BEFORE a concatenation, case conversion or JSON serialization.
        self.spend(size)
        if size > MAX_VALUE_BYTES:
            raise ExpressionError("Expression output exceeds 1 MiB.")
        return size

    def measure(self, value, depth=0, quoted=False):
        """Bounded traversal; never serialize an unbounded container to size it.

        Strings are measured in small chunks (including JSON escaping when
        nested). Container entries include a conservative per-object allowance.
        No cache retains evaluated values after their parent has consumed them.
        """
        self.spend()
        if depth > 32:
            raise ExpressionError("Expression value is nested too deeply.")
        if isinstance(value, str):
            if len(value) > MAX_VALUE_BYTES:
                raise ExpressionError("Expression output exceeds 1 MiB.")
            size = 2 if quoted else 0
            for start in range(0, len(value), 4096):
                part = value[start : start + 4096]
                self.spend(len(part))
                if quoted:
                    part = json.dumps(part, ensure_ascii=False)[1:-1]
                size += len(part.encode("utf-8", errors="surrogatepass"))
                if size > MAX_VALUE_BYTES:
                    raise ExpressionError("Expression output exceeds 1 MiB.")
            return size
        if isinstance(value, (dict, list)):
            size = 2
            items = value.items() if isinstance(value, dict) else enumerate(value)
            for key, item in items:
                size += max(64, self.measure(item, depth + 1, quoted=True)) + 1
                if isinstance(value, dict):
                    size += self.measure(key, depth + 1, quoted=True) + 1
                if size > MAX_VALUE_BYTES:
                    raise ExpressionError("Expression output exceeds 1 MiB.")
            return size
        return 64 if not isinstance(value, int) else max(64, value.bit_length())

    def prepare(self, kind, name, args):
        self.spend()
        if kind == "op" and name == "+" and all(type(v) is str for v in args):
            self.allocation(sum(self.measure(value) for value in args))
        if kind == "op" and name == "list":
            self.allocation(2 + sum(max(64, self.measure(v)) + 1 for v in args))

    def live(self, size):
        if size > MAX_LIVE_BYTES:
            raise ExpressionError("Expression intermediate memory limit exceeded.")

    def case(self, value, upper=False):
        size = self.measure(value)
        # Unicode case mapping can expand a character; ASCII never does.
        self.allocation(size if value.isascii() else 3 * size)
        return value.upper() if upper else value.lower()
