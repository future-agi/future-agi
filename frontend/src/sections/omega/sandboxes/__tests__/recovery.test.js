import { describe, expect, it, vi } from "vitest";

import { recoveryCopy, resolveRecovery } from "../lib/recovery";
import * as f from "./recoveryFixtures";

const unavailable = `Still unavailable — checked ${f.t}`;
const hostTiming = "Check again after your deployment admin connects a host.";
const hostLines = [`Still off — checked ${f.t}`, hostTiming];
const shareDetails = "Share the details with your deployment admin.";
const passRequest = "Ask your workspace admin to pass the request on.";
const changed = `Availability changed — checked ${f.t}`;
const blocked = `Creation is still blocked — checked ${f.t}`;
const settingsReady = `Sandbox settings are available — checked ${f.t}`;
const listReady = "The sandbox list is available";
const availabilityUnknown =
  "Can't create sandboxes: availability could not be confirmed.";
const sizeRefusal = "Can't create sandboxes: no usable size is available.";
const capReason = (limit) =>
  `Can't create sandboxes: this workspace is at its limit of ${limit} running sandbox${limit === 1 ? "" : "es"}.`;
const capLines = [
  `Workspace limit reached — checked ${f.t}`,
  "Hibernate or delete a running sandbox before creating another.",
];
const mixedSizeLines = [
  `Some sizes still can't run here — checked ${f.t}`,
  "Small can run here. The workspace's running limit still applies.",
];
const mixedTemplateLines = [
  `Some templates still can't run here — checked ${f.t}`,
  "Base can run here. The workspace's running limit still applies.",
];
const checkResult = (
  model,
  outcome,
  lines,
  component = "list",
  secondary = null,
) => ({
  ...model,
  check: { component, outcome, lines, secondary },
});

const modelForComponent = (model, component) => ({
  ...model,
  check: f.blankCheck(component),
});

const deepFreeze = (value) => {
  if (value && typeof value === "object" && !Object.isFrozen(value)) {
    Object.values(value).forEach(deepFreeze);
    Object.freeze(value);
  }
  return value;
};

function resolve(evidence, viewer = f.admin) {
  return resolveRecovery(deepFreeze(evidence), deepFreeze(viewer));
}

const families = [
  [
    "upgrade",
    "Sandboxes are paused during an upgrade.",
    "confirm when the upgrade is complete",
    "Can't create sandboxes: an upgrade is in progress.",
    "Try again after the upgrade finishes.",
  ],
  [
    "maintenance",
    "Sandboxes are paused for maintenance.",
    "confirm when maintenance is complete",
    "Can't create sandboxes: maintenance is in progress.",
    "Try again after maintenance finishes.",
  ],
  [
    "plan",
    "Your plan includes no sandboxes.",
    "switch to a plan that includes Sandboxes",
    "Can't create sandboxes: the current plan doesn't include Sandboxes.",
    "Check again after the plan includes Sandboxes.",
  ],
  [
    "artifact_store",
    "Sandboxes need file storage and account services, and neither is connected.",
    "connect file storage and account services to this deployment",
    "Can't create sandboxes: file storage and account services aren't connected.",
    "Check again after both are connected.",
  ],
];

const reasonModel = (sentence, change, reason) =>
  f.deployModel(
    "REASON",
    "Sandboxes are unavailable on this deployment",
    sentence,
    change,
    reason,
    f.unavailableSubtitle,
  );

function asMember(
  model,
  { workspaceName = "Example Lab", time = f.t, extra = "" } = {},
) {
  const [sentence] = model.body;
  const { change } = model;
  return {
    ...model,
    body: [
      sentence,
      `Send the copied request to your workspace admin (an Owner or Admin of ${workspaceName}) so they can ask the person who runs Future AGI for your organization to ${change}.`,
    ],
    primary: f.workCopy,
    secondary: [f.again],
    request: f.handoff(
      f.workCopy,
      f.workspace,
      `Workspace: ${workspaceName}\n${sentence}\n${extra}Please pass this to the deployment admin and ask them to ${change}.\nChecked at: ${time}`,
    ),
  };
}

function offAnswer(status, facts, identity = "off") {
  return f.answer(identity, {
    caps: status === 200 ? f.c1.caps : null,
    wire: f.wire({ status, marker: "deployment-off", ...facts }),
  });
}

function canonical(family, status = 200, slots = {}) {
  return offAnswer(
    status,
    {
      reason: f.slot("canonical", family),
      reasonAuthority: "reason",
      reasonFamily: family,
      ...slots,
    },
    family,
  );
}

const hostSources = [200, 409].flatMap((status) =>
  ["absent", "blank", "stock"].map((kind) => [status, kind]),
);

describe("deployment-off cause and handoff catalogue", () => {
  // Alias matching is wire-owned. These cases preserve the resolved family and
  // show that the resolver, including the clipboard, uses catalogue copy only.
  const authorityCases = [
    [
      "200 reason including normalized aliases",
      200,
      "reason",
      "canonical",
      "absent",
    ],
    ["409 reason with a masked message", 409, "reason", "canonical", "masked"],
    [
      "503 reason with matching canonical message",
      503,
      "reason",
      "canonical",
      "canonical",
    ],
    [
      "409 canonical message with absent reason",
      409,
      "message",
      "absent",
      "canonical",
    ],
    [
      "503 canonical message with stock reason",
      503,
      "message",
      "stock",
      "canonical",
    ],
  ];

  it.each(
    families.flatMap(([family, ...copy]) =>
      authorityCases.map(([path, ...facts]) => [family, path, copy, facts]),
    ),
  )(
    "L001 serializes canonical %s from %s",
    (
      family,
      _path,
      [sentence, change, reason],
      [status, authority, reasonKind, messageKind],
    ) => {
      const current = canonical(family, status, {
        reasonAuthority: authority,
        reason: f.slot(reasonKind, reasonKind === "canonical" ? family : null),
        message: f.slot(
          messageKind,
          messageKind === "canonical" ? family : null,
        ),
      });
      const expected = reasonModel(sentence, change, reason);
      expect(resolve(f.evidence(current), f.updater)).toStrictEqual(expected);
      expect(resolve(f.evidence(current), f.member)).toStrictEqual(
        asMember(expected),
      );
    },
  );

  it.each(families)(
    "L004 names the deployment admin and exact %s change",
    (family, sentence, change, reason) => {
      expect(resolve(f.evidence(canonical(family)))).toStrictEqual(
        reasonModel(sentence, change, reason),
      );
    },
  );

  it("L009 defines the workspace role in the upgrade forwarding sentence", () => {
    expect(resolve(f.evidence(f.upgrade), f.member).body).toStrictEqual([
      "Sandboxes are paused during an upgrade.",
      "Send the copied request to your workspace admin (an Owner or Admin of Example Lab) so they can ask the person who runs Future AGI for your organization to confirm when the upgrade is complete.",
    ]);
  });

  it("L011 pairs the host explainer with an immediately available named handoff", () => {
    const input = f.evidence(f.c1);
    const model = resolve(input);
    expect(model).toStrictEqual(f.hostAdmin);
    expect(recoveryCopy.actionHelp(input, f.admin, model)).toStrictEqual({
      operator:
        "If you run this deployment, open the setup guide to connect a host. If someone else runs it, copy the request for them.",
      timing: hostTiming,
      host: "A sandbox host is a machine that gives agents an isolated place to run code.",
      member: null,
      updates: null,
      recipientDefinition: null,
    });
  });

  it("L012 shows the canonical upgrade diagnosis rather than repeating the heading", () => {
    const model = resolve(f.evidence(f.upgrade), f.member);
    expect([model.title, model.body[0]]).toStrictEqual([
      "Sandboxes are unavailable on this deployment",
      "Sandboxes are paused during an upgrade.",
    ]);
  });

  it.each(families)(
    "L013 gives only the exact next step after rechecking %s",
    (family, sentence, change, reason, next) => {
      expect(resolve(f.confirmed(canonical(family)))).toStrictEqual(
        checkResult(reasonModel(sentence, change, reason), "same", [
          unavailable,
          next,
        ]),
      );
    },
  );

  it("L014 copies the upgrade sentence and precise forwarding request", () => {
    expect(resolve(f.evidence(f.upgrade), f.member).request).toStrictEqual(
      f.handoff(
        f.workCopy,
        f.workspace,
        `Workspace: Example Lab\nSandboxes are paused during an upgrade.\nPlease pass this to the deployment admin and ask them to confirm when the upgrade is complete.\nChecked at: ${f.t}`,
      ),
    );
  });

  it.each([
    [
      "upgrade",
      f.upgrade,
      f.reasonAdmin,
      [unavailable, "Try again after the upgrade finishes."],
    ],
    ["host", f.c1, f.hostAdmin, hostLines],
    [
      "unexplained service response",
      f.c3,
      f.serviceUpdater,
      [unavailable, shareDetails],
    ],
  ])(
    "L015 uses two lines without repeating the %s diagnosis",
    (_name, current, expected, lines) => {
      expect(resolve(f.confirmed(current), f.updater)).toStrictEqual(
        checkResult(expected, "same", lines),
      );
    },
  );

  it.each(hostSources)(
    "L031 shows the exact host next step for HTTP %s and %s wording",
    (status, kind) => {
      const current = offAnswer(status, {
        reason: f.slot(kind),
        reasonAuthority: "stock-or-absent",
      });
      const input = f.confirmed(current);
      const model = resolve(input);
      expect(model).toStrictEqual(checkResult(f.hostAdmin, "same", hostLines));
      expect(resolve(input, f.member)).toStrictEqual(
        checkResult(f.hostMember, "same", hostLines),
      );
      expect(recoveryCopy.actionHelp(input, f.admin, model).timing).toBeNull();
    },
  );

  it("L031 keeps the distinct guide return cue above a same-answer slot", () => {
    const input = f.confirmed(f.c1);
    const opened = {
      ...input,
      interactions: { ...input.interactions, openedSetup: true },
    };
    expect(
      recoveryCopy.actionHelp(opened, f.admin, resolve(opened)).timing,
    ).toBe(
      "The setup guide opened in a new tab. Come back and select Check again after a host is connected.",
    );
  });

  it.each([
    ["named workspace", "Example Lab", f.hostMember],
    [
      "missing workspace name",
      null,
      asMember(f.hostAdmin, { workspaceName: "this workspace" }),
    ],
  ])(
    "L032 names the workspace admin for a %s",
    (_name, workspaceName, expected) => {
      expect(
        resolve(f.evidence(f.c1), { ...f.member, workspaceName }),
      ).toStrictEqual(expected);
    },
  );

  it("L033 gives the same distinct host diagnosis to members", () => {
    expect(resolve(f.evidence(f.c1), f.member)).toStrictEqual(f.hostMember);
  });

  it("L034 supplies a discovery cue without inventing a contact or protected link", () => {
    const input = f.evidence(f.c1);
    const model = resolve(input, f.member);
    expect(model).toStrictEqual(f.hostMember);
    expect(recoveryCopy.actionHelp(input, f.member, model).member).toBe(
      "Not sure who your workspace admin is? Ask the person who invited you, or ask in your team channel: 'Who is an Owner or Admin of Example Lab?' Then send them the copied request. If neither is available, send the request to your organization's IT or help desk.",
    );
  });

  it("L035 binds the exact visible host diagnosis to the clipboard", () => {
    const model = resolve(f.evidence(f.c1), f.member);
    expect(model.body[0]).toBe(f.hostSentence);
    expect(model.request.text.split("\n")).toStrictEqual([
      "Workspace: Example Lab",
      f.hostSentence,
      "Please pass this to the deployment admin and ask them to connect a sandbox host to this deployment.",
      `Checked at: ${f.t}`,
    ]);
  });

  const neutralCases = [
    [
      "unrecognized caps reason",
      200,
      "unresolved",
      f.slot("nonstock"),
      f.slot("absent"),
    ],
    [
      "proxy boilerplate",
      409,
      "unresolved",
      f.slot("absent"),
      f.slot("nonstock"),
    ],
    [
      "stock with masked substantive message",
      409,
      "unresolved",
      f.slot("stock"),
      f.slot("masked"),
    ],
    [
      "unreadable reason with canonical message",
      409,
      "unresolved",
      f.slot("unreadable"),
      f.slot("canonical", "upgrade"),
    ],
    [
      "unrecognized reason with canonical message",
      409,
      "unresolved",
      f.slot("nonstock"),
      f.slot("canonical", "plan"),
    ],
    [
      "conflicting families",
      409,
      "conflict",
      f.slot("canonical", "upgrade"),
      f.slot("canonical", "plan"),
    ],
  ];

  it.each(neutralCases)(
    "L036 keeps to named requests and Check again for %s",
    (_name, status, reasonAuthority, reason, message) => {
      const current = offAnswer(status, { reasonAuthority, reason, message });
      expect(resolve(f.confirmed(current), f.updater)).toStrictEqual(
        checkResult(f.neutralAdmin, "same", [
          unavailable,
          "Share the request with your deployment admin.",
        ]),
      );
      expect(
        resolve(f.confirmed(current), { ...f.member, canOpenUpdates: true }),
      ).toStrictEqual(
        checkResult(asMember(f.neutralAdmin), "same", [
          unavailable,
          passRequest,
        ]),
      );
    },
  );

  it("L036 keeps the member host check outlined even while busy", () => {
    const input = f.evidence(f.c1);
    expect(
      resolve(
        {
          ...input,
          interactions: {
            ...input.interactions,
            checking: true,
            hasStartedManualCheck: true,
          },
        },
        f.member,
      ),
    ).toStrictEqual({
      ...f.hostMember,
      secondary: [f.act("check-again", "Checking…")],
    });
  });
});

