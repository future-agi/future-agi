# shellcheck shell=bash
# Host conditions under which the code-evaluation sandbox (the code-executor's
# nsjail) cannot build a run's jail: each run needs Linux user namespaces inside
# its container. Prints one line per condition found, and nothing when none
# applies or the host cannot be read. Sourced by bin/install after env.sh;
# reads only.

# The AppArmor profile Compose runs the code-executor under: the shell, then
# .env, then the compose files' default (fa-code-executor, the enforcing
# deploy/apparmor/fa-code-executor). An empty value is the default too, as
# Compose's ${CODE_EXECUTOR_APPARMOR_PROFILE:-fa-code-executor} reads it.
sandbox_apparmor_profile() {
  local value
  if declare -F compose_env_value > /dev/null; then
    value="$(compose_env_value CODE_EXECUTOR_APPARMOR_PROFILE fa-code-executor)"
  else
    value="${CODE_EXECUTOR_APPARMOR_PROFILE:-fa-code-executor}"
  fi
  printf '%s' "${value:-fa-code-executor}"
}

# Whether the AppArmor profile NAME is loaded: 0 yes, 1 no, 2 cannot tell. The
# kernel lists loaded profiles for any user as directories with a name file;
# its profiles file needs root.
sandbox_apparmor_loaded() { # NAME
  local dir="${SANDBOX_APPARMOR_POLICY:-/sys/kernel/security/apparmor/policy/profiles}" entry
  [[ -d "$dir" && -r "$dir" && -x "$dir" ]] || return 2
  for entry in "$dir"/*/name; do
    if [[ -r "$entry" && "$(cat -- "$entry" 2>/dev/null)" == "$1" ]]; then
      return 0
    fi
  done
  return 1
}

# The configured AppArmor profile when this Linux host visibly has not loaded
# it: Docker then cannot start the code-executor. Nothing otherwise.
sandbox_unloaded_profile() {
  local profile loaded=0
  [[ "$(uname -s 2>/dev/null || true)" == Linux ]] || return 0
  profile="$(sandbox_apparmor_profile)"
  [[ "$profile" != unconfined ]] || return 0
  sandbox_apparmor_loaded "$profile" || loaded=$?
  if (( loaded == 1 )); then
    printf '%s\n' "$profile"
  fi
  return 0
}

# The enforcing default (fa-code-executor) when this host has a profile of that
# name loaded in any mode but enforce: the profile shipped before OME-594 had
# the same name with flags=(unconfined), so a host that loaded it once would
# run the executor unconfined under the enforcing name. Prints "NAME MODE".
sandbox_unenforced_profile() {
  local dir="${SANDBOX_APPARMOR_POLICY:-/sys/kernel/security/apparmor/policy/profiles}" entry mode
  [[ "$(uname -s 2>/dev/null || true)" == Linux ]] || return 0
  [[ "$(sandbox_apparmor_profile)" == fa-code-executor ]] || return 0
  [[ -e "$dir" ]] || return 0
  if [[ ! -d "$dir" || ! -r "$dir" || ! -x "$dir" ]]; then
    printf 'fa-code-executor unreadable\n'
    return 0
  fi
  for entry in "$dir"/*/name; do
    if [[ -r "$entry" && "$(cat -- "$entry" 2>/dev/null)" == fa-code-executor ]]; then
      mode="$(cat -- "${entry%/name}/mode" 2>/dev/null || true)"
      if [[ -z "$mode" ]]; then
        printf 'fa-code-executor unknown\n'
      elif [[ "$mode" != enforce ]]; then
        printf 'fa-code-executor %s\n' "$mode"
      fi
      return 0
    fi
  done
  return 0
}

sandbox_host_conditions() {
  local value security profile loaded=0
  if [[ "$(uname -s 2>/dev/null || true)" == Linux ]]; then
    value="$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null || true)"
    if [[ "$value" == 1 ]]; then
      # Only the shipped profiles, seen loaded, lift the restriction for the
      # executor: deploy/apparmor/fa-code-executor (the default) and
      # deploy/apparmor/fa-code-executor-relaxed (the opt-out) both carry the
      # userns rule.
      profile="$(sandbox_apparmor_profile)"
      case "$profile" in
        fa-code-executor | fa-code-executor-relaxed)
          sandbox_apparmor_loaded "$profile" || loaded=$?
          ;;
        *) loaded=1 ;;
      esac
      if (( loaded != 0 )); then
        echo "the host restricts unprivileged user namespaces (kernel.apparmor_restrict_unprivileged_userns=1, the default on Ubuntu 23.10 and later), and the code executor is not set to run under a loaded fa-code-executor or fa-code-executor-relaxed AppArmor profile (CODE_EXECUTOR_APPARMOR_PROFILE)"
      fi
    fi
  fi
  security="$(docker info --format '{{json .SecurityOptions}}' 2>/dev/null || true)"
  if [[ "$security" == *'name=userns'* ]]; then
    echo "Docker runs with userns-remap, so every container is already inside a remapped user namespace"
  fi
  return 0
}
