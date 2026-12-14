#!/usr/bin/env bash
# Digest resolution for the Standalone rehearsal. Source this file from Bash.

registry_digest() {
  python3 - "$1" <<'PY'
import json
import ssl
import sys
import urllib.error
import urllib.request

try:
    name, tag = sys.argv[1].rsplit(":", 1)
    if name.startswith("ghcr.io/"):
        registry, repo = "ghcr.io", name[len("ghcr.io/") :]
        token_url = f"https://ghcr.io/token?scope=repository:{repo}:pull"
    else:
        registry, repo = "registry-1.docker.io", name
        token_url = (
            "https://auth.docker.io/token?service=registry.docker.io"
            f"&scope=repository:{repo}:pull"
        )
    with urllib.request.urlopen(token_url, timeout=30) as response:
        token = json.load(response)["token"]
    accept = ", ".join(
        [
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        ]
    )
    request = urllib.request.Request(
        f"https://{registry}/v2/{repo}/manifests/{tag}",
        method="HEAD",
        headers={"Authorization": f"Bearer {token}", "Accept": accept},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        print(response.headers["Docker-Content-Digest"])
except urllib.error.HTTPError as exc:
    sys.exit(f"HTTP {exc.code}" if 100 <= exc.code <= 599 else "lookup failed")
except urllib.error.URLError:
    sys.exit("URLError")
except TimeoutError:
    sys.exit("TimeoutError")
except ConnectionResetError:
    sys.exit("ConnectionResetError")
except ssl.SSLError:
    sys.exit("SSLError")
except json.JSONDecodeError:
    sys.exit("JSONDecodeError")
except Exception:
    sys.exit("lookup failed")
PY
}

# Only a successful method's validated stdout is a manifest digest.
checked_digest() {
  local out
  out=$("$@") || return 1
  [[ "$out" =~ ^sha256:[0-9a-f]{64}$ ]] || return 1
  printf '%s\n' "$out"
}

digest_error_class() (
  local LC_ALL=C exception last_line=${1##*$'\n'}
  local status='(^|[[:space:]])(HTTP(/[0-9.]+)?([[:space:]]+error)?|status([[:space:]]+code)?)[[:space:]:=]+([1-5][0-9]{2})([^[:alnum:]_]|$)'
  shopt -s nocasematch
  for exception in URLError TimeoutError ConnectionResetError SSLError JSONDecodeError; do
    if [[ $last_line == "$exception" || $last_line =~ ^([[:alnum:]_]+\.)*"$exception": ]]; then
      printf '%s\n' "$exception"
      return
    fi
  done
  if [[ $1 =~ $status ]]; then
    printf 'HTTP %s\n' "${BASH_REMATCH[6]}"
    return
  fi
  case "$1" in
    *'429 too many requests'*|*toomanyrequests*) echo 'HTTP 429'; return ;;
    *unauthorized*|*denied*|*forbidden*|*'authentication required'*) echo 'authorization error'; return ;;
    *manifest_unknown*|*'manifest unknown'*|*manifest-unknown*) echo 'manifest unknown'; return ;;
  esac
  echo 'lookup failed'
)

resolve_digest() (
  set +x  # Keep method output private even when the caller traces commands.
  local ref=$1 err
  if command -v crane >/dev/null 2>&1; then
    checked_digest crane digest "$ref" 2>/dev/null && return 0
  elif ((DOCKER_OK == 1)); then
    checked_digest docker run --rm --name "$PROJECT-crane-$$-$RANDOM" \
      "$CRANE_IMAGE" digest "$ref" 2>/dev/null && return 0
  fi

  # FD 3 sends a validated digest to the caller. The substitution captures
  # only the final method's stderr, in memory, for classification on failure.
  {
    err=$(checked_digest registry_digest "$ref" 2>&1 >&3) && return 0
  } 3>&1
  digest_error_class "$err"
  return 1
)

# Append component and chart pins to the rehearsal's manifest generator args.
append_manifest_digests() {
  local component spec repo suffix ref digest helm_digest
  : >"$RUN_DIR/30-digests.txt"
  while IFS='=' read -r component spec; do
    repo=${spec%%:*}
    suffix=""
    [[ "$spec" == *:* ]] && suffix=${spec#*:}
    ref="$repo:$TO_VERSION$suffix"
    digest=$(resolve_digest "$ref") || die "cannot resolve the digest of $ref: $digest"
    printf '%-18s %s@%s\n' "$component" "$ref" "$digest" >>"$RUN_DIR/30-digests.txt"
    args+=(--component "$component=docker.io/$ref@$digest")
    [[ "$component" == standalone ]] && SIGNED_DIGEST=$digest
  done <<<"$COMPONENTS"
  ref="ghcr.io/future-agi/charts/futureagi:${TO_VERSION#v}"
  helm_digest=$(resolve_digest "$ref") || die "cannot resolve the Helm chart digest: $helm_digest"
  printf '%-18s %s@%s\n' helm "$ref" "$helm_digest" >>"$RUN_DIR/30-digests.txt"
  args+=(--helm-digest "$helm_digest")
}