describe("frozen shape, scoped check results and held failures", () => {
  it.each([
    ["host admin", f.c1, f.admin, f.hostAdmin],
    ["host member", f.c1, f.member, f.hostMember],
    ["upgrade", f.upgrade, f.admin, f.reasonAdmin],
    ["service with Updates", f.c3, f.updater, f.serviceUpdater],
    ["size repair", f.c4, f.admin, f.fullSizeAdmin],
    ["mixed sizes", f.c5, f.admin, f.mixedSizeAdmin],
    ["neutral", f.neutral, f.admin, f.neutralAdmin],
    ["no answer", null, f.admin, f.blank()],
  ])(
    "BS-RESOLVER-FROZEN returns every K1 field for %s",
    (_name, current, viewer, expected) => {
      expect(resolve(f.evidence(current), viewer)).toStrictEqual(expected);
    },
  );

  it("BS-RESOLVER-FROZEN does not mutate or use the clock or network", () => {
    const input = deepFreeze(f.failureEvidence(f.c3, "http-504"));
    const viewer = deepFreeze({ ...f.updater });
    const beforeInput = structuredClone(input);
    const beforeViewer = structuredClone(viewer);
    const clock = vi.spyOn(Date, "now").mockImplementation(() => {
      throw new Error("Unexpected clock read");
    });
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => {
      throw new Error("Unexpected network call");
    });
    let actual;
    try {
      actual = resolveRecovery(input, viewer);
    } finally {
      clock.mockRestore();
      fetch.mockRestore();
    }
    expect(actual).toStrictEqual(f.c8OverService);
    expect(input).toStrictEqual(beforeInput);
    expect(viewer).toStrictEqual(beforeViewer);
    expect(resolve(input, viewer)).toStrictEqual(actual);
  });

  it.each([
    ["list", listReady],
    ["settings", "Sandbox settings are available"],
    ["record", "This sandbox opened"],
    ["creation", listReady],
  ])(
    "R2-COPY-SCOPED-READY names only the confirmed %s scope",
    (component, line) => {
      const current = f.readReady(
        component === "creation" ? "list" : component,
      );
      expect(
        resolve(
          f.confirmed(current, { component, previousIdentity: "prior-off" }),
        ),
      ).toStrictEqual({
        ...f.readyModel(component, line),
        canCreateNow: component === "list" || component === "creation",
      });
    },
  );

  it.each([
    ["no admitted pair", f.noCandidates, null, false, availabilityUnknown],
    ["known cap", f.readReady("list").candidates, 1, false, capReason(1)],
    [
      "visible count below limit",
      f.readReady("list").candidates,
      0,
      true,
      null,
    ],
  ])(
    "R2-COPY-SCOPED-READY does not claim creation readiness from %s",
    (_name, candidates, visibleActiveCount, canCreateNow, createReason) => {
      const current = {
        ...f.readReady("list"),
        candidates,
        cap: { visibleActiveCount, maxActiveSandboxes: 1 },
      };
      const input = f.confirmed(current, { previousIdentity: f.c1.identity });
      const expected = {
        ...f.readyModel("list", listReady),
        canCreateNow,
        createReason,
      };
      expect(resolve(input, f.admin)).toStrictEqual(expected);
      expect(resolve(input, f.member)).toStrictEqual(expected);
    },
  );

  it("R2-COPY-SCOPED-READY retains only the list check for a Settings return", () => {
    const input = f.evidence(f.readReady("list"));
    const { check, ...noSlot } = f.readyModel("list", listReady);
    expect(
      resolve({
        ...input,
        interactions: { ...input.interactions, returnCheck: true },
      }),
    ).toStrictEqual({
      ...noSlot,
      check: f.blankCheck(check.component),
      secondary: [f.again],
    });
  });

  it("L024 uses accepted UTC seconds for the scoped result and supporting draft", () => {
    const completedAt = f.epoch + 5_750;
    const time = "27 Nov 2026, 14:32:20 UTC";
    const input = f.confirmed(f.c1, { completedAt });
    const model = resolve(input);
    expect(model).toStrictEqual({
      ...checkResult(f.hostAdmin, "same", [
        `Still off — checked ${time}`,
        hostTiming,
      ]),
      request: {
        ...f.hostAdmin.request,
        text: f.hostAdmin.request.text.replace(f.t, time),
      },
    });
    expect(recoveryCopy.checkLabel(model.check.component)).toBe(
      "Sandboxes availability check",
    );
  });

  it("L024 records a passive answer only before the first manual activation", () => {
    const input = f.evidence(f.c1);
    expect(recoveryCopy.initialChecked(input)).toBe(`Last checked ${f.t}`);
    expect(recoveryCopy.initialChecked(f.confirmed(f.c1))).toBeNull();
    const unrecorded = f.evidence({ ...f.c1, checkedAt: null });
    expect(recoveryCopy.initialChecked(unrecorded)).toBeNull();
    expect(resolve(unrecorded).request.text).toBe(
      f.hostAdmin.request.text.replace(f.t, "Not recorded"),
    );
  });

  it.each([
    ["admin", f.admin, f.hostAdmin],
    ["member", f.member, f.hostMember],
  ])(
    "L053 holds a busy same-record check for %s and settles it in the detail slot",
    (_name, viewer, expected) => {
      const current = f.forScope(f.c1, "record");
      const emptySlot = modelForComponent(expected, "record");
      const before = f.evidence(current, {
        current: null,
        held: current,
        component: "record",
        surface: "record",
      });
      const active = {
        ...before,
        interactions: {
          ...before.interactions,
          checking: true,
          hasStartedManualCheck: true,
        },
      };
      const busy = resolve(active, viewer);
      expect(busy).toStrictEqual({
        ...emptySlot,
        secondary: [
          ...emptySlot.secondary.slice(0, -1),
          f.act("check-again", "Checking…"),
        ],
      });
      const settled = resolve(f.confirmed(current), viewer);
      expect(settled).toStrictEqual(
        checkResult(emptySlot, "same", hostLines, "record"),
      );
      expect(recoveryCopy.checkLabel(settled.check.component)).toBe(
        "Sandbox detail check",
      );
      expect(recoveryCopy.recordHint).toBe(
        "Use Check again here to check this sandbox. To check the workspace list, open Sandboxes.",
      );
    },
  );

  it.each(["not-found", "private"])(
    "BS-RESOLVER-FROZEN terminal record %s retires held recovery and the slot",
    (record) => {
      const held = f.forScope(f.c1, "record");
      const terminal = {
        ...f.readReady("record"),
        wire: f.wire({
          operation: "record",
          status: record === "private" ? 403 : 404,
          record,
        }),
      };
      const input = f.confirmed(terminal, { previousIdentity: held.identity });
      expect(resolve({ ...input, held })).toStrictEqual(f.blank("record"));
    },
  );

  it("BS-RESOLVER-FROZEN record readiness is not replaced by list refusal evidence", () => {
    const input = f.confirmed(f.readReady("record"), {
      previousIdentity: "prior-off",
    });
    expect(resolve({ ...input, held: f.c4 })).toStrictEqual(
      f.readyModel("record", "This sandbox opened"),
    );
  });

  const failures = [
    ["offline", null, "You're offline. Reconnect and try again."],
    [
      "network",
      null,
      "Your browser couldn't reach the server. Check your connection, then try again.",
    ],
    ["timeout", null, "The check took too long. Try again in a moment."],
    [
      "http-504",
      null,
      "The server didn't get an answer in time. Try again in a moment.",
    ],
    ["signed-out", null, "Your Future AGI session ended. Sign in again."],
    [
      "reauth-required",
      null,
      "Future AGI needs a recent check that it's you. Confirm it's you if the page asks, then check again.",
    ],
    [
      "session-refused",
      null,
      "Your sign-in doesn't have access to finish this check. Ask your workspace admin (an Owner or Admin of Example Lab) to check your access to Sandboxes.",
    ],
    [
      "sign-in-unconfirmed",
      null,
      "We couldn't confirm your sign-in. Reload the page and try again.",
    ],
    [
      "session-unavailable",
      null,
      "We couldn't start the check. Try again in a moment.",
    ],
    [
      "session-invalid",
      null,
      "We couldn't start the check. Try again in a moment.",
    ],
    ["session-throttled", 7, "Wait 7 seconds, then try again."],
    ["session-throttled", 1, "Wait 1 second, then try again."],
    ["session-throttled", null, "Wait a few seconds, then try again."],
    ["other", null, "The check didn't complete. Try again in a moment."],
  ];

  it.each(failures)(
    "L026 projects a slot-only %s failure (%s retry seconds) for admin and member",
    (kind, retryAfter, line) => {
      const input = f.failureEvidence(f.c1, kind, {
        retryAfter,
        completedAt: f.epoch + 5_000,
      });
      // The D/M body already defines workspace admin; no second definition.
      for (const [viewer, expected] of [
        [f.admin, f.hostAdmin],
        [f.member, f.hostMember],
      ]) {
        const workspaceAdminDefined = !viewer.canEdit;
        expect(
          resolve(
            {
              ...input,
              interactions: { ...input.interactions, workspaceAdminDefined },
            },
            viewer,
          ),
        ).toStrictEqual(
          checkResult(
            expected,
            "failed",
            [
              "Couldn't confirm availability — tried 27 Nov 2026, 14:32:20 UTC",
              workspaceAdminDefined
                ? line.replace(" (an Owner or Admin of Example Lab)", "")
                : line,
            ],
            "list",
            kind === "signed-out" ? f.signIn : null,
          ),
        );
      }
    },
  );

  it("L026 uses the workspace fallback in an undefined session-refused mention", () => {
    const input = f.failureEvidence(f.c1, "session-refused");
    const model = resolve(input, { ...f.admin, workspaceName: null });
    expect(model.check.lines).toStrictEqual([
      `Couldn't confirm availability — tried ${f.t}`,
      "Your sign-in doesn't have access to finish this check. Ask your workspace admin (an Owner or Admin of this workspace) to check your access to Sandboxes.",
    ]);
  });

  it.each([
    ["list", "admin", f.c1, f.admin, f.hostAdmin],
    ["settings", "admin", f.c1, f.admin, f.hostAdmin],
    ["record", "admin", f.c1, f.admin, f.hostAdmin],
    ["record", "member", f.c1, f.member, f.hostMember],
    ["list", "Updates viewer", f.c3, f.updater, f.serviceUpdater],
    [
      "list",
      "member",
      f.c3,
      f.member,
      asMember(f.serviceUpdater, { extra: "Status: 503\n" }),
    ],
  ])(
    "R2-SIGNIN-RESULT keeps Sign in slot-only on %s for %s",
    (kind, _role, held, viewer, expected) => {
      const input = f.failureEvidence(f.forScope(held, kind), "signed-out");
      expect(resolve(input, viewer)).toStrictEqual(
        checkResult(
          expected,
          "failed",
          f.c8SignedOut.check.lines,
          kind,
          f.signIn,
        ),
      );
    },
  );

  it("leaves the button for a recent sign-in check to the page", () => {
    expect(
      resolve(f.failureEvidence(f.c3, "reauth-required"), f.updater),
    ).toStrictEqual(f.c8ReauthRequired);
  });

  it.each(["signed-out", "reauth-required", "sign-in-unconfirmed", "other"])(
    "R2-SIGNIN-RESULT leaves the ordinary shell when %s precedes any confirmation",
    (kind) => {
      expect(resolve(f.failureEvidence(null, kind))).toStrictEqual(f.blank());
    },
  );

  it.each([
    [
      "http-504",
      "The server didn't get an answer in time. Try again in a moment.",
    ],
    [
      "network",
      "Your browser couldn't reach the server. Check your connection, then try again.",
    ],
  ])("L086 keeps a drawer refusal with a distinct %s slot", (kind, line) => {
    expect(
      resolve(f.failureEvidence(f.c4, kind, { component: "creation" })),
    ).toStrictEqual(
      checkResult(
        f.fullSizeAdmin,
        "failed",
        [`Couldn't confirm availability — tried ${f.t}`, line],
        "creation",
      ),
    );
  });

  it.each([
    [
      "list confirms and Settings times out",
      "timeout",
      "The check took too long. Try again in a moment.",
    ],
    [
      "list fails and Settings is cancelled",
      "network",
      "Your browser couldn't reach the server. Check your connection, then try again.",
    ],
  ])("L091 binds an accepted paired failure when %s", (_name, kind, line) => {
    // The owner publishes a failed join, not the successful leg's new facts.
    const input = f.failureEvidence(f.c4, kind, { component: "creation" });
    const model = resolve(input);
    expect(model).toStrictEqual(
      checkResult(
        f.fullSizeAdmin,
        "failed",
        [`Couldn't confirm availability — tried ${f.t}`, line],
        "creation",
      ),
    );
    expect(recoveryCopy.checkLabel(model.check.component)).toBe(
      "Sandbox creation check",
    );
  });

  it("L089 preserves the draft from before a paired timeout", () => {
    const input = f.failureEvidence(f.c4, "timeout", {
      component: "creation",
      completedAt: f.epoch + 60_000,
    });
    expect(resolve(input)).toStrictEqual(
      checkResult(
        f.fullSizeAdmin,
        "failed",
        [
          "Couldn't confirm availability — tried 27 Nov 2026, 14:33:15 UTC",
          "The check took too long. Try again in a moment.",
        ],
        "creation",
      ),
    );
  });

  it("L092 keeps a changed result visible while a proven Settings action becomes primary", () => {
    expect(
      resolve(
        f.confirmed(f.c4, { previousIdentity: "prior-deployment-repair" }),
      ),
    ).toStrictEqual(
      checkResult(f.fullSizeAdmin, "changed", [
        changed,
        "Open Sandbox settings to offer Small so people can create a sandbox.",
      ]),
    );
  });

  it.each([1, 2, 3])(
    "L145 distinguishes accepted completion %s in the same second without changing the draft",
    (sameSecondOrdinal) => {
      const suffix = ["", " (again)", " (check 3 this second)"][
        sameSecondOrdinal - 1
      ];
      const input = f.confirmed(f.c3, {
        sameSecondOrdinal,
        completedAt: f.epoch + sameSecondOrdinal * 200,
        issue: {
          issuedAt: 101 + sameSecondOrdinal,
          sequence: 2 + sameSecondOrdinal,
        },
      });
      expect(resolve(input, f.updater)).toStrictEqual(
        checkResult(f.serviceUpdater, "same", [
          `${unavailable}${suffix}`,
          shareDetails,
        ]),
      );
    },
  );

  it("L145 also distinguishes an accepted same-second slot failure", () => {
    expect(
      resolve(
        f.failureEvidence(f.c3, "http-504", { sameSecondOrdinal: 2 }),
        f.updater,
      ),
    ).toStrictEqual({
      ...f.c8OverService,
      check: {
        ...f.c8OverService.check,
        lines: [
          `Couldn't confirm availability — tried ${f.t} (again)`,
          f.c8OverService.check.lines[1],
        ],
      },
    });
  });

  it.each(["list", "settings"])(
    "L147 replaces only the failed slot above the held %s diagnostic",
    (kind) => {
      const held = f.forScope(f.c3, kind);
      const before = resolve(
        f.evidence(held, { component: kind, surface: kind }),
        f.updater,
      );
      const input = f.failureEvidence(held, "http-504", {
        completedAt: f.epoch + 43_000,
      });
      expect(resolve(input, f.updater)).toStrictEqual(
        checkResult(
          before,
          "failed",
          [
            "Couldn't confirm availability — tried 27 Nov 2026, 14:32:58 UTC",
            "The server didn't get an answer in time. Try again in a moment.",
          ],
          kind,
        ),
      );
    },
  );
});

