#!/usr/bin/env bash
# Says whether a pull request into main changes only release metadata on top
# of a tree that an earlier Update CI run already rehearsed, from the release
# that is still the latest. Prints `proven=<bool>` and `proven_run=<run id or
# empty>` for $GITHUB_OUTPUT. Reasons go to stderr and, when set, to
# $GITHUB_STEP_SUMMARY. Every expected "no" prints proven=false and exits 0.
#
# All of these must hold, else proven=false:
#   1. a pull request into main from a branch of this repository, without
#      the update-rehearsal label
#   2. the diff from BASE (the merge's first parent) touches only
#      CHANGELOG.md, .release-please-manifest.json, CITATION.cff and the
#      version/appVersion lines of the Helm chart
#   3. BASE and CANDIDATE have the same tree once those files and lines are
#      left out
#   4. a Real a-b-c marker records BASE's tree, and its run:
#      - is a pull request from a release/dev-<sha> branch, a dev-to-main
#        promotion branch, or from a release/vX.Y release line branch (the
#        distributed trials run on pull requests only)
#      - every pull request ever opened from that branch, at least one and
#        fewer than 100 of them, targets main or dev (a pull_request run tests the merge with
#        its base, and a closed pull request is no longer named by the run)
#      - none of those pull requests ever had its base changed: every page
#        of its timeline (at most 5000 events) has no base_ref_changed or
#        automatic_base_change_* event (the current base is not the base the
#        run merged with; a retarget leaves one of those events)
#      - has a head commit that is in BASE's history and has BASE's tree
#        once the release files and lines of item 3 are left out (the
#        distributed trials test that head, not the merge commit)
#      - ran .github/workflows/update-ci.yml, with the same blob as BASE's
#      - has upgrade markers for the same tree and source, a distributed
#        marker for its head and that source, and successful Real and
#        distributed jobs from the attempts that wrote the markers
#   5. that source is still the latest release, each image tag it used is
#      that release's tag or the tag plus "-gpu" (the one published suffix,
#      deploy/update/manifest.py COMPONENT_TAG_SUFFIX), and each
#      still resolves to the recorded native linux/amd64 image digest
#
# Items 4 and 5 are checked run by run for the newest 10 release-branch a-b-c
# markers among the 100 newest a-b-c markers; the first run that passes every
# check is the proof.
#
# Inputs (env): EVENT_NAME, BASE_REF, REPO (owner/name), REPO_ID,
# HEAD_REPO_ID, CANDIDATE, BASE, LABELLED and GH_TOKEN (actions, contents,
# pull-requests and issues: read).
# Needs bash, git, gh, jq, curl and unzip.
set -euo pipefail

# Only the two result lines reach stdout (fd 9); everything else is stderr.
exec 9>&1 1>&2

CHART=deploy/helm/futureagi/Chart.yaml
WORKFLOW=.github/workflows/update-ci.yml
ABC_JOB='Real one-opt-in v1.53.0 to v1.54.0 to v1.55.0'
UPGRADE_JOB='Real automatic latest-stable to PR and cold restore'
DISTRIBUTED_JOB='Distributed PeerDB trials after latest stable to exact PR head and rerun'
ABC_ARTIFACT=real-rehearsal-proof-abc
UPGRADE_ARTIFACT=real-rehearsal-proof-upgrade
DISTRIBUTED_ARTIFACT=real-rehearsal-proof-distributed
# Largest artifact archive or registry document read, in bytes.
MAX_DOWNLOAD=1048576
ACCEPT='application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json'

id_re='^[1-9][0-9]{0,15}$'
sha_re='^[0-9a-f]{40}$'
repo_re='^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+$'
release_re='^v[0-9]+\.[0-9]+\.[0-9]+$'
release_branch_re='^(release/dev-[0-9a-f]{7,40}|release/v[0-9]+\.[0-9]+)$'
scenario_re='^(forward|restore)$'
upgrade_name_re='^real-rehearsal-proof-upgrade(-(forward|restore))?$'
image_re='^docker\.io/futureagi/([a-z0-9-]+):(v[0-9]+\.[0-9]+\.[0-9]+(-[a-z0-9]+)?)$'
# What an image tag may add to the source release tag: only the suffix
# releases publish (deploy/update/manifest.py COMPONENT_TAG_SUFFIX), so an
# -rc1 or other build of the release tag never counts.
tag_suffix_re='^-gpu$'
count_re='^(0|[1-9][0-9]{0,6})$'
digest_re='^sha256:[0-9a-f]{64}$'
token_re='^[A-Za-z0-9._~+/=-]+$'
chart_line_re='^[+-](version|appVersion): '
size_re='^(0|[1-9][0-9]{0,6})$'
safe_path_re='^[A-Za-z0-9._/@+-]+$'

say() {
  echo "$1"
  if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
    printf '%s\n' "$1" >> "$GITHUB_STEP_SUMMARY" || true
  fi
}

# Never call this inside $(...), a pipeline, ( ) or check_run: it must exit
# the script.
no() {
  say "Real update rehearsals not proven: $1"
  printf 'proven=false\nproven_run=\n' >&9
  exit 0
}

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

