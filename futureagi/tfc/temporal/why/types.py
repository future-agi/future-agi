from dataclasses import dataclass

# The queue that runs change explanations, where Insights reports run too.
QUEUE = "tasks_xl"


@dataclass
class WhyRunInput:
    explanation_id: str


@dataclass
class WhyFailInput:
    explanation_id: str
    message: str
    # Why only an administrator can fix it ("license"), or "".
    code: str = ""
