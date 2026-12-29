// The environment's agent versions and their credentials (Overview → Manage
// versions). Credential values are never shown; only their names are.
export const AGENT_VERSIONS_COPY = {
  title: "Agent versions",
  empty: "This environment's agent has no versions yet.",
  loadError: "Couldn't load the agent versions. Try again in a moment.",
  disabled: "Versioning is switched off for this environment.",
  preflight: {
    pending: "Checking…",
    failed: "Check failed",
    passed: "Check passed",
  },
  checks: {
    passed: "passed",
    failed: "failed",
    skipped: "skipped",
  },
  missing: (names: string[]) => `Missing: ${names.join(", ")}`,
  invalid: (names: string[]) => `Rejected by the provider: ${names.join(", ")}`,
  unverified: (names: string[]) =>
    `Couldn't verify ${names.join(", ")}: the provider answers the same whether or not the key is valid. Check the key and the base URL.`,
  checkError: (code: string) => `The check couldn't finish (${code}).`,
  // Why a version whose check passed is not this environment's default.
  activation: {
    environment_busy: "Not made default: the environment was busy",
    rollback_unavailable:
      "Not made default: this combination hasn't been prepared yet",
    not_parent_default:
      "Not made default: the default changed while it was checked",
    default_moved_by_hand:
      "Not made default: the default was changed by hand while it was checked",
    superseded: "Not made default: a later change is already the default",
    discarded: "Not made default: it was discarded while it was checked",
    environment_gone: "Not made default: the environment was deleted",
    not_requested:
      "Not made default: its credentials were changed for another environment",
    offered: "Offered to this environment: rebuild from its card to use it",
    pinned: "Not made default: this environment is pinned to its version",
    unmeasured: "Offered: the change couldn't be judged yet, so nothing moved",
    major_change:
      "Offered: tools or rules changed, so this environment was not moved",
    not_bound: "Not made default: this environment can't use this version",
    rerun_only: "Made for a single rerun; not used as the default",
    failed: "Not made default: something went wrong; make it default by hand",
    validating:
      "Becomes the default once it passes a check with this environment",
    pair_failed: "Not made default: it failed its check with this environment",
    validation_retry:
      "Not made default: its check with this environment couldn't finish; make it default to try again",
  },
  activationOther: (code: string) => `Not made default (${code})`,
  // Read aloud when a version's check starts or lands.
  checkStatus: (label: string, status: string) => `${label}: ${status}`,
  discard: {
    action: "Discard",
    actionFor: (label: string) => `Discard ${label}`,
    title: (label: string) => `Discard ${label}?`,
    body: "It stays in this list but can no longer be run or made the default.",
    confirm: "Discard",
    pending: "Discarding…",
    error: "Couldn't discard this version. Try again in a moment.",
  },
  retry: {
    action: "Check again",
    actionFor: (label: string) => `Check ${label} again`,
    pending: "Starting…",
    error: "Couldn't start the check again. Try again in a moment.",
  },
  credentials: {
    title: "Credentials",
    subtitle: (label: string) =>
      `Variables the default version ${label} runs with.`,
    none: "No credentials are stored for the default version.",
    noDefault: "There's no default agent version yet.",
    requiredMissing: "required, not set",
    change: "Change values",
    checkRunning: "A credentials check is still running",
    newNameHint:
      "Adding variables may not be possible yet: this environment may have to be prepared again with them.",
    formHint:
      "Only the values you fill in change; every other variable keeps its value. Saving makes a new agent version, which is checked before it becomes the default.",
    name: "Name",
    value: "Value",
    addVariable: "Add variable",
    // Drops the row from this change only; the stored value stays.
    removeVariable: (name?: string) =>
      `Don't change ${name || "this variable"}`,
    invalidName:
      "Use letters, digits and underscores, not starting with a digit.",
    duplicateName: "This name is used twice.",
    fileLabel: "Google service-account JSON",
    chooseFile: "Upload JSON file",
    removeFile: "Remove file",
    uploading: "Uploading…",
    uploadError: "Couldn't upload the file.",
    nothingToSave: "Fill in at least one value or upload a file.",
    cancel: "Cancel",
    save: "Save values",
    saving: "Saving…",
    saved: (label: string) => `Saved as ${label}.`,
    errors: {
      credential_blob_too_large:
        "These values are too large to store. Remove some and try again.",
      agent_versions_unavailable:
        "This environment's agent can't take new credentials yet.",
      credential_file_invalid: "The credential file isn't valid.",
      secret_not_found: "The uploaded file has expired. Upload it again.",
      credential_missing: (error?: { name?: string }) =>
        `A stored value for ${error?.name || "a variable"} is missing; enter it again.`,
      version_not_runnable:
        "These variables can't be used yet: this environment would have to be prepared again with them, and that's turned off.",
    },
    error: "Couldn't save the values. Try again in a moment.",
  },
  // A new upload, prompt or settings for the agent, made in the environment.
  change: {
    watching: (repository: string, ref?: string | null) =>
      `Watching ${repository} @ ${ref || "the default branch"}`,
    builtFrom: (repository: string, ref?: string | null) =>
      `Built from ${repository} @ ${ref || "the default branch"}`,
    watchHint:
      "New commits become new agent versions automatically; they're checked before becoming the default.",
    checkRunning: "Another change is still being checked",
    upload: "Upload new source",
    uploading: (progress: number) => `Uploading… ${progress}%`,
    creating: "Saving…",
    editPrompt: "Edit prompt",
    prompt: "Prompt",
    evalInstructions: "Instructions used for evaluation",
    evalInstructionsHint: (provider?: string | null) =>
      `Your ${provider || "provider"} assistant keeps its own prompt; this only changes how runs are judged.`,
    count: (length: number, max: number) =>
      `${length.toLocaleString()} / ${max.toLocaleString()}`,
    phoneNumber: "Phone number",
    phoneHint: "In international format, like +14155550100.",
    savePrompt: "Save",
    cancel: "Cancel",
    created: (label?: string | null) =>
      label
        ? `New version ${label} is being checked.`
        : "The new version is being checked.",
    errors: {
      version_not_runnable:
        "A changed agent can't run yet: preparing new combinations is turned off.",
      agent_unchanged: "Nothing changed.",
      agent_connected:
        "This agent is managed on the Agents page; change it there.",
      agent_change_unsupported: "This agent's source doesn't take that change.",
      archive_source_not_found: "The upload expired; upload the folder again.",
    },
    error: "Couldn't save the change. Try again in a moment.",
  },
  // The environment nudge for a version, the same one the chat card shows.
  nudge: {
    title: "This environment can be rebuilt with this version",
    files: (n: number) => `${n} file${n === 1 ? "" : "s"} changed`,
    variables: (n: number) => `${n} variable${n === 1 ? "" : "s"} changed`,
    prompt: "prompt changed",
    settings: "settings changed",
    skipped: "Update skipped",
  },
};
