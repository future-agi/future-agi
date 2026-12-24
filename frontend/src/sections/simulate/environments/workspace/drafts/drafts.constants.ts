// Unsaved changes (drafts) to the environment and its scenarios, made live
// together by one Save. Counts and names only.
const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
export const DRAFTS_COPY = {
  title: "Unsaved changes",
  pieces: { environment: "environment", suite: "scenarios" },
  environmentChanges: (n: number) => plural(n, "change"),
  suiteChanges: ({ added = 0, removed = 0, changed = 0 } = {}) =>
    `${added} added, ${removed} removed, ${changed} changed`,
  lastEdited: (name: string | null | undefined, when: string) =>
    name ? `last edited by ${name}, ${when}` : `last edited ${when}`,
  discard: "Discard",
  discarding: "Discarding…",
  discardTitle: "Discard unsaved changes?",
  discardBody:
    "The unsaved changes are removed. The saved versions stay as they are.",
  stale: (piece: string, from?: string | null, now?: string | null) =>
    `These unsaved changes started from ${piece} ${from || "an earlier version"}; it is now ${now || "a newer version"}. Discard them, or ask chat to make them again on the current version.`,
  busy: "Chat is working; save when it finishes",
  refreshingGeneratedScenarios: "Refreshing the generated scenarios…",
  saveError: "Couldn't save the changes. Try again in a moment.",
  decideError: "Couldn't record your decisions. Try again.",
  decideNetworkError:
    "Couldn't reach the server, so your decisions may not have been recorded. Try again.",
  validateError: "Couldn't start validating. Try again in a moment.",
  validation: {
    validating: "Validating the changes. Save opens when it's done.",
    retry: "Validation did not start. Try again",
    superseded: "The environment changed while validating. Validate again",
    // The scenarios to change, else why the pair itself failed.
    failed: (n: number, reason?: string | null) => {
      if (n > 0)
        return `Validation failed. ${plural(n, "scenario")} need${n === 1 ? "s" : ""} a change`;
      return reason
        ? `Validation failed: ${reason}`
        : "Validation failed. Validate again";
    },
    check_unavailable:
      "The check is unavailable on our side, so this saves without a check. Re-check the pairing once it is back.",
    unavailable: "Validation isn't available right now. Try again later",
    outdated: "The changes moved since they were validated. Validate again",
  },
  discardError: "Couldn't discard the changes. Try again in a moment.",
  errors: {
    draft_changed:
      "Someone changed these edits a moment ago; review them and save again",
    draft_busy:
      "These changes are being edited right now. Try again in a moment.",
    review_stale:
      "The changes moved since you reviewed them. Review them again.",
    chat_working:
      "Chat is still saving its last changes; try again in a moment",
    rebuild_running: "An update is running; try again when it finishes",
    fix_waiting:
      "The builder is waiting on your answer in the chat. Answer it, then save.",
    environment_busy:
      "The environment is being built or updated; try again when it finishes",
    draft_not_found: "These changes were already saved or discarded.",
    source_generation_in_progress:
      "Save becomes available when source scenario generation finishes.",
    source_generation_not_ready:
      "Prepare the sources again or discard the draft before saving.",
    idempotency_key_reused:
      "These changes moved while saving; press Save again.",
    validation_required: "Validate these reviewed changes, then save them.",
    validation_running:
      "Scenarios are being validated. Save again when it finishes.",
    scenario_index_mismatch:
      "A scenario's entry in the suite list doesn't match the scenario itself. Ask chat to fix that scenario, then save again.",
    change_depends_on_rejected:
      "An accepted change needs one that was rejected. Accept both or reject both, then save again.",
  },
  // The Scenarios tab and the run dialog.
  unsaved: "Unsaved",
  saveToRun: "Save to run",
  saveToRunSelected: "Save the unsaved changes to run these scenarios",
  addedToDraft: "Added to unsaved changes",
  notInRun:
    "Unsaved changes aren't part of this run. Save them first to include them.",
};

// The review of unsaved changes, before they become a version.
const SAVE_KIND: Record<string, string> = {
  spec: "Environment spec edit",
  environment: "Environment edit",
  scenarios: "Scenario edit",
};
const SAVE_TARGET: Record<string, string> = {
  environment: "environment",
  suite: "scenarios",
};
const scenarioWord = (n: number) => `${n} scenario${n === 1 ? "" : "s"}`;
const affectedWord = (n: number) =>
  `${n} affected scenario${n === 1 ? "" : "s"}`;
