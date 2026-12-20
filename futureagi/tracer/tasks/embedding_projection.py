from tfc.temporal import temporal_activity
from tracer.services.embedding_projection import build_projection


@temporal_activity(max_retries=0, time_limit=600, queue="tasks_l")
def compute_embedding_projection(project_id, start, end):
    build_projection(project_id, start, end)