const serviceMember = asMember(f.serviceUpdater, { extra: "Status: 503\n" });
const serviceAdmin = { ...f.serviceUpdater, secondary: [f.again] };

function detailsModel(rows, component = "list", expected = f.serviceUpdater) {
  return {
    ...modelForComponent(expected, component),
    request: {
      ...expected.request,
      diagnosticRows: rows,
      text: rows.map(({ label, value }) => `${label}: ${value}`).join("\n"),
    },
  };
}

const replaceRow = (rows, label, value) =>
  rows.map((row) => (row.label === label ? { label, value } : row));
const messageRow = { label: "Server message", value: "Not available to share" };
const withRedactedRow = (rows) =>
  rows.flatMap((row) =>
    row.label === "Checked at" ? [messageRow, row] : [row],
  );
const imageTitle = "Sandbox creation is blocked by missing template images";
const imageSentence =
  "The sandbox host doesn't have the image for Omega agent.";
const imageChange = "install the image for Omega agent on the sandbox host";
const imageReason =
  "Can't create sandboxes: a required template image is missing.";
const imageSubtitle =
  "Review sandbox templates and image permissions for this workspace.";
const imageNext = "Check again after a required template image is installed.";
const imageAdmin = f.deployModel(
  "TEMPLATE_NONE",
  imageTitle,
  imageSentence,
  imageChange,
  imageReason,
  imageSubtitle,
);
const noSizeFact = "The sandbox host is too small for the blocked sizes.";
const hostSizeChange =
  "provide a sandbox host that can run at least one size for this workspace";
