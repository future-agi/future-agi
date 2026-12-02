#!/bin/bash
# fe1203 frontend bench VM bootstrap: SHA contract for the scratch commit (BASE + fe1203/) and the AUTH head,
# lane extraction + cmp of the boot copies, Node 22.18.0 (tarball checked against a sha256 pinned at review time),
# yarn 1.22.22, nginx, Lighthouse 12.6.1 + Playwright 1.48.2 Chromium, third-party egress preflight.
# Usage: bootstrap.sh <scratch_sha> <base_sha> <auth_sha>   (all three full 40-character SHAs)
#   The scratch commit must sit DIRECTLY on BASE ($SCRATCH^ == BASE) and differ from it only under fe1203/.
#   AUTH (1 commit above BASE) must descend from BASE. The three SHAs are fetched one at a time, each at depth 10
#   (BASE is the parent of AUTH and of SCRATCH, so depth 2 would do; 10 leaves a wide margin).
# Straight-line script: set -e, and every guard prints a STOP line before exiting non-zero.
set -euo pipefail
SCRATCH=$1; BASE=$2; AUTH=$3
LANE=fe1203
NODE_VER=22.18.0
NODE_SHA256=c1bfeecf1d7404fa74728f9db72e697decbd8119ccc6f5a294d795756dfcfca7
# The reviewed trees (rule.txt / README). The arguments must resolve to exactly these, in this order.
EXP_BASE=d9221c4cb35745cd1309cc4493fbc3938ccacb3f
EXP_AUTH=062c950bfffb1e5be907f7b8b612d2e30727b1f4
# Commits from BASE to each head (rev-list --count BASE..head); anything else is a wrong or swapped argument.
EXP_CHAIN_AUTH=1
EXP_CHAIN_SCRATCH=1
FETCH_DEPTH=10
# npm resolution cut-off for the browser tools' dependency tree (npm --before): only versions published on or
# before this instant are eligible, so a dependency published after review cannot enter the measuring stack.
# Same instant as fe1202, whose run this stack reproduces.
TOOLS_BEFORE=2026-12-02T00:00:00Z
sudo mkdir -p /srv/c && sudo chown "$(id -u):$(id -g)" /srv/c
mkdir -p /srv/c/logs /srv/c/results
exec > >(tee -a /srv/c/logs/bootstrap.log) 2>&1
step(){ echo "== $(date -u +%FT%TZ) $*"; }
free_gb(){ df --output=avail -B1G /srv/c | tail -1 | tr -d ' '; }
step "disk"
f=$(free_gb); echo "free ${f} GiB on /srv/c"
(( f >= 40 )) || { echo "STOP only ${f} GiB free; the run needs about 20 GiB (2 node_modules + yarn cache + builds + evidence)"; exit 1; }

