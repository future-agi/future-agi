from dataclasses import dataclass, field


@dataclass
class TopicSetupInput:
    preview_id: str
    organization_id: str
    project_id: str
    # The scope's filters, already checked and bound to the user who asked.
    scope_filters: list = field(default_factory=list)
    sample_size: int = 500


@dataclass
class TopicSetupFailInput:
    preview_id: str
    # One of tracer.services.topics.setup_preview.FAILURES, or "".
    code: str = ""
