#!/bin/bash
cd /srv/fleet/work/o32-scratch/out
python3 ../count2.py race-base race-tip > /tmp/race-cmp.txt 2>&1
python3 ../count2.py default-base default-tip > /tmp/def-cmp.txt 2>&1
jobs_table() { for a in "$@"; do for s in $a/jobs/*.start; do n=$(basename $s .start); e=$(cat $a/jobs/$n.exit 2>/dev/null || echo "NOT FINISHED (stopped at cutoff)"); echo "| $a | $n | $(cut -c12-19 $s) | $(cut -c12-19 $a/jobs/$n.end 2>/dev/null) | $e |"; done; done; }
{
echo '# OME-32 fold onto F10: proof'
echo
echo 'Arms: BASE = F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`. TIP = code tip `b1b9a752f7f503654bacfed6160b73ba1da6007d` (fold plus the RED test and fix). The commit that adds this file changes only docs; its `agentcc-gateway` tree is the same as b1b9a752'"'"'s.'
echo 'Toolchain: `golang:1.26.10` in docker, plus `redis-server` 8.0.2 from Debian in the image `o32-go-redis`. GOTOOLCHAIN=local, `-count=1`, no privileged container.'
echo 'Harness (r4-style, `proof.sh` + `plan.py`): one `redis-server` per job (TEST_REDIS_ADDR, TEST_REDIS_DB=0, TEST_CACHE_REDIS_ADDR).'
echo '- `internal/server` runs as 8 round-robin shards of top-level tests, plus the heavy roots, which are split by subtest, plus residual selectors.'
echo '- Packages are in three lanes: `lane-state` (mcp, redisstate, plugins, video; `-p=1`), `lane-cmd` and `lane-other`.'
echo '- Each arm ran with 4 job slots and both arms ran at the same time on one 8-CPU VM.'
echo
echo '## Jobs'
echo
echo '| arm | job | start | end | exit |'
echo '|---|---|---|---|---|'
jobs_table race-base race-tip default-base default-tip
echo
echo '## go test -race: per package (total/pass/fail/skip, top-level in parentheses)'
echo
sed -n '1,/^| \*\*TOTAL/p' /tmp/race-cmp.txt
echo
echo '```'
sed -n '/^P2F/,$p' /tmp/race-cmp.txt
echo '```'
echo
echo '## go test (default, no -race): per package'
echo
sed -n '1,/^| \*\*TOTAL/p' /tmp/def-cmp.txt
echo
echo '```'
sed -n '/^P2F/,$p' /tmp/def-cmp.txt
echo '```'
} > /tmp/PROOF-body.md
echo done
