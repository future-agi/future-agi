#!/usr/bin/env bash
# Scratch, not for merge: the SIM-E2E-006 fixture-token runs on a throwaway cloud VM.
# The VM clones everything it runs from GitHub; nothing is copied to it.
#
#   vm.sh setup <lane-head> <sweep-head>   Docker, Node 22.18, a checkout of the lane head
#   vm.sh build                            the distributed e2e-ci.yml leg's images, from the checkout
#   vm.sh up                               bin/e2e up
#   vm.sh sweep <sha>                      fixture tokens through the import's redaction path
#   vm.sh run <label> <sha> <repeat> <spec...>  the spec files as committed at <sha>, retries 0
# A <sha> not yet fetched is fetched from the scratch branch.
#   vm.sh checks                           yarn typecheck and yarn catalog:check on the lane head
#   vm.sh pack <label>                     ~/ev-<label>.tgz and its sha256
set -euo pipefail
REPO=https://github.com/future-agi/future-agi.git
FA=$HOME/fa
EV=$HOME/ev
NODE_VERSION=v22.18.0
export PATH=$HOME/node/bin:$PATH
export COREPACK_ENABLE_DOWNLOAD_PROMPT=0
export IMAGE_TAG=e2e-ci E2E_GOOGLE_IMAGE_TAG=e2e-ci CODE_EXECUTOR_VERSION=e2e-ci
mkdir -p "$EV"
stage=$1; shift
have() { git -C "$FA" cat-file -e "$1^{commit}" 2>/dev/null \
  || git -C "$FA" fetch -q --depth 8 origin test/sim6-token-sweep test/sim-e2e-006-fixture-token; git -C "$FA" cat-file -e "$1^{commit}"; }

case "$stage" in
setup)
  lane=$1; sweep=$2
  mkdir -p "$EV/setup"; exec > >(tee -a "$EV/setup/setup.log") 2>&1
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-compose-v2 docker-buildx jq
  sudo usermod -aG docker "$USER"
  sudo chmod 666 /var/run/docker.sock
  docker version --format '{{.Server.Version}}'; docker compose version; docker buildx version
  cd "$HOME"
  curl -fsSLO "https://nodejs.org/dist/$NODE_VERSION/node-$NODE_VERSION-linux-x64.tar.xz"
  curl -fsSLO "https://nodejs.org/dist/$NODE_VERSION/SHASUMS256.txt"
  grep " node-$NODE_VERSION-linux-x64.tar.xz\$" SHASUMS256.txt | sha256sum -c -
  mkdir -p node && tar -xJf "node-$NODE_VERSION-linux-x64.tar.xz" -C node --strip-components=1
  node --version; npm install -g --silent yarn@1.22.22; yarn --version
  [ -d "$FA/.git" ] || { git init -q "$FA"; git -C "$FA" remote add origin "$REPO"; }
  cd "$FA"
  git fetch -q --depth 4 origin dev test/sim-e2e-006-fixture-token test/sim6-token-sweep
  git cat-file -e "$lane^{commit}"; git cat-file -e "$sweep^{commit}"
  git checkout -q --detach "$lane"
  git log --format='%H %s' -3 | tee "$EV/setup/lane-log.txt"
  git diff --stat "$lane~2" "$lane" | tee "$EV/setup/lane-vs-dev.txt"
  df -h / | tee "$EV/setup/df.txt"
  ;;