const sizeDeployment = (
  sentence = f.fullSizeAdmin.body[0],
  change = hostSizeChange,
) =>
  f.deployModel(
    "SIZE_NONE",
    f.fullSizeAdmin.title,
    sentence,
    change,
    sizeRefusal,
    f.fullSizeAdmin.settingsSubtitle,
  );

function withoutRepairs(current, patch = {}) {
  return {
    ...current,
    ...patch,
    candidates: { ...current.candidates, repairs: [] },
  };
}

function withRepairs(current, repairs) {
  return { ...current, candidates: { ...current.candidates, repairs } };
}

function workspaceMember(model, text) {
  return {
    ...model,
    body: [
      model.body[0],
      `Ask your workspace admin (an Owner or Admin of Example Lab) to ${model.change}.`,
    ],
    primary: f.workCopy,
    secondary: [f.again],
    request: f.handoff(f.workCopy, f.workspace, text ?? model.request.text),
  };
}

function templateEditModel(
  cause,
  title,
  sentence,
  change,
  extra,
  reason,
  subtitle,
) {
  return {
    ...f.editModel(cause, title, sentence, change, extra, reason, subtitle),
    primary: f.act("open-settings", "Open Sandbox settings", "templates"),
    destination: "templates",
  };
}

const mixedTemplateAdmin = templateEditModel(
  "TEMPLATE_SOME",
  "Some sandbox templates can't run here",
  "The Omega agent image is missing from the sandbox host; Base can run here.",
  "remove Omega agent from the template offer and keep Base available",
  "Blocked templates in the workspace offer: Omega agent.\n",
  null,
  "Review the templates people can use to create sandboxes.",
);

const sizeRepair = f.c4.candidates.repairs[0];

describe("service diagnostics, authority and selected snapshot", () => {
  it("L045 publishes the stock-response status once and omits the stock message", () => {
    const current = {
      ...f.c3,
      wire: { ...f.c3.wire, message: f.slot("stock") },
    };
    const { request } = resolve(f.evidence(current), f.updater);
    expect(request).toStrictEqual(f.serviceUpdater.request);
    expect(
      request.diagnosticRows.filter(({ label }) => label === "Status"),
    ).toStrictEqual([request.visibleStatus]);
  });

  it("L134 confines the unconfirmed older-version possibility to one diagnostic row", () => {
    const model = resolve(f.confirmed(f.c3), f.updater);
    expect(model).toStrictEqual(
      checkResult(f.serviceUpdater, "same", [unavailable, shareDetails]),
    );
    const { request, ...panel } = model;
    expect(JSON.stringify(panel)).not.toContain("older version");
    expect(
      request.diagnosticRows.filter(
        ({ label }) => label === "Possible explanation",
      ),
    ).toStrictEqual([f.diagnosticRows[5]]);
  });

  it("L138 serializes the exposed status and disclosed rows in catalogue order", () => {
    const { request } = resolve(f.evidence(f.c3), f.updater);
    expect(request).toStrictEqual(f.serviceUpdater.request);
    expect(request.text).toBe(
      [
        "Workspace: Example Lab",
        "What was checked: Sandboxes availability",
        `Finding: ${f.serviceSentence}`,
        "Status: 503 — unavailable",
        "Version: Not reported by the server",
        "Possible explanation: This deployment may be running an older version. This check did not confirm that.",
        `Checked at: ${f.t}`,
        "Requested change: Please check Sandboxes and restore access.",
      ].join("\n"),
    );
  });

  it("L140 gives the member only the observed status inside a forwarding request", () => {
    const current = {
      ...f.c3,
      wire: {
        ...f.c3.wire,
        diagnostic: { status: 503, version: "v1.2.3", redactedMessage: true },
      },
    };
    expect(resolve(f.confirmed(current), f.member)).toStrictEqual(
      checkResult(serviceMember, "same", [unavailable, passRequest]),
    );
  });

  it("L141 shows unshareable message presence rather than prose and retains eligible Updates", () => {
    const current = offAnswer(503, {
      reasonAuthority: "unresolved",
      message: f.slot("masked"),
      diagnostic: { status: 503, version: null, redactedMessage: true },
    });
    const input = f.confirmed(current);
    const model = resolve(input, f.updater);
    expect(model).toStrictEqual(
      checkResult(detailsModel(withRedactedRow(f.diagnosticRows)), "same", [
        unavailable,
        shareDetails,
      ]),
    );
    expect(recoveryCopy.actionHelp(input, f.updater, model).updates).toBe(
      "See whether a newer version is available. An update isn't a confirmed fix.",
    );
  });

  it.each([
    ["list", "list", "Sandboxes availability"],
    ["settings", "settings", "Sandbox settings"],
    ["record", "record", "This sandbox"],
    ["creation", "list", "Sandboxes availability"],
  ])(
    "L142 serializes the %s slot using its supporting %s read",
    (component, kind, scopeCopy) => {
      const current = f.forScope(f.c3, kind);
      const input = f.evidence(current, {
        component,
        surface: component === "creation" ? "drawer" : component,
      });
      expect(resolve(input, f.updater)).toStrictEqual(
        detailsModel(
          replaceRow(f.diagnosticRows, "What was checked", scopeCopy),
          component,
        ),
      );
    },
  );

  it.each([
    ["initial", f.evidence(f.c3), f.serviceUpdater],
    [
      "pending",
      (() => {
        const input = f.evidence(f.c3, { current: null, held: f.c3 });
        return {
          ...input,
          interactions: {
            ...input.interactions,
            checking: true,
            hasStartedManualCheck: true,
          },
        };
      })(),
      {
        ...f.serviceUpdater,
        secondary: [f.updates, f.act("check-again", "Checking…")],
      },
    ],
    [
      "completed",
      f.confirmed(f.c3),
      checkResult(f.serviceUpdater, "same", [unavailable, shareDetails]),
    ],
  ])(
    "L143 removes ineligible Updates and its help from the %s snapshot only",
    (_name, input, expected) => {
      expect(resolve(input, f.updater)).toStrictEqual(expected);
      const model = resolve(input, f.admin);
      expect(model).toStrictEqual({
        ...expected,
        secondary: expected.secondary.slice(1),
      });
      expect(recoveryCopy.actionHelp(input, f.admin, model).updates).toBeNull();
    },
  );

  it.each([
    ["stock", "stock-or-absent", f.slot("absent"), f.slot("stock"), false],
    [
      "absent with client fallback",
      "stock-or-absent",
      f.slot("absent"),
      f.slot("absent"),
      false,
    ],
    [
      "proxy boilerplate",
      "unresolved",
      f.slot("absent"),
      f.slot("nonstock"),
      false,
    ],
    [
      "nonshareable text",
      "unresolved",
      f.slot("absent"),
      f.slot("masked"),
      true,
    ],
    [
      "obsolete region pause",
      "unresolved",
      f.slot("absent"),
      f.slot("nonstock"),
      true,
    ],
    [
      "malformed reason with canonical message",
      "unresolved",
      f.slot("unreadable"),
      f.slot("canonical", "plan"),
      false,
    ],
    [
      "conflicting families",
      "conflict",
      f.slot("canonical", "plan"),
      f.slot("canonical", "maintenance"),
      false,
    ],
  ])(
    "L149 projects only safe response facts for %s",
    (_name, reasonAuthority, reason, message, redactedMessage) => {
      const input = f.evidence(
        offAnswer(503, {
          reasonAuthority,
          reason,
          message,
          diagnostic: { status: 503, version: null, redactedMessage },
        }),
      );
      expect(resolve(input, f.updater)).toStrictEqual(
        detailsModel(
          redactedMessage
            ? withRedactedRow(f.diagnosticRows)
            : f.diagnosticRows,
        ),
      );
    },
  );

  // The adapter supplies a null version after rejecting the optional input;
  // rejected raw values never enter the normalized Evidence contract.
  it.each([
    ["absent", null, f.diagnosticRows],
    [
      "validated v1.2.3",
      "v1.2.3",
      replaceRow(
        f.diagnosticRows.filter(
          ({ label }) => label !== "Possible explanation",
        ),
        "Version",
        "v1.2.3",
      ),
    ],
    ["not/a/version rejected before projection", null, f.diagnosticRows],
  ])(
    "R3-GAP-S9-1 selects the diagnostic version variant for %s",
    (_name, version, rows) => {
      const current = {
        ...f.c3,
        wire: {
          ...f.c3.wire,
          diagnostic: { status: 503, version, redactedMessage: false },
        },
      };
      expect(resolve(f.confirmed(current), f.updater)).toStrictEqual(
        checkResult(detailsModel(rows), "same", [unavailable, shareDetails]),
      );
    },
  );

  it.each([
    ["host", f.c1, "list"],
    ["missing image", f.c6, "creation"],
  ])(
    "L144 replaces the held %s with the current diagnostic and the changed slot",
    (_name, held, component) => {
      const input = f.confirmed(f.c3, {
        component,
        previousIdentity: held.identity,
      });
      expect(resolve({ ...input, held }, f.updater)).toStrictEqual(
        checkResult(
          f.serviceUpdater,
          "changed",
          [changed, shareDetails],
          component,
        ),
      );
    },
  );

  it("L144 does not invent a changed outcome on a first confirmation", () => {
    const input = f.confirmed(f.c3, { previousIdentity: null });
    expect(resolve(input, f.admin)).toStrictEqual(
      checkResult(serviceAdmin, "same", [unavailable, shareDetails]),
    );
  });

  it.each([false, true])(
    "BS-AUTH-REVOKE immediately reprojects held C3 after edit revocation with stale Updates flag %s",
    (canOpenUpdates) => {
      const completed = f.confirmed(f.c3);
      const input = { ...completed, held: completed.current, current: null };
      expect(resolve(input, f.updater)).toStrictEqual(
        checkResult(f.serviceUpdater, "same", [unavailable, shareDetails]),
      );
      expect(resolve(input, { ...f.member, canOpenUpdates })).toStrictEqual(
        checkResult(serviceMember, "same", [unavailable, passRequest]),
      );
    },
  );

  it("BS-AUTH-REVOKE removes privileged offer names and an unproven destination from held C4", () => {
    const internal = {
      ...f.large,
      id: "internal-size",
      label: "Test private size",
      refusedBy: null,
      findings: [],
    };
    const retained = {
      ...f.c4,
      caps: { ...f.c4.caps, sizes: [...f.c4.caps.sizes, internal] },
      offer: {
        ...f.c4.offer,
        offeredIds: {
          ...f.c4.offer.offeredIds,
          size: [f.large.id, internal.id],
        },
        storedCount: { size: 2, template: 1 },
      },
    };
    const completed = f.confirmed(retained);
    const input = { ...completed, held: completed.current, current: null };
    const adminModel = resolve(input);
    expect(adminModel.request.text).toContain(
      "Blocked sizes in the workspace offer: Large, Test private size.",
    );
    expect(adminModel.primary).toStrictEqual(f.settings);
    const memberModel = resolve(input, { ...f.member, canOpenUpdates: true });
    expect(memberModel).toStrictEqual(
      checkResult(asMember(sizeDeployment(adminModel.body[0])), "same", [
        blocked,
        "Check again after a usable size is available.",
      ]),
    );
    expect(memberModel.body[0]).toContain(
      "Large needs 4 GB of memory, but the sandbox host has 3.8 GB",
    );
    expect(JSON.stringify(memberModel)).not.toContain("Test private size");
  });

  it("BS-RESOLVER-FROZEN matches scope and generation by value without blending snapshots", () => {
    const input = f.evidence(f.c3, {
      scope: { ...f.list },
      generation: 2,
      held: { ...f.c1, scope: { ...f.list }, generation: 2 },
      check: f.check("list", "answer", f.c3.identity),
    });
    expect(resolve(input)).toStrictEqual(f.hostAdmin);
    expect(
      resolve({
        ...input,
        current: {
          ...f.c3,
          generation: 2,
          scope: { ...f.list, workspaceId: "ws_elsewhere" },
        },
        held: null,
      }),
    ).toStrictEqual(f.blank());
  });

  it("BS-RESOLVER-FROZEN does not reuse a previous record on a different record id", () => {
    const held = f.forScope(f.c1, "record");
    const input = f.evidence(held, {
      scope: { ...held.scope, recordId: "sbx_elsewhere" },
      current: null,
      held,
      component: "record",
      surface: "record",
    });
    expect(resolve(input)).toStrictEqual(f.blank("record"));
  });

  it("BS-RESOLVER-FROZEN retains a matching result through a later same-identity passive answer", () => {
    const input = f.confirmed(f.c3);
    const passive = { ...input.current, issue: { issuedAt: 110, sequence: 6 } };
    expect(resolve({ ...input, current: passive }, f.updater)).toStrictEqual(
      checkResult(f.serviceUpdater, "same", [unavailable, shareDetails]),
    );
    expect(
      resolve({ ...input, current: { ...f.c1, issue: passive.issue } }),
    ).toStrictEqual(f.hostAdmin);
  });
});

