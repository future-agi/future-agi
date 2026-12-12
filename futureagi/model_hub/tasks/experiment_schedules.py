from tfc.temporal import temporal_activity


@temporal_activity(max_retries=0, time_limit=300, queue="tasks_s")
def dispatch_experiment_schedules():
    """Periodic dispatcher: start due scheduled runs and alert on finished ones."""
    from model_hub.services.experiment_schedules import run_schedule_tick

    return run_schedule_tick()
