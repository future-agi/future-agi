#!/bin/bash
# build_tree.sh <TREE> <sha>: production build of one tree from its own commit, as the frontend Dockerfile does it.
#   worktree /srv/c/trees/<TREE> at <sha>; yarn install --frozen-lockfile; yarn build with a clean env
#   (VITE_ENVIRONMENT=production, VITE_HOST_API=http://127.0.0.1:8000, VITE_SKILL_TRACES=off, nothing else);
#   delete dist/**/*.map and the tree's own Dockerfile PRUNE_PUBLIC_ASSETS dirs (with the Dockerfile's
#   reference check); write dist/config.js with the tree's own docker-entrypoint.sh (FRONTEND_CONFIG_ONLY=true);
#   add dist/speedapp-blank.html (harness storage-seeding page, referenced by nothing in the app).
# Writes results/builds.txt (one line), results/build-<TREE>.time, results/dist-<TREE>.sha256,
# results/index-<TREE>.html, results/config-<TREE>.js, logs/yarn-install-<TREE>.log, logs/build-<TREE>.log.
# Every command's rc is checked explicitly (no -e); any failure prints STOP and exits 1.
set -uo pipefail
T=$1; SHA=$2
R=/srv/c/results; LG=/srv/c/logs; TR=/srv/c/trees/$T; F=$TR/frontend
NODEBIN=/srv/c/node/bin
SKILL_TRACES=off
API=http://127.0.0.1:8000
CLEAN_PATH=$NODEBIN:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
stop(){ echo "STOP build $T: $*"; exit 1; }
say(){ echo "== $(date -u +%FT%TZ) build $T: $*"; }

# Disk check sized to this step: node_modules (~2-3 GiB) + yarn cache growth (~2 GiB on the first tree) +
# vite build output and temp (~1 GiB), with margin.
free=$(df --output=avail -B1G /srv/c | tail -1 | tr -d ' ')
say "free ${free} GiB"
(( free >= 12 )) || stop "only ${free} GiB free, need 12"

mkdir -p /srv/c/trees
if [[ -d $TR ]]; then
  [[ $(git -C "$TR" rev-parse HEAD 2>/dev/null) == "$SHA" ]] || stop "$TR exists at another commit"
else
  git -C /srv/c/repo worktree add -q --detach "$TR" "$SHA" || stop "worktree add failed"
fi
head=$(git -C "$TR" rev-parse HEAD) || stop "rev-parse failed"
[[ $head == "$SHA" ]] || stop "worktree HEAD $head != $SHA"
[[ -z $(git -C "$TR" status --porcelain) ]] || stop "worktree not clean before the build"
# Vite loads .env, .env.local, .env.production(.local) from the project root: none may exist besides the example.
envs=$(cd "$F" && ls -a | grep '^\.env' | grep -v '^\.env\.example$' || true)
[[ -z $envs ]] || stop "unexpected env files in frontend/: $envs"
[[ $("$NODEBIN/node" -v) == v22.18.0 ]] || stop "node is not v22.18.0"

say "yarn install"
t0=$SECONDS
(cd "$F" && timeout 1500 env -i HOME="$HOME" PATH="$CLEAN_PATH" LANG=C.UTF-8 \
  yarn install --frozen-lockfile --non-interactive --network-timeout 600000) > "$LG/yarn-install-$T.log" 2>&1
rc=$?; install_s=$((SECONDS - t0))
(( rc == 0 )) || { tail -40 "$LG/yarn-install-$T.log"; stop "yarn install rc=$rc"; }

say "yarn build"
rm -rf "$F/dist"
t0=$SECONDS
(cd "$F" && /usr/bin/time -v -o "$R/build-$T.time" timeout 2400 env -i HOME="$HOME" PATH="$CLEAN_PATH" LANG=C.UTF-8 \
  VITE_ENVIRONMENT=production VITE_HOST_API="$API" VITE_SKILL_TRACES="$SKILL_TRACES" yarn build) > "$LG/build-$T.log" 2>&1
rc=$?; build_s=$((SECONDS - t0))
(( rc == 0 )) || { tail -60 "$LG/build-$T.log"; stop "yarn build rc=$rc"; }
[[ -f $F/dist/index.html ]] || stop "dist/index.html missing"
maxrss=$(awk -F': ' '/Maximum resident set size/{print $2}' "$R/build-$T.time")

say "Dockerfile post-build steps"
find "$F/dist" -name '*.map' -delete || stop "map delete failed"
prune=$(grep -m1 '^ARG PRUNE_PUBLIC_ASSETS=' "$F/Dockerfile" | sed -e 's/^ARG PRUNE_PUBLIC_ASSETS="\(.*\)"$/\1/')
[[ -n $prune && $prune != *ARG* ]] || stop "cannot read PRUNE_PUBLIC_ASSETS from frontend/Dockerfile"
for d in $prune; do rm -rf "${F:?}/dist/$d" || stop "prune $d failed"; done
pruned="$(printf '%s|' $prune)"
if grep -rlE "(${pruned%|})/" "$F/dist" --include='*.html' --include='*.js' --include='*.css' --include='*.json'; then
  stop "dist references a pruned public/ directory (the Docker build would fail)"
fi

say "config.js via the tree's docker-entrypoint.sh"
env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin CONFIG_PATH="$F/dist/config.js" FRONTEND_CONFIG_ONLY=true VITE_HOST_API="$API" \
  sh "$F/docker-entrypoint.sh" > "$LG/entrypoint-$T.log" 2>&1
rc=$?
(( rc == 0 )) || { cat "$LG/entrypoint-$T.log"; stop "docker-entrypoint.sh rc=$rc"; }
grep -qF "VITE_HOST_API: \"$API\"," "$F/dist/config.js" || { cat "$F/dist/config.js"; stop "config.js does not carry VITE_HOST_API"; }
cp "$F/dist/config.js" "$R/config-$T.js"
printf '<!doctype html><meta charset="utf-8"><title>blank</title>\n' > "$F/dist/speedapp-blank.html" || stop "blank page write failed"

say "manifest"
(cd "$F/dist" && find . -type f -print0 | sort -z | xargs -0 sha256sum) > "$R/dist-$T.sha256" || stop "manifest failed"
cp "$F/dist/index.html" "$R/index-$T.html"
files=$(wc -l < "$R/dist-$T.sha256")
bytes=$(du -sb "$F/dist" | cut -f1)
jsn=$(find "$F/dist/assets" -name '*.js' | wc -l)
idx=$(sha256sum "$F/dist/index.html" | cut -c1-64)
mp=$(grep -o 'rel="modulepreload"' "$F/dist/index.html" | wc -l)
gf_html=$(grep -c 'fonts.googleapis.com' "$F/dist/index.html")
gf_css=$( (grep -l 'fonts.googleapis.com' "$F"/dist/assets/*.css 2>/dev/null || true) | wc -l)
git_dirty=$(git -C "$TR" status --porcelain | wc -l)
line="tree=$T sha=$SHA index_sha256=$idx dist_files=$files dist_bytes=$bytes js_files=$jsn modulepreload_links=$mp googlefonts_in_index=$gf_html css_with_googlefonts=$gf_css install_s=$install_s build_s=$build_s build_maxrss_kb=$maxrss tracked_changes_after_build=$git_dirty skill_traces=$SKILL_TRACES"
echo "$line" | tee -a "$R/builds.txt"
say "done"