describe("size refusal, offer evidence, and coherent repairs", () => {
  it("L058 asks the workspace admin to forward a host repair rather than perform it", () => {
    const current = withoutRepairs(f.c4, { offer: null });
    expect(resolve(f.evidence(current), f.member)).toStrictEqual(
      asMember(sizeDeployment()),
    );
  });

  it.each([
    ["size", "list", "list", f.c4, f.fullSizeAdmin],
    ["size", "banner", "list", f.c4, f.fullSizeAdmin],
    ["size", "drawer", "creation", f.c4, f.fullSizeAdmin],
    ["template", "list", "list", f.c6, imageAdmin],
    ["template", "banner", "list", f.c6, imageAdmin],
    ["template", "drawer", "creation", f.c6, imageAdmin],
  ])(
    "L075 supplies a visible %s refusal reason on the %s",
    (_dimension, surface, component, current, expected) => {
      const input = f.evidence(current, { component, surface });
      expect(resolve(input)).toStrictEqual(
        modelForComponent(expected, component),
      );
    },
  );

  it.each([
    ["saved and removable", f.c5, f.mixedSizeAdmin],
    [
      "saved and locked",
      withRepairs(f.c5, [{ ...f.c5.candidates.repairs[0], save: "rejected" }]),
      {
        ...f.deployModel(
          "SIZE_SOME",
          f.mixedSizeAdmin.title,
          f.mixedSizeAdmin.body[0],
          "provide a sandbox host that can run Large",
          null,
          f.mixedSizeAdmin.settingsSubtitle,
        ),
        canCreateNow: true,
        request: f.handoff(
          f.depCopy,
          f.deploy,
          `Workspace: Example Lab\n${f.mixedSizeAdmin.body[0]}\nBlocked sizes in the workspace offer: Large.\nPlease provide a sandbox host that can run Large.\nChecked at: ${f.t}`,
        ),
      },
    ],
  ])(
    "L079 only proposes a verified net removal from a %s offer",
    (_name, current, expected) => {
      expect(resolve(f.evidence(current))).toStrictEqual(expected);
    },
  );

  const independent = withRepairs({ ...f.c4, offer: null }, [
    { ...sizeRepair, requiresEditEvidence: false },
  ]);
  const independentMember = workspaceMember(
    f.fullSizeAdmin,
    f.fullSizeAdmin.request.text.replace(
      "Blocked sizes in the workspace offer: Large.\n",
      "",
    ),
  );

  it("L082 projects a timed list refusal from caps-only evidence after expected Settings denial", () => {
    expect(
      resolve(f.confirmed(independent, { component: "creation" }), f.member),
    ).toStrictEqual(
      checkResult(
        independentMember,
        "same",
        [
          blocked,
          "Ask your workspace admin to offer Small so people can create a sandbox.",
        ],
        "creation",
      ),
    );
  });

  it("L093 retains a proven workspace-excluded repair without a saved offer or protected link", () => {
    expect(resolve(f.evidence(independent), f.member)).toStrictEqual(
      independentMember,
    );
  });

  it("L093 uses the permission-only body without claiming a workspace role", () => {
    const viewer = { ...f.admin, role: null };
    const input = f.evidence(f.c4);
    const model = resolve(input, viewer);
    expect(model).toStrictEqual({
      ...f.fullSizeAdmin,
      body: [
        f.fullSizeAdmin.body[0],
        "You can offer Small so people can create a sandbox in Sandbox settings.",
      ],
    });
    expect(
      recoveryCopy.actionHelp(input, viewer, model).recipientDefinition,
    ).toBe("an Owner or Admin of Example Lab");
  });

  it.each([
    ["withheld", { size: null, template: null }, null],
    ["known empty", { size: [], template: [] }, null],
    [
      "independently proven",
      { size: ["large"], template: ["base"] },
      "Blocked sizes in the workspace offer: Large.\n",
    ],
  ])(
    "L099 separates confirmed item facts from %s saved membership",
    (_name, offeredIds, membershipLine) => {
      const source =
        offeredIds.template?.length === 0
          ? withoutRepairs(independent)
          : independent;
      const current = {
        ...source,
        offer: {
          offeredIds,
          storedCount: {
            size: offeredIds.size?.length ?? 1,
            template: offeredIds.template?.length ?? 1,
          },
          requiresEdit: false,
        },
      };
      const model = resolve(f.evidence(current), f.member);
      if (offeredIds.template?.length === 0) {
        // Known empty template membership cannot support the size-only edit.
        expect(model).toStrictEqual(asMember(sizeDeployment()));
      } else {
        expect(model).toStrictEqual(
          workspaceMember(
            f.fullSizeAdmin,
            independentMember.request.text.replace(
              "In Sandbox settings",
              `${membershipLine ?? ""}In Sandbox settings`,
            ),
          ),
        );
      }
    },
  );

  it("L095 never describes unchecked Large and XL as the saved offer", () => {
    const xl = { ...f.large, id: "xl", label: "XL", findings: [] };
    const current = withoutRepairs(f.c4, {
      caps: { ...f.c4.caps, sizes: [f.large, xl] },
      offer: {
        ...f.c4.offer,
        offeredIds: { size: [], template: ["base"] },
        storedCount: { size: 0, template: 1 },
      },
    });
    const model = resolve(f.evidence(current));
    expect(model.request.text).not.toContain(
      "Blocked sizes in the workspace offer:",
    );
    expect(model.body[0]).toContain(
      "Large needs 4 GB of memory, but the sandbox host has 3.8 GB",
    );
    expect(model.change).toBe(hostSizeChange);
  });

  it("L090 keeps distinct structured measurements with their items and out of the next step", () => {
    const xl = {
      ...f.large,
      label: "XL",
      id: "xl",
      refusedBy: "ceiling",
      findings: [
        {
          kind: "ceiling",
          itemId: "xl",
          required: [],
          observed: [
            { value: 2, unit: "CPU" },
            { value: 4, unit: "GB" },
          ],
        },
      ],
    };
    const current = {
      ...f.c4,
      caps: { ...f.c4.caps, sizes: [...f.c4.caps.sizes, xl] },
      offer: {
        ...f.c4.offer,
        offeredIds: { size: ["large", "xl"], template: ["base"] },
        storedCount: { size: 2, template: 1 },
      },
    };
    const model = f.editModel(
      "SIZE_NONE",
      f.fullSizeAdmin.title,
      "Large needs 4 GB of memory, but the sandbox host has 3.8 GB; XL exceeds the deployment limit of 2 CPUs and 4 GB.",
      f.fullSizeAdmin.change,
      "Blocked sizes in the workspace offer: Large, XL.\n",
      sizeRefusal,
      f.fullSizeAdmin.settingsSubtitle,
    );
    expect(resolve(f.confirmed(current))).toStrictEqual(
      checkResult(model, "same", [
        blocked,
        "Open Sandbox settings to offer Small so people can create a sandbox.",
      ]),
    );
  });

  const excludedBase = { ...f.base, available: false, refusedBy: "workspace" };
  const twoCard = {
    ...sizeRepair,
    kind: "offer-both",
    excludedIds: { size: ["small"], template: ["base"] },
  };
  const twoCardAnswer = withRepairs(
    {
      ...f.c4,
      caps: { ...f.c4.caps, templates: [excludedBase] },
      offer: {
        ...f.c4.offer,
        offeredIds: { size: ["large"], template: [] },
        storedCount: { size: 1, template: 0 },
      },
    },
    [twoCard],
  );
  const twoCardModel = f.editModel(
    "SIZE_NONE",
    f.fullSizeAdmin.title,
    f.fullSizeAdmin.body[0],
    "offer Small and the Base template so people can create a sandbox",
    "Blocked sizes in the workspace offer: Large.\n",
    sizeRefusal,
    f.fullSizeAdmin.settingsSubtitle,
  );

  it.each([
    ["list", "list", "list"],
    ["settings", "settings", "settings"],
    ["drawer", "list", "creation"],
  ])(
    "L128 offers both verified changes from the %s and targets Sizes first",
    (surface, kind, component) => {
      const input = f.evidence(f.forScope(twoCardAnswer, kind), {
        surface,
        component,
      });
      expect(resolve(input)).toStrictEqual(
        modelForComponent(twoCardModel, component),
      );
    },
  );

  it.each([
    ["no net change", { netChange: false }],
    ["unknown fit", { pair: { ...f.pair, fit: "unknown" } }],
    ["incompatible pair", { pair: { ...f.pair, fit: "incompatible" } }],
    ["invalid form", { pair: { ...f.pair, formValid: false } }],
    ["rejected save", { save: "rejected" }],
    ["unproved save", { save: "unknown" }],
  ])("L128 does not recommend a two-card edit with %s", (_name, patch) => {
    const current = withRepairs(twoCardAnswer, [{ ...twoCard, ...patch }]);
    const model = resolve(f.evidence(current));
    expect(model).toStrictEqual({
      ...sizeDeployment(),
      request: f.handoff(
        f.depCopy,
        f.deploy,
        `Workspace: Example Lab\n${f.fullSizeAdmin.body[0]}\nBlocked sizes in the workspace offer: Large.\nPlease ${hostSizeChange}.\nChecked at: ${f.t}`,
      ),
    });
  });

  it("R3-GAP-S5-READY-WITH-REFUSAL keeps the scoped Settings result alongside C4", () => {
    const settingsBlock = f.forScope(
      withoutRepairs(f.c4, {
        offer: null,
        caps: { ...f.c4.caps, sizes: [{ ...f.large, findings: [] }] },
      }),
      "settings",
    );
    const input = f.confirmed(settingsBlock, {
      previousIdentity: f.c1.identity,
    });
    expect(resolve(input)).toStrictEqual(
      checkResult(
        sizeDeployment(noSizeFact),
        "ready",
        [settingsReady],
        "settings",
      ),
    );
    expect(recoveryCopy.checkLabel("settings")).toBe("Sandbox settings check");
  });
});

