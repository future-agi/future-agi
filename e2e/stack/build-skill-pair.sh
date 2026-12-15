#!/usr/bin/env bash
# Build from the three checkouts selected by the workflow. Do not consume local packages.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
sdk=$(realpath "${1:?SDK checkout}"); traceai=$(realpath "${2:?traceAI checkout}")
dist=${3:?new absolute output directory}
product=$(git -C "$root" rev-parse HEAD)
[[ $dist == /* && ! -e $dist && $product == "${GITHUB_SHA:?}" ]]
sdk_commit=$(jq -er '.sdk.commit' <<< "${SKILL_REFS:?resolved branches and commits}")
trace_commit=$(jq -er '.traceai.commit' <<< "$SKILL_REFS")
[[ $(git -C "$sdk" rev-parse HEAD) == "$sdk_commit" ]]
[[ $(git -C "$traceai" rev-parse HEAD) == "$trace_commit" ]]
printf 'Testing %s with %s @ %s and %s @ %s\n' "$product" \
  "$(jq -er '.sdk.branch' <<< "$SKILL_REFS")" "$sdk_commit" "$(jq -er '.traceai.branch' <<< "$SKILL_REFS")" "$trace_commit"
for repo in "$sdk" "$traceai"; do
  state=$(git -C "$repo" status --porcelain --untracked-files=all --ignored)
  [[ -z $state ]] || { echo 'Expected clean disposable package checkouts' >&2; exit 1; }
done
contract=$(python3 -IB "$root/e2e/stack/check-skill-contract.py" "$root" "$sdk" "$product")
mkdir -p "$dist"
pnpm_tools=$(mktemp -d)
trap 'rm -rf "$pnpm_tools"' EXIT

# Use the pnpm major matching each checkout's frozen lock format, not a floating CLI.
pnpm_version() {
  case $(sed -n "s/^lockfileVersion: ['\"]*\([0-9]*\).*/\1/p" "$1/pnpm-lock.yaml") in
    6) echo 8.15.0 ;;
    9) echo 10.30.1 ;;
    *) echo 'Unsupported pnpm lockfile version' >&2; return 1 ;;
  esac
}
sdk_pnpm_ver=$(pnpm_version "$sdk/typescript/futureagi")
trace_pnpm_ver=$(pnpm_version "$traceai/typescript")

# Overlap Python wheel builds with installing each pinned pnpm CLI once (avoiding
# repeated cold `npx --yes` downloads across install, build, and pack).
(
  for repo in "$sdk" "$traceai"; do
    uv build --python 3.11 --wheel "$repo/python" --out-dir "$dist"
  done
) &
pid_py=$!

if [[ $sdk_pnpm_ver == "$trace_pnpm_ver" ]]; then
  pnpm_versions=("$sdk_pnpm_ver")
else
  pnpm_versions=("$sdk_pnpm_ver" "$trace_pnpm_ver")
fi
pnpm_install_pids=()
for ver in "${pnpm_versions[@]}"; do
  npm install --prefix "$pnpm_tools/$ver" --cache "$pnpm_tools/npm-cache-$ver" --no-audit --no-fund --ignore-scripts "pnpm@$ver" &
  pnpm_install_pids+=($!)
done
install_status=0
for pid in "${pnpm_install_pids[@]}"; do wait "$pid" || install_status=$?; done
if (( install_status != 0 )); then
  wait "$pid_py" || true
  exit "$install_status"
fi

sdk_pnpm="$pnpm_tools/$sdk_pnpm_ver/node_modules/.bin/pnpm"
trace_pnpm="$pnpm_tools/$trace_pnpm_ver/node_modules/.bin/pnpm"

(
  cd "$sdk/typescript/futureagi"
  export PATH="$(dirname "$sdk_pnpm"):$PATH"
  XDG_CACHE_HOME="$pnpm_tools/cache-sdk" XDG_STATE_HOME="$pnpm_tools/state-sdk" \
    pnpm install --store-dir "$pnpm_tools/store-sdk" --ignore-workspace --frozen-lockfile --ignore-scripts
  pnpm run build
  # Some npm releases still run the package's prepare script (`pnpm run build`)
  # during pack; PATH already places the lockfile's pinned pnpm first.
  npm pack --ignore-scripts --pack-destination "$dist"
) &
pid_sdk=$!

(
  cd "$traceai/typescript"
  export PATH="$(dirname "$trace_pnpm"):$PATH"
  XDG_CACHE_HOME="$pnpm_tools/cache-traceai" XDG_STATE_HOME="$pnpm_tools/state-traceai" \
    pnpm --filter '@traceai/fi-core...' install --store-dir "$pnpm_tools/store-traceai" --frozen-lockfile --ignore-scripts
  pnpm --workspace-concurrency=1 --filter '@traceai/fi-core...' run build
  # Pack sequentially in dependency order: each package's `prepare` script runs
  # `pnpm run build` (`rimraf dist && tsc ...`), so packing both concurrently
  # wipes `fi-semantic-conventions/dist` while `fi-core`'s `tsc` reads it.
  for pkg in fi-semantic-conventions fi-core; do
    pnpm --dir "packages/$pkg" pack --pack-destination "$dist"
  done
) &
pid_trace=$!

build_status=0
for pid in "$pid_py" "$pid_sdk" "$pid_trace"; do wait "$pid" || build_status=$?; done
(( build_status == 0 )) || exit "$build_status"

cd "$dist"
# Match exactly one real artifact per role before issuing the source/build receipt.
record() {
  [[ $# == 1 && -f $1 ]] || { echo 'Expected exactly one package for this role' >&2; return 1; }
  jq -n --arg file "$1" --arg sha "$(sha256sum "$1" | cut -d' ' -f1)" '{file:$file,sha256:$sha}'
}
shopt -s nullglob
sdk_py=$(record futureagi-*.whl); trace_py=$(record fi_instrumentation_otel-*.whl)
sdk_ts=$(record future-agi-sdk-*.tgz); core=$(record traceai-fi-core-*.tgz); sem=$(record traceai-fi-semantic-conventions-*.tgz)
jq -n --arg product "$product" --argjson refs "$SKILL_REFS" --argjson contract "$contract" \
  --argjson sdk_python "$sdk_py" --argjson traceai_python "$trace_py" --argjson sdk_ts "$sdk_ts" \
  --argjson traceai_ts "$core" --argjson semconv_ts "$sem" \
  '{schema:2,sources:{$product,sdk:$refs.sdk.commit,traceai:$refs.traceai.commit},
    branches:($refs | map_values(.branch)),contract:$contract,
    artifacts:{$sdk_python,$traceai_python,$sdk_ts,$traceai_ts,$semconv_ts}}' > pair.json
sha256sum -- *.whl *.tgz > SHA256SUMS
sha=$(sha256sum pair.json | cut -d' ' -f1)
python3 -I "$root/e2e/stack/verify-skill-packages.py" "$dist" "$sha" "$product" "$sdk_commit" "$trace_commit" --require-sums
printf 'pair_sha256=%s\n' "$sha" >> "${GITHUB_OUTPUT:?}"
printf 'sdk_sha256=%s\n' "$(jq -er '.sha256' <<< "$sdk_py")" >> "$GITHUB_OUTPUT"
