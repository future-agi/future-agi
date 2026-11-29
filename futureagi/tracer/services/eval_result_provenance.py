"""Capture the project of the loaded evaluation source, not of mutable config."""

from tracer.models.observation_span import EvalTargetType

EXECUTION_PROJECT_KEY = "_fi_execution_project_id"


def stamp_execution_project(fields):
    """Reserve the metadata key for the writer, never the evaluator output."""
    target = fields.get("target_type", EvalTargetType.SPAN)
    if target == EvalTargetType.SPAN:
        source = fields.get("observation_span")
    elif target == EvalTargetType.TRACE:
        source = fields.get("trace")
    else:
        return

    metadata = fields.get("output_metadata")
    project_id = (
        getattr(source, "project_id", None)
        if not fields.get("error") and fields.get("skipped_reason") is None
        else None
    )
    if project_id is None and not (
        isinstance(metadata, dict) and EXECUTION_PROJECT_KEY in metadata
    ):
        return
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    metadata.pop(EXECUTION_PROJECT_KEY, None)
    if project_id is not None:
        metadata[EXECUTION_PROJECT_KEY] = str(project_id)
    fields["output_metadata"] = metadata
