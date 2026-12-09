#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
for db in o18_v_life o18_v_new o18_v_fake o18_v_initial o18_v_oldseed o18_v_newseed \
    o18_v_drift_old o18_v_drift_new o18_v_lock o18_v_data_old o18_v_data_new o18_v_orphan \
    o18_v_runtime_old o18_v_runtime_new o18_v_order_old o18_v_order_new o18_v_isolation o18_v_reverse; do
    drop "$db"
done
run git -C "$root" worktree remove --force "$wt"
run git -C "$root" worktree list --porcelain
postgres -Atc "SELECT count(*) AS remaining_verifier_db_count FROM pg_database WHERE datname ~ '^o18_v_'"
run date -u
