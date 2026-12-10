#!/usr/bin/env bash
# Decides whether Update CI runs its two Real rehearsals for this event, and
# prints `upgrade=<bool>` and `abc=<bool>` for $GITHUB_OUTPUT. Each rehearsal
# takes about three hours, so a pull request runs them only when it can change
# their result:
#
#   schedule, workflow_dispatch, push to dev   both, always
#   label update-rehearsal        both (ask for them on any pull request)
#   pull request into main,       neither: it changes release metadata only, and
#   proven                        an earlier run passed both on the same tree
#                                 with the current latest release
#                                 (scripts/update-rehearsal-proven.sh)
#   pull request into main        both (a release)
#   batch-train rollup            neither: Update CI is not a required check, so
#                                 nothing reads it; each member that changes the
#                                 update path rehearsed on its own pull request,
#                                 and the push to dev rehearses the combined state
#                                 (the label comes first)
#   draft pull request            neither: marking it ready for review starts a
#                                 run that decides again (the label and a pull
#                                 request into main come first)
#   update tooling changed        both
#   the update path of what the   latest-stable -> PR only: it builds the pull
#   images build and boot changed request and boots it on real data; a-b-c installs
#   (Dockerfiles, entrypoints,    published releases and builds nothing from it
#   boot installers, chart, a
#   migration with an
#   UPDATE_SAFETY declaration)
#   anything else                 neither (main push, other pull requests). Update
#                                 CI has no merge_group trigger.
#
# Inputs, from the workflow: EVENT_NAME, BASE_REF, and for a pull request
# LABELLED, TOOLING_CHANGED and BUILT_CHANGED, each "true" or "false".
# Optional for a pull request: PROVEN, "true" or "false" (unset or empty means
# false; older workflows do not pass it), PROVEN_RUN, the run id of that
# proof, used only in the reason text, DRAFT, "true" or "false" for whether
# the pull request is a draft, and ROLLUP, "true" or "false" for whether it is
# a batch-train rollup (unset or empty means false for both).
set -euo pipefail

upgrade=false
abc=false
case "${EVENT_NAME:?EVENT_NAME is required}" in
  schedule | workflow_dispatch)
    upgrade=true abc=true why="every $EVENT_NAME run"
    ;;
  push)
    why="push outside dev"
    if [[ ${BASE_REF:-} == dev ]]; then upgrade=true abc=true why="full dev control"; fi
    ;;
  pull_request)
    for name in LABELLED TOOLING_CHANGED BUILT_CHANGED; do
      case "${!name:-}" in
        true | false) ;;
        *)
          echo "$name must be true or false for a pull request, got '${!name:-}'" >&2
          exit 1
          ;;
      esac
    done
    proven=${PROVEN:-false}
    case "$proven" in
      true | false) ;;
      *)
        echo "PROVEN must be true or false for a pull request, got '$proven'" >&2
        exit 1
        ;;
    esac
    draft=${DRAFT:-false}
    case "$draft" in
      true | false) ;;
      *)
        echo "DRAFT must be true or false for a pull request, got '$draft'" >&2
        exit 1
        ;;
    esac
    rollup=${ROLLUP:-false}
    case "$rollup" in
      true | false) ;;
      *)
        echo "ROLLUP must be true or false for a pull request, got '$rollup'" >&2
        exit 1
        ;;
    esac
    proof="an earlier run"
    if [[ ${PROVEN_RUN:-} =~ ^[0-9]{1,20}$ ]]; then proof="run $PROVEN_RUN"; fi
    if [[ "${BASE_REF:-}" == main ]]; then
      if [[ "$LABELLED" == true ]]; then
        upgrade=true abc=true why="label update-rehearsal"
      elif [[ "$proven" == true ]]; then
        why="release metadata only; rehearsals proven by $proof for this tree and the current latest release"
      else
        upgrade=true abc=true why="pull request into main"
      fi
    elif [[ "$LABELLED" == true ]]; then
      upgrade=true abc=true why="label update-rehearsal"
    elif [[ "$rollup" == true ]]; then
      why="batch-train rollup; its members rehearsed on their own pull requests, and the push to dev rehearses the combined state"
    elif [[ "$draft" == true ]]; then
      why="draft pull request; mark it ready for review to run the Real rehearsals, or add the update-rehearsal label"
    elif [[ "$TOOLING_CHANGED" == true ]]; then
      upgrade=true abc=true why="update tooling changed"
    elif [[ "$BUILT_CHANGED" == true ]]; then
      upgrade=true why="an image build, entrypoint, boot install, chart or declared migration changed"
    else
      why="nothing a rehearsal builds or runs changed; add the update-rehearsal label and re-run this workflow to run them"
    fi
    ;;
  *)
    why="never on $EVENT_NAME"
    ;;
esac
echo "Real update rehearsals: latest-stable to PR=$upgrade, a-b-c=$abc ($why)" >&2
printf 'upgrade=%s\nabc=%s\n' "$upgrade" "$abc"
