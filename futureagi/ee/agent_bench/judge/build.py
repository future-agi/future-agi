"""Builds a set of judge cases from a plan and a seed.

    python -m ee.agent_bench.judge.build --out <folder outside the repository>

The development set is the default. For another set give ``--part sealed``, a plan
(JSON: stratum to number of cases) and the name of an environment variable that holds
the seed, so that the seed is in no command line and in no log.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ee.agent_bench.cases import check_case, load_cases, shared_sources
from ee.agent_bench.judge.cache import cache_folder
from ee.agent_bench.judge.deep import DEPTHS, deep_cases
from ee.agent_bench.judge.sources import LOADERS

DEVELOPMENT_SEED = "development-2026-12-31"
# 200 cases in the proportions of the sealed plan (500 pass/fail, 160 score, 140
# choices), without its 50 TRAIL cases, which are not allowed here. Constructed cases
# stay at their share of the sealed set: they are where the fixes are known to help,
# and more of them would flatter the new arms.
DEVELOPMENT_PLAN = {
    "grounding": 36,
    "content_safety": 12,
    "agent_trajectory": 36,
    "deep_evidence": 24,
    "image_claims": 16,
    "helpfulness_score": 30,
    "image_answer_score": 10,
    "preference_choice": 16,
    "correct_answer_choice": 10,
    "emotion_choice": 10,
}


def _save_pdf(body: bytes) -> str:
    name = f"deep/{hashlib.sha256(body).hexdigest()[:20]}.pdf"
    path = cache_folder() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return name


def build(
    part: str,
    seed: str,
    plan: dict[str, int],
    after: Sequence[dict[str, Any]] = (),
    without: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """``after``: a set made with the same seed. This one then goes on where that one
    ended: the next cases of every class, from other sources, with numbers of their own.

    ``without``: other cases whose sources are not drawn, such as those that readers have
    refused. In the order of the draw they would come first."""
    cases = []
    used = {f"{c['source']['name']}/{c['source']['ref']}" for c in [*after, *without]}
    for stratum, n in plan.items():
        # Each stratum has its own seed: a change in one does not move the others.
        rnd = random.Random(f"{seed}/{stratum}")
        if stratum == "deep_evidence":
            # Two pairs as a trace for each pair as a PDF, at every depth.
            pairs, rest = divmod(n, 2 * len(DEPTHS))
            if rest:
                raise ValueError(f"deep_evidence needs a multiple of {2 * len(DEPTHS)}")
            pdf = pairs // 3
            if after:
                rnd = random.Random(f"{seed}/{stratum}/after {len(after)}")
            cases += deep_cases(rnd, pairs - pdf, pdf, _save_pdf)
        else:
            cases += LOADERS[stratum](part, n, rnd, used)
    # Mixed, so that a run that stops early has seen every stratum, and so that a
    # number says nothing about the answer.
    random.Random(f"{seed}/order").shuffle(cases)
    short = "dev" if part == "development" else "s"
    cases = [
        {"id": f"judge-{short}-{number:04d}", **case}
        for number, case in enumerate(cases, len(after) + 1)
    ]
    for case in cases:
        check_case(case)
    return cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--part", choices=("development", "sealed"), default="development"
    )
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--seed-env")
    parser.add_argument("--apart-from", type=Path, help="a set to share no source with")
    parser.add_argument("--after", type=Path, help="a set to go on from, same seed")
    parser.add_argument(
        "--without", type=Path, nargs="+", help="files of cases not to be drawn again"
    )
    options = parser.parse_args()
    if options.part == "sealed" and not (options.seed_env and options.plan):
        parser.error("a sealed set needs --plan and --seed-env")
    repository = Path(__file__).resolve().parents[4]
    if options.out.resolve().is_relative_to(repository):
        parser.error("--out must be outside the repository: the data may not be in it")
    seed = os.environ[options.seed_env] if options.seed_env else DEVELOPMENT_SEED
    plan = json.loads(options.plan.read_text()) if options.plan else DEVELOPMENT_PLAN

    before = load_cases(options.after) if options.after else []
    refused = load_cases(*options.without) if options.without else []
    cases = build(options.part, seed, plan, before, refused)
    options.out.mkdir(parents=True, exist_ok=True)
    name = f"judge-{options.part}" + ("-more" if before else "")
    path = options.out / f"{name}.jsonl"
    text = "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in cases)
    path.write_text(text, encoding="utf-8")
    load_cases(path)
    print(f"{path}: {len(cases)} cases")  # noqa: T201 - a command line tool
    print("sha256", hashlib.sha256(text.encode()).hexdigest())  # noqa: T201 - a command line tool
    for stratum, count in sorted(Counter(case["stratum"] for case in cases).items()):
        print(f"  {stratum}: {count}")  # noqa: T201 - a command line tool
    if options.apart_from:
        shared = shared_sources(cases, load_cases(options.apart_from))
        print("sources shared with the other set:", len(shared))  # noqa: T201 - a command line tool
        if shared:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