# Full-SHA arguments only: git cannot fetch an abbreviated SHA, and the exact-SHA contract below needs the full value.
for pair in "SCRATCH:$SCRATCH" "BASE:$BASE" "AUTH:$AUTH"; do
  n=${pair%%:*}; s=${pair#*:}
  [[ $s =~ ^[0-9a-f]{40}$ ]] || { echo "STOP $n argument '$s' is not a full 40-character lowercase hex SHA"; exit 1; }
done

step apt
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -qq
sudo apt-get install -y -qq git curl xz-utils ca-certificates python3 jq time nginx build-essential >/dev/null
# The harness runs its own nginx master as this user (serve.sh); the packaged service must not hold port 80 or
# add load during walks.
sudo systemctl disable --now nginx >/dev/null 2>&1 || true
nginx -v

step clone
[[ -d /srv/c/repo/.git ]] || { git init -q /srv/c/repo && git -C /srv/c/repo remote add origin https://github.com/future-agi/future-agi.git; }
# One fetch per SHA (not one call for all): each is checked on its own, so the log shows which one failed.
for pair in "BASE:$BASE" "AUTH:$AUTH" "SCRATCH:$SCRATCH"; do
  n=${pair%%:*}; s=${pair#*:}
  timeout 900 git -C /srv/c/repo fetch -q --depth "$FETCH_DEPTH" origin "$s" || { echo "STOP git fetch of $n $s failed"; exit 1; }
done
BASE=$(git -C /srv/c/repo rev-parse "$BASE^{commit}")
AUTH=$(git -C /srv/c/repo rev-parse "$AUTH^{commit}")
SCRATCH=$(git -C /srv/c/repo rev-parse "$SCRATCH^{commit}")
# Fixed-SHA contract: a swapped argument pair or a wrong dev SHA would pass every relative check below.
[[ $BASE == "$EXP_BASE" ]] || { echo "STOP base argument resolves to $BASE, expected $EXP_BASE"; exit 1; }
[[ $AUTH == "$EXP_AUTH" ]] || { echo "STOP auth argument resolves to $AUTH, expected $EXP_AUTH"; exit 1; }
for pair in "AUTH:$AUTH:$EXP_CHAIN_AUTH" "SCRATCH:$SCRATCH:$EXP_CHAIN_SCRATCH"; do
  IFS=: read -r n s want <<< "$pair"
  git -C /srv/c/repo merge-base --is-ancestor "$BASE" "$s" || { echo "STOP BASE $BASE is not an ancestor of $n $s"; exit 1; }
  cnt=$(git -C /srv/c/repo rev-list --count "$BASE..$s")
  echo "chain $n: $cnt commit(s) from BASE (expected $want)"
  [[ $cnt == "$want" ]] || { echo "STOP chain $n is $cnt commit(s) from BASE, expected $want"; exit 1; }
done
scratch_parent=$(git -C /srv/c/repo rev-parse "$SCRATCH^")
[[ $scratch_parent == "$BASE" ]] || { echo "STOP $SCRATCH^ is $scratch_parent, expected BASE $BASE (direct parent)"; exit 1; }
# --no-renames: with rename detection a file moved from outside $LANE/ into it would list only its new path.
names=$(git -C /srv/c/repo diff --no-renames --name-only "$BASE" "$SCRATCH")
other=$(printf '%s\n' "$names" | grep -v -e "^$LANE/" -e '^$' || true)
[[ -z "$other" ]] || { echo "STOP scratch changes files outside $LANE/: $other"; exit 1; }
printf 'base %s\nauth %s\nscratch %s\n' "$BASE" "$AUTH" "$SCRATCH" | tee /srv/c/results/states.txt
echo "frontend files changed BASE..AUTH: $(git -C /srv/c/repo diff --name-only "$BASE" "$AUTH" -- frontend | wc -l)"
git -C /srv/c/repo diff --stat "$BASE" "$AUTH" | tail -1

step lane
rm -rf /srv/c/lane && mkdir -p /srv/c/lane
git -C /srv/c/repo archive "$SCRATCH" "$LANE" | tar -x -C /srv/c/lane --strip-components=1
# Every other lane file must be the reviewed content (the sha256 of each of the 15 files other than this one, written
# at review time). bootstrap.sh cannot pin itself; the operator's boot command checks the sha256 of BOTH
# lane-boot/bootstrap.sh and lane-boot/run_all.sh before it starts anything.
EXPECTED_LANE_SHA256='e63b6e590be7e83618637f8032e53b0d04974bf3b62aa1d758b22c619401dcc7  README.md
861e747a70da8483e112704b9434eceed50f8b8c0e707fc3a5ade2a01d155fd2  build_tree.sh
3693c6f352844bf18eaa8419a6825d3c105b025616ddcaa6d594d09d5881381f  cells.json
727397a24d1e7922eff0432b26b70b78f948a6e9d37d289c049b5a27b908fbc5  cells.py
5a198ba588b303293155e78f4d296ecc6f7d890acf24409a3b90a5197d71f040  dry_report.py
55e84587d3212c47c37defb465a333513c7e6aa74a95831c909cec4062d6796a  lh_pass.mjs
1f673c13a93cd9978f7998611564e18eb7f76b10cf52792522880091f1271f3d  parse_walk.py
3d6177e3097ae4f2a8c32079ca3cf48f691afcb4d95552f548126a2024dc8e84  pw_pass.mjs
ff90afde1a17a358b8c7653e7e32387c5a653098c91bec99a5476b3378c93e2f  rule.txt
b45478927d3ebc0af241a99227379106deb1a244b5a4c64b86783210242c9d80  run_all.sh
054aa4a66ca956146bd23f589e2785b8cc5fd5730bedc17089e7a1a1f2c2f885  run_walk.sh
3bc8a77f03655dc2fc34bedda498c087e3edf66f779dfeacff0bab9660d84d88  serve.sh
0143ea96bf4cf68ded63d871396b0fa2150ebd44eda33b4710f21056d8004d1c  stub_api.py
75d93be074eba2c6d57d9523f74235969d24f3c911680d3d22327856fe37c45a  stub_selfcheck.py
6df71cd41b90f1925c0784d870359cdb3260144cddb68b42f03974f7152d9b14  summarize.py'
# Not a comparison with the placeholder text: the list must be exactly 15 lines of "<64 hex>  <file name>".
lane_lines=$(printf '%s\n' "$EXPECTED_LANE_SHA256" | grep -c -E '^[0-9a-f]{64}  [A-Za-z0-9._-]+$' || true)
lane_total=$(printf '%s\n' "$EXPECTED_LANE_SHA256" | wc -l)
[[ $lane_lines == 15 && $lane_total == 15 ]] \
  || { echo "STOP EXPECTED_LANE_SHA256 is not 15 lines of '<sha256>  <file>' (lane hash list not filled at review: $lane_lines valid of $lane_total lines)"; exit 1; }
(cd /srv/c/lane && printf '%s\n' "$EXPECTED_LANE_SHA256" | sha256sum --check --strict --quiet -) \
  || { echo "STOP a lane file differs from the reviewed sha256 (see above)"; exit 1; }
expected_names=$( { printf '%s\n' "$EXPECTED_LANE_SHA256" | awk '{print $2}'; echo bootstrap.sh; } | sort)
actual_names=$(cd /srv/c/lane && ls -A | sort)
[[ "$expected_names" == "$actual_names" ]] \
  || { echo "STOP the lane file set differs from the reviewed 16 files"; diff <(echo "$expected_names") <(echo "$actual_names"); exit 1; }
# The two files that started this run came from a separate boot fetch; they must be the reviewed blobs.
for f in bootstrap.sh run_all.sh; do
  cmp -s "/srv/c/lane-boot/$f" "/srv/c/lane/$f" || { echo "STOP lane-boot/$f differs from $SCRATCH:$LANE/$f"; exit 1; }
done
{
  (cd /srv/c/lane && sha256sum -- *)
  echo "-- git blob ids at $SCRATCH"
  for f in $(cd /srv/c/lane && ls); do echo "$(git -C /srv/c/repo rev-parse "$SCRATCH:$LANE/$f") $f"; done
} > /srv/c/results/lane-sha256.txt
cat /srv/c/results/lane-sha256.txt

step "node pin"
for pair in "BASE:$BASE" "AUTH:$AUTH"; do
  n=${pair%%:*}; s=${pair#*:}
  nv=$(git -C /srv/c/repo show "$s:frontend/.nvmrc" | tr -d ' \r\n')
  eng=$(git -C /srv/c/repo show "$s:frontend/package.json" | jq -r '.engines.node')
  pm=$(git -C /srv/c/repo show "$s:frontend/package.json" | jq -r '.packageManager' | cut -d+ -f1)
  echo "$n .nvmrc=$nv engines.node=$eng packageManager=$pm"
  [[ $nv == 22.18 || $nv == v22.18 || $nv == 22.18.0 || $nv == v22.18.0 ]] || { echo "STOP $n .nvmrc is $nv, the harness pins $NODE_VER"; exit 1; }
  [[ $eng == ">=22.18.0" ]] || { echo "STOP $n engines.node is $eng (expected >=22.18.0)"; exit 1; }
  [[ $pm == yarn@1.22.22 ]] || { echo "STOP $n packageManager is $pm (expected yarn@1.22.22)"; exit 1; }
done
if [[ ! -x /srv/c/node/bin/node ]]; then
  rm -rf /srv/c/dl && mkdir -p /srv/c/dl
  timeout 600 curl -fsSL -o /srv/c/dl/node-v$NODE_VER-linux-x64.tar.xz "https://nodejs.org/dist/v$NODE_VER/node-v$NODE_VER-linux-x64.tar.xz"
  # Pinned at review time from https://nodejs.org/dist/v22.18.0/SHASUMS256.txt (fetched 2 Dec 2026).
  (cd /srv/c/dl && echo "$NODE_SHA256  node-v$NODE_VER-linux-x64.tar.xz" | sha256sum -c -) || { echo "STOP node tarball sha256 differs from the reviewed pin"; exit 1; }
  echo "$NODE_SHA256  node-v$NODE_VER-linux-x64.tar.xz" | tee /srv/c/results/node-sha256.txt
  mkdir -p /srv/c/node && tar -xJf /srv/c/dl/node-v$NODE_VER-linux-x64.tar.xz -C /srv/c/node --strip-components=1
fi
export PATH=/srv/c/node/bin:$PATH
[[ $(node -v) == "v$NODE_VER" ]] || { echo "STOP node $(node -v)"; exit 1; }
timeout 300 npm install -g --no-audit --no-fund yarn@1.22.22 >/dev/null
[[ $(yarn -v) == 1.22.22 ]] || { echo "STOP yarn $(yarn -v)"; exit 1; }

step tools
mkdir -p /srv/c/tools
cd /srv/c/tools
[[ -f package.json ]] || printf '{"name":"fe1203-tools","private":true,"type":"module"}\n' > package.json
# No reviewed lockfile is committed (it can only be generated by running npm, which the review side does not do);
# --before pins the transitive resolution (puppeteer-core, chrome-launcher, ...) to the registry as of review.
timeout 900 npm install --no-audit --no-fund --save-exact --before="$TOOLS_BEFORE" lighthouse@12.6.1 playwright@1.48.2 >/srv/c/logs/tools-npm.log 2>&1 || { echo "STOP npm install of the browser tools failed"; tail -30 /srv/c/logs/tools-npm.log; exit 1; }
cp /srv/c/tools/package.json /srv/c/results/tools-package.json
cp /srv/c/tools/package-lock.json /srv/c/results/tools-package-lock.json || { echo "STOP npm wrote no package-lock.json for the tools"; exit 1; }
timeout 900 sudo env PATH="$PATH" /srv/c/tools/node_modules/.bin/playwright install-deps chromium >/srv/c/logs/tools-deps.log 2>&1 || { echo "STOP playwright install-deps failed"; tail -30 /srv/c/logs/tools-deps.log; exit 1; }
timeout 900 /srv/c/tools/node_modules/.bin/playwright install chromium >/srv/c/logs/tools-chromium.log 2>&1 || { echo "STOP playwright install chromium failed"; tail -30 /srv/c/logs/tools-chromium.log; exit 1; }
# Node resolves bare imports from the script's own directory: the walk scripts live in /srv/c/lane.
ln -sfn /srv/c/tools/node_modules /srv/c/lane/node_modules
CHROME=$(cd /srv/c/lane && node -p 'require("playwright").chromium.executablePath()') || { echo "STOP cannot resolve playwright from /srv/c/lane"; exit 1; }
[[ -x "$CHROME" ]] || { echo "STOP chromium not found at $CHROME"; exit 1; }
LHV=$(node -p 'require("/srv/c/tools/node_modules/lighthouse/package.json").version') || { echo "STOP lighthouse not installed"; exit 1; }
PWV=$(node -p 'require("/srv/c/tools/node_modules/playwright/package.json").version') || { echo "STOP playwright not installed"; exit 1; }
# lh_pass.mjs imports puppeteer-core (lighthouse's own dependency, as in kit2); it must be resolvable top-level.
PPV=$(node -p 'require("/srv/c/tools/node_modules/puppeteer-core/package.json").version') || { echo "STOP puppeteer-core not hoisted under /srv/c/tools/node_modules"; exit 1; }
[[ $LHV == 12.6.1 && $PWV == 1.48.2 ]] || { echo "STOP tool versions lighthouse=$LHV playwright=$PWV"; exit 1; }
[[ $PPV =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "STOP puppeteer-core version '$PPV' is not a plain release"; exit 1; }
{
  echo "os $(. /etc/os-release && echo "$PRETTY_NAME") kernel $(uname -r) $(nproc) vCPU $(free -g | awk '/Mem:/{print $2}') GiB"
  echo "node $(node -v) sha256 $(cut -d' ' -f1 /srv/c/results/node-sha256.txt 2>/dev/null || echo preinstalled)"
  echo "npm $(npm -v)"; echo "yarn $(yarn -v)"
  echo "lighthouse $LHV"; echo "playwright $PWV"; echo "puppeteer-core $PPV (lighthouse dependency)"
  echo "npm --before $TOOLS_BEFORE; tools lockfile sha256 $(sha256sum /srv/c/tools/package-lock.json | cut -c1-64)"
  echo "chromium $CHROME $("$CHROME" --version 2>/dev/null)"
  echo "nginx $(nginx -v 2>&1)"; echo "python $(python3 --version 2>&1)"; echo "git $(git --version)"
} | tee /srv/c/results/versions.txt
npm ls --all > /srv/c/results/npm-ls-tools.txt 2>&1 || true
cd /srv/c

step "egress preflight"
# BASE's global.css @imports Google Fonts (render-blocking) and the app loads Iconify icons from the Iconify API;
# if these hosts are unreachable, BASE would hang on a dead request and the comparison would be wrong. STOP.
UA="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
pre=/srv/c/results/egress_preflight.txt; : > $pre
css=$(timeout 30 curl -fsS -A "$UA" "https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400&display=swap") || { echo "STOP fonts.googleapis.com unreachable"; exit 1; }
echo "fonts.googleapis.com ok $(printf '%s' "$css" | wc -c) bytes" | tee -a $pre
furl=$(printf '%s' "$css" | grep -o 'https://fonts.gstatic.com/[^)]*' | head -1)
[[ -n $furl ]] || { echo "STOP no fonts.gstatic.com url in the Google Fonts css"; exit 1; }
code=$(timeout 30 curl -sS -o /dev/null -w '%{http_code}' -A "$UA" "$furl") || code=000
[[ $code == 200 ]] || { echo "STOP fonts.gstatic.com answered $code"; exit 1; }
echo "fonts.gstatic.com ok $code" | tee -a $pre
code=$(timeout 30 curl -sS -o /dev/null -w '%{http_code}' "https://api.iconify.design/mdi.json?icons=home") || code=000
[[ $code == 200 ]] || { echo "STOP api.iconify.design answered $code"; exit 1; }
echo "api.iconify.design ok $code" | tee -a $pre

touch /srv/c/BOOTSTRAP_DONE
step done
