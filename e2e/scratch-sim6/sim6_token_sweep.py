"""Scratch, not for merge: sweep SIM-E2E-006 fixture tokens through the import's
own redaction path (parse_transcript + stored_transcripts), for both suffix forms.

Run inside the E2E backend container:
  bin/e2e compose exec -T backend python manage.py shell < e2e/scratch-sim6/sim6_token_sweep.py
Prints one JSON object.
"""

import json
import os
import random
import time

from simulate.selectors.evidence_import import stored_transcripts
from simulate.utils.transcript_parse import parse_transcript

DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
SAMPLES = int(os.environ.get("SIM6_SAMPLES", "1500"))


def base36(n):
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = DIGITS[r] + out
    return out or "0"


def suffixes(worker, ms):
    return {
        "base36": f"{worker}-{base36(ms)}",
        "digits": f"{worker}-{'_'.join(str(ms))}",
    }


def stored(name):
    text = f"User: {name}: where is my refund?\nAgent: It is on its way."
    [one], redaction = stored_transcripts([(name, parse_transcript(text, "text"))])
    user = next(turn.text for turn in one.turns if turn.role == "user")
    return one.name, user, redaction.method


rng = random.Random(10734)
now = int(time.time() * 1000)
year = 365 * 24 * 3600 * 1000
result = {"samples": SAMPLES, "start_ms": now, "methods": set()}
for form in ("base36", "digits"):
    result[form] = {"altered": 0, "examples": []}
for _ in range(SAMPLES):
    worker, ms = rng.randrange(4), now + rng.randrange(year)
    for form, suffix in suffixes(worker, ms).items():
        for side in ("a", "b"):
            name = f"e2e-sim6-{suffix}-{side}"
            got_name, got_user, method = stored(name)
            result["methods"].add(method)
            if got_name != name or got_user != f"{name}: where is my refund?":
                result[form]["altered"] += 1
                if len(result[form]["examples"]) < 15:
                    result[form]["examples"].append(
                        {"worker": worker, "ms": ms, "side": side, "name": name,
                         "stored_name": got_name, "stored_user_turn": got_user}
                    )
result["methods"] = sorted(result["methods"])
print("SIM6_SWEEP " + json.dumps(result, sort_keys=True))
