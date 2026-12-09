#!/usr/bin/env bash
set -uo pipefail
export LC_ALL=C
unset -f grep 2>/dev/null || :
repo=/srv/fleet/work/w1
out=$repo/proof/ome18-0108/refs
board=/home/fleet/.claude/projects/-srv-fleet-work-w1/a349201d-4928-4ff0-bd1f-5e6bac6069c9/tool-results/mcp-plugin_fleet_board-tasks-1795838922625.txt
branch='hosted connect.{0,60}(round |r)(8|9|10|11|12|13)([^0-9]|$)|hosted-connect(-ux)?-r(8|9|10|11|12|13)([^0-9]|$)|lens-hc-r(8|9|10|11|12|13)([^0-9]|$)|hosted-connect-0108-fix|ome-30/|lens-fin|OME-30|prism 0108|hosted 0108|31068b6a|8400ed785|b8117ee6|0dbf4f3a|gwaudit'
public() { grep -viE 'password|secret|token|credentials?|authorization:|private[-_. ]?key|access[-_. ]?key|api[-_. ]?key|https?://[^ ]+@|gh[pousr]_|github_pat_' || :; }
g() { git -C "$repo" "$@"; }
{
  printf '+ mcp__plugin_fleet_board__tasks {"status":"done"}\nTool returned capped JSON to %s\n' "$board"
  printf '+ jq (query below), --arg branch %q %q\n' "$branch" "$board"
  query='.result | length, (.[] | select((.title+" "+(.result//""))|test($branch;"i")) | [.id,.status,.title,(.result//"")] | @tsv)'
  printf '%s\n' "$query"
  jq -r --arg branch "$branch" "$query" "$board" | public
  printf '\n+ git show --name-status --format=%%H,%%P,%%s for each grade-only tip\n'
  for sha in aab68b5a f7a969b5 6c96201a 2b53e729 0435d7e9 355e7822 ea326fdc; do g show --name-status --format='%H %P %s' "$sha" | public; done
  printf '\n+ git show r13 walk writer result, finisher lens, and r13 grade read-only setup lines (credential screen applied)\n'
  for spec in '9d05a4e9:docs/ux/hosted-connect-r13/RESULT.md' 'ea326fdc:REVIEW-OME30-FIN.md' '355e7822:docs/ux/LENS-HOSTED-CONNECT-R13.md'; do
    printf '+ git -C %q show %q | grep -niE %q\n' "$repo" "$spec" 'stack|standalone|image|worktree|compose|Method|evidence|INPUT|test'
    g show "$spec" | grep -niE 'stack|standalone|image|worktree|compose|Method|evidence|INPUT|test' | public
  done
  printf '\n+ Git ls-tree exact migration at build/test commits explicitly named by board (including earlier OLD proof base and r13 overlaid base)\n'
  for sha in a2f1e67e afc00c66 76d2ded10 3543a6bf9 e8a04d31e 657e35f3 4bfb1aad 0202e760f a977791d 3d4c2846 fc057016 9d05a4e9 ea326fdc; do
    printf '+ git -C %q ls-tree %q -- %s\n' "$repo" "$sha" 'futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py'
    g ls-tree "$sha" -- futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
  done
} > "$out/board-corroboration.txt"
