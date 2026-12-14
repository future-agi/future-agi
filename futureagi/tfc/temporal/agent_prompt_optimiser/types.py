from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class RunAgentPromptOptimiserWorkflowInput:
    run_id: str
    task_queue: str = "tasks_xl"
    resume: bool = True


@dataclass
class RunAgentPromptOptimiserWorkflowOutput:
    run_id: str
    status: str
    best_prompt: Optional[str] = None
    best_score: Optional[float] = None
    trials_completed: int = 0
    error: Optional[str] = None


@dataclass
class SetupRunOutput:
    run_id: str
    total_trials: int
    current_trial_number: int
    scenario_manifest: List[str] = field(default_factory=list)
    optimizer_state: Optional[Dict[str, Any]] = None
    best_prompt: Optional[str] = None
    best_score: Optional[float] = None
