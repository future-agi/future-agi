// Synthetic normalized fixtures; the base builders and K1 examples are from RECOVERY-CONTRACT §A.
const epoch = Date.UTC(2026, 10, 27, 14, 32, 15);
const t = "27 Nov 2026, 14:32:15 UTC";
const admin = {
  canEdit: true,
  canOpenUpdates: false,
  role: "admin",
  workspaceName: "Example Lab",
};
const member = { ...admin, canEdit: false, role: "member" };
const updater = { ...admin, canOpenUpdates: true };
const list = { workspaceId: "ws_example", kind: "list", recordId: null };
const issue = { issuedAt: 100, sequence: 1 };
const slot = (kind, family = null) => ({ kind, family });
const wire = (patch = {}) => ({
  operation: "list",
  origin: "http",
  status: 200,
  marker: null,
  reason: slot("absent"),
  message: slot("absent"),
  reasonAuthority: null,
  reasonFamily: null,
  diagnostic: null,
  record: null,
  settingsDenial: null,
  create: null,
  failure: null,
  ...patch,
});
const emptyCaps = {
  createRefusal: null,
  sizes: [],
  templates: [],
  defaultSizeId: null,
  defaultTemplateId: null,
};
const noCandidates = { ordinaryFormUsable: false, pairs: [], repairs: [] };
const answer = (identity, patch = {}) => ({
  scope: list,
  generation: 1,
  issue,
  source: "read",
  primaryComponent: "list",
  checkedAt: epoch,
  identity,
  wire: wire(),
  caps: null,
  offer: null,
  candidates: noCandidates,
  cap: { visibleActiveCount: null, maxActiveSandboxes: null },
  ...patch,
});
const evidence = (current, patch = {}) => ({
  scope: current?.scope ?? list,
  generation: 1,
  component: "list",
  surface: "list",
  current,
  held: null,
  check: null,
  interactions: {
    checking: false,
    hasStartedManualCheck: Boolean(patch.check),
    openedSetup: false,
    bodyVisible: true,
    workspaceAdminDefined: false,
    returnCheck: false,
  },
  ...patch,
});
const marker = (field, full = false) => ({
  field,
  code: "sandboxes_unavailable",
  full,
  templateBlock: null,
  findings: [],
});
const offCaps = { ...emptyCaps, createRefusal: marker("deployment", true) };
const c1 = answer("host", {
  caps: offCaps,
  wire: wire({
    marker: "deployment-off",
    reasonAuthority: "stock-or-absent",
  }),
});
const upgrade = answer("upgrade", {
  caps: offCaps,
  wire: wire({
    marker: "deployment-off",
    reason: slot("canonical", "upgrade"),
    reasonAuthority: "reason",
    reasonFamily: "upgrade",
  }),
});
const c3 = answer("service", {
  wire: wire({
    status: 503,
    marker: "deployment-off",
    reasonAuthority: "stock-or-absent",
    diagnostic: { status: 503, version: null, redactedMessage: false },
  }),
});
const neutral = answer("neutral", {
  caps: offCaps,
  wire: wire({
    marker: "deployment-off",
    reason: slot("nonstock"),
    reasonAuthority: "unresolved",
  }),
});
const large = {
  id: "large",
  label: "Large",
  available: false,
  refusedBy: "host",
  minimumSizeId: null,
  findings: [
    {
      kind: "host",
      itemId: "large",
      required: [{ value: 4, unit: "GB" }],
      observed: [{ value: 3.8, unit: "GB" }],
    },
  ],
};
const small = {
  id: "small",
  label: "Small",
  available: true,
  refusedBy: null,
  minimumSizeId: null,
  findings: [],
};
const base = {
  id: "base",
  label: "Base",
  available: true,
  refusedBy: null,
  minimumSizeId: "small",
  findings: [],
};
const pair = {
  sizeId: "small",
  templateId: "base",
  formValid: true,
  fit: "verified",
};
const repair = {
  pair,
  netChange: true,
  save: "verified",
  badDefault: false,
  requiresEditEvidence: true,
};
const mixedOffer = {
  offeredIds: { size: ["small", "large"], template: ["base"] },
  storedCount: { size: 2, template: 1 },
  requiresEdit: true,
};
const c4 = answer("full-size", {
  wire: wire({ marker: "other-create-refusal" }),
  caps: {
    ...emptyCaps,
    sizes: [{ ...small, available: false, refusedBy: "workspace" }, large],
    templates: [base],
    createRefusal: marker("size", true),
  },
  offer: {
    ...mixedOffer,
    offeredIds: { ...mixedOffer.offeredIds, size: ["large"] },
    storedCount: { ...mixedOffer.storedCount, size: 1 },
  },
  candidates: {
    ...noCandidates,
    repairs: [
      {
        ...repair,
        kind: "offer-size",
        excludedIds: { size: ["small"], template: [] },
        removeIds: [],
      },
    ],
  },
});
const c5 = answer("partial-size", {
  caps: {
    ...emptyCaps,
    sizes: [
      small,
      {
        ...large,
        findings: [
          {
            kind: "host",
            itemId: "large",
            required: [],
            observed: [],
          },
        ],
      },
    ],
    templates: [base],
    defaultSizeId: "small",
    defaultTemplateId: "base",
  },
  offer: mixedOffer,
  cap: { visibleActiveCount: 0, maxActiveSandboxes: 1 },
  candidates: {
    ordinaryFormUsable: true,
    pairs: [pair],
    repairs: [
      {
        ...repair,
        kind: "cleanup-size",
        excludedIds: { size: [], template: [] },
        removeIds: ["large"],
      },
    ],
  },
});
const check = (component, kind, answerIdentity, patch = {}) => ({
  component,
  kind,
  answerIdentity,
  issue: { issuedAt: 101, sequence: 2 },
  completedAt: epoch,
  previousIdentity: answerIdentity,
  sameSecondOrdinal: 1,
  failure: null,
  ...patch,
});
const readReady = (kind) =>
  answer(`ready-${kind}`, {
    scope: {
      ...list,
      kind,
      recordId: kind === "record" ? "sbx_example" : null,
    },
    primaryComponent: kind,
    issue: { issuedAt: 101, sequence: 2 },
    wire: wire({
      operation: kind,
      record: kind === "record" ? "opened" : null,
    }),
    caps: kind === "record" ? null : c5.caps,
    ...(kind === "list" && {
      cap: { visibleActiveCount: 0, maxActiveSandboxes: null },
    }),
    candidates: {
      ...noCandidates,
      ordinaryFormUsable: kind === "list",
      pairs: kind === "list" ? [pair] : [],
    },
  });

