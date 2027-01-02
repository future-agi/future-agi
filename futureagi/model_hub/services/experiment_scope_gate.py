"""Whether a server accepts run settings; split selection is not owned here.

On by default: an unset or blank EXPERIMENT_SCOPE_ENABLED keeps run settings
on, and only an explicit off value turns them off.

Off removes the run-setting fields from the create, update and detail
serializers, and create and update refuse a request that uses one with
SCOPE_OFF_MESSAGE. No settings, snapshots or execution state are rewritten by
this gate.
"""

from tfc.utils.default_on import on_unless_turned_off

SCOPE_FIELDS = ("row_ids", "sample", "metadata", "error_policy", "limits")

# What an edit may change, for the experiment's next run. The rows it runs on
# (picked rows and sample) are copied into its snapshot when it is created and
# stay as they are. (The update's row_ids adds rows to an HTTP experiment; it
# is not a run setting.)
EDITABLE_RUN_SETTINGS = ("metadata", "error_policy", "limits")
SAMPLE_FIXED_MESSAGE = (
    "An experiment's rows are chosen when it is created, so its sample can't "
    "change. Create a new experiment to sample other rows."
)

# What a person reads when a create uses a run setting this server turned off.
SCOPE_OFF_MESSAGE = (
    "Choosing rows, sampling, per-row limits, an error policy and experiment "
    "metadata are turned off on this server. Clear them to run, or ask your "
    "administrator."
)
SCOPE_OFF_FIELD_MESSAGE = "Turned off on this server."


def scope_enabled():
    # On while EXPERIMENT_SCOPE_ENABLED is unset or blank; only an explicit
    # value the settings read as False (or a settings override) turns it off.
    return on_unless_turned_off("EXPERIMENT_SCOPE_ENABLED")


def without_scope_fields(fields):
    if not scope_enabled():
        for name in SCOPE_FIELDS:
            fields.pop(name, None)
    return fields
