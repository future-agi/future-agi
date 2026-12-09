#!/usr/bin/env bash
set -uo pipefail
export LC_ALL=C
unset -f grep 2>/dev/null || :
repo=/srv/fleet/work/w1
out=$repo/proof/ome18-0108/refs
g() { git -C "$repo" "$@"; }
# Only collect public build/deploy source in allowed paths. Skip files that look like they hold keys/secrets.
allowed() { grep -viE '(^|/)(ee|settings)(/|$)|(^|/)(\.env[^/]*|settings[^/]*\.py|values[^/]*\.ya?ml|openapi\.py)$|password|secret|credentials|token|(^|[/_.-])([[:alnum:]_-]*[-_])?keys?([-_./]|$)|\.(pem|pfx|crt|png|jpe?g|gif|gz|zip|bin|so|woff2?|pdf|ttf|mp4|ico|webp|tar)$|(^|/)\.dockerignore$'; }
# Exclude full lines likely to carry credentials. Keep GitHub secret *references* only if they don't carry values (omitted here too).
public() { grep -viE 'password|secret|([[:alnum:]_-]*[-_])?token|access[-_. ]?key|api[-_. ]?key|private[-_. ]?key|credentials|https?://[^ ]+@' || :; }
selected_paths() {
  grep -Ei '^\.github/workflows/|(^|/)dockerfile[^/]*$|^release-please-config\.json$|^deploy/images\.toml$|^bin/|^deploy/[^/]+\.(md|sh)$|^deploy/helm/[^/]+/(templates/|hack/|Chart\.yaml$|README\.md$|UPGRADING\.md$)|^deploy/standalone/(bin/|supervisord\.conf$)|^futureagi/tfc/management/commands/bootstrap_install\.py$|^e2e/walks/hosted/run-hosted\.sh$|^e2e/stack/mcp-mock/build\.sh$|^(scripts|\.github/actions)/|(^|/)([^/]*entrypoint[^/]*\.sh|[^/]*compose[^/]*\.ya?ml)$' | allowed
}
{
  for sha in $(awk -F '\t' 'NR>1 && $4=="yes" {print $3}' "$out/all-ref-tips.tsv" | sort -u); do
    mapfile -t selected < <(g ls-tree -r --name-only "$sha" | selected_paths)
    if ((${#selected[@]})); then
      g ls-tree -r "$sha" -- "${selected[@]}" | awk -F '\t' -v sha="$sha" 'BEGIN {OFS="\t"} {split($1,a," "); print sha,a[3],$2}'
    fi
  done
} > "$out/build-path-variants.tsv"
{
  date -u
  printf 'Path and blob variants grouped from every containing ref, including: .github/workflows, Dockerfile*, deploy, bin, release-please, entrypoints, compose, Helm. Paths enumerated with git ls-tree -r, filtered in build-proof.sh. Inputs:\n'
  awk -F '\t' 'NR>1 && $4=="yes" {print $1,$3}' "$out/all-ref-tips.tsv"
  printf '\nSelected path/commit rows: %s; unique path/blob pairs: %s\n' "$(wc -l < "$out/build-path-variants.tsv")" "$(cut -f2- "$out/build-path-variants.tsv" | sort -u | wc -l)"
  while IFS=$'\t' read -r blob name; do
    contents=$(g cat-file blob "$blob") || continue
    signal='docker[ -](build|tag|push|buildx)|docker/(build-push|metadata|setup-buildx)-action|build-image-multiarch|release-images|image:|IMAGE_(TAG|REF|REPOSITORY)|ghcr\.io/|oci\.image\.revision|hosted_gateway_migrate|manage\.py.{0,100}migrate|[[:space:]]migrate[[:space:]]+--|RUN_MIGRATIONS|SKIP_MIGRATIONS|NO_STARTUP_DB_MUTATIONS|AUTO_MIGRATE|[Ee]ntrypoint|--push|migrate_and_seed|call\([[:space:]]*"migrate"|bootstrap_install|STARTUP_DB_MUTATION_MODE|E2E_STANDALONE_TAG|standalone_tag\('
    if [[ $name == .github/workflows/* ]]; then
      printf '\n+ git -C %q cat-file blob %q  # %s: trigger and build/push/deploy control lines (credentials omitted)\n' "$repo" "$blob" "$name"
      { grep -nE '^(name|on):|^[ ]{2}(push|pull_request(_target)?|release|workflow_call|workflow_dispatch|workflow_run|schedule|repository_dispatch|merge_group|deployment|deployment_status):|^[ ]{4}(branches(-ignore)?|tags(-ignore)?|types|workflows):|^[ ]{4,10}-( |\x27|\x22)(main|master|dev|release|develop|[vV][0-9*]|\*|refs/)|^[ ]+[[:alnum:]_-]*push[[:alnum:]_-]*:|^[ ]+if:.*(github\.|publish|push|release)|release_created|tag_name' <<< "$contents"; grep -nEi "$signal" <<< "$contents"; } | sort -t: -n -u | public
      # Image-relevant files get complete trigger block, preserving exact branch and tag matchers.
      if grep -qiE "$signal|(^|[-_ ])publish|release-please|container registry" <<< "$contents"; then
        printf 'on block:\n'
        awk '/^on:/ {printing=1} printing && !/^on:/ && /^[^#[:space:]]/ {exit} printing {print NR ":" $0}' <<< "$contents" | public
      fi
    elif [[ $name == release-please-config.json || $name == deploy/images.toml ]]; then
      printf '\n+ git -C %q cat-file blob %q  # %s\n' "$repo" "$blob" "$name"
      nl -ba <<< "$contents" | public
    elif grep -qiE "$signal" <<< "$contents" || [[ ${name,,} == *dockerfile* ]]; then
      printf '\n+ git -C %q cat-file blob %q  # %s: build and runtime signals (credentials omitted)\n' "$repo" "$blob" "$name"
      grep -nEi "$signal|^[[:space:]]*(FROM|COPY|CMD|ENTRYPOINT|command:|[Bb]uild:|context:|dockerfile:|pull_policy:|args:)|bootstrap|startup_args|release_boundary|--phase|helm\.sh/hook" <<< "$contents" | public
    fi
  done < <(cut -f2- "$out/build-path-variants.tsv" | sort -u -t $'\t' -k2,2 -k1,1)
} > "$out/build-definitions.txt"
{
  states=()
  for sha in $(awk -F '\t' 'NR>1 && $4=="yes" {print $3}' "$out/all-ref-tips.tsv" | sort -u); do
    printf '\n[%s] workflow publication/migration controls by commit: \n' "$sha"
    printf '+ git -C %q grep -nEI %q %q -- %s\n' "$repo" 'hosted_gateway_migrate|manage[.]py.{0,36}migrate|push:[ ]*(true|\$\{\{)|docker[ ]+(buildx[ ]+build|build|push)|docker/(build-push|metadata)-action' "$sha" '<each allowlisted path as enumerated in build-path-variants.tsv>'
    mapfile -t paths < <(awk -F '\t' -v s="$sha" '$1==s {print $3}' "$out/build-path-variants.tsv")
    g grep -nEI 'hosted_gateway_migrate|manage[.]py.{0,36}migrate|push:[ ]*(true|\$\{\{)|docker[ ]+(buildx[ ]+build|build|push)|docker/(build-push|metadata)-action' "$sha" -- "${paths[@]}" | public
  done
} > "$out/build-path-usage-by-commit.txt"