const restricted = {
  ...f.omegaAgent,
  findings: [{ ...f.omegaAgent.findings[0], kind: "restricted" }],
  refusedBy: "operator",
};
const fitBlock = {
  ...f.omegaAgent,
  findings: [{ ...f.omegaAgent.findings[0], kind: "size-fit" }],
  refusedBy: "size",
};
const imageLimit = {
  ...f.omegaAgent,
  findings: [{ ...f.omegaAgent.findings[0], kind: "image-limit" }],
  refusedBy: "ceiling",
};
const incompatible = {
  ...fitBlock,
  label: "Python data",
  id: "python-data",
  findings: [{ ...fitBlock.findings[0], itemId: "python-data" }],
};

const fitFull = f.templateBlock("size-fit", [fitBlock]);
const limitFull = f.templateBlock(
  "image-limit",
  // The unoffered row in this member-facing case is known to be excluded
  // from public caps, not merely absent from the privileged checked offer.
  [imageLimit, { ...incompatible, refusedBy: "workspace", findings: [] }],
  [imageLimit.id],
);
const imageFull = f.templateBlock(
  "image-missing",
  [f.omegaAgent, incompatible],
  [f.omegaAgent.id],
);
const ambiguousFull = f.templateBlock(null, [imageLimit, f.base]);
const restrictedFull = {
  ...f.templateBlock("restricted", [restricted]),
  offer: null,
};
const restrictedAdmin = f.deployModel(
  "TEMPLATE_NONE",
  "Template restrictions block sandbox creation",
  "Deployment policy does not allow Omega agent.",
  "allow the Omega agent template on this deployment",
  "Can't create sandboxes: the templates are restricted on this deployment.",
  imageSubtitle,
);

const surfaces = [
  ["list", "list", "list"],
  ["Settings", "settings", "settings"],
  ["drawer", "list", "creation"],
];

describe("template refusal and the already-open drawer", () => {
  it("L104 preserves the exact missing-image cause across admin and member projections", () => {
    expect(resolve(f.evidence(f.c6), f.admin)).toStrictEqual(imageAdmin);
    expect(resolve(f.evidence(f.c6), f.member)).toStrictEqual(
      asMember(imageAdmin),
    );
  });

  it("L111 omits saved template names when no stored membership is proved", () => {
    const current = {
      ...f.c6,
      offer: {
        offeredIds: { size: ["small"], template: null },
        storedCount: { size: 1, template: 1 },
        requiresEdit: true,
      },
    };
    expect(resolve(f.evidence(current))).toStrictEqual(imageAdmin);
  });

  it("L124 offers the different fitting Base template and targets Templates", () => {
    const next = { ...f.base, available: false, refusedBy: "workspace" };
    const current = withRepairs(
      {
        ...imageFull,
        caps: { ...imageFull.caps, templates: [f.omegaAgent, next] },
      },
      [
        {
          ...sizeRepair,
          kind: "offer-template",
          excludedIds: { size: [], template: ["base"] },
        },
      ],
    );
    const expected = templateEditModel(
      "TEMPLATE_NONE",
      imageTitle,
      imageSentence,
      "offer the Base template so people can create a sandbox",
      "Blocked templates in the workspace offer: Omega agent.\n",
      imageReason,
      imageSubtitle,
    );
    expect(resolve(f.evidence(current))).toStrictEqual(expected);
  });

  it("L126 asks for the independently proven size change without exposing a Settings link", () => {
    const needsSmall = { ...fitBlock, minimumSizeId: f.small.id };
    const excludedSmall = {
      ...f.small,
      available: false,
      refusedBy: "workspace",
    };
    const current = withRepairs(
      {
        ...fitFull,
        offer: null,
        caps: {
          ...fitFull.caps,
          sizes: [excludedSmall],
          defaultSizeId: null,
          templates: [needsSmall],
        },
      },
      [
        {
          ...sizeRepair,
          pair: { ...f.pair, templateId: needsSmall.id },
          requiresEditEvidence: false,
        },
      ],
    );
    const expected = f.editModel(
      "TEMPLATE_NONE",
      "No available sandbox size fits the template(s)",
      "Omega agent needs at least Small, but no compatible size is available to use.",
      "offer Small so Omega agent can run",
      "",
      "Can't create sandboxes: no compatible template can run.",
      "Review sandbox templates and the sizes they need.",
    );
    expect(
      resolve(
        f.evidence(current, { component: "creation", surface: "drawer" }),
        f.member,
      ),
    ).toStrictEqual(modelForComponent(workspaceMember(expected), "creation"));
  });

  it.each([
    [false, imageSentence],
    [true, imageNext],
  ])(
    "L127 preserves the missing-image fact when the changed drawer body visibility is %s",
    (bodyVisible, line) => {
      const input = f.confirmed(f.c6, {
        component: "creation",
        previousIdentity: f.c4.identity,
      });
      const model = resolve({
        ...input,
        held: f.c4,
        interactions: { ...input.interactions, bodyVisible },
      });
      expect(model).toStrictEqual(
        checkResult(imageAdmin, "changed", [changed, line], "creation"),
      );
    },
  );

  it("L129 uses the offered image blocker rather than a different unoffered template fit issue", () => {
    expect(resolve(f.confirmed(imageFull))).toStrictEqual(
      checkResult(
        {
          ...imageAdmin,
          request: {
            ...imageAdmin.request,
            text: imageAdmin.request.text.replace(
              `\nPlease ${imageChange}.`,
              `\nBlocked templates in the workspace offer: Omega agent.\nPlease ${imageChange}.`,
            ),
          },
        },
        "same",
        [blocked, imageNext],
      ),
    );
  });

  it("L131 generates a complete installation request without a disclosure interaction", () => {
    const current = f.forScope(f.c6, "settings");
    const model = resolve(
      f.evidence(current, { component: "settings", surface: "settings" }),
    );
    expect(model).toStrictEqual(modelForComponent(imageAdmin, "settings"));
    expect(model.request.text).toBe(
      `Workspace: Example Lab\nThe sandbox host doesn't have the image for Omega agent.\nPlease install the image for Omega agent on the sandbox host.\nChecked at: ${f.t}`,
    );
  });

  it("L133 does not treat a fitting-looking form as an image-policy bypass of the hard marker", () => {
    // Image policy is a local field, not usable admission evidence. Even a
    // fitting-looking catalogue pair cannot bypass a current template marker.
    const current = f.forScope(
      {
        ...f.c7,
        caps: { ...f.c7.caps, createRefusal: f.marker("template", true) },
        wire: f.wire({ marker: "other-create-refusal" }),
      },
      "settings",
    );
    const model = resolve(
      f.evidence(current, { component: "settings", surface: "settings" }),
    );
    expect(model).toMatchObject({
      cause: "TEMPLATE_NONE",
      title: "No usable sandbox template is available",
      canCreateNow: false,
      createReason: "Can't create sandboxes: no usable template is available.",
    });
  });

  it.each(
    surfaces.flatMap(([surface, kind, component]) => [
      [surface, kind, component, "admin", f.admin, restrictedAdmin],
      [surface, kind, component, "member", f.member, asMember(restrictedAdmin)],
    ]),
  )(
    "L156 keeps the policy-restriction title on %s (%s scope, %s check) for %s",
    (surface, kind, component, _role, viewer, expected) => {
      expect(
        resolve(
          f.evidence(f.forScope(restrictedFull, kind), {
            surface: surface.toLowerCase(),
            component,
          }),
          viewer,
        ),
      ).toStrictEqual(modelForComponent(expected, component));
    },
  );

  it.each(
    surfaces.flatMap(([surface, kind, component]) => [
      [
        "image limit",
        surface,
        kind,
        component,
        limitFull,
        "A template image exceeds the size limit",
      ],
      [
        "size fit",
        surface,
        kind,
        component,
        fitFull,
        "No available sandbox size fits the template(s)",
      ],
      [
        "ambiguous block",
        surface,
        kind,
        component,
        ambiguousFull,
        "No usable sandbox template is available",
      ],
    ]),
  )(
    "R2-COPY-C6-TITLE picks the exact %s title on the %s",
    (_variant, surface, kind, component, current, expected) => {
      const input = f.evidence(f.forScope(current, kind), {
        surface: surface.toLowerCase(),
        component,
      });
      for (const viewer of kind === "settings"
        ? [f.admin]
        : [f.admin, f.member]) {
        const model = resolve(input, viewer);
        expect(model).toMatchObject({
          cause: "TEMPLATE_NONE",
          title: expected,
          canCreateNow: false,
        });
      }
    },
  );

  it.each([
    [
      "size fit",
      fitFull,
      "No available size meets the blocked templates' requirements.",
      "make a compatible size available for at least one blocked template",
      "Check again after a compatible sandbox size is available.",
    ],
    [
      "image limit",
      limitFull,
      "The image for Omega agent exceeds this deployment's image size limit.",
      "make an image for Omega agent available within this deployment's size limit",
      "Check again after the image for Omega agent fits the size limit.",
    ],
  ])(
    "R3-COPY-S8-TOO-BIG gives distinct same-answer guidance for %s",
    (_name, current, sentence, change, line) => {
      const model = resolve(f.confirmed(current, { component: "creation" }));
      expect(model).toMatchObject({
        body: [sentence, f.depLine(change)],
        primary: f.depCopy,
        destination: "deployment",
        change,
        check: {
          component: "creation",
          outcome: "same",
          lines: [blocked, line],
          secondary: null,
        },
      });
    },
  );
});