export const REVIEW_COPY = {
  title: "Review changes",
  // `named` is the version's number and name; its number alone is enough the second time.
  subtitle: (
    n: number,
    piece: string,
    named?: string | null,
    label?: string | null,
  ) =>
    `${n} edit${n === 1 ? "" : "s"} since ${named ? `${SAVE_TARGET[piece]} ${named}` : "the saved version"}. Untick any you don't want. Runs use ${label || "the saved version"} until you save.`,
  emptyTitle: "Nothing waiting",
  emptyBody: "Every edit is saved.",
  loadError: "Couldn't load the changes",
  loadErrorBody: "Your edits are still there. Try again in a moment.",
  refreshError:
    "Couldn't refresh the changes. What's shown may be out of date.",
  retry: "Try again",
  announced: {
    accepted: (summary: string) => `Accepted: ${summary}`,
    rejected: (summary: string) => `Rejected: ${summary}`,
    restored: (summary: string) => `Restored: ${summary}`,
    undecided: (summary: string) => `Undecided: ${summary}`,
    bulk: (decision: string, n: number) =>
      `${decision === "accepted" ? "Accepted" : "Rejected"} ${n} change${n === 1 ? "" : "s"}`,
  },
  allAccepted: "Accepted all remaining changes",
  groupTitle: (label: string, n: number) => `${label} · ${n}`,
  noSource: "Source not recorded",
  fromChat: "From the builder chat",
  fromFile: (name?: string | null) => `From ${name || "an imported file"}`,
  fileRow: (row: number | string) => `row ${row}`,
  byHand: "By hand",
  fromUpdate: "From an agent update",
  openInChat: "Open in chat",
  openFile: (name: string) => `Open ${name}`,
  open: "Open",
  accept: "Accept",
  reject: "Reject",
  accepted: "Accepted",
  rejected: "Rejected",
  change: "Reject instead",
  validateFirst: "Checks the changes before you save.",
  restore: "Restore",
  rejectBlocked: (title: string) =>
    `"${title}" needs this. Reject that one first.`,
  restoreBlocked: (title: string) =>
    `This needs "${title}", which is rejected. Restore that one first.`,
  acceptAll: "Accept all",
  acceptRemaining: "Accept all remaining",
  accepting: "Accepting…",
  pending: "Pending",
  includedLine: (included: number, total: number) =>
    `${included} of ${total} included`,
  // The control that shows where a change stands and opens its menu.
  decisionLabel: (state: string, summary?: string | null) =>
    summary
      ? `${state}: ${summary}. Change decision`
      : `${state}. Change decision`,
  includeChange: (summary: string) => `Include ${summary}`,
  includeGroup: (label: string) => `Include all ${label}`,
  moreActions: "More actions",
  discardAllMenu: "Discard all changes…",
  heldInGroup: (n: number, decision: string) =>
    decision === "rejected"
      ? `${n} stay${n === 1 ? "s" : ""} in: another change needs ${n === 1 ? "it" : "them"}.`
      : `${n} stay${n === 1 ? "s" : ""} out: ${n === 1 ? "it needs" : "they need"} a change that is rejected.`,
  progress: ({
    total,
    accepted,
    rejected,
    undecided,
  }: Record<"total" | "accepted" | "rejected" | "undecided", number>) =>
    [
      `${total - undecided} of ${total} decided`,
      accepted && `${accepted} accepted`,
      rejected && `${rejected} rejected`,
      rejected && "restore any until you save",
    ]
      .filter(Boolean)
      .join(" · "),
  saveWaiting: (n: number) =>
    `Accept or reject the ${n} change${n === 1 ? "" : "s"} still waiting first.`,
  saveAllRejected: "Every change is rejected. Discard all puts the world back.",
  reviewAndSave: "Review and save",
  showChange: "Show the change",
  hideChange: "Hide the change",
  andMore: (n: number) => `and ${n} more`,
  rechecked: (n: number) => `Re-tests ${scenarioWord(n)}.`,
  showWhich: "Show which",
  hide: "Hide",
  // A plain save names the version only if asked; a validated one needs a name.
  nameLabel: (optional?: boolean) =>
    optional ? "Name this version (optional)" : "Name this version",
  nameNeeded: "Name the version to save it.",
  scenariosValidating:
    "Scenarios are being validated. Save waits until it finishes.",
  nameTooLong: (max: number) => `Use ${max} characters or fewer.`,
  namePlaceholder: "For example: Refund window from the 2026 policy",
  discardAll: "Discard all",
  discardTitle: (n: number) => `Discard ${n} edit${n === 1 ? "" : "s"}?`,
  discardBody: (piece: string, label?: string | null) => {
    const saved = label
      ? `${SAVE_TARGET[piece]} ${label}`
      : "the saved version";
    return piece === "suite"
      ? `The scenarios go back to ${saved} as they were saved. This can't be undone.`
      : `The world goes back to ${saved} as it was saved. This can't be undone.`;
  },
  discard: "Discard",
  saveLine: ({ kind, rechecked }: { kind: string; rechecked: number }) =>
    `${SAVE_KIND[kind]} → new version · ${scenarioWord(rechecked)} rechecked`,
  runsKept: (label: string) => `Runs on ${label} stay on ${label}.`,
  // The hand edits waiting in the environment draft, each undone on its own.
  handEdits: {
    title: "Edits by hand",
    madeBy: (name?: string | null, when?: string | null) =>
      [name, when].filter(Boolean).join(" · "),
    undo: "Undo",
    undoNamed: (summary: string) => `Undo ${summary}`,
    undoFailed: "Couldn't undo this edit. Try again in a moment.",
  },
  save: "Save version",
  validate: "Validate",
  validateCount: (n: number) => `Validate ${n} change${n === 1 ? "" : "s"}`,
  validating: "Validating…",
  saved: "Saved as a new version.",
  notActive: (n: number) =>
    `${n} scenario${n === 1 ? "" : "s"} won't run yet. Their reasons are on the Scenarios tab.`,
  dismissed: (detail: string) => `Dismissed: ${detail}`,
  failed: "Couldn't apply",
  failedMeta: ({
    source_id: id,
    source_name: source = id,
    scenarios,
  }: {
    source_id?: string;
    source_name?: string;
    scenarios?: string[];
  }) => {
    let held = "no scenario depends on it";
    if (scenarios?.length) {
      const more =
        scenarios.length > 3 ? ` and ${scenarios.length - 3} more` : "";
      held = `holds up ${scenarios.slice(0, 3).join(", ")}${more}`;
    }
    return [
      source && `From ${source}`,
      held,
      "the rest of the draft saves without it",
    ]
      .filter(Boolean)
      .join(" · ");
  },
  fix: "Fix",
  fixIn: (name: string) => `Fix in ${name}`,
  fixes: { supply: "Supply the records", attach: "Attach a file" },
  dismiss: "Dismiss",
  viewIn: (name: string) => `View in ${name}`,
  undo: "Undo",
  dismissedCount: (n: number) => `${n} dismissed`,
  show: "Show",
  bringBack: "Bring back",
  rejectedEdits: (n: number) => `${n} rejected edit${n === 1 ? "" : "s"}`,
  checkFirst: (n: number) => `Check the ${affectedWord(n)} before you save`,
  checking: (n: number) => `Checking ${affectedWord(n)}…`,
  checked: (n: number) => `${affectedWord(n)} checked, all pass`,
  runChecks: "Run checks",
  runChecksFirst: "Run the affected scenario checks first.",
  comparability: ({ rechecked, exact }: { rechecked: number; exact: number }) =>
    `${scenarioWord(rechecked)} pair with past runs as Rechecked if their gates pass, outdated if not; ${exact} compare exactly. Agent, scenario set and evals don't move.`,
  unsavedEdits: (n: number) => `${n} unsaved edit${n === 1 ? "" : "s"}`,
  unsavedEditsUncounted: "Unsaved edits",
  couldntApply: (n: number) =>
    `${n} change${n === 1 ? "" : "s"} couldn't apply`,
  sampleSaved: "Sample data: nothing was saved.",
  sampleDiscarded: "Sample data: nothing was discarded.",
};
