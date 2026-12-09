#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
repo=/srv/fleet/work/w1
out=$repo/proof/ome18-0108/refs
path=futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
old=aed7a753eaf15255d7a94df685002bb3405f452a
new=7533f972026cb725f3bea038d8d9dc40ac64004d
g() { git -C "$repo" "$@"; }
{
  printf 'commit\t0108_class\t0108_blob\n'
  mapfile -t commits < <(awk -F '\t' 'NR>1 && $3 != "-" {print $3}' "$out/all-ref-tips.tsv" | sort -u | g rev-list --stdin)
  paste <(printf '%s\n' "${commits[@]}") <(printf '%s:'"$path"'\n' "${commits[@]}" | g cat-file --batch-check='%(objectname) %(objecttype) %(rest)') | awk -v old="$old" -v new="$new" 'BEGIN {OFS="\t"} $3=="missing" {print $1,"absent","-"; next} $3=="blob" {print $1,($2==old?"OLD":$2==new?"NEW":"other"),$2; next} {print $1,"unexpected",$0}'

} > "$out/all-reachable-commits.tsv"
{
  printf '+ git -C %q rev-list --stdin over captured local-ref snapshot tips; git -C %q cat-file --batch-check for each commit:path (see history-proof.sh and all-reachable-commits.tsv)\n' "$repo" "$repo"
  awk -F '\t' 'NR>1 {n[$2]++} END {for (k in n) printf "%s\t%s\n", k,n[k]}' "$out/all-reachable-commits.tsv" | sort
  printf '\n+ for every other-body commit: git ls-tree <sha> -- <path>; git show -s --format=%%H,%%P,%%s <sha>\n'
  while IFS=$'\t' read -r sha _ blob; do
    g show -s --format='%H %P %s' "$sha"
    g ls-tree "$sha" -- "$path"
  done < <(awk -F '\t' '$2=="other"' "$out/all-reachable-commits.tsv")
  printf '\n+ git diff OLD_blob other_blob -- (migration body differences only)\n'
  while read -r blob; do
    g diff "$old" "$blob" --
  done < <(awk -F '\t' '$2=="other" {print $3}' "$out/all-reachable-commits.tsv" | sort -u)
} > "$out/reachable-history-summary.txt"
{
  printf '+ For every reachable OLD commit, inspect release and startup files with git ls-tree SHA -- <paths>. Counts include all distinct blob IDs.\n'
  paths=(.github/workflows/release-please.yml .github/workflows/release-images.yml .github/workflows/release-backend.yml .github/workflows/build-image-multiarch.yml .github/workflows/base-image-publish.yml .github/workflows/standalone-ci.yml .github/workflows/e2e-ci.yml release-please-config.json futureagi/entrypoint.sh futureagi/agentcc/hosted_migrations.py futureagi/agentcc/management/commands/hosted_gateway_migrate.py futureagi/tfc/management/commands/bootstrap_install.py deploy/standalone/bin/bootstrap.py deploy/docker-compose.hosted.yml deploy/helm/futureagi/templates/hosted-migration-job.yaml bin/e2e)
  printf 'paths:'; printf ' %q' "${paths[@]}"; printf '\n'
  while read -r sha; do
    g ls-tree "$sha" -- "${paths[@]}" | awk -v sha="$sha" 'BEGIN{OFS="\t"}{print sha,$3,$4}'
  done < <(awk -F '\t' '$2=="OLD" {print $1}' "$out/all-reachable-commits.tsv")
} > "$out/old-history-build-paths.tsv"
