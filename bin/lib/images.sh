# shellcheck shell=bash
# bin/install's floating-image check. Sourced; needs env.sh (compose_env_value).
#
# A `latest` or untagged image is whatever the registry serves on the day of
# the pull, so two installs of one checkout can run different code and a
# re-pull can swap the release under a running install. The shipped compose
# files pin every image; an override file, an exported variable or a .env
# entry can still select a floating one. The installer refuses it unless the
# operator opts in with FI_ALLOW_FLOATING_IMAGES=1 (in the shell or .env).

# Succeeds when IMAGE floats: no digest, and no tag, an empty tag or `latest`.
# A digest pins the image whatever its tag says. The tag is after the last `:`
# of the last path component, so a registry port (host:5000/repo) is not one.
image_ref_floats() { # IMAGE
  local ref="$1" last
  if [[ "$ref" == *@* ]]; then return 1; fi
  last="${ref##*/}"
  if [[ "$last" != *:* ]]; then return 0; fi
  case "${last##*:}" in
    "" | latest) return 0 ;;
  esac
  return 1
}

# Reads service<TAB>image lines and prints those whose image floats.
floating_service_images() {
  local service image
  while IFS=$'\t' read -r service image; do
    if [[ -z "$service" || -z "$image" ]]; then continue; fi
    if image_ref_floats "$image"; then printf '%s\t%s\n' "$service" "$image"; fi
  done
}

# Succeeds when the operator allows floating images: FI_ALLOW_FLOATING_IMAGES
# is 1, true or yes, exported in the shell or else set in .env.
floating_images_allowed() {
  case "$(compose_env_value FI_ALLOW_FLOATING_IMAGES "")" in
    1 | true | TRUE | True | yes | YES | Yes) return 0 ;;
  esac
  return 1
}

# Parses a semver release tag (optional leading v, optional @sha256:... digest)
# into "major minor patch pre_rank pre_num" on stdout. Fails on empty, local,
# latest, dev or other non-semver tags.
parse_release_semver() { # TAG
  local raw="$1" cleaned major minor patch pre pre_num pre_rank
  cleaned="${raw%%@*}"
  cleaned="${cleaned#"${cleaned%%[![:space:]]*}"}"
  cleaned="${cleaned%"${cleaned##*[![:space:]]}"}"
  if [[ "$cleaned" =~ ^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-(alpha|beta|rc)\.(0|[1-9][0-9]*))?$ ]]; then
    major="${BASH_REMATCH[1]}"
    minor="${BASH_REMATCH[2]}"
    patch="${BASH_REMATCH[3]}"
    pre="${BASH_REMATCH[5]:-}"
    pre_num="${BASH_REMATCH[6]:-0}"
    case "$pre" in
      alpha) pre_rank=0 ;;
      beta)  pre_rank=1 ;;
      rc)    pre_rank=2 ;;
      "")    pre_rank=3; pre_num=0 ;;
    esac
    printf '%s %s %s %s %s\n' "$major" "$minor" "$patch" "$pre_rank" "$pre_num"
    return 0
  fi
  return 1
}

# Succeeds when semver tag A is strictly older than semver tag B. Returns 1 if
# either tag is empty/non-semver or A >= B.
semver_lt() { # A B
  local a_maj a_min a_pat a_rank a_num
  local b_maj b_min b_pat b_rank b_num
  read -r a_maj a_min a_pat a_rank a_num < <(parse_release_semver "$1") || return 1
  read -r b_maj b_min b_pat b_rank b_num < <(parse_release_semver "$2") || return 1
  if (( a_maj != b_maj )); then (( a_maj < b_maj )); return $?; fi
  if (( a_min != b_min )); then (( a_min < b_min )); return $?; fi
  if (( a_pat != b_pat )); then (( a_pat < b_pat )); return $?; fi
  if (( a_rank != b_rank )); then (( a_rank < b_rank )); return $?; fi
  (( a_num < b_num ))
}

# Refuses upgrading FUTURE_AGI_VERSION while AGENTCC_GATEWAY_VERSION is older.
# Empty, local, latest, dev or other non-semver tags are allowed.
check_gateway_version_order() { # BACKEND_VERSION GATEWAY_VERSION
  local backend_ver="${1:-}" gateway_ver="${2:-}" backend_target
  if semver_lt "$gateway_ver" "$backend_ver"; then
    backend_target="${backend_ver%%@*}"
    printf 'Refusing to upgrade FUTURE_AGI_VERSION (%s) while AGENTCC_GATEWAY_VERSION (%s) is older: upgrade AGENTCC_GATEWAY_VERSION to at least %s first and wait until agentcc-gateway is healthy before upgrading FUTURE_AGI_VERSION.\n' \
      "$backend_ver" "$gateway_ver" "$backend_target" >&2
    return 1
  fi
  return 0
}

# Refuses starting a backend with an older pinned fi-collector: once the
# backend's release has encrypted the stored API keys, a fi-collector from
# before that cannot check them and answers every trace with 401.
# Empty, local, latest, dev or other non-semver tags are allowed.
check_collector_version_order() { # BACKEND_VERSION COLLECTOR_VERSION
  local backend_ver="${1:-}" collector_ver="${2:-}"
  if semver_lt "$collector_ver" "$backend_ver"; then
    printf 'FI_COLLECTOR_VERSION (%s) is older than the backend (%s): an older fi-collector can refuse every trace with 401 once the API keys are encrypted. Set FI_COLLECTOR_VERSION to %s too (or empty it to build fi-collector from this checkout), then run the installer again' \
      "$collector_ver" "$backend_ver" "${backend_ver%%@*}" >&2
    return 1
  fi
  return 0
}