const act = (id, label, target = null) => ({ id, label, target });
const again = act("check-again", "Check again");
const guide = act("open-setup-guide", "Open setup guide", "setup-guide");
const updates = act("open-updates", "Open Updates", "updates");
const settings = act("open-settings", "Open Sandbox settings", "sizes");
const depCopy = act("copy-request", "Copy request for your deployment admin");
const workCopy = act("copy-request", "Copy request for your workspace admin");
const details = act("copy-details", "Copy details for your deployment admin");
const signIn = act("sign-in", "Sign in", "sign-in");
const blankRequest = {
  recipient: null,
  label: null,
  text: null,
  toast: null,
  diagnosticRows: [],
  visibleStatus: null,
};
const blankCheck = (component) => ({
  component,
  outcome: null,
  lines: [],
  secondary: null,
});
const blank = (component = "list") => ({
  cause: null,
  title: null,
  body: [],
  actor: null,
  change: null,
  destination: null,
  primary: null,
  secondary: [],
  request: blankRequest,
  check: blankCheck(component),
  canCreateNow: false,
  createReason: null,
  settingsSubtitle: null,
});
const handoff = (action, recipient, text) => ({
  ...blankRequest,
  recipient,
  label: action.label,
  text,
  toast: `Request copied. Paste it to ${recipient}.`,
});
const deploy = "your deployment admin";
const workspace = "your workspace admin";
const depLine = (change) =>
  `Ask your deployment admin (the person who runs Future AGI for your organization) to ${change}.`;
const memLine = (change) =>
  `Send the copied request to your workspace admin (an Owner or Admin of Example Lab) so they can ask the person who runs Future AGI for your organization to ${change}.`;
const editLine = (change) =>
  `As a workspace admin (an Owner or Admin of Example Lab), you can ${change}.`;
const depDraft = (sentence, change) =>
  `Workspace: Example Lab\n${sentence}\nPlease ${change}.\nChecked at: ${t}`;
const memDraft = (sentence, change) =>
  `Workspace: Example Lab\n${sentence}\nPlease pass this to the deployment admin and ask them to ${change}.\nChecked at: ${t}`;
const editDraft = (sentence, change, extra) =>
  `Workspace: Example Lab\n${sentence}\n${extra}In Sandbox settings, please ${change}.\nChecked at: ${t}`;
