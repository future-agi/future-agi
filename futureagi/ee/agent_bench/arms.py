"""The arms, chosen the way a deployment chooses an engine: by organization.

Each arm is an organization of its own in ``AGENT_ENGINE_ORGS``, so the product code
that picks the engine runs as it does for a customer. Nothing is patched.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from ee.agent_bench.cases import ARMS

if TYPE_CHECKING:
    from ee.agent_runtime.contracts import EngineChoice

ENGINE = {"A0": "python", "A1": "python_v2", "A2": "omega"}
ORGANIZATION = {
    arm: str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{arm}.agent-bench.invalid"))
    for arm in ARMS
}


class ArmNotAvailable(RuntimeError):
    pass


def configure(arms: Iterable[str]) -> None:
    """Set the switches for this process and prove that each arm gets its engine."""
    from django.conf import settings

    settings.AGENT_ENGINE_CHAT = settings.AGENT_ENGINE_EVAL = "python"
    settings.AGENT_ENGINE_ORGS = ",".join(
        f"{ORGANIZATION[arm]}={ENGINE[arm]}" for arm in ARMS
    )
    settings.AGENT_ENGINE_SECOND_LOOK = True
    for arm in arms:
        if arm != "A0":
            arm_choice(arm)


def arm_choice(arm: str, surface: str = "eval") -> EngineChoice:
    """The engine of an arm. Never another one: ``omega`` without its files would
    quietly run as ``python_v2`` and be reported as a result of Omega."""
    from ee.agent_runtime.selection import resolve_engine

    choice = resolve_engine(ORGANIZATION[arm], surface)  # type: ignore[arg-type]
    look = arm == "A2" and surface == "eval"
    if choice.name != ENGINE[arm] or choice.second_look != look:
        raise ArmNotAvailable(
            f"{arm} would run as {choice.name} (second look: {choice.second_look}, "
            f"reason: {choice.reason}). For A2 set OMEGA_ENGINE_NODE and "
            "OMEGA_ENGINE_BUNDLE, and call configure() first."
        )
    return choice


def warm_up(arms: Iterable[str], seconds: float = 60.0) -> None:
    """Start the engine before the first run that needs it.

    A run waits two seconds for it and then goes on in Python. In a deployment one
    process serves thousands of runs, so its start hardly counts. Here it would be one
    of the two takeovers that 200 cases allow.
    """
    if "A2" not in arms:
        return
    import asyncio
    import time

    from ee.agent_runtime.contracts import EngineFault
    from ee.agent_runtime.process import get_process

    async def wait() -> None:
        until = time.monotonic() + seconds
        while True:
            try:
                (await get_process("run").connect()).close()
                return
            except EngineFault as fault:
                if time.monotonic() > until:
                    raise ArmNotAvailable(
                        f"The engine does not start: {fault.code}"
                    ) from fault
                await asyncio.sleep(0.2)

    asyncio.run(wait())


def build_name(*, with_benchmark: bool = False) -> str:
    """Commit and a hash of everything that differs from it: a results file must hold
    runs of one build only. The benchmark itself is left out unless asked for."""
    root = Path(__file__).resolve().parents[2]

    def git(*arguments: str) -> str:
        done = subprocess.run(
            # Reading only: others work in this checkout and hold its index.
            ["git", "--no-optional-locks", "-C", str(root), *arguments],
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout

    try:
        commit = git("rev-parse", "--short=10", "HEAD").strip()
        changed = git("diff", "--name-only", "--relative", "HEAD").splitlines()
        new = git("ls-files", "--others", "--exclude-standard").splitlines()
    except (OSError, subprocess.CalledProcessError):
        # A plain copy without git: name it by its evaluator and loop.
        commit, changed, new = "copy", ["ee/evals", "ee/falcon_ai"], []
    digest = hashlib.sha256()
    names = sorted(
        name
        for name in {*changed, *new}
        if (with_benchmark or not name.startswith("ee/agent_bench/"))
        and "/tests/" not in name
    )
    for name in names:
        path = root / name
        files = sorted(path.rglob("*.py")) if path.is_dir() else [path]
        for file in files:
            digest.update(str(file.relative_to(root)).encode())
            digest.update(file.read_bytes() if file.is_file() else b"deleted")
    return f"{commit}+{digest.hexdigest()[:10]}" if names else commit


def frozen_build() -> str:
    """The commit, for a run that costs money. Refused while anything differs from it:
    nobody could make such a run again, or say what it has measured."""
    name = build_name(with_benchmark=True)
    if not re.fullmatch(r"[0-9a-f]+", name):
        raise ArmNotAvailable(
            f"This checkout is no plain commit ({name}). Use a worktree of its own."
        )
    return name
