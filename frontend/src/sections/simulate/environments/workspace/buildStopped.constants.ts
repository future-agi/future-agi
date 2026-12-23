export const SUPPORTED_AGENTS_DOCS_HREF =
  "https://docs.futureagi.com/docs/environments/reference/supported-agents";
export const TOOL_SHAPES_DOCS_HREF = `${SUPPORTED_AGENTS_DOCS_HREF}#tool-shapes`;

export const HELD_END_COPY = {
  canceled:
    "Stopped before it started, while the agent version was being checked",
  failed: "Never started: the agent version failed its check",
};

export const FAILURE_ATTRIBUTION_COPY = {
  badge: "Build stopped",
  needsInputBadge: "Needs input",
  agentCodeBadge: "Issue in your agent code",
  agentConfigBadge: "Configuration issue",
  titles: {
    outside_scope: "This agent isn't supported yet",
    user_actionable: "Your repo needs a change",
    platform_internal: "Something went wrong on our side",
    canceled: "Build stopped",
  },
  fallbacks: {
    outside_scope:
      "This agent isn't supported yet. Changing the repo won't fix this today.",
    user_actionable:
      "Your repo needs a change before we can build this environment.",
    platform_internal:
      "Something went wrong on our side. Retrying usually works.",
    canceled: "You stopped the build before it finished.",
  },
  whatWeSupport: "What we support",
  whatWeSupportHref: SUPPORTED_AGENTS_DOCS_HREF,
  toolShapes: "Supported tool shapes",
  toolShapesHref: TOOL_SHAPES_DOCS_HREF,
  // A Clone & rewire repo with more than one HTTP service. A resume reuses the same settings,
  // so the fix is a new build with the field set.
  capabilityHint: {
    before: "Start a new build with ",
    field: "Public HTTP capability",
    after: " set to the one that serves your tools.",
  },
  newBuild: "New build",
  answerQuestion: "Answer question",
  copyRef: "Copy reference",
  copiedRef: "Copied",
  sentence: {
    needsInput:
      "The build paused because required inputs are missing. Earlier steps are saved.",
    agentCode:
      "Your agent code ran into an error during the build. Fix the issue in your code and rebuild.",
    agentConfig:
      "Your agent configuration needs to be updated before the build can finish.",
    worldCheck:
      "A tool didn't answer truthfully, so the world wasn't finished.",
    toolUntruthful: (tool: string) =>
      `${tool} didn't answer truthfully, so the world wasn't finished.`,
    toolNotBound:
      "We couldn't connect your agent's tools to the test world. Change the unbindable tools to a shape the world can bind, then build again.",
    world: "The world couldn't be written for every use case.",
    scenarios: "Some use cases got no scenario that passed all three checks.",
    checks: "Couldn't reach your agent.",
    agent: "Couldn't read the agent.",
    checksOther: "The release checks didn't finish.",
    ours: "An issue occurred while building. Nothing you set up was lost.",
    canceled: "You stopped the build before it finished.",
  },
  checkConnection: "Check the connection",
  newerVersion: {
    available: (label: string) =>
      `A newer agent version (${label}) is available`,
    tryOn: (label: string) => `Try again on ${label}`,
    checking: (label: string) => `Checking ${label}`,
    checkingTip: (label: string) =>
      `Reading ${label} to see what the build can keep. This takes a minute.`,
    keepTip: (steps: string) =>
      `Keeps your approved design and runs ${steps} again.`,
    startOverNote: "Its tools or rules changed, so the build starts over.",
    confirmTitle: (label: string) => `Try again on ${label}?`,
    confirmContent: (steps: string, redesign: boolean) =>
      `These steps run again: ${steps}.${
        redesign
          ? " The new design waits for your approval before the world is written."
          : ""
      }`,
    confirm: "Try again",
    failed: "Couldn't start the build again. Try again in a moment.",
    unnamed: "the newer version",
    steps: {
      reading: "reading the agent",
      design: "the design",
      world: "the world",
      scenarios: "the scenarios",
      validation: "validation",
      checks: "the release checks",
    },
  },
  startOver: "Start over from step 1",
  retry: {
    default: "Try again",
    start: (readsAgent: boolean) =>
      readsAgent ? "Try again from the start" : "Try again from the world",
    world: "Resume from world",
    scenarios: "Resume from scenarios",
    validation: "Resume from validation",
    checks: "Try again from the checks",
  },
  retryTip: {
    start: (readsAgent: boolean) =>
      readsAgent
        ? "Reads the agent and builds again."
        : "Builds again from your approved design.",
    world: "The agent contract is kept; resumes directly at world generation.",
    scenarios:
      "The agent contract and world are kept; resumes directly at scenario generation.",
    validation:
      "Reading, world, and scenarios are kept; resumes directly at validation.",
    checks:
      "The world and scenarios are kept; the build starts again at the release checks.",
  },
  missingInput: {
    submitLabel: (stage?: string | null) => {
      if (stage === "world") return "Validate & resume from world";
      if (stage === "scenarios") return "Validate & resume from scenarios";
      if (stage === "validation") return "Validate & resume from validation";
      if (stage === "checks") return "Validate & resume from checks";
      return "Validate & continue build";
    },
    submitting: "Validating inputs…",
    secretHint:
      "Stored encrypted in a new agent version. Values are never saved in build logs.",
    uploadFile: "Upload credential file",
    replaceFile: "Replace file",
    uploadedFile: (name: string) => `Uploaded ${name}`,
    uploadFailed:
      "Couldn't upload the credential file. Check the file and try again.",
    validationFailed:
      "Please fix the highlighted fields before resuming the build.",
    requestFailed: "Couldn't resume the build. Try again.",
    resumedToast: (
      stage?: string | null,
      versionNumber?: number | string | null,
    ) => {
      const stagePart =
        stage && stage !== "start"
          ? `Resuming from ${stage}`
          : "Continuing build";
      return versionNumber
        ? `Inputs validated · Created agent version v${versionNumber} · ${stagePart}.`
        : `Inputs validated · ${stagePart}.`;
    },
  },
  codeIssueHeading: "Error from your agent",
  logTitle: (step: string, no: number, total: number) =>
    `Build log · ${step} (step ${no} of ${total})`,
  canceledLog: "Stopped by you.",
  showDetails: "Show details",
  hideDetails: "Hide details",
  retryFailed: "Couldn't start the build again. Try again.",
};

// Backwards-compatible alias for existing callers and tests.
export const BUILD_STOPPED_COPY = FAILURE_ATTRIBUTION_COPY;

export const STOPPED_NOTE_COPY = {
  text: (step: string) => `Not written. The build stopped at ${step}.`,
  neverStarted: "Not written. The build never started.",
  tip: (reason: string) =>
    `${reason} The strip at the top says what to do next.`,
  why: "Why it stopped",
};
