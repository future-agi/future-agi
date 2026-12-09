#!/usr/bin/env bash
source /srv/fleet/work/w1/proof/ome18-0108/adversarial/common.sh
set -euo pipefail
seed=$root/proof/ome18-0108/schema/seed.sql
clone o18_v_oldseed o18_base
run git -C "$wt" hash-object "$migfile"
test "$(git -C "$wt" hash-object "$migfile")" = aed7a753eaf15255d7a94df685002bb3405f452a
pg_file o18_v_oldseed "$seed" -v stage1=1 -v old_callback=https://backend.example.test/agentcc/mcp/connect/callback/
manage "$wt" o18_v_oldseed migrate prism "$migration"
status_fk o18_v_oldseed
pg_file o18_v_oldseed "$seed" -v stage1=0 -v hosted_callback=https://app.example.test/connect/callback/
manage "$root" o18_v_oldseed migrate
status_fk o18_v_oldseed
status_col o18_v_oldseed
