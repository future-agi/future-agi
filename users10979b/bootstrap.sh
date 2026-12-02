#!/bin/bash
# TH-10979 users remap bench (PR #5363, BASE vs HEAD) VM bootstrap: the scratch commit (PR head + users10979b/)
# from public GitHub, uv venv, test compose, base/head worktrees.
# Usage: bootstrap.sh <scratch_sha> <head_sha> <base_sha>   (all three full 40-hex shas)
#   head_sha = PR #5363 head 5a38e61e9dce6abf89b356abc3bc96366317df79, TWO commits on base.
#   base_sha = dev 4334051f944a4944ee4d2423c1e60eae39c95fbe, the PR's base. Hard-coded below; any other value STOPs.
#   scratch  = ONE commit directly on head_sha that adds only users10979b/.
set -euo pipefail
SCRATCH=$1; HEAD_SHA=$2; BASE_SHA=$3
LANE=users10979b
EXPECT_HEAD=5a38e61e9dce6abf89b356abc3bc96366317df79
EXPECT_BASE=4334051f944a4944ee4d2423c1e60eae39c95fbe
EXPECT_PR_COMMITS=2
# BASE..SCRATCH is EXPECT_PR_COMMITS + 1 = 3 commits. Pitfall 2 (memory vm-bench-harness-pitfalls: a depth-5 fetch
# of a tip 6 commits past DEV hid DEV): fetch each sha by itself at depth >= commit count + 2 = 5; 8 leaves
# margin, and every ancestry check below runs only after the exact shas are present.
DEPTH=8
MARKER=seeded_survivor_map_subquery
CHANGED_REQUIRED=(
  futureagi/tracer/services/clickhouse/v2/id_remap_sql.py
  futureagi/tracer/services/clickhouse/query_builders/user_list.py
)
# Files in head that must carry the marker.
MARKER_FILES=(
  futureagi/tracer/services/clickhouse/v2/id_remap_sql.py
  futureagi/tracer/services/clickhouse/query_builders/user_list.py
)
# Dependency / image inputs that must be the same blob at base and head (the two worktrees share ONE venv).
DEP_FILES=(futureagi/pyproject.toml futureagi/uv.lock futureagi/docker-compose.test.yml)
# Pin of every other lane file, filled before the scratch commit: lines "<sha256>  <name>" for the ten files
# README.md build_dbs.sh cache_preflight.sh env.sh rule.txt run_all.sh run_walk.sh seed_fixtures.py summarize.py
# test_zz_users10979b.py. bootstrap.sh cannot pin itself; the operator's boot command checks the sha256 of BOTH
# /srv/c/lane-boot/bootstrap.sh and /srv/c/lane-boot/run_all.sh before starting (README), and this script cmp's
# both lane-boot copies with the scratch commit's blobs below.
EXPECTED_LANE_SHA256='72c48cc000255ebe67c02aaf50d7916986840e50c34045094cc978d02a4bb9e6  README.md
e12b452b1b9b4ae6fab16e085d7dc179f51d2e89f7ceb8d2df50d8923623b5c7  build_dbs.sh
d21417e1b24763b3616705cdd35647f158676380399122791fb4070d4616783d  cache_preflight.sh
ed8434b16f0c0be80e98f08764f7bd03d521033974fb47e9d4162e5ce4766343  env.sh
7d128125efce2578f8f3d5c33713a7813b93f5333dea3da9375eb9f1428e92f4  rule.txt
c7ad60ff89edb6e14c10e73db09b8cf75659cf46e1a140fa5a9092d3aea1ecdd  run_all.sh
47149698caacbac801bf5342a53e558d50a7fc32f33642e332829efc1808c24d  run_walk.sh
4cd98ee3e1c1615aa3143b327fb2e95d2e08f473f95f66db1ba88a068339e7cf  seed_fixtures.py
ce41c1c5b432fc7dacdeb69a322cf926e1eda1e386e7f057228a8aab96f079e9  summarize.py
5f998dae5398028c0577eac17554e40ce9c4f57ebc055414f96862659e7b35ae  test_zz_users10979b.py'
PLACEHOLDER="__FILL_AT_""REVIEW__"
stop(){ echo "STOP $*"; exit 1; }
# Fail before any apt/network work while the pin is still the placeholder.
[[ $EXPECTED_LANE_SHA256 != "$PLACEHOLDER" ]] || stop "EXPECTED_LANE_SHA256 is still the placeholder; the operator fills it after review"
sudo mkdir -p /srv/c && sudo chown "$(id -u):$(id -g)" /srv/c
mkdir -p /srv/c/logs /srv/c/results
exec > >(tee -a /srv/c/logs/bootstrap.log) 2>&1
step(){ echo "== $(date -u +%FT%TZ) $*"; }
for pair in "scratch:$SCRATCH" "head:$HEAD_SHA" "base:$BASE_SHA"; do
  [[ ${pair#*:} =~ ^[0-9a-f]{40}$ ]] || stop "${pair%%:*} sha '${pair#*:}' is not 40 lowercase hex"
done
[[ $HEAD_SHA == "$EXPECT_HEAD" ]] || stop "head $HEAD_SHA is not the PR #5363 head $EXPECT_HEAD"
[[ $BASE_SHA == "$EXPECT_BASE" ]] || stop "base $BASE_SHA is not the dev base $EXPECT_BASE"
[[ $SCRATCH != "$HEAD_SHA" && $SCRATCH != "$BASE_SHA" && $HEAD_SHA != "$BASE_SHA" ]] || stop "scratch/head/base shas are not distinct"
export DEBIAN_FRONTEND=noninteractive
step apt
sudo apt-get update -qq
sudo apt-get install -y -qq build-essential pkg-config libpq-dev jq python3-venv python3-dev curl ca-certificates git docker.io docker-compose-v2 >/dev/null
sudo systemctl enable --now docker >/dev/null
step clone
[[ -d /srv/c/repo/.git ]] || { git init -q /srv/c/repo && git -C /srv/c/repo remote add origin https://github.com/future-agi/future-agi.git; }
G(){ git -C /srv/c/repo "$@"; }
# All three exact commits, one fetch per sha, depth DEPTH.
for c in "$BASE_SHA" "$HEAD_SHA" "$SCRATCH"; do
  G fetch -q --depth "$DEPTH" origin "$c"
done
for c in "$BASE_SHA" "$HEAD_SHA" "$SCRATCH"; do
  G cat-file -e "$c^{commit}" || stop "commit $c not present after fetch"
done
# Ancestry first (fail-closed), then counts (a count over a non-ancestor would walk to the shallow boundary).
G merge-base --is-ancestor "$BASE_SHA" "$HEAD_SHA" || stop "base $BASE_SHA is not an ancestor of head $HEAD_SHA"
G merge-base --is-ancestor "$HEAD_SHA" "$SCRATCH" || stop "head $HEAD_SHA is not an ancestor of scratch $SCRATCH"
[[ $(G merge-base "$BASE_SHA" "$HEAD_SHA") == "$BASE_SHA" ]] || stop "merge-base(base, head) is not base"
n_pr=$(G rev-list --count "$BASE_SHA..$HEAD_SHA")
n_scratch=$(G rev-list --count "$HEAD_SHA..$SCRATCH")
merges=$(G rev-list --merges "$BASE_SHA..$SCRATCH" | wc -l)
echo "chain base..head $n_pr commit(s); head..scratch $n_scratch commit(s); merges $merges; fetch depth $DEPTH"
G log --format='commit %H parents %P %s' "$BASE_SHA..$SCRATCH"
[[ $n_pr == "$EXPECT_PR_COMMITS" ]] || stop "base..head has $n_pr commits, expected $EXPECT_PR_COMMITS"
[[ $n_scratch == 1 ]] || stop "head..scratch has $n_scratch commits, expected exactly 1"
[[ $merges == 0 ]] || stop "base..scratch contains $merges merge commit(s)"
(( DEPTH >= n_pr + n_scratch + 2 )) || stop "fetch depth $DEPTH < commit count $(( n_pr + n_scratch )) + 2"
scratch_parent=$(G rev-parse "$SCRATCH^")
[[ $scratch_parent == "$HEAD_SHA" ]] || stop "$SCRATCH^ is $scratch_parent, expected head $HEAD_SHA (direct parent)"
names=$(G diff --name-only --no-renames "$HEAD_SHA" "$SCRATCH")
[[ -n $names ]] || stop "scratch commit changes no file"
other=$(printf '%s\n' "$names" | grep -v -e "^$LANE/" -e '^$' || true)
[[ -z "$other" ]] || stop "scratch changes files outside $LANE/: $other"
# The change: stays inside futureagi/tracer/ (the two worktrees share one .venv synced from head) and contains the
# two expected files; it touches no ClickHouse schema file (the databases are built once, with the head checkout).
change=$(G diff --name-only --no-renames "$BASE_SHA" "$HEAD_SHA")
printf '%s\n' "$change" > /srv/c/results/change-files.txt
[[ -n $change ]] || stop "change base..head is empty"
outside=$(printf '%s\n' "$change" | grep -v -e '^futureagi/tracer/' -e '^$' || true)
[[ -z "$outside" ]] || stop "change base..head touches files outside futureagi/tracer/ (shared venv): $outside"
schema=$(printf '%s\n' "$change" | grep -e '/schema/' || true)
[[ -z "$schema" ]] || stop "change base..head touches schema files (one set of databases is built): $schema"
for f in "${CHANGED_REQUIRED[@]}"; do
  printf '%s\n' "$change" | grep -qx -F "$f" || stop "change base..head does not touch $f"
done
# Dependency files: one shared venv is synced from head, so base must carry the very same blobs.
for f in "${DEP_FILES[@]}"; do
  bb=$(G rev-parse "$BASE_SHA:$f") || stop "$f missing at base"
  hb=$(G rev-parse "$HEAD_SHA:$f") || stop "$f missing at head"
  echo "dep $f base $bb head $hb" | tee -a /srv/c/results/blobs.txt
  [[ $bb == "$hb" ]] || stop "dependency file $f differs between base and head (shared venv would be wrong)"
done
# The marker: present in head (both files), never anywhere in base.
for f in "${MARKER_FILES[@]}"; do
  nh=$(G show "$HEAD_SHA:$f" | grep -c -F "$MARKER" || true)
  (( nh >= 1 )) || stop "marker '$MARKER' not found in head $f"
done
nb=$(G grep -l -F "$MARKER" "$BASE_SHA" -- futureagi || true)
[[ -z "$nb" ]] || stop "marker '$MARKER' already present in base: $nb"
printf 'base %s\nhead %s\nscratch %s\n' "$BASE_SHA" "$HEAD_SHA" "$SCRATCH" | tee /srv/c/results/states.txt
for c in "$BASE_SHA" "$HEAD_SHA"; do
  for f in "${CHANGED_REQUIRED[@]}"; do echo "blob $c:$f $(G rev-parse "$c:$f")"; done
done | tee -a /srv/c/results/blobs.txt
G checkout -q -f "$HEAD_SHA"
[[ $(G rev-parse HEAD) == "$HEAD_SHA" ]] || stop "checkout is not at head"
rm -rf /srv/c/lane && mkdir -p /srv/c/lane && G archive "$SCRATCH" "$LANE" | tar -x -C /srv/c/lane --strip-components=1
# Every other lane file must be the reviewed content (single sha256 block + exact file-set compare).
(cd /srv/c/lane && printf '%s\n' "$EXPECTED_LANE_SHA256" | sha256sum --check --strict --quiet -) \
  || stop "a lane file differs from the reviewed sha256"
expected_names=$( { printf '%s\n' "$EXPECTED_LANE_SHA256" | awk '{print $2}'; echo bootstrap.sh; } | sort)
actual_names=$(cd /srv/c/lane && ls -A | sort)
[[ "$expected_names" == "$actual_names" ]] || stop "the lane file set differs from the reviewed 11 files"
# The two files that started this run came from a separate boot fetch; they must be the reviewed blobs.
for f in bootstrap.sh run_all.sh; do
  cmp -s "/srv/c/lane-boot/$f" "/srv/c/lane/$f" || stop "lane-boot/$f differs from $SCRATCH:$LANE/$f"
done
(cd /srv/c/lane && sha256sum * | cut -c1-16,65-) > /srv/c/results/lane-sha256.txt
step worktrees
for s in base head; do rm -rf "/srv/c/wt-$s"; done
G worktree prune
G worktree add -q --detach /srv/c/wt-base "$BASE_SHA"
G worktree add -q --detach /srv/c/wt-head "$HEAD_SHA"
[[ $(git -C /srv/c/wt-base rev-parse HEAD) == "$BASE_SHA" && $(git -C /srv/c/wt-head rev-parse HEAD) == "$HEAD_SHA" ]] \
  || stop "worktrees are not at base/head"
for f in "${MARKER_FILES[@]}"; do
  wh=$(grep -c -F "$MARKER" "/srv/c/wt-head/$f" || true)
  wb=$(grep -c -F "$MARKER" "/srv/c/wt-base/$f" || true)
  (( wh >= 1 && wb == 0 )) || stop "worktree $f does not carry the expected marker split (head=$wh base=$wb)"
done
step uv
[[ -x /srv/c/uvboot/bin/uv ]] || { python3 -m venv /srv/c/uvboot && /srv/c/uvboot/bin/pip install -q uv==0.11.33; }
/srv/c/uvboot/bin/uv --version
cd /srv/c/repo/futureagi
/srv/c/uvboot/bin/uv sync --frozen --all-extras --no-install-package en-core-web-sm 2>&1 | tail -3
step compose
sudo docker compose -f docker-compose.test.yml -p futureagi-test up -d --wait --wait-timeout 300 test-db test-redis test-clickhouse
for c in futureagi-test-test-clickhouse-1 futureagi-test-test-db-1 futureagi-test-test-redis-1; do
  img=$(sudo docker inspect --format '{{.Config.Image}}' $c)
  dg=$(sudo docker image inspect --format '{{index .RepoDigests 0}}' "$img")
  echo "image $c $img $dg" | tee -a /srv/c/results/images.txt
done
v=$(sudo docker exec futureagi-test-test-clickhouse-1 clickhouse-client -q "SELECT version()")
echo "clickhouse $v" | tee -a /srv/c/results/images.txt
# The absolute thresholds (P1, P3, P4) are calibrated on the earlier runs' server, 25.3.14.14.
[[ $v == 25.3.14.14 ]] || stop "ClickHouse $v, expected 25.3.14.14 (the earlier runs)"
touch /srv/c/BOOTSTRAP_DONE
step done
