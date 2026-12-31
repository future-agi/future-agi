#!/usr/bin/env bash
# Environment helpers for the manual standalone rehearsal. Sourcing starts nothing.

env_set() { # file, key, value: replace the last KEY= line, or append
  python3 - "$1" "$2" "$3" <<'PY'
import os, re, sys
path, key, value = sys.argv[1:4]
lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
hit = None
for i, line in enumerate(lines):
    if not line.lstrip().startswith("#") and re.match(r"^\s*(?:export\s+)?%s\s*=" % re.escape(key), line):
        hit = i
if hit is None:
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f"{key}={value}\n")
else:
    lines[hit] = f"{key}={value}\n"
mode = os.stat(path).st_mode & 0o777
with open(path, "w", encoding="utf-8") as handle:
    handle.write("".join(lines))
os.chmod(path, mode)
PY
}

# The bind variables bin/update writes to keep the UI and the gateway listening
# on every interface, one NAME=value per line (none for an install it leaves
# alone): the app publishes the port on every interface, the target release
# would narrow it to 127.0.0.1, and neither .env nor the shell sets the variable.
wide_binds_to_keep() ( # checkout, target version, the app's PortBindings (JSON), compose command...
  set -o pipefail
  cd "$1" || exit 1
  local version=$2 bindings=$3
  shift 3
  # The model contains install secrets. Only the bind lines leave this pipe.
  FUTURE_AGI_VERSION="$version" "$@" config --format json 2>/dev/null | python3 -Ic 'import json, os, re, sys
ports = json.load(sys.stdin)["services"]["app"].get("ports") or []
published = json.loads(sys.argv[1])
env = open(".env", encoding="utf-8").read()
for name, port in (("FI_UI_BIND", 3000), ("FI_GATEWAY_BIND", 8080)):
    if name in os.environ or re.search(r"(?m)^\s*(?:export\s+)?%s\s*=" % name, env):
        continue
    if not any(str(p.get("target")) == str(port) and p.get("host_ip") == "127.0.0.1" for p in ports):
        continue
    hosts = {row.get("HostIp", "") for row in published.get("%d/tcp" % port) or []}
    if "" in hosts or {"0.0.0.0", "::"} <= hosts:
        print(name + "=")
    elif hosts & {"0.0.0.0", "::"}:
        print(name + "=" + (hosts & {"0.0.0.0", "::"}).pop())' "$bindings" 2>/dev/null
)

# Whether one bin/update run changed exactly the .env keys it must, each to the
# value it must have, and nothing else (comments and order included). Prints key
# names, never a value. What a manual run writes:
#   apply and stage  FUTURE_AGI_VERSION; AGENTCC_MCP_STATE_KEYS when it has no
#                    value; the binds of wide_binds_to_keep
#   apply only       CODE_EXECUTOR_API_TOKEN when it has no value;
#                    GATEWAY_POOL_MASTER_KEY when it has no value; a new
#                    FI_API_SECRET_PEPPER in place of none, the published default
#                    or a CHANGEME- one, which joins FI_API_SECRET_PEPPERS_RETIRED
check_update_env() { # before, after, from version, to version, apply|stage, bind lines
  python3 -I - "$@" <<'PY'
import os, re, sys

before_path, after_path, from_version, to_version, kind, binds = sys.argv[1:7]
PEPPER, RETIRED = "FI_API_SECRET_PEPPER", "FI_API_SECRET_PEPPERS_RETIRED"
PUBLISHED = "local-dev-only-api-secret-pepper-replace-me"


def read(path):
    lines, values = [], {}
    for line in open(path, encoding="utf-8").read().splitlines():
        found = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line)
        key = found.group(1) if found else None
        if key:
            value = found.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key] = value
        lines.append((key, line))
    return lines, values


def generated(value):
    return re.fullmatch(r"[0-9a-f]{64}", value) is not None


def generated_fernet(value):
    return re.fullmatch(r"[A-Za-z0-9_-]{43}=", value) is not None


def equal_to(want):
    return lambda value: value == want


before_lines, before = read(before_path)
after_lines, after = read(after_path)
expected = {"FUTURE_AGI_VERSION": equal_to(to_version)}
for line in binds.splitlines():
    name, _, value = line.partition("=")
    expected[name] = equal_to(value)
if not before.get("AGENTCC_MCP_STATE_KEYS"):
    expected["AGENTCC_MCP_STATE_KEYS"] = generated
if kind == "apply":
    if not before.get("CODE_EXECUTOR_API_TOKEN") and "CODE_EXECUTOR_API_TOKEN" not in os.environ:
        expected["CODE_EXECUTOR_API_TOKEN"] = generated
    if not before.get("GATEWAY_POOL_MASTER_KEY") and "GATEWAY_POOL_MASTER_KEY" not in os.environ:
        expected["GATEWAY_POOL_MASTER_KEY"] = generated_fernet
    pepper = before.get(PEPPER) or ""
    if pepper in ("", PUBLISHED) or pepper.startswith("CHANGEME-"):
        parts = (before.get(RETIRED) or "") + "," + (pepper or PUBLISHED)
        retired = ",".join(dict.fromkeys(p.strip() for p in parts.split(",") if p.strip()))
        expected[PEPPER] = generated
        if before.get(RETIRED) != retired:
            expected[RETIRED] = equal_to(retired)

changed = {key for key in {**before, **after} if before.get(key) != after.get(key)}
problems = []
if before.get("FUTURE_AGI_VERSION") != from_version:
    problems.append("FUTURE_AGI_VERSION did not select the installed release")
problems += ["%s was not written" % key for key in sorted(set(expected) - changed)]
problems += ["%s changed" % key for key in sorted(changed - set(expected))]
problems += [
    "%s has an unexpected value" % key
    for key in sorted(changed & set(expected))
    if key not in after or not expected[key](after[key])
]
rest = [[line for key, line in lines if key not in expected] for lines in (before_lines, after_lines)]
if rest[0] != rest[1] and not changed - set(expected):
    problems.append("another line changed")
print("; ".join(problems) if problems else "changed " + ", ".join(sorted(changed)))
sys.exit(bool(problems))
PY
}

pin_standalone_telemetry() {
  # Compose gives exported host settings precedence over the generated .env.
  unset FUTURE_AGI_TELEMETRY_DISABLED FUTURE_AGI_TELEMETRY_URL
  env_set "$1" FUTURE_AGI_TELEMETRY_DISABLED true &&
    env_set "$1" FUTURE_AGI_TELEMETRY_URL http://127.0.0.1:9
}

check_standalone_telemetry() ( # checkout, version about to boot, compose command...
  set -o pipefail
  cd "$1" || exit 1
  local version=$2
  shift 2
  # The model contains install secrets. Only the exit status leaves this pipe.
  FUTURE_AGI_VERSION="$version" "$@" config --format json 2>/dev/null | python3 -Ic 'import json, sys
app = json.load(sys.stdin)["services"]["app"]["environment"]
sys.exit(not (app.get("FUTURE_AGI_TELEMETRY_DISABLED") == "true" and
              app.get("FUTURE_AGI_TELEMETRY_URL") == "http://127.0.0.1:9"))' 2>/dev/null
)
