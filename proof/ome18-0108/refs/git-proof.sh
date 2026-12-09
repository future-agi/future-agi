#!/usr/bin/env bash
set -uo pipefail
export LC_ALL=C
repo=/srv/fleet/work/w1
out=$repo/proof/ome18-0108/refs
old_commit=431d16ebee2d1fdc7f443c7d99668d1c05e64362
old_blob=aed7a753eaf15255d7a94df685002bb3405f452a
fix_commit=397e9f15c4a7c52e8c637480298abe20333cc248
path=futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py
mdir=${path%/*}
hosted=futureagi/agentcc/hosted_migrations.py
cmd=futureagi/agentcc/management/commands/hosted_gateway_migrate.py
entry=futureagi/entrypoint.sh
redact() { sed -E 's#(https?://)[^ /:@]+(:[^ /@]*)?@#\1[redacted]@#g'; }
g() { git -C "$repo" "$@"; }
run() { printf '+ git -C %q' "$repo"; printf ' %q' "$@"; printf '\n'; g "$@" 2>&1 | redact; printf 'exit=%s\n' "${PIPESTATUS[0]}"; }
new_blob=$(g rev-parse "$fix_commit:$path") || exit 1
class() { case "$1" in "$old_blob") echo OLD;; "$new_blob") echo NEW;; '') echo absent;; *) echo other;; esac; }
{
  date -u
  run for-each-ref --contains "$old_commit" --format='%(refname)%09%(objectname)%09%(*objectname)'
  run ls-remote origin
  run config --get-all remote.origin.fetch
  run rev-parse --is-shallow-repository
} > "$out/ref-inventory.txt"
g for-each-ref --format='%(refname)%09%(objectname)%09%(*objectname)' > "$out/local-refs.tsv"
# Pull the exact remote output from the archived query, excluding command lines and status.
awk -F '\t' 'NF == 2 && $1 ~ /^[a-f0-9]+$/ && ($2 == "HEAD" || $2 ~ /^refs\//)' "$out/ref-inventory.txt" > "$out/remote-refs.tsv"
{
  printf '+ compare advertised object IDs against native head tracking refs and tags\n'
  while IFS=$'\t' read -r sha ref; do
    case "$ref" in
      HEAD) localref=refs/remotes/origin/HEAD;;
      refs/heads/*) localref=refs/remotes/origin/${ref#refs/heads/};;
      *) localref=$ref;;
    esac
    if [[ $ref == HEAD ]] && ! g show-ref --verify --quiet "$localref"; then
      printf 'SYMBOLIC_HEAD_NO_LOCAL_ALIAS\t%s\t%s\n' "$ref" "$sha"
      continue
    fi
    got=$(g rev-parse --verify -q "$localref" || :)
    if [[ $got != "$sha" ]]; then printf 'DIFF\t%s\t%s\t%s\n' "$ref" "$sha" "${got:-missing}"; fi
  done < "$out/remote-refs.tsv"
  printf 'advertised rows=%s local ref rows=%s\n' "$(wc -l < "$out/remote-refs.tsv")" "$(wc -l < "$out/local-refs.tsv")"
} > "$out/remote-completeness.txt"
{
  printf 'ref\ttip_object\tpeeled_commit\tcontains_431d16eb\t0108_class\t0108_blob\tRELEASE_BOUNDARY\tall_prism_0108_filenames\tlast_prism_migration_lexical\thosted_path_blob\tentrypoint_blob\thosted_command_blob\n'
  while IFS=$'\t' read -r ref tip peeled; do
    commit=$(g rev-parse --verify -q "$tip^{commit}" || :)
    has=no; [[ -n $commit ]] && g merge-base --is-ancestor "$old_commit" "$commit" && has=yes
    blob=$(g rev-parse --verify -q "$tip:$path" || :)
    hosted_blob=$(g rev-parse --verify -q "$tip:$hosted" || :)
    entry_blob=$(g rev-parse --verify -q "$tip:$entry" || :)
    cmd_blob=$(g rev-parse --verify -q "$tip:$cmd" || :)
    boundary=absent
    if [[ -n $hosted_blob ]]; then
      boundary=$(g cat-file blob "$hosted_blob" | grep -m1 '^RELEASE_BOUNDARY[[:space:]]*=' || :)
      boundary=${boundary:-'(declaration not matched)'}
    fi
    migrations=$(g ls-tree --name-only "$tip:$mdir" 2>/dev/null || :)
    names=$(grep -E '^0108.*\.py$' <<< "$migrations" | paste -sd, -)
    last=$(grep -E '^[0-9]{4}_.*\.py$' <<< "$migrations" | sort | tail -n1)
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$ref" "$tip" "${commit:--}" "$has" "$(class "$blob")" "${blob:--}" "$boundary" "${names:--}" "${last:--}" "${hosted_blob:--}" "${entry_blob:--}" "${cmd_blob:--}"
  done < "$out/local-refs.tsv"
} > "$out/all-ref-tips.tsv"
{
  printf 'Path: %s\nOLD: %s\nNEW: %s\n' "$path" "$old_blob" "$new_blob"
  run log --all --find-object="$old_blob" --format='%H %P %s' --raw --no-abbrev
  run log --all -m --full-history --find-object="$old_blob" --format='%H %P %s' --raw --no-abbrev
  run log --all --format='%H' -- "$path"
  run log --all --full-history -m --format='%H' -- "$path"
  printf '+ for each path-history commit and each diff parent, use git ls-tree SHA -- %q\n' "$path"
  { g log --all --format='%H' -- "$path"; g log --all --full-history -m --format='%H %P' -- "$path"; } | tr ' ' '\n' | sed '/^$/d' | sort -u | while read -r commit; do
    row=$(g ls-tree "$commit" -- "$path")
    blob=$(awk '{print $3}' <<< "$row")
    printf '%s\t%s\t%s\n' "$commit" "$(class "$blob")" "${row:--}"
  done
} > "$out/blob-history.txt"
{
  run ls-tree "$fix_commit" -- "$path" "$hosted" "$entry"
  for sha in 31068b6a 8400ed785222d5c66b5dcf73578557d4877af0cf; do
    run cat-file -t "$sha"
    run fetch origin "$sha"
    run cat-file -t "$sha"
    run ls-tree "$sha" -- "$path" "$hosted" "$entry"
    run for-each-ref --contains "$sha" --format='%(refname) %(objectname)'
    printf '+ git -C %q rev-list --all | grep -E %q ; counts from same walk\n' "$repo" "^$sha"
    g rev-list --all | awk -v sha="$sha" 'index($0,sha)==1 {print; n++} END {printf "reachable commits=%d matches=%d\n", NR, n}'
    printf '+ git -C %q rev-parse --disambiguate=%q\n' "$repo" "$sha"
    g rev-parse --disambiguate="$sha"
  done
} > "$out/candidate-objects.txt"
{
  printf '+ awk -F TAB: pick containing ref rows and print tree and gates\n'
  awk -F '\t' 'NR==1 || $4=="yes"' "$out/all-ref-tips.tsv"
  printf '\n+ awk -F TAB: tabulate ancestor status, blob class and RELEASE_BOUNDARY\n'
  awk -F '\t' 'NR>1 {n[$4 OFS $5 OFS $7]++} END {for (k in n) print n[k],k}' "$out/all-ref-tips.tsv" | sort
  printf '\n+ awk -F TAB: noncontaining refs with any 0108 filename\n'
  awk -F '\t' 'NR==1 || ($4=="no" && $8!="-")' "$out/all-ref-tips.tsv"
  printf '\n+ awk -F TAB: noncontaining main and release-looking refs\n'
  awk -F '\t' 'NR==1 || ($4=="no" && $1 ~ /(refs\/tags\/|refs\/heads\/(main|master)$|^refs\/remotes\/origin\/(main|master|HEAD|[^/]*release[^/]*|release\/|fleet-snap\/))/)' "$out/all-ref-tips.tsv"
} > "$out/relevant-ref-tips.txt"
{
  printf '+ unique hosted_migrations.py, hosted_gateway_migrate.py and entrypoint.sh blobs from containing refs (commands take corresponding blob ID)\n'
  while IFS=$'\t' read -r kind sha; do
    printf '\n[%s]\n' "$kind"
    printf '+ git -C %q cat-file blob %q | grep -nE %q\n' "$repo" "$sha" 'RELEASE_BOUNDARY|phase_targets|prism|migrate|verify-indexes|leaf_nodes|apply' 
    g cat-file blob "$sha" | grep -nE 'RELEASE_BOUNDARY|phase_targets|prism|migrate|verify-indexes|leaf_nodes|apply'
  done < <(awk -F '\t' 'NR>1 && $4=="yes" {if($10!="-") print "hosted_migrations.py\t"$10; if($11!="-") print "entrypoint.sh\t"$11; if($12!="-") print "hosted_gateway_migrate.py\t"$12}' "$out/all-ref-tips.tsv" | sort -u)
  printf '\n+ git -C %q show %q | nl -ba | sed -n %q\n' "$repo" "$fix_commit:$hosted" '20,205p'
  g show "$fix_commit:$hosted" | nl -ba | sed -n '20,205p'
} > "$out/ref-migration-gates.txt"
