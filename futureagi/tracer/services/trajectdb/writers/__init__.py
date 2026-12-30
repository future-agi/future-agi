"""The backend's writes to TrajectDB, the only store telemetry is read from.

``spans``       spans of the ingest paths the collector does not serve
``traces``      a trace's own fields, in ``curated_traces``
``dimensions``  end users and sessions, in ``curated_*``
``tags``        tags edited in the app, in ``saved_tags``
``deletes``     erasure, and the ``deleted_traces`` list the collector asks
``adapter``     the row shapes; no I/O

Postgres keeps a ``Trace`` and an ``ObservationSpan`` row on some of these
paths because evals, scores and annotations point at them, and because an
import merges into them. Nothing reads telemetry from there, so a write that
fails must not pass unseen: ``write_*`` raise, and ``store_*``, which run after
a Postgres commit, queue a retried job that sends the rows again.

Importing this package needs neither Django nor a server.
"""
