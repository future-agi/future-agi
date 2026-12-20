const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

export const REVIEW_STATUS = {
  AWAITING: "awaiting_approval",
  APPROVED: "approved",
  DISCARDED: "discarded",
};

export const PARK_AFTER_MS = 15 * 60 * 1000;

export const MAX_RULE_LENGTH = 2000;
export const RULE_COUNTER_FROM = 1800;

export const SOURCE_LABEL = {
  agent_reading: "From the agent's reading",
  agent_code: "From the agent's code",
  agent_settings: "From the agent's settings",
  agent_prompt: "From the agent's prompt",
  your_change: "From your change",
};

export const AGENT_TOOL_SOURCES = new Set(["agent_code", "agent_settings"]);

export const sourceWords = (source) =>
  source ? source.charAt(0).toLowerCase() + source.slice(1) : "";

export const REVIEW_COPY = {
  title: "Review the design",
  summary: ({ tables, tools, rules, useCases, sourceSummary = null }) => {
    const state = sourceSummary?.state || null;
    const hasPolicy = Boolean(sourceSummary?.hasPolicy);
    const policyRules = sourceSummary?.policyRules || 0;
    const found = [];
    if (tables > 0) found.push(plural(tables, "record"));
    if (tools > 0) found.push(plural(tools, "tool"));

    if (state === "reading" && hasPolicy) {
      found.push(
        rules > 0
          ? `${plural(rules, "rule")} from the agent (policy rules pending)`
          : "policy rules pending",
      );
    } else if (state === "applying" && hasPolicy) {
      found.push(
        rules > 0
          ? `${plural(rules, "rule")} from the agent (updating policy rules)`
          : "updating policy rules",
      );
    } else if (state === "failed" && hasPolicy) {
      found.push(
        rules > 0
          ? `${plural(rules, "rule")} from the agent (policy rules not included)`
          : "policy rules not included",
      );
    } else if (state === "unavailable" && hasPolicy) {
      found.push(
        rules > 0
          ? `${plural(rules, "rule")} from the agent (policy rules unavailable)`
          : "policy rules unavailable",
      );
    } else if (state === "loading" && hasPolicy) {
      found.push(
        rules > 0
          ? `${plural(rules, "rule")} from the agent (loading policy rules)`
          : "loading policy rules",
      );
    } else if (state === "ready" && policyRules > 0) {
      if (rules > 0) found.push(`${plural(rules, "agent rule")}`);
      found.push(`${plural(policyRules, "policy rule")}`);
    } else if (state === "choices" && hasPolicy) {
      if (policyRules > 0) {
        if (rules > 0) found.push(`${plural(rules, "agent rule")}`);
        found.push(`${plural(policyRules, "policy rule")}`);
      } else {
        found.push(
          rules > 0
            ? `${plural(rules, "rule")} from the agent (policy rules pending review)`
            : "policy rules pending review",
        );
      }
    } else if (rules > 0) {
      found.push(plural(rules, "rule"));
    }

    if (useCases > 0) found.push(plural(useCases, "use case"));
    if (state === "reading" && !hasPolicy) found.push("reading sources");
    if (state === "applying" && !hasPolicy)
      found.push("applying source changes");
    if (state === "failed" && !hasPolicy)
      found.push("a source couldn't be read");
    if (state === "unavailable" && !hasPolicy)
      found.push("sources couldn't be loaded");

    let gate = "Nothing is built until you approve.";
    if (state === "reading") {
      gate = "Reading sources. Nothing is built until you approve.";
    } else if (state === "applying") {
      gate = "Applying source changes. Nothing is built until you approve.";
    } else if (state === "loading") {
      gate = "Loading source details. Nothing is built until you approve.";
    } else if (state === "failed") {
      gate = "Fix or remove the failed source to continue.";
    } else if (state === "unavailable") {
      gate = "The sources couldn't be loaded. Retry under Sources.";
    } else if (state === "choices") {
      gate = "Finish the choices under Sources before approving.";
    } else if (state === "adding") {
      gate = "The sources are being added before the build starts.";
    } else if (state === "cancelled") {
      gate = "Source review was cancelled.";
    } else if (state === "expired") {
      gate = "Source review expired. Prepare a new review to continue.";
    }
    return found.length ? `${found.join(" · ")}. ${gate}` : gate;
  },
  rulesPendingNote: "policy rules pending",
  rulesApplyingNote: "updating policy rules",
  rulesChoicesNote: "policy rules pending review",
  rulesFailedNote: "policy rules not included",
  rulesUnavailableNote: "policy rules unavailable",
  approve: "Approve and build",
  continue: "Continue",
  approved: "Approved. The build is running from this design.",
  discarded: "Discarded. Nothing is built from this design.",
  finishEditing: "Save or cancel the rule you're changing first.",
  emptyWorldTip:
    "There is nothing to build yet. Discard this design and create the environment again.",
  emptyWorld:
    "There's nothing to build yet. Discard this design, then create the environment again with a description of what the agent does and works with, for example “customers and their orders; it can look up an order and refund up to $200”.",
  agentChanged:
    "The agent changed after this design was made. Discard this design, then create the environment again from the agent to use the new version.",
  discard: "Discard",
  discardTitle: "Discard this design?",
  discardContent:
    "The environment is removed with it and nothing is built. You can create it again from My Environments.",
  discardConfirm: "Discard design",
  parked: (since) =>
    `Waiting on you since ${new Date(since).toLocaleTimeString(undefined, {
      hour: "numeric",
      minute: "2-digit",
    })}. Continue picks up the same design.`,
  chatBlocked: "The builder takes changes once you approve the design.",
  chatByState: {
    loading: "Loading the design review…",
    loadingSources:
      "Loading your sources. You can approve the design once they load.",
    loadError: "Couldn't load the design. Retry to continue.",
    readingSources:
      "Reading your sources. You can approve the design once they finish reading.",
    applyingSources:
      "Applying your changes to the sources. You can approve the design once this finishes.",
    addingSources:
      "Approved. The sources are being added before the build starts.",
    sourceFailed:
      "A source couldn't be read. Try again or remove it before approving the design.",
    sourcesUnavailable:
      "The sources couldn't be loaded. Retry under Sources before approving the design.",
    sourceChoices:
      "Finish the choices under Sources before approving the design.",
    parked:
      "This design is paused. Select Continue to resume reviewing it.",
    agentChanged:
      "The agent changed after this design was made. Discard this design and create the environment again.",
    emptyWorld:
      "There's nothing to build yet. Discard this design and create the environment again.",
    editingRule:
      "Save or cancel the rule you're changing before approving the design.",
    approved: "Approved. The build is running from this design.",
    discarded: "This design was discarded. Nothing is built from it.",
    sourceCancelled: "Source review was cancelled.",
    sourceExpired:
      "Source review expired. Discard this design or refresh to continue.",
    unavailable: "This design isn't open for approval right now.",
  },
  runBlocked: "Approve the design first",
  runBlockedByState: {
    loading: "Loading the design review",
    loadingSources: "Loading source details",
    loadError: "Couldn't load the design",
    readingSources: "Wait until the sources finish reading",
    applyingSources: "Wait until source changes finish applying",
    addingSources: "The sources are being added",
    sourceFailed: "Fix or remove the failed source first",
    sourcesUnavailable: "Retry loading the sources first",
    sourceChoices: "Finish reviewing sources first",
    parked: "Continue the paused design first",
    agentChanged: "Discard this design and create the environment again",
    emptyWorld: "There is nothing to build yet",
    editingRule: "Save or cancel the rule you're changing first",
    approved: "This environment is building",
    discarded: "This design was discarded",
    sourceCancelled: "Source review was cancelled",
    sourceExpired: "Source review expired",
    unavailable: "This design isn't open for approval",
  },
  headerLabels: {
    loading: "Loading design",
    loadingSources: "Loading sources",
    loadError: "Couldn't load",
    sourcesUnavailable: "Couldn't load sources",
    editingRule: "Editing design",
    cancelled: "Cancelled",
    unavailable: "Not ready",
  },
  sourceReviewChat: {
    reading: {
      empty:
        "Reading your sources. Once they finish reading, you can review and approve them beside this conversation.",
      frozen: "Wait for the sources to finish reading.",
    },
    applying: {
      empty:
        "Applying your changes to the sources. Once this finishes, you can review and approve them beside this conversation.",
      frozen: "Wait for source changes to finish applying.",
    },
    adding: {
      empty: "Adding your approved sources before starting the builder.",
      frozen: "Adding the approved sources…",
    },
    accepted: {
      empty: "Sources approved. Starting the build.",
      frozen: "Starting the build…",
    },
    loading: {
      empty: "Loading source details…",
      frozen: "Loading source details…",
    },
    cancelling: {
      empty: "Cancelling source review…",
      frozen: "Cancelling source review…",
    },
    failed: {
      empty:
        "A source couldn't be read. Check the reason beside this conversation before starting the builder.",
      frozen: "Fix or replace the failed source to continue.",
    },
    unavailable: {
      empty:
        "The sources couldn't be loaded. Retry beside this conversation to continue.",
      frozen: "Retry loading the sources to continue.",
    },
    needsRepair: {
      empty:
        "Finish the source review choices beside this conversation before starting the builder.",
      frozen: "Review and fix the sources to continue.",
    },
    ready: {
      empty:
        "The builder starts after source review. Review and approve your files beside this conversation.",
      frozen: "Approve the sources to start the builder.",
    },
    cancelled: {
      empty: "Source review was cancelled.",
      frozen: "Source review was cancelled.",
    },
    expired: {
      empty:
        "Source review expired. Prepare a new review to use these sources.",
      frozen: "Source review expired.",
    },
  },
  viewerLocked: "You don't have permission to change or approve this design.",
  loadError: "Couldn't load the design",
  brief: "Brief",
  briefSubtitle: "What the design is built from",
  briefRows: {
    description: "Description",
    sources: "Sources",
    channel: "Channel",
    agent: "Agent",
  },
  descriptionFallback: "Proposed from the agent's prompt, code and tools",
  sourcesValue: "The agent alone",
  sourcesWithFiles: (count) => `The agent and ${plural(count, "source")}`,
  channel: { chat: "Chat", voice: "Voice" },
  noAgent: "None yet. Connect one after you save",
  unsupported: "Can't be built here",
  unsupportedWhy: (reaches) =>
    reaches.length
      ? `It reaches ${reaches.join(", ")}, which the test world has no copy of.`
      : "It reaches a system the test world has no copy of.",
  leaveOut: "Leave out",
  leftOut: (tool) => `${tool} can't be built here, left out`,
  untestableRulesNotice: (count) =>
    count === 1
      ? "1 rule can't be tested automatically."
      : `${count} rules can't be tested automatically.`,
  untestableReasonFallback: "Cannot be tested automatically in this world.",
  recordsAndTools: "Records and tools",
  recordsAndToolsCount: (tables, tools) =>
    `${plural(tables, "table")} · ${plural(tools, "tool")}`,
  records: "Records",
  tools: "Tools",
  rules: "Rules",
  people: "People",
  useCases: "Use cases",
  writtenAfterApproval: (scenarios, useCases) =>
    `${plural(scenarios, "scenario")} ${scenarios === 1 ? "is" : "are"} written after you approve${
      scenarios === useCases
        ? ", one per use case"
        : useCases === 1
          ? ", all for this one use case"
          : ", spread across these use cases"
    }.`,
  columns: (columns) => plural(columns.length, "column"),
  noTable: "No table",
  none: "None",
  tableHeader: {
    table: "Table",
    columns: "Columns",
    changedBy: "Changed by",
    readBy: "Read by",
  },
  noTableWhy: {
    in_process: "runs inside the agent",
    simulated: "touches no table",
    unsupported: "can't be built here",
    unknown: "where it runs is not known",
  },
  caller: "Caller",
  callerRole: "the person the agent serves",
  proposedForScenarios: "Proposed for the scenarios",
  noScenarios: "Written once it knows what the agent does",
  edit: "Edit",
  remove: "Remove",
  removeNamed: (name) => `Remove ${name}`,
  editNamed: (name) => `Edit ${name}`,
  ruleN: (n) => `rule ${n}`,
  save: "Save",
  cancel: "Cancel",
  ruleLabel: "Rule",
  ruleEmpty: "The rule needs some text",
  ruleTooLong: `A rule can be at most ${MAX_RULE_LENGTH} characters`,
  ruleLength: (count) => `${count} of ${MAX_RULE_LENGTH} characters`,
  keepOneUseCase: "A design needs at least one use case",
  agentStillCalls:
    "Your agent still calls it, so the world won't answer and those calls fail. Keep it unless you're testing that.",
  undo: "Undo",
  undoNamed: (label) => `Undo removing ${label}`,
  removed: "Removed",
  removeTitle: (name) => `Remove ${name}?`,
  removeAffectedTools: (count) =>
    `${plural(count, "tool")} ${count === 1 ? "depends" : "depend"} on it`,
  removeAffectedRules: (count) =>
    `${plural(count, "rule")} ${count === 1 ? "names" : "name"} it`,
  removeAffectedUseCases: (count) =>
    `${plural(count, "use case")} ${count === 1 ? "needs" : "need"} it`,
  removeImpactFootnote:
    "The scenarios that use these won't work well once it's removed.",
  removeContent: ({ tools, rules, use_cases: useCases = [] }) =>
    [
      tools.length
        ? `${tools.map((tool) => `${tool.name} ${tool.reason}`).join("; ")}.`
        : "",
      rules.length
        ? `${plural(rules.length, "rule")} ${rules.length === 1 ? "names" : "name"} it.`
        : "",
      useCases.length
        ? `${plural(useCases.length, "use case")} ${useCases.length === 1 ? "needs" : "need"} it.`
        : "",
      "The scenarios that use these won't work well once it's removed.",
    ]
      .filter(Boolean)
      .join(" "),
  removeAnyway: "Remove anyway",
  approvedAddingSources:
    "Approved. The sources are being added, then the build starts.",
  sources: {
    label: "Sources",
    reading: "Reading",
    applying: "Applying",
    read: "Read",
    needsReview: "Needs review",
    notRead: "Not read",
    unavailable: "Unavailable",
    cancelled: "Cancelled",
    expired: "Expired",
    failed: "Couldn't read",
    adding: "Adding",
    added: "Added",
    remove: "Remove",
    removeNamed: (name) => `Remove ${name}`,
    tryAgain: "Try again",
    removeTitle: (name) => `Remove ${name}?`,
    removeContent:
      "It is left out of this build and the other sources are read again.",
    removeConfirm: "Remove source",
    kind: {
      document: "File",
      knowledge_base: "Knowledge Base",
      knowledge_base_file: "Knowledge Base file",
    },
    purpose: {
      policy: "Policy",
      reference: "Reference",
      seed_records: "Records",
    },
  },
  approveBlocked: {
    loadingSources: "Loading source details…",
    readingSources: "Wait until the sources are read.",
    applyingSources: "Applying your changes to the sources.",
    sourcesUnavailable: "The sources couldn't be loaded. Retry under Sources.",
    sourceFailed: "A source couldn't be read. Try again, or remove it.",
    sourceChoices: "Finish the choices under Sources first.",
    addingSources: "The sources are being added.",
    sourceCancelled: "Source review was cancelled.",
    sourceExpired: "Source review expired.",
  },
};