const hostSentence = "No sandbox host is connected.";
const hostChange = "connect a sandbox host to this deployment";
const unavailableSubtitle =
  "Settings appear here when Sandboxes are available again.";
const unavailableReason = "Can't create sandboxes: Sandboxes are unavailable.";
const deployModel = (
  cause,
  title,
  sentence,
  change,
  createReason,
  settingsSubtitle,
) => ({
  ...blank(),
  cause,
  title,
  body: [sentence, depLine(change)],
  actor: "deployment-admin",
  change,
  destination: "deployment",
  primary: depCopy,
  secondary: [again],
  request: handoff(depCopy, deploy, depDraft(sentence, change)),
  createReason,
  settingsSubtitle,
});
const hostAdmin = {
  ...deployModel(
    "HOST",
    "Sandboxes are off on this deployment",
    hostSentence,
    hostChange,
    "Can't create sandboxes: no sandbox host is connected.",
    "Sizes, network and limits appear here once a sandbox host is connected.",
  ),
  secondary: [guide, again],
};
const hostMember = {
  ...hostAdmin,
  body: [hostSentence, memLine(hostChange)],
  primary: workCopy,
  secondary: [again],
  request: handoff(workCopy, workspace, memDraft(hostSentence, hostChange)),
};
const reasonAdmin = deployModel(
  "REASON",
  "Sandboxes are unavailable on this deployment",
  "Sandboxes are paused during an upgrade.",
  "confirm when the upgrade is complete",
  "Can't create sandboxes: an upgrade is in progress.",
  unavailableSubtitle,
);
const serviceSentence =
  "We don't know what's preventing Sandboxes from opening.";
const serviceChange = "check Sandboxes and restore access";
const visibleStatus = { label: "Status", value: "503 — unavailable" };
const diagnosticRows = [
  { label: "Workspace", value: "Example Lab" },
  { label: "What was checked", value: "Sandboxes availability" },
  { label: "Finding", value: serviceSentence },
  visibleStatus,
  { label: "Version", value: "Not reported by the server" },
  {
    label: "Possible explanation",
    value:
      "This deployment may be running an older version. This check did not confirm that.",
  },
  { label: "Checked at", value: t },
  {
    label: "Requested change",
    value: "Please check Sandboxes and restore access.",
  },
];
const serviceUpdater = {
  ...deployModel(
    "SERVICE",
    "Sandboxes are unavailable",
    serviceSentence,
    serviceChange,
    unavailableReason,
    unavailableSubtitle,
  ),
  primary: details,
  secondary: [updates, again],
  request: {
    ...handoff(
      details,
      deploy,
      diagnosticRows.map(({ label, value }) => `${label}: ${value}`).join("\n"),
    ),
    diagnosticRows,
    visibleStatus,
  },
};
const editModel = (
  cause,
  title,
  sentence,
  change,
  extra,
  createReason,
  settingsSubtitle,
) => ({
  ...blank(),
  cause,
  title,
  body: [sentence, editLine(change)],
  actor: "workspace-admin",
  change,
  destination: "sizes",
  primary: settings,
  secondary: [workCopy, again],
  request: handoff(workCopy, workspace, editDraft(sentence, change, extra)),
  canCreateNow: createReason === null,
  createReason,
  settingsSubtitle,
});
const fullSizeAdmin = editModel(
  "SIZE_NONE",
  "Sandbox creation is blocked by size",
  "Large needs 4 GB of memory, but the sandbox host has 3.8 GB.",
  "offer Small so people can create a sandbox",
  "Blocked sizes in the workspace offer: Large.\n",
  "Can't create sandboxes: no usable size is available.",
  "Review the sandbox sizes and limits for this workspace.",
);
const mixedSizeAdmin = editModel(
  "SIZE_SOME",
  "Some sandbox sizes can't run here",
  "Large exceeds the sandbox host's capacity; Small can run here.",
  "remove Large from the size offer and keep Small available",
  "Blocked sizes in the workspace offer: Large.\n",
  null,
  "Review the sizes people can use to create sandboxes.",
); // outlined New sandbox, not in secondary
const neutralAdmin = deployModel(
  "NEUTRAL",
  "Sandboxes are off on this deployment",
  "No reason was confirmed.",
  serviceChange,
  unavailableReason,
  unavailableSubtitle,
);
const readyModel = (component, prefix) => ({
  ...blank(component),
  cause: "READY",
  canCreateNow: component === "list",
  check: {
    ...blankCheck(component),
    outcome: "ready",
    lines: [`${prefix} — checked ${t}`],
  },
});
const c8OverService = {
  ...serviceUpdater,
  check: {
    ...blankCheck("list"),
    outcome: "failed",
    lines: [
      `Couldn't confirm availability — tried ${t}`,
      "The server didn't get an answer in time. Try again in a moment.",
    ],
  },
};
const c8SignedOut = {
  ...c8OverService,
  check: {
    ...c8OverService.check,
    lines: [
      `Couldn't confirm availability — tried ${t}`,
      "Your Future AGI session ended. Sign in again.",
    ],
    secondary: signIn,
  },
};
const c8ReauthRequired = {
  ...c8OverService,
  check: {
    ...c8OverService.check,
    lines: [
      `Couldn't confirm availability — tried ${t}`,
      "Future AGI needs a recent check that it's you. Confirm it's you if the page asks, then check again.",
    ],
    secondary: null,
  },
};