# 1. Which events may skip.
[[ ${EVENT_NAME:-} == pull_request ]] || no "not a pull request"
[[ ${BASE_REF:-} == main ]] || no "not a pull request into main"
[[ ${LABELLED:-} == false ]] || no "the update-rehearsal label asks for them (LABELLED is not false)"
[[ ${REPO:-} =~ $repo_re && $REPO != *..* ]] || no "REPO is not owner/name"
[[ ${REPO_ID:-} =~ $id_re ]] || no "REPO_ID is not a repository id"
[[ ${HEAD_REPO_ID:-} =~ $id_re && $HEAD_REPO_ID == "$REPO_ID" ]] ||
  no "the head branch is not in this repository"
[[ ${CANDIDATE:-} =~ $sha_re && ${BASE:-} =~ $sha_re ]] || no "CANDIDATE and BASE must be 40-hex commit ids"
[[ -n ${GH_TOKEN:-} ]] || no "no token to read workflow runs"
if ! git cat-file -e "$CANDIDATE^{commit}" 2>/dev/null || ! git cat-file -e "$BASE^{commit}" 2>/dev/null; then
  no "CANDIDATE or BASE is not a commit in this checkout"
fi
if ! parent=$(git rev-parse --verify --quiet "$CANDIDATE^1^{commit}") || [[ $parent != "$BASE" ]]; then
  no "BASE is not the first parent of CANDIDATE"
fi

# 2. Only release metadata changed.
git diff --name-only --no-renames --no-ext-diff "$BASE" "$CANDIDATE" > "$work/changed"
[[ -s $work/changed ]] || no "nothing changed since BASE"
chart_changed=false
while IFS= read -r -u 3 path; do
  case "$path" in
    CHANGELOG.md | .release-please-manifest.json | CITATION.cff) ;;
    "$CHART") chart_changed=true ;;
    *)
      if [[ $path =~ $safe_path_re ]]; then
        no "a file other than release metadata changed: $path"
      fi
      no "a file other than release metadata changed"
      ;;
  esac
done 3< "$work/changed"

if [[ $chart_changed == true ]]; then
  git diff -U0 --no-renames --no-ext-diff --no-textconv "$BASE" "$CANDIDATE" -- "$CHART" > "$work/chart.diff"
  # Everything before the first hunk is the header; a removed line that
  # starts with "--" would look like one, so do not filter on +++/---.
  in_hunk=false
  while IFS= read -r -u 3 line; do
    if [[ $line == @@* ]]; then
      in_hunk=true
      continue
    fi
    [[ $in_hunk == true ]] || continue
    [[ $line =~ $chart_line_re ]] || no "$CHART changed outside its version and appVersion lines"
  done 3< "$work/chart.diff"
  git show "$CANDIDATE:$CHART" > "$work/chart.yaml" 2>/dev/null || no "the candidate has no $CHART"
  versions=$(grep -c '^version: ' "$work/chart.yaml" || true)
  app_versions=$(grep -c '^appVersion: ' "$work/chart.yaml" || true)
  [[ $versions == 1 && $app_versions == 1 ]] ||
    no "the candidate $CHART needs exactly one version line and one appVersion line"
fi

# 3. The rest of the tree is identical. Each listing is the sorted
# `git ls-tree -r` without the release files, with the chart's blob id taken
# after blanking its version and appVersion values.
stripped() {
  local commit=$1 out=$2 entry meta mode type oid normal
  entry=$(git ls-tree --full-tree "$commit" -- "$CHART") || return 1
  git ls-tree -r --full-tree "$commit" > "$out.ls" || return 1
  awk -F '\t' -v chart="$CHART" \
    '$2 != "CHANGELOG.md" && $2 != ".release-please-manifest.json" && $2 != "CITATION.cff" && $2 != chart' \
    "$out.ls" > "$out.lines" || return 1
  if [[ -n $entry ]]; then
    meta=${entry%%$'\t'*}
    read -r mode type oid <<< "$meta" || return 1
    [[ $type == blob && $oid =~ $sha_re ]] || return 1
    git cat-file blob "$oid" > "$out.chart" || return 1
    sed -e 's/^version: .*/version: X/' -e 's/^appVersion: .*/appVersion: X/' "$out.chart" > "$out.chart.x" || return 1
    normal=$(git hash-object --no-filters --stdin < "$out.chart.x") || return 1
    printf '%s %s %s\t%s\n' "$mode" "$type" "$normal" "$CHART" >> "$out.lines" || return 1
  fi
  LC_ALL=C sort "$out.lines" > "$out" || return 1
}
if ! stripped "$BASE" "$work/base.tree" || ! stripped "$CANDIDATE" "$work/candidate.tree"; then
  no "could not list the BASE and CANDIDATE trees"
fi
cmp -s "$work/base.tree" "$work/candidate.tree" || no "the tree differs from BASE beyond release metadata"

if ! base_tree=$(git rev-parse --verify --quiet "$BASE^{tree}") || ! [[ $base_tree =~ $sha_re ]]; then
  no "could not read BASE's tree"
fi
if ! workflow_blob=$(git rev-parse --verify --quiet "$BASE:$WORKFLOW") || ! [[ $workflow_blob =~ $sha_re ]]; then
  no "BASE has no $WORKFLOW"
fi

# 4. A run that proved BASE's tree.
api() {
  gh api "$1" > "$2"
}

# Every page of a list endpoint, as one JSON array of page arrays.
api_pages() {
  gh api --paginate --slurp "$1" > "$2"
}

