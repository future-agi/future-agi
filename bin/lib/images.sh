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
