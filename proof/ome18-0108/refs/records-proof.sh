#!/usr/bin/env bash
set -uo pipefail
export LC_ALL=C
unset -f grep 2>/dev/null || :
repo=/srv/fleet/work/w1
out=$repo/proof/ome18-0108/refs
board=/home/fleet/.claude/projects/-srv-fleet-work-w1/a349201d-4928-4ff0-bd1f-5e6bac6069c9/tool-results/mcp-plugin_fleet_board-tasks-1795838004891.txt
branch='hosted-connect(-ux)?-r(8|9|10|11|12|13)([^0-9]|$)|lens-hc-r(8|9|10|11|12|13)([^0-9]|$)|hosted-connect-0108-fix|ome-30/|lens-fin|ome-18-update-safety-0108|gwc2197|OME-30|prism 0108|31068b6a|8400ed785|gwaudit|a2f1e67e|954aa568|8b1ad5c7|308b025f|aab68b5a|f7a969b5|6c96201a|2b53e729|3d4c2846|9d05a4e9|a977791d|ea326fdc|0435d7e9|355e7822|397e9f15|736727ea|431d16eb|657e35f3|746f95bf'
activity='image[a-z]*|stack[a-z]*|walk[a-z]*|compose|docker|deploy[a-z]*|staging|prod(uction)?|build|publish|run|test|e2e|ghcr\.io|registry'
public() {
  awk '{lower=tolower($0); if (lower ~ /(password|secret|token|credential|authorization|bearer|private[-_. ]?key|api[-_. ]?key|access[-_. ]?key|session[-_. ]?key|https?:\/\/[^ ]+@|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|sk-[[:alnum:]]{20}|eyJ[a-zA-Z0-9_-]{10})/) {if (match($0,/^[0-9]+[:\t]/)) print substr($0,1,RLENGTH) "[line omitted by credential filter]"; next} print}'
}
{
  printf '+ jq given board dump (%s): count and result lengths\n' "$board"
  jq -rc '.result | {rows:length, nonempty_results:map(select(.result!=null))|length, result_lengths:(map(select(.result!=null)|.result|length)|group_by(.)|map({length:.[0],rows:length}))}' "$board"
  printf '+ jq branch-or-tip selections plus terms in title/result, --arg branch %q --arg activity %q (credential screen applied)\n' "$branch" "$activity"
  jq -r --arg branch "$branch" --arg activity "$activity" '.result[] | select((.title+" "+(.result//"")) | test($branch;"i")) | [.id,.status,.title,((.result//"")|length),((.title+" "+(.result//""))|test("\\b("+$activity+")\\b";"i")),(.result//"")] | @tsv' "$board" | public
  printf '+ jq count all workflow-related branch terms + image/stack/deploy terms, archived separately if not associated with a containing ref\n'
  jq -r --arg branch "$branch" --arg activity "$activity" '[.result[] | select((.title+" "+(.result//""))|test("\\b("+$activity+")\\b";"i"))] | {activity_rows:length, branch_activity_rows:(map(select((.title+" "+(.result//""))|test($branch;"i")))|length)}' "$board"
} > "$out/board-excerpts.txt"
{
  printf '+ find /srv/fleet/logs /srv/fleet/state -maxdepth 2 -type f with secret-looking files omitted\n'
  find /srv/fleet/logs /srv/fleet/state -maxdepth 2 -type f ! -iname '*secret*' ! -iname '*token*' ! -iname '*key*' ! -iname '*.env*' ! -iname '*credential*' ! -iname '*password*' ! -iname 'values*.yaml' ! -iname 'settings*.py' ! -iname '*.settings.json' -printf '%s\t%p\n' | sort -k2
  printf 'Omitted by credential/configuration filter: w1.settings.json. Query below selects only projected record fields and matching lines; it never emits raw JSON, agent prompts, thought text, tool command input, or env values.\n'
  printf '\n+ jq compact metadata fields of /srv/fleet/logs/metrics.jsonl /srv/fleet/state/usage.json /srv/fleet/state/w1.json\n'
  jq -rc '{file:input_filename,fields:keys, time:.t, session:.session_id, agent:.agent_id, restarts:.restarts, workers:(if (.workers|type)=="number" then .workers else null end)}' /srv/fleet/logs/metrics.jsonl /srv/fleet/state/usage.json /srv/fleet/state/w1.json | public
  printf '\n+ wc -l /srv/fleet/logs/w1.jsonl /srv/fleet/logs/supervisor.log /srv/fleet/logs/w1.stderr.log /srv/fleet/state/operator.cursor\n'
  wc -l /srv/fleet/logs/w1.jsonl /srv/fleet/logs/supervisor.log /srv/fleet/logs/w1.stderr.log /srv/fleet/state/operator.cursor
  printf '\n+ grep safe extracts of supervisor and stderr operational logs, branch-or-tip or activity terms\n'
  grep -nEi -e "$branch|$activity" /srv/fleet/logs/supervisor.log /srv/fleet/logs/w1.stderr.log | public
  printf '\n+ jq -r from /srv/fleet/logs/w1.jsonl: task/system summaries and tool_result/text fields; filter by branch regex or relevant image/deploy regex\n'
  jq -r --arg branch "$branch" --arg activity "$activity" '
    input_line_number as $n | . as $record |
    ([.summary,.result,.description,.title] + [(.message.content | if type=="array" then .[]|select(.type=="text" or .type=="tool_result")|.text//(.content|if type=="string" then . else empty end)//empty else empty end)])[]
    | select(type=="string") | select(test($branch;"i") or test("docker (build|compose|push)|image[: ]|test stack|hosted.*walk|hosted.*deploy|ghcr\\.io|stage.*prod|prod.*stage";"i")) | split("\n")[]
    | select(test($branch;"i") or test("\\b("+$activity+")\\b";"i")) | select(length<1200)
    | [$n,$record.type,($record.subtype//""),.] | @tsv' /srv/fleet/logs/w1.jsonl | public
} > "$out/fleet-excerpts.txt"
{
  printf '+ docker ps -a --format <name, configured image, status>\n'
  docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' | public
  printf '\n+ docker image ls --no-trunc --format <repository, tag, image ID, creation time>\n'
  docker image ls --no-trunc --format '{{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}' | public
  printf '\n+ docker image inspect --format <image ID, OCI revision> on unique local image IDs\n'
  while read -r id; do
    docker image inspect --format '{{.Id}}\t{{with .Config}}{{with index . "Labels"}}{{index . "org.opencontainers.image.revision"}}{{end}}{{end}}' "$id" 2>&1 | public
  done < <(docker image ls -aq --no-trunc | sort -u)
} > "$out/local-docker-inventory.txt"
{
  printf '+ git -C %q log --all --ancestry-path 431d16eb.. --format=%%H%%n%%s%%n%%b (safe stack/build/deploy matching lines only)\n' "$repo"
  git -C "$repo" log --all --ancestry-path 431d16eb.. --format='%H%n%s%n%b%n' | PAT="$activity" awk 'BEGIN {pat=ENVIRON["PAT"]} /^[0-9a-f]{40}$/ {sha=$0; next} tolower($0) ~ ("(^|[^a-z])("pat")([^a-z]|$)") {print sha "\t" $0}' | public
  printf '\n+ git ls-tree -r --name-only <distinct containing commit> -- proof e2e/walks (only evidence-looking names, no substantive read)\n'
  while read -r sha; do
    git -C "$repo" ls-tree -r --name-only "$sha" -- proof e2e/walks | grep -Ei 'hosted|ome[-_]30|2197|proof.*r(8|9|10|11|12|13)' | grep -viE '(^|/)(ee|settings)(/|$)|(^|/)(\.env[^/]*|settings[^/]*\.py|values[^/]*\.ya?ml|openapi\.py)$|secret|password|credential|token|(^|[-_/])keys?([_.-/]|$)' | sed "s/^/$sha\\t/"
  done < <(awk -F '\t' 'NR>1 && $4=="yes" {print $3}' "$out/all-ref-tips.tsv" | sort -u)
} > "$out/in-tree-record-inventory.txt"