const omegaAgent = {
  ...base,
  id: "omega-agent",
  label: "Omega agent",
  available: false,
  minimumSizeId: null,
  findings: [
    {
      kind: "image-missing",
      itemId: "omega-agent",
      required: [],
      observed: [],
    },
  ],
};

const templateBlock = (
  block,
  templates,
  offered = templates.map(({ id }) => id),
) =>
  answer(`full-template-${block}`, {
    wire: wire({ marker: "other-create-refusal" }),
    caps: {
      ...emptyCaps,
      createRefusal: { ...marker("template", true), templateBlock: block },
      sizes: [small],
      defaultSizeId: "small",
      templates,
    },
    offer: {
      offeredIds: { size: ["small"], template: offered },
      storedCount: { size: 1, template: offered.length },
      requiresEdit: true,
    },
  });

const c6 = { ...templateBlock("image-missing", [omegaAgent]), offer: null };
const c7 = answer("partial-template", {
  caps: {
    ...readReady("list").caps,
    sizes: [small],
    templates: [base, omegaAgent],
  },
  cap: c5.cap,
  offer: {
    ...mixedOffer,
    offeredIds: { size: ["small"], template: ["base", "omega-agent"] },
    storedCount: { size: 1, template: 2 },
  },
  candidates: {
    ...noCandidates,
    ordinaryFormUsable: true,
    pairs: [pair],
    repairs: [
      {
        ...repair,
        kind: "cleanup-template",
        excludedIds: { size: [], template: [] },
        removeIds: ["omega-agent"],
      },
    ],
  },
});

const forScope = (current, kind) => ({
  ...current,
  scope: readReady(kind).scope,
  primaryComponent: kind,
  wire: { ...current.wire, operation: kind },
});

// A confirmed manual result shares the primary issue and joined time with its answer.
const confirmed = (current, patch = {}) => {
  const component = patch.component ?? current.primaryComponent;
  const issue = { issuedAt: 101, sequence: 2 };
  const result = check(component, "answer", current.identity, {
    issue,
    ...patch,
  });
  return evidence(
    { ...current, issue, checkedAt: result.completedAt },
    {
      component,
      surface: component === "creation" ? "drawer" : component,
      check: result,
    },
  );
};

const failureEvidence = (held, kind, options = {}) => {
  const {
    component = held?.primaryComponent ?? "list",
    retryAfter = null,
    ...patch
  } = options;
  return evidence(null, {
    scope: held?.scope ?? list,
    component,
    surface: component === "creation" ? "drawer" : component,
    held,
    check: check(component, "failure", held?.identity ?? null, {
      failure: { kind, retryAfter },
      ...patch,
    }),
  });
};

export {
  act,
  admin,
  again,
  answer,
  base,
  blank,
  blankCheck,
  c1,
  c3,
  c4,
  c5,
  c6,
  c7,
  c8OverService,
  c8ReauthRequired,
  c8SignedOut,
  check,
  confirmed,
  depCopy,
  depLine,
  deploy,
  deployModel,
  diagnosticRows,
  editModel,
  epoch,
  evidence,
  failureEvidence,
  forScope,
  fullSizeAdmin,
  handoff,
  hostAdmin,
  hostMember,
  hostSentence,
  large,
  list,
  marker,
  member,
  mixedSizeAdmin,
  neutral,
  neutralAdmin,
  noCandidates,
  omegaAgent,
  pair,
  readReady,
  readyModel,
  reasonAdmin,
  serviceSentence,
  serviceUpdater,
  settings,
  signIn,
  slot,
  small,
  t,
  templateBlock,
  unavailableReason,
  unavailableSubtitle,
  updater,
  updates,
  upgrade,
  wire,
  workCopy,
  workspace,
};