describe("admission proof and independent visible cap", () => {
  it("L083 keeps the refusal authoritative when a separate cap is also reached", () => {
    const current = {
      ...f.c4,
      cap: { visibleActiveCount: 1, maxActiveSandboxes: 1 },
    };
    expect(resolve(f.confirmed(current))).toStrictEqual(
      checkResult(f.fullSizeAdmin, "same", [
        blocked,
        "Open Sandbox settings to offer Small so people can create a sandbox.",
      ]),
    );
  });

  it.each([
    [
      "size",
      f.c4,
      f.fullSizeAdmin,
      "Open Sandbox settings to offer Small so people can create a sandbox.",
    ],
    ["template", f.c6, imageAdmin, imageNext],
  ])(
    "L085 shows the timed same %s refusal and one next step in the drawer",
    (_name, current, expected, next) => {
      expect(
        resolve(f.confirmed(current, { component: "creation" })),
      ).toStrictEqual(
        checkResult(expected, "same", [blocked, next], "creation"),
      );
    },
  );

  it.each([
    [
      "before refusal",
      f.readReady("list"),
      { ...f.blank("creation"), cause: "READY", canCreateNow: true },
    ],
    ["after refusal", f.c6, modelForComponent(imageAdmin, "creation")],
  ])(
    "L087 returns only the active drawer recovery primary %s",
    (_name, current, expected) => {
      expect(
        resolve(
          f.evidence(current, { surface: "drawer", component: "creation" }),
        ),
      ).toStrictEqual(expected);
    },
  );

  it.each(
    [
      [
        "scoped hard marker",
        f.marker("template", true),
        "TEMPLATE_NONE",
        "Can't create sandboxes: no usable template is available.",
      ],
      [
        "incomplete proof of full template block",
        f.marker("template"),
        "NEUTRAL",
        f.unavailableReason,
      ],
      [
        "unknown hard marker",
        { ...f.marker("unknown"), code: null },
        "NEUTRAL",
        f.unavailableReason,
      ],
    ].flatMap(([name, createRefusal, cause, createReason]) => [
      [name, "list", "list", createRefusal, cause, createReason],
      [name, "drawer", "creation", createRefusal, cause, createReason],
    ]),
  )(
    "L130 lets a %s dominate fitting saved Base on the %s",
    (_name, surface, component, createRefusal, cause, createReason) => {
      const current = {
        ...f.c7,
        caps: { ...f.c7.caps, createRefusal },
        wire: f.wire({ marker: "other-create-refusal" }),
      };
      const model = resolve(f.evidence(current, { surface, component }));
      expect(model).toMatchObject({ cause, canCreateNow: false, createReason });
      expect(JSON.stringify(model)).not.toContain("offer the Base template");
      expect(model.primary).toStrictEqual(f.depCopy);
    },
  );

  it.each([
    ["unknown fit", { ...f.pair, fit: "unknown" }],
    ["incompatible fit", { ...f.pair, fit: "incompatible" }],
    ["invalid form", { ...f.pair, formValid: false }],
    ["different but excluded template", { ...f.pair, templateId: "excluded" }],
    ["unavailable saved template", { ...f.pair, templateId: f.omegaAgent.id }],
  ])("L130 never treats %s as an admitted mixed pair", (_name, pair) => {
    const current = {
      ...f.c7,
      caps: {
        ...f.c7.caps,
        templates: [
          ...f.c7.caps.templates,
          {
            ...f.base,
            id: "excluded",
            available: false,
            refusedBy: "workspace",
          },
        ],
      },
      candidates: { ...f.noCandidates, pairs: [pair] },
    };
    expect(resolve(f.evidence(current))).toStrictEqual({
      ...f.blank(),
      cause: "READY",
      createReason: availabilityUnknown,
    });
  });

  const mixed = [
    ["sizes", f.c5, f.mixedSizeAdmin, mixedSizeLines],
    ["templates", f.c7, mixedTemplateAdmin, mixedTemplateLines],
  ];

  it("L130 does not blend a current ordinary list answer with retained mixed membership", () => {
    const current = f.readReady("list");
    const input = f.evidence(current, { held: f.c5 });
    expect(resolve(input)).toStrictEqual({
      ...f.blank(),
      cause: "READY",
      canCreateNow: true,
    });
  });

  it("L130 prefers the size diagnosis when both mixed dimensions are equally proven", () => {
    const current = {
      ...f.c5,
      caps: { ...f.c5.caps, templates: f.c7.caps.templates },
      offer: {
        ...f.c5.offer,
        offeredIds: {
          ...f.c5.offer.offeredIds,
          template: f.c7.offer.offeredIds.template,
        },
        storedCount: { size: 2, template: 2 },
      },
      candidates: {
        ...f.c5.candidates,
        repairs: [...f.c5.candidates.repairs, ...f.c7.candidates.repairs],
      },
    };
    expect(resolve(f.confirmed(current))).toMatchObject({
      cause: "SIZE_SOME",
      title: f.mixedSizeAdmin.title,
      body: f.mixedSizeAdmin.body,
      primary: f.settings,
      canCreateNow: true,
      check: { outcome: "same", lines: mixedSizeLines },
    });
  });

  it.each([1, 10])(
    "R3-B1-NO-CAP-PROOF scopes list readiness at a visible count of zero and max %s",
    (maxActiveSandboxes) => {
      const current = {
        ...f.readReady("list"),
        cap: { visibleActiveCount: 0, maxActiveSandboxes },
      };
      const input = f.confirmed(current, { previousIdentity: f.c1.identity });
      expect(resolve(input, f.admin)).toStrictEqual(
        f.readyModel("list", listReady),
      );
      expect(resolve(input, f.member)).toStrictEqual(
        f.readyModel("list", listReady),
      );
    },
  );

  it.each(
    mixed.flatMap(([name, current, expected, lines]) =>
      [1, 10].map((max) => [name, max, current, expected, lines]),
    ),
  )(
    "R3-B1-NO-CAP-PROOF permits admitted %s at visible count zero and max %s without claiming capacity",
    (_name, maxActiveSandboxes, source, expected, lines) => {
      const current = {
        ...source,
        cap: { visibleActiveCount: 0, maxActiveSandboxes },
      };
      expect(resolve(f.confirmed(current))).toStrictEqual(
        checkResult(expected, "same", lines),
      );
    },
  );

  it.each(mixed)(
    "R3-B1-NO-CAP-PROOF keeps ordinary readiness for a member without independent %s offer evidence",
    (_name, source) => {
      const current = {
        ...source,
        cap: { visibleActiveCount: 0, maxActiveSandboxes: 10 },
      };
      const input = f.confirmed(current);
      expect(resolve(input, f.member)).toStrictEqual(
        f.readyModel("list", listReady),
      );
    },
  );

  it.each(mixed)(
    "R3-B1-NO-CAP-PROOF gives the same entry and timed result for independently proven %s",
    (_name, source, expected, lines) => {
      const current = {
        ...source,
        offer: { ...source.offer, requiresEdit: false },
        candidates: {
          ...source.candidates,
          repairs: source.candidates.repairs.map((repair) => ({
            ...repair,
            requiresEditEvidence: false,
          })),
        },
      };
      const input = f.confirmed(current);
      expect(resolve(input, f.admin)).toStrictEqual(
        checkResult(expected, "same", lines),
      );
      expect(resolve(input, f.member)).toStrictEqual(
        checkResult(workspaceMember(expected), "same", lines),
      );
    },
  );

  const unprovedCaps = [
    ["count", { visibleActiveCount: null, maxActiveSandboxes: 1 }],
    ["limit", { visibleActiveCount: 0, maxActiveSandboxes: null }],
    ["count and limit", { visibleActiveCount: null, maxActiveSandboxes: null }],
  ];

  it.each(
    mixed.flatMap(([name, current, expected, lines]) =>
      unprovedCaps.map(([capName, cap]) => [
        name,
        capName,
        current,
        expected,
        lines[0],
        cap,
      ]),
    ),
  )(
    "R3-B1-NO-CAP-PROOF disables mixed %s entry when the %s is unknown",
    (_name, _capName, source, expected, firstLine, cap) => {
      const current = { ...source, cap };
      expect(resolve(f.confirmed(current))).toStrictEqual(
        checkResult(
          {
            ...expected,
            canCreateNow: false,
            createReason: availabilityUnknown,
          },
          "same",
          [firstLine, availabilityUnknown],
        ),
      );
    },
  );

  it.each(mixed)(
    "S7-CAP-TRANSITION keeps the %s diagnosis and fix across arrival and clearance of the cap",
    (_name, below, expected, lines) => {
      const capped = {
        ...below,
        identity: `${below.identity}-capped`,
        cap: { visibleActiveCount: 1, maxActiveSandboxes: 1 },
      };
      const limited = {
        ...expected,
        canCreateNow: false,
        createReason: capReason(1),
      };
      expect(resolve(f.confirmed(below))).toStrictEqual(
        checkResult(expected, "same", lines),
      );
      expect(
        resolve(f.confirmed(capped, { previousIdentity: below.identity })),
      ).toStrictEqual(checkResult(limited, "changed", [changed, capLines[1]]));
      expect(resolve(f.confirmed(capped))).toStrictEqual(
        checkResult(limited, "same", capLines),
      );
      expect(
        resolve(f.confirmed(below, { previousIdentity: capped.identity })),
      ).toStrictEqual(checkResult(expected, "changed", [changed, lines[1]]));
      expect(resolve(f.confirmed(below))).toStrictEqual(
        checkResult(expected, "same", lines),
      );
    },
  );

  it("S7-CAP-TRANSITION uses the known maximum rather than the larger visible count", () => {
    const capped = {
      ...f.c7,
      cap: { visibleActiveCount: 3, maxActiveSandboxes: 2 },
    };
    expect(resolve(f.confirmed(capped))).toStrictEqual(
      checkResult(
        {
          ...mixedTemplateAdmin,
          canCreateNow: false,
          createReason: capReason(2),
        },
        "same",
        capLines,
      ),
    );
  });
});