# Marker shape. jq's test() takes \A and \z as whole-string anchors.
MARKER_JQ='
def str($re): type == "string" and test($re);
def positive: type == "number" and . == floor and . >= 1 and . < 1e15;
def release: str("\\Av[0-9]+\\.[0-9]+\\.[0-9]+\\z");
def common($kind; $extra):
  type == "object"
  and ((keys - ["kind", "run_attempt", "run_id", "schema_version", "source", "tested_commit", "tested_tree"] - $extra) == [])
  and has("source") and .schema_version == 1 and .kind == $kind
  and (.run_id | positive) and (.run_attempt | positive)
  and (.tested_commit | str("\\A[0-9a-f]{40}\\z")) and (.tested_tree | str("\\A[0-9a-f]{40}\\z"));
def component:
  type == "object" and keys == ["digest", "image"]
  and (.image | str("\\Adocker\\.io/futureagi/[a-z0-9-]+:v[0-9]+\\.[0-9]+\\.[0-9]+(-[a-z0-9]+)?\\z"))
  and (.digest | str("\\Asha256:[0-9a-f]{64}\\z"));
def abc: common("abc"; []) and .source == null;
def upgrade:
  common("upgrade"; ["scenario"])
  and ((has("scenario") | not) or (.scenario | str("\\A(forward|restore)\\z")))
  and (.source | type == "object" and keys == ["components", "fallback", "latest", "tag"]
    and (.tag | release) and (.latest | release) and (.fallback | type == "boolean")
    and (.components | type == "object" and length > 0
      and all(to_entries[]; (.key | str("\\A[A-Za-z0-9_.-]{1,64}\\z")) and (.value | component))));
def distributed:
  type == "object"
  and keys == ["kind", "run_attempt", "run_id", "schema_version", "stable_tag", "tested_head"]
  and .schema_version == 1 and .kind == "distributed"
  and (.run_id | positive) and (.run_attempt | positive)
  and (.stable_tag | release) and (.tested_head | str("\\A[0-9a-f]{40}\\z"));
'