build)
  mkdir -p "$EV/build"; exec > >(tee -a "$EV/build/build.log") 2>&1
  cd "$FA"
  python3 -I futureagi/.ci/lock_wheels.py fetch futureagi/uv.lock "$HOME/lock-wheels-cache" "$HOME/lock-wheels"
  mkdir -p futureagi/docker/lock-wheels && cp "$HOME"/lock-wheels/*.whl futureagi/docker/lock-wheels/
  sha256sum futureagi/docker/lock-wheels/*.whl | tee "$EV/build/lock-wheels.sha256"
  printf '\n%s\n' "FUTURE_AGI_VERSION=$IMAGE_TAG" >> e2e/stack/e2e.env
  printf '%s\n' "E2E_FI_COLLECTOR_VERSION=$IMAGE_TAG" >> e2e/stack/e2e.env
  printf '\n%s\n' "FRONTEND_VERSION=$IMAGE_TAG" >> e2e/stack/e2e.env
  printf '\n%s\n' "AGENTCC_GATEWAY_VERSION=$IMAGE_TAG" >> e2e/stack/e2e.env
  docker buildx inspect e2e >/dev/null 2>&1 || docker buildx create --name e2e --driver docker-container >/dev/null
  start=$(date +%s)
  docker buildx bake --builder e2e -f e2e/stack/docker-bake.hcl code-executor backend fi-collector frontend gateway
  echo "bake_seconds=$(( $(date +%s) - start ))"
  BUILDX_BUILDER=default docker build --build-arg BASE_TAG="$IMAGE_TAG" -t "futureagi/future-agi:$IMAGE_TAG" -f e2e/stack/backend/Dockerfile .
  BUILDX_BUILDER=default docker build --build-arg BASE_TAG="$IMAGE_TAG" -t "futureagi/frontend:$IMAGE_TAG" -f e2e/stack/frontend/Dockerfile .
  docker buildx prune --builder e2e -af >/dev/null || true
  docker images --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' | grep ":$IMAGE_TAG " | tee "$EV/build/images.txt"
  (cd e2e && yarn install --frozen-lockfile && npx playwright install --with-deps chromium)
  df -h / | tee "$EV/build/df.txt"
  ;;
up)
  mkdir -p "$EV/up"; exec > >(tee -a "$EV/up/up.log") 2>&1
  cd "$FA"
  rc=0; bin/e2e up || rc=$?
  bin/e2e ps > "$EV/up/ps.txt" 2>&1 || true
  if [ "$rc" != 0 ]; then bin/e2e logs --no-color --tail 300 > "$EV/up/logs-tail.txt" 2>&1 || true; fi
  echo "up rc=$rc"; exit "$rc"
  ;;
sweep)
  sha=$1; mkdir -p "$EV/sweep"; cd "$FA"; have "$sha"
  git show "$sha:e2e/scratch-sim6/sim6_token_sweep.py" > "$EV/sweep/sim6_token_sweep.py"
  sha256sum "$EV/sweep/sim6_token_sweep.py" | tee "$EV/sweep/script.sha256"
  bin/e2e compose exec -T backend python manage.py shell < "$EV/sweep/sim6_token_sweep.py" > "$EV/sweep/out.txt" 2> "$EV/sweep/err.txt"
  grep '^SIM6_SWEEP ' "$EV/sweep/out.txt" | sed 's/^SIM6_SWEEP //' | jq . > "$EV/sweep/sweep.json"
  jq '{samples, methods, base36: .base36.altered, digits: .digits.altered}' "$EV/sweep/sweep.json"
  ;;
run)
  label=$1; sha=$2; repeat=$3; shift 3
  D="$EV/run-$label"; mkdir -p "$D"; cd "$FA"
  have "$sha"
  for spec in "$@"; do git show "$sha:$spec" > "$spec"; done
  git diff --stat > "$D/spec-diff.txt"; git diff > "$D/spec.diff"
  echo "$sha" > "$D/spec-sha.txt"
  rc=0
  (cd e2e && PLAYWRIGHT_JSON_OUTPUT_NAME="$D/report.json" timeout 7200 yarn -s playwright test \
    "${@#e2e/}" --repeat-each "$repeat" --retries 0 --workers 2 --reporter=list,json) > "$D/list.txt" 2>&1 || rc=$?
  git checkout -q -- e2e/flows
  echo "rc=$rc" > "$D/rc.txt"
  find e2e/test-results -name error-context.md 2>/dev/null | head -20 | while read -r f; do
    mkdir -p "$D/errors/$(dirname "${f#e2e/test-results/}")"; cp "$f" "$D/errors/${f#e2e/test-results/}"; done
  rm -rf e2e/test-results
  node -e '
    const r = require(process.argv[1]); const out = [];
    const walk = (s) => { for (const x of s.suites || []) walk(x);
      for (const sp of s.specs || []) for (const t of sp.tests) for (const res of t.results) {
        const att = (res.attachments || []).filter((a) => a.name === "stored-first-user-turn")
          .map((a) => a.body ? Buffer.from(a.body, "base64").toString() : null);
        out.push({ title: sp.title.split(":")[0], file: sp.file, status: res.status, ms: res.duration,
          error: res.error ? String(res.error.message || "").split("\n").slice(0, 8).join("\n") : null,
          storedFirstUserTurn: att });
      } };
    walk(r); require("fs").writeFileSync(process.argv[2], JSON.stringify({ stats: r.stats, results: out }, null, 2));
  ' "$D/report.json" "$D/summary.json" || true
  tail -5 "$D/list.txt"; jq -c '.stats' "$D/summary.json" || true
  rm -f "$D/report.json"
  ;;
checks)
  D="$EV/checks"; mkdir -p "$D"; cd "$FA/e2e"
  rc=0; yarn -s typecheck > "$D/typecheck.txt" 2>&1 || rc=$?; echo "typecheck rc=$rc" | tee -a "$D/rc.txt"
  rc=0; yarn -s catalog:check > "$D/catalog.txt" 2>&1 || rc=$?; echo "catalog:check rc=$rc" | tee -a "$D/rc.txt"
  tail -3 "$D/catalog.txt"
  ;;
pack)
  label=$1; cd "$EV"
  find . -type f ! -name VM-SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > VM-SHA256SUMS
  tar czf "$HOME/ev-$label.tgz" -C "$HOME" ev
  (cd "$HOME" && sha256sum "ev-$label.tgz" > "ev-$label.tgz.sha256" && cat "ev-$label.tgz.sha256" && du -h "ev-$label.tgz")
  ;;
*) echo "unknown stage $stage" >&2; exit 2 ;;
esac