describe("promoted POST facts and non-promotable failures", () => {
  it.each(
    [409, 503].flatMap((status) => [
      ["admin", status, f.admin],
      ["member", status, f.member],
    ]),
  )(
    "BS-POST-DRAWER promotes a proven deployment-wide reason for %s on HTTP %s",
    (_name, status, viewer) => {
      const prior = f.confirmed(f.readReady("list"), { component: "creation" });
      const current = f.answer("posted-upgrade", {
        source: "create",
        issue: { issuedAt: 102, sequence: 3 },
        checkedAt: f.epoch + 30_000,
        wire: {
          ...canonical("upgrade", status).wire,
          operation: "create",
          create: "full-scope",
        },
      });
      const expected = viewer.canEdit ? f.reasonAdmin : asMember(f.reasonAdmin);
      expect(
        resolve({ ...prior, current, held: prior.current }, viewer),
      ).toStrictEqual({
        ...modelForComponent(expected, "creation"),
        request: {
          ...expected.request,
          text: expected.request.text.replace(f.t, "27 Nov 2026, 14:32:45 UTC"),
        },
      });
      const supported = f.confirmed(f.readReady("list"), {
        component: "creation",
        previousIdentity: current.identity,
        issue: { issuedAt: 103, sequence: 4 },
      });
      expect(resolve({ ...supported, held: current }, viewer)).toStrictEqual({
        ...f.readyModel("creation", listReady),
        canCreateNow: true,
      });
    },
  );

  it.each([
    ["bare 503", 503, "bare-503", "http"],
    ["network-on restriction", 409, "network-on-only", "http"],
    ["selected source failure", 409, "local", "http"],
    ["quota failure", 429, "local", "http"],
    ["validation failure", 422, "local", "http"],
    ["mint failure", null, "local", "session"],
    ["transport failure", null, "local", "transport"],
  ])(
    "BS-POST-DRAWER does not project a shared block for a local %s",
    (_name, status, create, origin) => {
      const current = f.answer("not-promotable", {
        source: "create",
        wire: f.wire({ operation: "create", origin, status, create }),
      });
      const input = f.evidence(current, {
        component: "creation",
        surface: "drawer",
      });
      expect(resolve(input)).toStrictEqual(f.blank("creation"));
      expect(resolve({ ...input, current: f.readReady("list") })).toStrictEqual(
        { ...f.blank("creation"), cause: "READY", canCreateNow: true },
      );
    },
  );
});

describe("phase 1 gate evidence regressions", () => {
  const excludedSmall = {
    ...f.small,
    available: false,
    refusedBy: "workspace",
  };
  const medium = { ...f.small, id: "medium", label: "Medium" };
  const baseNeedsSmall = {
    ...f.base,
    available: false,
    refusedBy: "size",
  };

  it.each([
    ["fitting Medium", [medium], [medium.id], false],
    [
      "unavailable Medium",
      [{ ...medium, available: false }],
      [medium.id],
      true,
    ],
    [
      "Medium with unknown availability",
      [{ ...medium, available: null }],
      [medium.id],
      false,
    ],
    ["an unchecked Medium", [medium], [], true],
    ["a checked size absent from the catalog", [medium], ["xl"], false],
    ["unreadable membership", [medium], null, false],
  ])(
    "L111 requires saved fit evidence before using workspace-offer wording: %s",
    (_name, sizes, offeredSizes, savedMismatch) => {
      const source = f.templateBlock("size-fit", [baseNeedsSmall]);
      const current = {
        ...source,
        caps: { ...source.caps, sizes: [excludedSmall, ...sizes] },
        offer: {
          ...source.offer,
          offeredIds: { ...source.offer.offeredIds, size: offeredSizes },
        },
      };
      const sentence = savedMismatch
        ? "Base needs at least Small, but this workspace doesn't offer a compatible size."
        : "Base needs at least Small, but no compatible size is available to use.";
      const model = resolve(f.evidence(current));
      expect(model.body[0]).toBe(sentence);
      expect(model.request.text).toContain(`\n${sentence}\n`);
      expect(model.canCreateNow).toBe(false);
    },
  );

  it("L111 proves the saved fit mismatch when every checked size is below the minimum", () => {
    const source = f.templateBlock("size-fit", [
      { ...baseNeedsSmall, minimumSizeId: medium.id },
    ]);
    const current = {
      ...source,
      caps: { ...source.caps, sizes: [f.small, medium] },
    };
    expect(resolve(f.evidence(current)).body[0]).toBe(
      "Base needs at least Medium, but this workspace doesn't offer a compatible size.",
    );
  });

  it("L129 diagnoses a checked missing image without treating an unchecked policy row as its cause", () => {
    const missingBase = {
      ...f.base,
      available: false,
      refusedBy: "host",
      findings: [{ ...f.omegaAgent.findings[0], itemId: f.base.id }],
    };
    const current = f.templateBlock(
      null,
      [missingBase, restricted],
      [f.base.id],
    );
    const input = f.confirmed(current, { component: "creation" });
    const admin = resolve(input);
    expect(admin).toMatchObject({
      title: imageTitle,
      body: [
        "The sandbox host doesn't have the image for Base.",
        f.depLine("install the image for Base on the sandbox host"),
      ],
      createReason: imageReason,
      canCreateNow: false,
      check: { outcome: "same", lines: [blocked, imageNext] },
    });
    expect(admin.request.text).not.toContain("Omega agent");
    const member = resolve(input, f.member);
    expect(member.title).toBe("No usable sandbox template is available");
    expect(member.request.text).not.toContain("in the workspace offer");
  });

  it("L156 does not promote one checked policy blocker to the cause of a broader offer", () => {
    const current = f.templateBlock(null, [restricted, f.base]);
    expect(resolve(f.evidence(current))).toMatchObject({
      title: "No usable sandbox template is available",
      canCreateNow: false,
    });
  });

  it("R3-B1-NO-CAP-PROOF keeps ordinary list entry closed without a known visible count", () => {
    const current = {
      ...f.readReady("list"),
      cap: { visibleActiveCount: null, maxActiveSandboxes: 10 },
    };
    expect(resolve(f.confirmed(current))).toStrictEqual({
      ...f.readyModel("list", listReady),
      canCreateNow: false,
      createReason: availabilityUnknown,
    });
  });

  it.each([
    ["size", f.c5],
    ["template", f.c7],
  ])(
    "L130 does not call a configured %s runnable when the ordinary form is unverified",
    (_name, source) => {
      const current = {
        ...source,
        candidates: { ...source.candidates, ordinaryFormUsable: false },
      };
      expect(resolve(f.confirmed(current))).toStrictEqual({
        ...f.readyModel("list", listReady),
        canCreateNow: false,
        createReason: availabilityUnknown,
      });
    },
  );
});

it("BS-AUTH-REVOKE recomputes the held C6 subtype without privileged checked templates", () => {
  const missingBase = {
    ...f.base,
    available: false,
    refusedBy: "host",
    findings: [{ ...f.omegaAgent.findings[0], itemId: f.base.id }],
  };
  const held = f.templateBlock(
    "image-missing",
    [missingBase, restricted],
    [f.base.id],
  );
  const completed = f.confirmed(held, { component: "creation" });
  const input = { ...completed, current: null, held: completed.current };
  const admin = resolveRecovery(input, f.admin);
  expect(admin).toMatchObject({
    title: imageTitle,
    createReason: imageReason,
    check: { outcome: "same", lines: [blocked, imageNext] },
  });
  expect(admin.request.text).toContain(
    "Blocked templates in the workspace offer: Base.",
  );

  const member = resolveRecovery(input, f.member);
  expect(member).toMatchObject({
    cause: "TEMPLATE_NONE",
    title: "No usable sandbox template is available",
    body: [
      "Base is missing its image, and deployment policy does not allow Omega agent.",
      expect.any(String),
    ],
    primary: f.workCopy,
    createReason: "Can't create sandboxes: no usable template is available.",
    canCreateNow: false,
    check: {
      outcome: "same",
      lines: [blocked, "Check again after a usable template is available."],
    },
  });
  expect(member.request.text).not.toContain("in the workspace offer");
  expect(member.request.text).toContain(`Checked at: ${f.t}`);

  const publicImageBlock = f.templateBlock(
    "image-missing",
    [missingBase, f.omegaAgent],
    [f.base.id],
  );
  expect(resolveRecovery(f.evidence(publicImageBlock), f.member).title).toBe(
    imageTitle,
  );
});
