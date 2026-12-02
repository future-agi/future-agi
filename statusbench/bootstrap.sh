#!/bin/bash
# TH-8459 status-seed bench (PR #5342) VM bootstrap: the scratch commit (PR head + statusbench/) from public
# GitHub, uv venv, test compose, base/head worktrees.
# Usage: bootstrap.sh <scratch_sha> <head_sha> <base_sha>   (all three full 40-hex shas)
#   head_sha = PR #5342 head (perf/span-list-status-seed, prefix f2c3fefeb), THREE commits on base.
#   base_sha = the PR's base = merge-base with dev = origin/dev (prefix 5c416a54e). Taken as given, never derived.
#   scratch  = ONE commit directly on head_sha that adds only statusbench/.
set -euo pipefail
SCRATCH=$1; HEAD_SHA=$2; BASE_SHA=$3
LANE=statusbench
EXPECT_HEAD_PREFIX=f2c3fefeb
EXPECT_BASE_PREFIX=5c416a54e
EXPECT_PR_COMMITS=3
# BASE..SCRATCH is EXPECT_PR_COMMITS + 1 = 3 commits. Pitfall 2 (memory: a depth-5 fetch of a scratch tip 6
# commits past DEV hid DEV): fetch each sha by itself at depth >= commit count + 2 = 6; 8 leaves margin, and every
# ancestry check below runs only after the exact shas are present.
DEPTH=8
MARKER=post_collapse_seed_admissible
COMPILER=futureagi/tracer/services/clickhouse/query_builders/latest_filter_predicates.py
EXPECTED_FILES=(
  futureagi/tracer/services/clickhouse/query_builders/latest_filter_predicates.py
  futureagi/tracer/services/clickhouse/query_builders/span_list.py
  futureagi/tracer/services/clickhouse/v2/query_builders/span_list.py
)
# Files in head that must carry the marker (the compiler field and the v2 builder's admission hook).
MARKER_FILES=(
  futureagi/tracer/services/clickhouse/query_builders/latest_filter_predicates.py
  futureagi/tracer/services/clickhouse/v2/query_builders/span_list.py
)
sudo mkdir -p /srv/c && sudo chown "$(id -u):$(id -g)" /srv/c
mkdir -p /srv/c/logs /srv/c/results
exec > >(tee -a /srv/c/logs/bootstrap.log) 2>&1
step(){ echo "== $(date -u +%FT%TZ) $*"; }
stop(){ echo "STOP $*"; exit 1; }
for pair in "scratch:$SCRATCH" "head:$HEAD_SHA" "base:$BASE_SHA"; do
  [[ ${pair#*:} =~ ^[0-9a-f]{40}$ ]] || stop "${pair%%:*} sha '${pair#*:}' is not 40 lowercase hex"
done
[[ $HEAD_SHA == "$EXPECT_HEAD_PREFIX"* ]] || stop "head $HEAD_SHA does not start with $EXPECT_HEAD_PREFIX (PR #5342 head)"
[[ $BASE_SHA == "$EXPECT_BASE_PREFIX"* ]] || stop "base $BASE_SHA does not start with $EXPECT_BASE_PREFIX (origin/dev merge-base)"
[[ $SCRATCH != "$HEAD_SHA" && $SCRATCH != "$BASE_SHA" && $HEAD_SHA != "$BASE_SHA" ]] || stop "scratch/head/base shas are not distinct"
export DEBIAN_FRONTEND=noninteractive
step apt
sudo apt-get update -qq
sudo apt-get install -y -qq build-essential pkg-config libpq-dev jq python3-venv python3-dev curl ca-certificates git docker.io docker-compose-v2 >/dev/null
sudo systemctl enable --now docker >/dev/null
step clone
[[ -d /srv/c/repo/.git ]] || { git init -q /srv/c/repo && git -C /srv/c/repo remote add origin https://github.com/future-agi/future-agi.git; }
G(){ git -C /srv/c/repo "$@"; }
# All three exact commits, each by sha, depth DEPTH.
G fetch -q --depth "$DEPTH" origin "$BASE_SHA" "$HEAD_SHA" "$SCRATCH"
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
other=$(printf '%s\n' "$names" | grep -v -e "^$LANE/" -e '^$' || true)
[[ -z "$other" ]] || stop "scratch changes files outside $LANE/: $other"
# The change: stays inside futureagi/tracer/ (the two worktrees share one .venv synced from head) and contains the
# three expected files.
change=$(G diff --name-only --no-renames "$BASE_SHA" "$HEAD_SHA")
printf '%s\n' "$change" > /srv/c/results/change-files.txt
outside=$(printf '%s\n' "$change" | grep -v -e '^futureagi/tracer/' -e '^$' || true)
[[ -z "$outside" ]] || stop "change base..head touches files outside futureagi/tracer/ (shared venv): $outside"
for f in "${EXPECTED_FILES[@]}"; do
  printf '%s\n' "$change" | grep -qx -F "$f" || stop "change base..head does not touch $f"
done
# The marker: present in head (compiler and v2 builder), never anywhere in base.
for f in "${MARKER_FILES[@]}"; do
  nh=$(G show "$HEAD_SHA:$f" | grep -c -F "$MARKER" || true)
  (( nh >= 1 )) || stop "marker '$MARKER' not found in head $f"
done
nb=$(G grep -l -F "$MARKER" "$BASE_SHA" -- futureagi || true)
[[ -z "$nb" ]] || stop "marker '$MARKER' already present in base: $nb"
printf 'base %s\nhead %s\nscratch %s\n' "$BASE_SHA" "$HEAD_SHA" "$SCRATCH" | tee /srv/c/results/states.txt
for c in "$BASE_SHA" "$HEAD_SHA"; do
  for f in "${EXPECTED_FILES[@]}"; do echo "blob $c:$f $(G rev-parse "$c:$f")"; done
done | tee /srv/c/results/blobs.txt
G checkout -q -f "$HEAD_SHA"
[[ $(G rev-parse HEAD) == "$HEAD_SHA" ]] || stop "checkout is not at head"
rm -rf /srv/c/lane && mkdir -p /srv/c/lane && G archive "$SCRATCH" "$LANE" | tar -x -C /srv/c/lane --strip-components=1
# Every other lane file must be the reviewed content. bootstrap.sh cannot pin itself; the operator's boot
# command checks its sha256 before starting it.
EXPECTED_LANE_SHA256='fb382934158c8db01c595a92c9062b78b76a917e37e3c226ca20b13e18423561  README.md
8f5db10bfb89c9d9553b641d86ed0c9b4e1d2897f2aed0293700d941d1740cf8  build_dbs.sh
e23e593ff7afd0ad2fa7abed6523be2e4c7fd6a35609a3a652ba6b35fa919072  cache_preflight.sh
758524313dcc2ebaa8b0221352d6e4e223a030129df70e6f83fa8c2858261cb2  env.sh
0597e949c1a49f1a7cd60fd7504398cc7007cddeaff96cf7cdc2b6900ec41919  rule.txt
bf81f8ff5e612f1ec6b4880c0df0378ad31802b70a82b47187a82767046872bf  run_all.sh
2af5fe0bf3e9423288d2d5d509e953ed29f2e12a8e15cbcf89ddf70f4a632768  run_walk.sh
1ee2eb3077348f83aec0e10b97b5028fd3a1605d438ff1f9a158b5211d3ac585  seed_fixtures.py
955a432bea974c9b13666b8a7b560ae6f3954c4283a5c54e40e6e6092b206652  summarize.py
412bb8e7aec26896b6b49357b0c5a033d130884eda538434813455adc3fc0158  test_zz_statusbench.py'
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
wh=$(grep -c -F "$MARKER" "/srv/c/wt-head/$COMPILER" || true)
wb=$(grep -c -F "$MARKER" "/srv/c/wt-base/$COMPILER" || true)
(( wh >= 1 && wb == 0 )) || stop "worktree compilers do not carry the expected marker split (head=$wh base=$wb)"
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
# The repo's test sidecar tag is the floating 25.3-alpine; the earlier runs got 25.3.14.14. Any 25.3 patch is the
# same for base and head; the exact version is recorded.
[[ $v == 25.3.* ]] || stop "ClickHouse $v, expected a 25.3 release"
touch /srv/c/BOOTSTRAP_DONE
step done