# Downloads artifact $1, whose listed size_in_bytes (as JSON) is $2, and
# copies its only member, $3, to $4. Returns 1 if the download failed and 2
# if the archive is not one small file. The listed size is checked first, so
# an archive listed as missing, odd or too large is never downloaded.
fetch_marker() {
  local id=$1 listed=$2 member=$3 out=$4 zip="$work/artifact-$1.zip" size listing
  [[ $listed =~ $size_re ]] || return 2
  ((listed <= MAX_DOWNLOAD)) || return 2
  gh api "repos/$REPO/actions/artifacts/$id/zip" > "$zip" || return 1
  size=$(wc -c < "$zip") || return 2
  size=${size//[[:space:]]/}
  [[ $size =~ ^[0-9]+$ ]] || return 2
  ((size <= MAX_DOWNLOAD)) || return 2
  listing=$(unzip -Z1 "$zip" 2>/dev/null) || return 2
  [[ $listing == "$member" ]] || return 2
  unzip -p "$zip" "$member" 2>/dev/null | head -c 65537 > "$out" || return 2
  size=$(wc -c < "$out") || return 2
  size=${size//[[:space:]]/}
  [[ $size =~ ^[0-9]+$ ]] || return 2
  ((size <= 65536)) || return 2
}

# Prints the attempt of the one successful job named $1 in job list $2, or
# nothing.
job_attempt() {
  jq -r --arg name "$1" '
    [.jobs[] | select(.name == $name)]
    | if length == 1 and .[0].conclusion == "success" and (.[0].run_attempt | type) == "number"
      then .[0].run_attempt else empty end
  ' "$2"
}

# The native linux/amd64 image of a multi-platform index, chosen as
# deploy/tests/update_e2e/acceptance.py registry_digest chooses it: exactly
# one entry for linux/amd64 (variant absent, "" or "v1"), which must be an
# image manifest with a sha256 digest. Anything else, including a tag that is
# a single image manifest rather than an index, prints nothing.
LEAF_JQ='
if length == 1 and (.[0] | type) == "object" and (.[0] | has("manifests"))
  and (.[0].manifests | type) == "array"
  and all(.[0].manifests[]; type != "object" or (has("platform") | not) or (.platform | type) == "object")
then
  [.[0].manifests[] | select(type == "object" and (.platform | type) == "object"
    and .platform.os == "linux" and .platform.architecture == "amd64"
    and ((.platform | has("variant") | not) or .platform.variant == "" or .platform.variant == "v1"))]
  | if length == 1
      and (.[0].mediaType == "application/vnd.oci.image.manifest.v1+json"
        or .[0].mediaType == "application/vnd.docker.distribution.manifest.v2+json")
      and (.[0].digest | type == "string" and test("\\Asha256:[0-9a-f]{64}\\z"))
    then .[0].digest else empty end
else empty end
'

# Prints the native linux/amd64 image digest that tag $2 of futureagi/$1 has
# now, read with an anonymous pull token. Returns 1 on any other answer.
# Runs as `now=$(...) || ...` inside check_run, where errexit is off: every
# step checks itself.
registry_digest() {
  local repository=$1 tag=$2 token body="$work/manifest.json" size digest
  token=$(curl -fsS --proto '=https' --max-time 20 --retry 2 \
    "https://auth.docker.io/token?service=registry.docker.io&scope=repository:futureagi/$repository:pull" |
    jq -r '.token | strings') || return 1
  [[ $token =~ $token_re ]] || return 1
  ((${#token} <= 16384)) || return 1
  rm -f -- "$body" || return 1
  curl -fsS --proto '=https' --max-time 20 --retry 2 --max-filesize "$MAX_DOWNLOAD" \
    -H "Authorization: Bearer $token" -H "Accept: $ACCEPT" \
    "https://registry-1.docker.io/v2/futureagi/$repository/manifests/$tag" > "$body" || return 1
  size=$(wc -c < "$body") || return 1
  size=${size//[[:space:]]/}
  [[ $size =~ ^[0-9]+$ ]] || return 1
  ((size <= MAX_DOWNLOAD)) || return 1
  digest=$(jq -r -s "$LEAF_JQ" "$body" 2>/dev/null) || return 1
  [[ $digest =~ $digest_re ]] || return 1
  printf '%s\n' "$digest"
}

# Says why a candidate run is not the proof. Always returns 1.
reject() {
  say "Candidate rejected: $1"
  return 1
}

# Checks the run that wrote a-b-c marker $1, listed for run $2 with size
# $3 (as JSON). If every check passes, sets proven_run and proven_latest and
# returns 0; otherwise says why and returns 1. It runs only as
# `if check_run ...`, where errexit is off, so every step that may fail ends
# in `|| { reject ...; return 1; }` and never calls no().
check_run() {
  local abc_id=$1 abc_run=$2 abc_size=$3
  local d="$work/candidate-$1"
  local marker= status=0 tree= R= abc_attempt= tested_commit=
  local run_path= event= branch= head_sha= ran_blob= attempt= distributed_attempt=
  local single= leg= scenario= legs=0 legs_seen=' '
  local distributed_entry= distributed_id= distributed_size= extra=
  local markers=0 names_seen=' ' first_source= source_marker=
  local up_id= up_name= up_size= up_marker= up_tree= up_run= up_commit= up_attempt=
  local up_scenario= up_source= leg_scenario=
  local distributed_marker= dist_run= dist_attempt= dist_stable= dist_head= upgrade_tag=
  local fallback= source_tag= source_latest= latest=
  local name= image= digest= repository= tag= now= pulls=
  local number= timeline= events= timelines=0

  mkdir -- "$d" || { reject "could not make a scratch directory for a-b-c marker $abc_id"; return 1; }

  # The a-b-c marker records BASE's tree.
  marker="$d/abc.json"
  fetch_marker "$abc_id" "$abc_size" abc.json "$marker" || status=$?
  ((status != 1)) || { reject "could not download a-b-c marker $abc_id"; return 1; }
  ((status == 0)) || { reject "a-b-c marker $abc_id is not a single small file"; return 1; }
  jq -e -s "$MARKER_JQ length == 1 and (.[0] | abc)" "$marker" > /dev/null 2>&1 ||
    { reject "a-b-c marker $abc_id is not a valid marker"; return 1; }
  tree=$(jq -r '.tested_tree' "$marker") || { reject "unreadable a-b-c marker $abc_id"; return 1; }
  [[ $tree == "$base_tree" ]] || { reject "a-b-c marker $abc_id records another tree than BASE's"; return 1; }
  R=$(jq -r '.run_id' "$marker") || { reject "unreadable a-b-c marker $abc_id"; return 1; }
  abc_attempt=$(jq -r '.run_attempt' "$marker") || { reject "unreadable a-b-c marker $abc_id"; return 1; }
  tested_commit=$(jq -r '.tested_commit' "$marker") || { reject "unreadable a-b-c marker $abc_id"; return 1; }
  [[ $R =~ $id_re && $abc_attempt =~ $id_re && $tested_commit =~ $sha_re ]] ||
    { reject "unreadable a-b-c marker $abc_id"; return 1; }
  [[ $R == "$abc_run" ]] || { reject "a-b-c marker $abc_id names run $R but belongs to run $abc_run"; return 1; }

  # The run itself: its workflow path, repository, event and branch.
  api "repos/$REPO/actions/runs/$R" "$d/run.json" || { reject "could not read run $R"; return 1; }
  jq -e --argjson rid "$REPO_ID" --argjson run "$R" '
    type == "object" and .id == $run
    and (.head_repository | type) == "object" and .head_repository.id == $rid
    and ((.repository.id? // $rid) == $rid)
  ' "$d/run.json" > /dev/null 2>&1 || { reject "run $R is not a run of this repository"; return 1; }
  run_path=$(jq -r '.path | strings' "$d/run.json") || { reject "unreadable run $R"; return 1; }
  event=$(jq -r '.event | strings' "$d/run.json") || { reject "unreadable run $R"; return 1; }
  branch=$(jq -r '.head_branch | strings' "$d/run.json") || { reject "unreadable run $R"; return 1; }
  head_sha=$(jq -r '.head_sha | strings' "$d/run.json") || { reject "unreadable run $R"; return 1; }
  [[ $run_path == "$WORKFLOW" ]] || { reject "run $R did not run $WORKFLOW"; return 1; }
  [[ $head_sha =~ $sha_re ]] || { reject "run $R has no head commit"; return 1; }
  # Only pull request runs have the distributed trials.
  [[ $event == pull_request ]] || { reject "run $R was not started by a pull request"; return 1; }
  # Only release/dev-<sha> promotion branches and release/vX.Y release line
  # branches; other branch names, such as the release-please branch, are
  # reused across every release. A release line is reused only by its own
  # patches, and every pull request from it is still checked below.
  [[ $branch =~ $release_branch_re ]] ||
    { reject "run $R is a pull request from a branch that is not a release branch"; return 1; }
  # A pull_request run executes the merge of its head with its pull
  # request's base, so a pull request from this branch into any base other
  # than main or dev could have run an edited workflow file. The run object
  # no longer names its pull request once that closes, so every pull request
  # ever opened from the branch is listed and checked. The branch matched the
  # release branch pattern above, so it is safe in the query string. A full
  # page of 100 may be cut short, so it counts as no.
  api "repos/$REPO/pulls?head=${REPO%%/*}:$branch&state=all&per_page=100" "$d/pulls.json" ||
    { reject "could not list the pull requests from the branch of run $R"; return 1; }
  pulls=$(jq -r 'if type == "array" then length else empty end' "$d/pulls.json" 2>/dev/null) ||
    { reject "unreadable pull request list for the branch of run $R"; return 1; }
  [[ $pulls =~ $count_re ]] || { reject "unreadable pull request list for the branch of run $R"; return 1; }
  ((pulls >= 1)) || { reject "no pull request comes from the branch of run $R"; return 1; }
  ((pulls < 100)) ||
    { reject "the branch of run $R has 100 or more pull requests, so the list may be cut short"; return 1; }
  jq -e --arg branch "$branch" --argjson rid "$REPO_ID" '
    all(.[]; type == "object" and (.head | type) == "object" and .head.ref == $branch
      and (.head.repo | type) == "object" and .head.repo.id == $rid)
  ' "$d/pulls.json" > /dev/null 2>&1 ||
    { reject "a pull request listed for the branch of run $R has another head"; return 1; }
  jq -e '
    all(.[]; (.base | type) == "object" and (.base.ref == "main" or .base.ref == "dev"))
  ' "$d/pulls.json" > /dev/null 2>&1 ||
    { reject "a pull request from the branch of run $R targets a branch other than main or dev"; return 1; }
  # The current base is not the base the run merged with: a pull request
  # retargeted after the run would hide that base. A retarget leaves a
  # base-change event in the pull request's timeline, so every page of each
  # timeline is read and must have none: a manual retarget (base_ref_changed)
  # or GitHub's own when a base branch is deleted (automatic_base_change_*),
  # the set .github/scripts/ci_base_gate.py treats as a base change, plus
  # automatic_base_change_failed.
  # Commits are timeline events too, so a large promotion has many pages; more
  # than 5000 events counts as no. tojson keeps a string or fraction from
  # passing as a number.
  jq -r '.[] | .number | tojson' "$d/pulls.json" > "$d/pull-numbers" 2>/dev/null ||
    { reject "unreadable pull request list for the branch of run $R"; return 1; }
  while IFS= read -r -u 3 number; do
    [[ $number =~ $id_re ]] ||
      { reject "a pull request from the branch of run $R has no valid number"; return 1; }
    timeline="$d/timeline-$timelines.json"
    api_pages "repos/$REPO/issues/$number/timeline?per_page=100" "$timeline" ||
      { reject "could not read the timeline of pull request $number from the branch of run $R"; return 1; }
    events=$(jq -r -s 'if length == 1 and (.[0] | type) == "array" and (.[0] | length) >= 1
        and all(.[0][]; type == "array") then [.[0][][]] | length else empty end' \
      "$timeline" 2>/dev/null) ||
      { reject "unreadable timeline of pull request $number from the branch of run $R"; return 1; }
    [[ $events =~ $count_re ]] ||
      { reject "unreadable timeline of pull request $number from the branch of run $R"; return 1; }
    ((events <= 5000)) ||
      { reject "the timeline of pull request $number has more than 5000 events"; return 1; }
    ((events >= 1)) ||
      { reject "empty timeline of pull request $number from the branch of run $R"; return 1; }
    jq -e -s 'all(.[0][][]; type == "object")' "$timeline" > /dev/null 2>&1 ||
      { reject "unreadable timeline of pull request $number from the branch of run $R"; return 1; }
    jq -e -s 'all(.[0][][]; .event != "base_ref_changed" and .event != "automatic_base_change_succeeded"
        and .event != "automatic_base_change_failed")' "$timeline" > /dev/null 2>&1 ||
      { reject "pull request $number from the branch of run $R had its base changed"; return 1; }
    timelines=$((timelines + 1))
  done 3< "$d/pull-numbers" ||
    { reject "unreadable pull request list for the branch of run $R"; return 1; }
  ((timelines == pulls)) ||
    { reject "not every pull request from the branch of run $R had its timeline checked"; return 1; }
  # The code that ran is part of BASE. A commit missing from this checkout
  # (full history) makes git exit non-zero, which counts as no.
  git merge-base --is-ancestor "$head_sha" "$BASE" 2>/dev/null ||
    { reject "the head commit of run $R is not in BASE's history"; return 1; }
  # The distributed trials check out and test that head, not the merge
  # commit, so it must have BASE's tree once release metadata is left out.
  stripped "$head_sha" "$d/head.tree" || { reject "could not list the tree of the head of run $R"; return 1; }
  cmp -s "$work/base.tree" "$d/head.tree" ||
    { reject "the head of run $R differs from BASE beyond release metadata"; return 1; }

  # The workflow file that run ran is BASE's.
  api "repos/$REPO/contents/$WORKFLOW?ref=$head_sha" "$d/workflow.json" ||
    { reject "could not read the workflow file of run $R"; return 1; }
  ran_blob=$(jq -r 'if type == "object" and .type == "file" then (.sha | strings) else empty end' "$d/workflow.json") ||
    { reject "unreadable workflow file of run $R"; return 1; }
  [[ $ran_blob =~ $sha_re && $ran_blob == "$workflow_blob" ]] ||
    { reject "run $R ran a different $WORKFLOW than BASE has"; return 1; }

  # Jobs from the latest attempt of each job.
  api "repos/$REPO/actions/runs/$R/jobs?filter=latest&per_page=100" "$d/jobs.json" ||
    { reject "could not read the jobs of run $R"; return 1; }
  jq -e '
    type == "object" and (.jobs | type) == "array" and .total_count == (.jobs | length)
    and all(.jobs[]; type == "object" and (.name | type) == "string")
  ' "$d/jobs.json" > /dev/null 2>&1 || { reject "the job list of run $R is incomplete or unreadable"; return 1; }

  attempt=$(job_attempt "$ABC_JOB" "$d/jobs.json") || { reject "unreadable job list of run $R"; return 1; }
  [[ $attempt =~ $id_re ]] || { reject "run $R has no successful '$ABC_JOB' job"; return 1; }
  [[ $attempt == "$abc_attempt" ]] ||
    { reject "the a-b-c marker is from attempt $abc_attempt, not the job's attempt $attempt"; return 1; }
  distributed_attempt=$(job_attempt "$DISTRIBUTED_JOB" "$d/jobs.json") ||
    { reject "unreadable job list of run $R"; return 1; }
  [[ $distributed_attempt =~ $id_re ]] || { reject "run $R has no successful '$DISTRIBUTED_JOB' job"; return 1; }

  single=$(jq -r --arg name "$UPGRADE_JOB" '[.jobs[] | select(.name == $name)] | length' "$d/jobs.json") ||
    { reject "unreadable job list of run $R"; return 1; }
  jq -r --arg prefix "$UPGRADE_JOB (" '.jobs[] | select(.name | startswith($prefix)) | .name' \
    "$d/jobs.json" > "$d/legs" || { reject "unreadable job list of run $R"; return 1; }
  while IFS= read -r -u 3 leg; do
    scenario=${leg#"$UPGRADE_JOB ("}
    scenario=${scenario%")"}
    [[ $leg == "$UPGRADE_JOB ($scenario)" && $scenario =~ $scenario_re ]] ||
      { reject "run $R has an unexpected upgrade job"; return 1; }
    [[ $legs_seen != *" $scenario "* ]] || { reject "run $R has two $scenario upgrade jobs"; return 1; }
    legs_seen+="$scenario "
    legs=$((legs + 1))
  done 3< "$d/legs" || { reject "unreadable job list of run $R"; return 1; }
  if [[ $single != 0 ]]; then
    ((legs == 0)) || { reject "run $R has both a single upgrade job and matrix legs"; return 1; }
    attempt=$(job_attempt "$UPGRADE_JOB" "$d/jobs.json") || { reject "unreadable job list of run $R"; return 1; }
    [[ $attempt =~ $id_re ]] || { reject "run $R has no successful '$UPGRADE_JOB' job"; return 1; }
  else
    ((legs >= 2)) || { reject "run $R has no '$UPGRADE_JOB' job"; return 1; }
  fi

  # Every marker belongs to run R, and the upgrade markers match its upgrade jobs.
  api "repos/$REPO/actions/runs/$R/artifacts?per_page=100" "$d/run-artifacts.json" ||
    { reject "could not list the artifacts of run $R"; return 1; }
  jq -e --argjson rid "$REPO_ID" --argjson run "$R" --argjson abc "$abc_id" '
    type == "object" and (.artifacts | type) == "array" and .total_count == (.artifacts | length)
    and all(.artifacts[]; type == "object" and (.name | type) == "string")
    and ([.artifacts[] | select(.name | startswith("real-rehearsal-proof-"))]
      | all(.[]; .expired == false and (.workflow_run | type) == "object"
          and .workflow_run.id == $run and .workflow_run.head_repository_id == $rid
          and ((.workflow_run | has("repository_id") | not) or .workflow_run.repository_id == $rid)))
    and ([.artifacts[] | select(.name == "real-rehearsal-proof-abc")] | length == 1 and .[0].id == $abc)
  ' "$d/run-artifacts.json" > /dev/null 2>&1 || { reject "the markers of run $R do not all belong to it"; return 1; }
  distributed_entry=$(jq -r --arg name "$DISTRIBUTED_ARTIFACT" '
    [.artifacts[] | select(.name == $name)]
    | if length == 1 then "\(.[0].id) \(.[0].size_in_bytes | tojson)" else empty end
  ' "$d/run-artifacts.json") || { reject "unreadable artifact list of run $R"; return 1; }
  read -r distributed_id distributed_size extra <<< "$distributed_entry" || true
  [[ $distributed_id =~ $id_re && -n $distributed_size && -z $extra ]] ||
    { reject "run $R needs exactly one $DISTRIBUTED_ARTIFACT marker"; return 1; }
  jq -r --arg abc "$ABC_ARTIFACT" --arg distributed "$DISTRIBUTED_ARTIFACT" '
    .artifacts[] | select(.name | startswith("real-rehearsal-proof-") and . != $abc and . != $distributed)
    | "\(.id) \(.name) \(.size_in_bytes | tojson)"' "$d/run-artifacts.json" > "$d/upgrade-artifacts" ||
    { reject "unreadable artifact list of run $R"; return 1; }

  while IFS=' ' read -r -u 3 up_id up_name up_size extra; do
    [[ $up_id =~ $id_re && $up_name =~ $upgrade_name_re && -n $up_size && -z $extra ]] ||
      { reject "run $R has an unexpected marker artifact"; return 1; }
    [[ $names_seen != *" $up_name "* ]] || { reject "run $R has two $up_name artifacts"; return 1; }
    names_seen+="$up_name "
    markers=$((markers + 1))
    up_marker="$d/upgrade-$up_id.json"
    status=0
    fetch_marker "$up_id" "$up_size" upgrade.json "$up_marker" || status=$?
    ((status != 1)) || { reject "could not download upgrade marker $up_id"; return 1; }
    ((status == 0)) || { reject "upgrade marker $up_id is not a single small file"; return 1; }
    jq -e -s "$MARKER_JQ length == 1 and (.[0] | upgrade)" "$up_marker" > /dev/null 2>&1 ||
      { reject "upgrade marker $up_id is not a valid marker"; return 1; }
    up_tree=$(jq -r '.tested_tree' "$up_marker") || { reject "unreadable upgrade marker $up_id"; return 1; }
    up_run=$(jq -r '.run_id' "$up_marker") || { reject "unreadable upgrade marker $up_id"; return 1; }
    up_commit=$(jq -r '.tested_commit' "$up_marker") || { reject "unreadable upgrade marker $up_id"; return 1; }
    up_attempt=$(jq -r '.run_attempt' "$up_marker") || { reject "unreadable upgrade marker $up_id"; return 1; }
    up_scenario=$(jq -r '.scenario // ""' "$up_marker") || { reject "unreadable upgrade marker $up_id"; return 1; }
    up_source=$(jq -cS '.source' "$up_marker") || { reject "unreadable upgrade marker $up_id"; return 1; }
    [[ $up_tree == "$base_tree" ]] || { reject "upgrade marker $up_id records another tree"; return 1; }
    [[ $up_run == "$R" ]] || { reject "upgrade marker $up_id names run $up_run, not $R"; return 1; }
    [[ $up_commit == "$tested_commit" ]] ||
      { reject "upgrade marker $up_id records another commit than the a-b-c marker"; return 1; }
    if [[ -z $first_source ]]; then
      first_source=$up_source
      source_marker=$up_marker
    fi
    [[ $up_source == "$first_source" ]] || { reject "the upgrade markers of run $R record different sources"; return 1; }
    if [[ $up_name == "$UPGRADE_ARTIFACT" ]]; then
      [[ $single != 0 && -z $up_scenario ]] ||
        { reject "upgrade marker $up_id does not match the single upgrade job"; return 1; }
      attempt=$(job_attempt "$UPGRADE_JOB" "$d/jobs.json") || { reject "unreadable job list of run $R"; return 1; }
    else
      leg_scenario=${up_name#"$UPGRADE_ARTIFACT-"}
      [[ $single == 0 && $up_scenario == "$leg_scenario" && $legs_seen == *" $leg_scenario "* ]] ||
        { reject "upgrade marker $up_id does not match an upgrade leg"; return 1; }
      attempt=$(job_attempt "$UPGRADE_JOB ($leg_scenario)" "$d/jobs.json") ||
        { reject "unreadable job list of run $R"; return 1; }
      [[ $attempt =~ $id_re ]] || { reject "run $R has no successful $leg_scenario upgrade leg"; return 1; }
    fi
    [[ $attempt == "$up_attempt" ]] ||
      { reject "upgrade marker $up_id is from attempt $up_attempt, not the job's attempt $attempt"; return 1; }
  done 3< "$d/upgrade-artifacts" || { reject "unreadable artifact list of run $R"; return 1; }
  if [[ $single != 0 ]]; then
    ((markers == 1)) || { reject "run $R needs exactly one upgrade marker, found $markers"; return 1; }
  else
    ((markers == legs)) || { reject "run $R has $legs upgrade legs but $markers upgrade markers"; return 1; }
  fi
  [[ -n $source_marker ]] || { reject "run $R has no upgrade marker"; return 1; }

  # The distributed trials of run R ran the head of R from the same source.
  distributed_marker="$d/distributed-$distributed_id.json"
  status=0
  fetch_marker "$distributed_id" "$distributed_size" distributed.json "$distributed_marker" || status=$?
  ((status != 1)) || { reject "could not download distributed marker $distributed_id"; return 1; }
  ((status == 0)) || { reject "distributed marker $distributed_id is not a single small file"; return 1; }
  jq -e -s "$MARKER_JQ length == 1 and (.[0] | distributed)" "$distributed_marker" > /dev/null 2>&1 ||
    { reject "distributed marker $distributed_id is not a valid marker"; return 1; }
  dist_run=$(jq -r '.run_id' "$distributed_marker") ||
    { reject "unreadable distributed marker $distributed_id"; return 1; }
  dist_attempt=$(jq -r '.run_attempt' "$distributed_marker") ||
    { reject "unreadable distributed marker $distributed_id"; return 1; }
  dist_stable=$(jq -r '.stable_tag' "$distributed_marker") ||
    { reject "unreadable distributed marker $distributed_id"; return 1; }
  dist_head=$(jq -r '.tested_head' "$distributed_marker") ||
    { reject "unreadable distributed marker $distributed_id"; return 1; }
  upgrade_tag=$(jq -r '.source.tag' "$source_marker") || { reject "unreadable upgrade marker"; return 1; }
  [[ $dist_run == "$R" ]] || { reject "distributed marker $distributed_id names run $dist_run, not $R"; return 1; }
  [[ $dist_attempt =~ $id_re && $dist_attempt == "$distributed_attempt" ]] ||
    { reject "the distributed marker is from attempt $dist_attempt, not the job's attempt $distributed_attempt"; return 1; }
  [[ $dist_stable =~ $release_re && $dist_stable == "$upgrade_tag" ]] ||
    { reject "the distributed marker records stable $dist_stable, not the upgrade source $upgrade_tag"; return 1; }
  [[ $dist_head == "$head_sha" ]] ||
    { reject "the distributed marker records a head other than the head of run $R"; return 1; }

  # 5. The upgrade source is still the latest release, image for image.
  fallback=$(jq -r '.source.fallback | tostring' "$source_marker") || { reject "unreadable upgrade marker"; return 1; }
  source_tag=$(jq -r '.source.tag' "$source_marker") || { reject "unreadable upgrade marker"; return 1; }
  source_latest=$(jq -r '.source.latest' "$source_marker") || { reject "unreadable upgrade marker"; return 1; }
  [[ $fallback == false ]] || { reject "run $R upgraded from a fallback source, not the latest release"; return 1; }
  api "repos/$REPO/releases/latest" "$d/latest.json" || { reject "could not read the latest release"; return 1; }
  latest=$(jq -r 'if type == "object" and .draft == false and .prerelease == false then (.tag_name | strings) else empty end' \
    "$d/latest.json") || { reject "unreadable latest release"; return 1; }
  [[ $latest =~ $release_re ]] || { reject "the latest release is not a stable release"; return 1; }
  [[ $source_tag == "$latest" && $source_latest == "$latest" ]] ||
    { reject "run $R upgraded from $source_tag, but the latest release is now $latest"; return 1; }

  jq -r '.source.components | to_entries[] | [.key, .value.image, .value.digest] | @tsv' \
    "$source_marker" > "$d/components" || { reject "unreadable upgrade marker"; return 1; }
  while IFS=$'\t' read -r -u 3 name image digest extra; do
    [[ -n $name && -z $extra && $image =~ $image_re && $digest =~ $digest_re ]] ||
      { reject "the upgrade marker has an unexpected component"; return 1; }
    # Match the image last so BASH_REMATCH holds its groups.
    [[ $image =~ $image_re ]] || { reject "the upgrade marker has an unexpected component"; return 1; }
    repository=${BASH_REMATCH[1]}
    tag=${BASH_REMATCH[2]}
    # The image is the source release's own build: its tag, or its tag plus
    # -gpu. $source_tag equals $latest, a stable release.
    [[ $tag == "$source_tag" || ${tag#"$source_tag"} =~ $tag_suffix_re ]] ||
      { reject "the upgrade marker records $image, whose tag is not the source $source_tag or a suffixed form of it"; return 1; }
    now=$(registry_digest "$repository" "$tag") ||
      { reject "could not resolve $image to one native linux/amd64 image on Docker Hub"; return 1; }
    [[ $now == "$digest" ]] || { reject "$image no longer resolves to the digest run $R tested"; return 1; }
  done 3< "$d/components" || { reject "unreadable upgrade marker"; return 1; }

  proven_run=$R
  proven_latest=$latest
}

api "repos/$REPO/actions/artifacts?name=$ABC_ARTIFACT&per_page=100" "$work/abc-artifacts.json" ||
  no "could not list the a-b-c markers"
# Only markers of pull requests from release/dev-<sha> or release/vX.Y branches can qualify,
# so the window of 10 is spent on those (among the newest 100 markers).
# check_run checks the run's branch again.
jq -r --argjson rid "$REPO_ID" --arg name "$ABC_ARTIFACT" '
  [.artifacts[] | select(type == "object" and .name == $name and .expired == false
    and (.workflow_run | type) == "object"
    and .workflow_run.head_repository_id == $rid
    and ((.workflow_run | has("repository_id") | not) or .workflow_run.repository_id == $rid)
    and (.workflow_run.head_branch | type == "string" and test("\\A(release/dev-[0-9a-f]{7,40}|release/v[0-9]+\\.[0-9]+)\\z")))]
  | sort_by(.created_at // "") | reverse | .[:10] | .[]
  | "\(.id) \(.workflow_run.id) \(.size_in_bytes | tojson)"
' "$work/abc-artifacts.json" > "$work/abc-candidates" 2>/dev/null || no "the a-b-c marker list is not readable"

# Newest first; the first run that passes every check is the proof. The
# loop reads fd 4 because check_run reads its own lists on fd 3.
candidates=0
proven_run=
proven_latest=
while IFS=' ' read -r -u 4 abc_id abc_run abc_size extra; do
  [[ $abc_id =~ $id_re && $abc_run =~ $id_re && -n ${abc_size:-} && -z ${extra:-} ]] ||
    no "the a-b-c marker list has an unexpected entry"
  candidates=$((candidates + 1))
  if check_run "$abc_id" "$abc_run" "$abc_size"; then
    break
  fi
  proven_run=
  proven_latest=
done 4< "$work/abc-candidates"
[[ $proven_run =~ $id_re && $proven_latest =~ $release_re ]] ||
  no "no qualifying proof among $candidates candidates"

say "Real update rehearsals: release metadata only since run $proven_run, which proved this tree with source $proven_latest"
printf 'proven=true\nproven_run=%s\n' "$proven_run" >&9
