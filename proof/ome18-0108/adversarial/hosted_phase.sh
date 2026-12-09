#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
for db in o18_v_oldseed o18_v_newseed; do
    status_fk "$db"
    py_file "$root" "$db" "$proof/hosted_phase.py"
done
