"""The eval mapping sources the grader fills from a call recording.

The grader (``simulate.temporal.activities.xl`` and
``simulate.services.test_executor``) resolves these, and the harness's
recording gate (``simulate.services.harness_evals.reads_recording``) refuses
them where an environment keeps no recordings, so both read this one module
and cannot drift. It imports nothing: ``xl`` imports ``harness_evals``, so
neither of those can hold the constants for the other.
"""

# Keys of a call's transcript data that hold a recording. The grader also
# accepts each as ``call.<key>``.
RECORDING_KEYS = frozenset(
    {"voice_recording", "stereo_recording", "assistant_recording", "customer_recording"}
)

# Simulation-context keys that carry a recording's URL, each with the
# CallExecution field it is read from. The grader also accepts
# ``call.recording_url`` and ``call.stereo_recording_url``.
RECORDING_URL_FIELDS = {
    "audio_url": "recording_url",
    "recording_url": "recording_url",
    "stereo_recording_url": "stereo_recording_url",
}
