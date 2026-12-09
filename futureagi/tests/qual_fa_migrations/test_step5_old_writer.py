"""Step 5: an old (v1.59.1) writer on its own connection while the TO
migration job runs, per chain.

Real deploy order (deploy/helm/futureagi/templates/bootstrap/job.yaml): the
Job ``<fullname>-bootstrap`` is a ``pre-upgrade`` Helm hook that runs
``manage.py bootstrap_install`` (Django migrate) with the TARGET image while
the old ``<fullname>-backend`` and ``<fullname>-worker*`` Deployments
(backend/deployment.yaml, worker/deployment.yaml) are still serving; the
chart has no writer fence. So old writers can insert and update between
0076 and 0077 (A) and between 0103 and 0104 (B), and during them.

Property, either way the job ends: no row ends without a readable secret -
every row (seeded or written by the old pod) reads back its LAST committed
value, from ciphertext through TO's codec or from the kept plaintext.
"""

import json
import time

import pytest

from . import harness as h

pytestmark = h.requires_qual_env

STAGES = {
    "A": ("prism", "0076_encrypt_webhook_credentials", "prism.0077_remove_webhook_plaintext", h.REFUSAL_A),
    "B": ("simulate", "0103_encrypt_agent_definition_api_key", "simulate.0104_remove_agent_definition_api_key",
          h.REFUSAL_B_0104),
}


def _writer(chain, db, mode, name, stop=None):
    out = h.WORK / f"{name}-writes.json"
    args = [str(h.HERE / "old_writer_from.py"), "--chain", chain, "--mode", mode, "--out", str(out)]
    if stop:
        args += ["--stop", str(stop)]
    return args, out


def _no_row_without_readable_secret(db, chain, writes, name):
    back = h.readback(db, name, writes=writes, chains=chain)[chain]
    assert back["missing_ids"] == []
    assert back["mismatched_ids"] == [], f"{len(back['mismatched_ids'])} rows without their last secret"
    total = back["seeded"]
    assert back["rows"] == total
    if chain == "A":
        assert back.get("decrypted_matched", 0) + (back.get("plaintext_matched", 0)
                                                   if back["plaintext_columns_present"] else 0) >= total
    else:
        assert back["matched"] == total
    return back


@pytest.mark.parametrize("ops", ["insert+update", "update-only"])
@pytest.mark.parametrize("chain", ["A", "B"])
def test_old_writer_between_encrypt_and_remove(chain, ops):
    app, encrypt, remove, refusal = STAGES[chain]
    label = f"step5-{chain.lower()}-between-{ops.replace('+', '-')}"
    db = h.migrated_to(app, encrypt, label)
    args, writes = _writer(chain, db, "once" if ops == "insert+update" else "update", label)
    wrote = h.run(h.FROM_TREE, db, args, f"{label}-writer")
    counts = h.result_line(wrote, "QUAL-WRITER")
    assert counts["inserts"] == (1 if ops == "insert+update" else 0) and counts["updates"] == 1 and counts["errors"] == 0
    job = h.manage(h.TO_TREE, db, "migrate", app, "-v", "2", name=f"{label}-job")
    back = _no_row_without_readable_secret(db, chain, writes, f"{label}-readback")
    # An old pod's insert is not encrypted and its update leaves the stored
    # ciphertext stale (A) or a plaintext api_key (B): the removal must refuse.
    assert not job.ok and job.says(refusal) and h.last_started(job.output) == remove
    assert back["plaintext_columns_present"] is True
    if chain == "A":
        assert len(back["ciphertext_not_current_ids"]) == 1  # the updated row: its ciphertext is stale
        assert back.get("not_encrypted", 0) == (1 if ops == "insert+update" else 0)
    h.record(label, {"writer": counts, "job_exit": job.code, "refused_at": h.last_started(job.output),
                     "rows": back["rows"], "readable": back["seeded"]})
    print(f"QUAL step5 {chain} between {ops}: writer={counts} job refused at {h.last_started(job.output)}; readable {back['seeded']}/{back['rows']}")


@pytest.mark.parametrize("chain", ["A", "B"])
def test_old_writer_concurrent_with_the_migration_job(chain):
    app, encrypt, remove, refusal = STAGES[chain]
    db = h.migrated_to(app, encrypt, f"step5-{chain.lower()}-concurrent")
    stop = h.WORK / f"step5-{chain.lower()}-concurrent.stop"
    stop.unlink(missing_ok=True)
    args, writes = _writer(chain, db, "loop", f"step5-{chain.lower()}-concurrent", stop=stop)
    table, column = ("agentcc_webhook", "name") if chain == "A" else ("simulate_agent_definition", "agent_name")
    inserted = f"SELECT count(*) FROM {table} WHERE {column} LIKE 'oldwriter-%%'"
    writer = h.spawn(h.FROM_TREE, db, args, f"step5-{chain.lower()}-concurrent-writer")
    try:
        # the old pod is writing before the job starts (its start-up can be slow)
        deadline = time.monotonic() + 180
        while h.sql(db, inserted)[0][0] < 5 and time.monotonic() < deadline and writer.poll() is None:
            time.sleep(1)
        at_start = h.sql(db, inserted)[0][0]
        job = h.manage(h.TO_TREE, db, "migrate", app, "-v", "2", name=f"step5-{chain.lower()}-concurrent-job")
        at_end = h.sql(db, inserted)[0][0]
        time.sleep(3)  # and keeps writing after it
    finally:
        stop.write_text("stop")
        writer.wait(timeout=120)
    # The two connections overlapped: the old pod committed rows while the job ran.
    assert at_end > at_start > 0
    log = (h.log_dir() / f"step5-{chain.lower()}-concurrent-writer.log").read_text(errors="replace")
    counts = json.loads(log.rsplit("QUAL-WRITER ", 1)[1].splitlines()[0])
    assert counts["inserts"] + counts["updates"] > 0
    back = _no_row_without_readable_secret(db, chain, writes, f"step5-{chain.lower()}-concurrent-readback")
    if not job.ok:
        assert job.says(refusal) and h.last_started(job.output) == remove
        assert back["plaintext_columns_present"] is True
    h.record(f"step5-{chain}-concurrent", {"writer": counts, "job_exit": job.code,
                                           "job_stopped_at": h.last_started(job.output),
                                           "removal_applied": remove.split(".", 1)[1] in h.applied(db, app),
                                           "old_writer_inserts_committed_during_job": at_end - at_start,
                                           "rows": back["rows"], "readable": back["seeded"]})
    print(f"QUAL step5 {chain} concurrent: writer={counts} job_exit={job.code} at {h.last_started(job.output)}; readable {back['seeded']}/{back['rows']}")