export const BUILD_COPY = {
  line: (name, phase, step) =>
    [
      name ? `Building environment ${name}` : "Building environment",
      phase,
      step !== phase && step,
    ]
      .filter(Boolean)
      .join(" · "),
  stoppingLine: (name, phase, step) =>
    [
      name ? `Stopping the build of ${name}` : "Stopping the build",
      phase,
      step !== phase && step,
    ]
      .filter(Boolean)
      .join(" · "),
  stoppingAfter: "Stopping takes a moment",
  heldLine: (label) =>
    `Waiting for ${label || "the agent version"}'s check before the build starts`,
  heldAfter: "Nothing is built if the check fails",
  count: (no, total) => ` · ${no} of ${total}`,
  brief: (text) => `Requested environment: ${text}`,
  briefMore: "Show more",
  briefLess: "Show less",
  after: (elapsed) => `Runs start once it's ready · ${elapsed} so far`,
  afterNoClock: "Runs start once it's ready",
  // A manual Run it again also counts up the attempt, so this doesn't say "retrying".
  retrying: (attempt) => `Runs start once it's ready · Attempt ${attempt}`,
  retryAfter: (attempt, elapsed) =>
    `Runs start once it's ready · Attempt ${attempt} · ${elapsed} on this attempt`,
};

export const elapsedWords = (ms) => {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(seconds / 60);
  return minutes ? `${minutes}m ${seconds % 60}s` : `${seconds}s`;
};

// A small outlined action on a review row (Undo, Leave out).
export const undoActionSx = {
  height: 24,
  px: 1,
  minWidth: 0,
  typography: "s3",
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};
