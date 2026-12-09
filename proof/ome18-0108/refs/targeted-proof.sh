#!/usr/bin/env bash
set -uo pipefail
export LC_ALL=C
unset -f grep 2>/dev/null || :
repo=/srv/fleet/work/w1
out=$repo/proof/ome18-0108/refs
ref=397e9f15c4a7c52e8c637480298abe20333cc248
old=a2f1e67e81ab805a81f8b7300a19fb318756fac2
g() { git -C "$repo" "$@"; }
public() { grep -viE 'password|secret|token|credentials?|authorization:|private[-_. ]?key|access[-_. ]?key|api[-_. ]?key|https?://[^ ]+@|gh[pousr]_|github_pat_' || :; }
extract() {
  printf '\n+ git -C %q show %q | nl -ba | sed -n %q  # credential-bearing lines removed\n' "$repo" "$1:$2" "$3"
  g show "$1:$2" | nl -ba | sed -n "$3" | public
}
{
  date -u
  printf '+ git -C %q ls-remote --symref origin HEAD\n' "$repo"
  g ls-remote --symref origin HEAD 2>&1 | sed -E 's#(https?://)[^ /:@]+(:[^ /@]*)?@#\1[redacted]@#g'
  printf '\n+ count advertised refs by namespace from remote-refs.tsv\n'
  awk -F '\t' '{if($2~/^refs\/heads\//)n["refs/heads/*"]++; else if($2~/^refs\/tags\//)n["refs/tags/*"]++; else n[$2]++} END{for(k in n)print k,n[k]}' "$out/remote-refs.tsv" | sort
  printf '\n+ classify local Git origin transport from config (URL not emitted)\n'
  origin=$(g config --get remote.origin.url || :)
  case "$origin" in /*|file://*|./*|../*) echo 'local file origin';; https://*|http://*) echo 'HTTP(S) origin';; ssh://*|git@*) echo 'SSH origin';; *) echo 'other or unknown transport';; esac
  printf '\n+ extract noncontaining main/branch snapshots/release-looking ref tips from all-ref-tips.tsv\n'
  awk -F '\t' 'NR == 1 || ($4=="no" && tolower($1) ~ /(^|\/)(main|master|dev|develop|head|prod|stage|staging)(\/|$)|refs\/tags\/|fleet-snap\/|(^|[\/_.-])(release|final|sealed|fold|candidate|recut|re-cut|hotfix)([\/_.-]|$)/)' "$out/all-ref-tips.tsv" | cut -f1-9
  printf '\n+ exact noncontaining refs with unrelated numbered 0108 files\n'
  awk -F '\t' 'NR==1 || ($4=="no" && $8!="-")' "$out/all-ref-tips.tsv" | cut -f1-9
  printf '\n+ aggregate noncontaining refs and prism 0108 filenames\n'
  awk -F '\t' 'NR>1 && $4=="no" {n++; if($8!="-") h++} END {printf "non-containing refs=%d\nnon-containing with any 0108*.py=%d\n", n,h}' "$out/all-ref-tips.tsv"
} > "$out/release-ref-scope.txt"
{
  extract "$old" futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py '1,66p'
  extract "$ref" futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py '1,112p'
  extract "$old" futureagi/agentcc/hosted_migrations.py '33,83p'
  extract "$ref" futureagi/agentcc/hosted_migrations.py '33,83p'
  extract "$ref" futureagi/agentcc/management/commands/hosted_gateway_migrate.py '131,164p;179,231p;260,291p'
  extract "$ref" futureagi/manage.py '8,24p'
  extract "$ref" futureagi/model_hub/apps.py '58,77p;213,266p;378,406p'
  extract "$ref" futureagi/entrypoint.sh '15,90p;221,234p;299,339p'
  extract "$ref" deploy/README.md '94,127p'
  extract "$ref" docker-compose.distributed.yml '304,333p'
  extract "$ref" deploy/docker-compose.production.yml '1,14p;55,68p'
  extract "$ref" deploy/docker-compose.hosted.yml '1,51p;88,115p'
  extract "$ref" deploy/helm/futureagi/templates/hosted-migration-job.yaml '1,92p'
  extract "$ref" deploy/helm/futureagi/templates/bootstrap/job.yaml '1,17p;38,46p;85,99p'
  extract "$ref" deploy/standalone/supervisord.conf '84,98p'
  extract "$ref" deploy/standalone/bin/bootstrap.py '587,602p;690,719p;747,790p'
  extract "$ref" futureagi/tfc/management/commands/bootstrap_install.py '184,249p;373,455p'
} > "$out/startup-routes.txt"
{
  extract "$ref" .github/workflows/release-please.yml '1,41p'
  extract "$ref" release-please-config.json '1,9p;49,62p'
  extract "$ref" .github/workflows/release-images.yml '1,44p;49,72p;95,174p;221,255p;515,531p;551,565p;657,699p'
  extract "$ref" .github/workflows/build-image-multiarch.yml '31,44p;119,131p;218,237p;321,356p;386,392p'
  extract "$ref" .github/workflows/release-backend.yml '1,53p'
  extract "$ref" .github/workflows/base-image-publish.yml '1,25p;30,60p'
  extract "$ref" .github/workflows/standalone-ci.yml '47,75p;82,90p;210,248p;299,367p'
  extract "$ref" .github/workflows/e2e-ci.yml '1,46p;220,241p;308,315p'
  extract "$ref" .github/workflows/images-ci.yml '1,16p;40,75p'
  extract "$ref" futureagi/Dockerfile.oss '1,30p;274,309p'
  extract "$ref" deploy/standalone/Dockerfile '2,43p;150,225p'
  printf '\n+ Git source of bin/e2e default standalone tag and Docker build paths\n'
  extract "$ref" bin/e2e '306,347p'
  g show "$ref:bin/e2e" | /usr/bin/grep -nE -A4 'standalone_tag\(\)' | public
  extract "$ref" bin/lib/build-local.sh '1,92p'
  extract "$ref" e2e/stack/mcp-mock/build.sh '1,120p'
  printf '\n+ blob variant counts for key build and deployment inputs, per build-path-variants.tsv\n'
  cut -f2- "$out/build-path-variants.tsv" | sort -u | awk -F '\t' '$2 ~ /(\/workflows\/(release-|build-image|base-image|e2e-ci|standalone-ci)|\/entrypoint\.sh$|deploy\/standalone\/bin\/bootstrap.py$|\/bootstrap_install\.py$|\/hosted-migration-job.yaml$|\/docker-compose.hosted.yml$|bin\/e2e$)/ {n[$2]++} END {for (k in n) print n[k],k}' | sort -k2
} > "$out/image-publication-routes.txt"
{
  printf 'ref\ttip_sha\t0108_blob_class\tRELEASE_BOUNDARY\thosted_schema\thosted_backfill_apply\thosted_check\tplain_migrate_if_authorized\tentrypoint_backend_or_bootstrap_if_authorized_fast_startup_false\n'
  awk -F '\t' 'BEGIN{OFS="\t"} NR>1 && $4=="yes" { if($5=="OLD") print $1,$2,$5,$7,"refuses: graph/contract mismatch","refuses: graph/contract mismatch","refuses: graph/contract mismatch","applies OLD if pending","applies OLD if pending"; else if($5=="NEW") print $1,$2,$5,$7,"accepted; targets 0046, not 0108","applies NEW if pending and phase gates pass","read-only; passes leaf gate, rejects pending plan","applies NEW if pending","applies NEW if pending"; else print $1,$2,$5,$7,"review","review","review","review","review" }' "$out/all-ref-tips.tsv"
} > "$out/ref-application-matrix.tsv"
{
  printf '+ bash -n Git/build/history/records/targeted proof runners\n'
  for f in "$out"/*.sh; do bash -n "$f" && printf 'ok %s\n' "$f"; done
  printf '\nFor evidence file context, read-only: /srv/fleet/inputs/o18decl/MIG0108-OLDCODE-SAFETY-ROW.md\n'
  printf '+ grep adjudication lines (the full file was read separately)\n'
  grep -nE 'gwaudit-repo|\*\*Old code|^## Forward bug|phase_targets then raises|\*\*AS WRITTEN' /srv/fleet/inputs/o18decl/MIG0108-OLDCODE-SAFETY-ROW.md
} > "$out/proof-checks.txt"
