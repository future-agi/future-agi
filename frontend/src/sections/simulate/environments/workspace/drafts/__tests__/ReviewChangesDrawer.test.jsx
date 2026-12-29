import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));

const decide = vi.fn();
const decideReset = vi.fn();
const decideState = {
  mutate: decide,
  isPending: false,
  isError: false,
  error: null,
  variables: undefined,
  reset: decideReset,
};
vi.mock("src/api/simulate-environments/versions", async (importOriginal) => ({
  ...(await importOriginal()),
  useDecideChanges: vi.fn(() => decideState),
  useEnvironmentVersions: vi.fn(() => ({
    data: {
      defaults: { environment: { label: "v1" }, suite: { label: "v2" } },
    },
  })),
}));

// What the shared save flow says, set per test.
const flow = {};
vi.mock("../useDraftSaveFlow", () => ({ default: vi.fn(() => flow) }));

const focusBuilderChat = vi.fn();
vi.mock("../../../buildEnvironment/console/builderChatFocusBus", () => ({
  focusBuilderChat: (...args) => focusBuilderChat(...args),
  subscribeBuilderChatFocus: () => () => {},
}));

const { default: ReviewChangesDrawer } = await import("../ReviewChangesDrawer");
const { useEnvironmentVersions } = await import(
  "src/api/simulate-environments/versions"
);

const change = (overrides) => ({
  id: "tool:refund",
  piece: "environment",
  kind: "tool",
  key: "refund",
  action: "changed",
  patch: [{ op: "add", path: "/note", value: "new" }],
  summary: "Change refund",
  decision: null,
  sources: [],
  depends_on: [],
  graded: true,
  revalidate: ["s1"],
  ...overrides,
});

const setFlow = (changes, overrides = {}) => {
  Object.keys(flow).forEach((key) => delete flow[key]);
  Object.assign(flow, {
    open: true,
    review: { drafts: { environment: { id: "d1", revision: 3 } }, changes },
    reviewQuery: { isLoading: false, isError: false, refetch: vi.fn() },
    needsValidate: true,
    canSaveValidated: false,
    validating: false,
    pending: false,
    onValidate: vi.fn(),
    onSave: vi.fn(),
    onSaveValidated: vi.fn(),
    onDiscard: vi.fn(),
    clearRefusals: vi.fn(),
    ...overrides,
  });
};

const renderDrawer = (props = {}) => {
  const onSaved = vi.fn();
  const onClose = vi.fn();
  const drawer = () => (
    <ReviewChangesDrawer
      open
      env={{ id: "env-1", versioning: { enabled: true } }}
      onClose={onClose}
      onSaved={onSaved}
      {...props}
    />
  );
  const { unmount, rerender } = render(drawer());
  return { onSaved, onClose, unmount, rerender: () => rerender(drawer()) };
};

beforeEach(() => {
  decide.mockReset();
  decideReset.mockReset();
  Object.assign(decideState, {
    mutate: decide,
    isPending: false,
    isError: false,
    error: null,
    variables: undefined,
    reset: decideReset,
  });
  enqueueSnackbar.mockReset();
  focusBuilderChat.mockReset();
});

describe("ReviewChangesDrawer", () => {
  it("represents shared source artifacts as a group while retaining their real decision IDs", async () => {
    const files = [
      "reviewed-source.json",
      "sources/manifest.json",
      "sources/tested-agent.json",
    ].map((key) =>
      change({ id: key, key, kind: "file", summary: "Add " + key }),
    );
    setFlow([...files, change()]);
    renderDrawer({
      addedSources: [{ source_id: "p", filename: "refund-policy.txt" }],
    });
    expect(screen.getByText("refund-policy.txt added")).toBeVisible();
    for (const file of files)
      expect(screen.queryByText(file.summary)).toBeNull();
    expect(screen.getByText("Change refund")).toBeVisible();
    expect(screen.getByText(/^2 of 2 included/)).toBeVisible();
    await userEvent.click(
      screen.getByRole("button", { name: "Accept source changes" }),
    );
    expect(decide.mock.lastCall[0]).toEqual({
      expectedRevisions: { environment: 3 },
      decisions: files.map(({ id }) => ({ id, decision: "accepted" })),
    });
  });

  it("opens an actors file change on the Actors tab, with no chevron when there's nothing to show", async () => {
    const onOpenTab = vi.fn();
    setFlow([
      change({
        id: "file:actors",
        kind: "file",
        key: "actors.json",
        patch: [],
        summary: "Change actors",
      }),
    ]);
    renderDrawer({
      env: { id: "env-1", versioning: { enabled: true }, actorsTab: "list" },
      onOpenTab,
    });
    expect(
      screen.queryByRole("button", { name: "Show the change" }),
    ).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(onOpenTab).toHaveBeenCalledWith("actors", undefined);
  });

  it("rejects a change, with the revisions the person saw, when its box is unticked", async () => {
    const user = userEvent.setup();
    setFlow([change()]);
    renderDrawer();
    const box = screen.getByRole("checkbox", { name: "Include Change refund" });
    expect(box).toBeChecked();
    await user.click(box);
    expect(decide.mock.lastCall[0]).toEqual({
      expectedRevisions: { environment: 3 },
      decisions: [{ id: "tool:refund", decision: "rejected" }],
    });
  });

  it("keeps a rejected change listed, unticked, to tick again until the save", async () => {
    const user = userEvent.setup();
    setFlow([change({ decision: "rejected" })]);
    renderDrawer();
    const box = screen.getByRole("checkbox", { name: "Include Change refund" });
    expect(box).not.toBeChecked();
    await user.click(box);
    // The server only takes accepted or rejected, so ticking it again accepts it.
    expect(decide.mock.lastCall[0].decisions).toEqual([
      { id: "tool:refund", decision: "accepted" },
    ]);
  });

  it("treats a change nobody decided as included", () => {
    setFlow([
      change({ decision: null }),
      change({ id: "tool:b", decision: "accepted" }),
    ]);
    renderDrawer();
    screen
      .getAllByRole("checkbox", { name: /^Include Change refund/ })
      .forEach((box) => expect(box).toBeChecked());
  });

  it("unticks a whole group in one request from its heading", async () => {
    const user = userEvent.setup();
    setFlow([
      change({ id: "tool:a", summary: "Change a" }),
      change({ id: "tool:b", summary: "Change b" }),
    ]);
    renderDrawer();
    await user.click(
      screen.getByRole("checkbox", { name: "Include all Tools" }),
    );
    expect(decide.mock.calls.at(-1)[0]).toEqual({
      expectedRevisions: { environment: 3 },
      decisions: [
        { id: "tool:a", decision: "rejected" },
        { id: "tool:b", decision: "rejected" },
      ],
    });
  });

  it("ticks a group again from its heading, and shows a mixed group as such", async () => {
    const user = userEvent.setup();
    setFlow([
      change({ id: "tool:a", summary: "Change a", decision: "rejected" }),
      change({ id: "tool:b", summary: "Change b" }),
    ]);
    renderDrawer();
    const group = screen.getByRole("checkbox", { name: "Include all Tools" });
    expect(group).toHaveAttribute("data-indeterminate", "true");
    await user.click(group);
    expect(decide.mock.lastCall[0].decisions).toEqual([
      { id: "tool:a", decision: "accepted" },
    ]);
  });

  it("keeps in a group's untick a change a kept one still needs", async () => {
    const user = userEvent.setup();
    setFlow([
      change({ id: "actor:a", kind: "actor", summary: "Added a" }),
      change({
        id: "scenario:s",
        kind: "scenario",
        summary: "Change s",
        depends_on: ["actor:a"],
      }),
    ]);
    renderDrawer();
    await user.click(
      screen.getByRole("checkbox", { name: "Include all Actors" }),
    );
    expect(decide).not.toHaveBeenCalled();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "1 stays in: another change needs it.",
      { variant: "info" },
    );
  });

  it("keeps Discard all in the header menu, behind a confirm", async () => {
    const user = userEvent.setup();
    setFlow([change({ decision: "accepted" })]);
    renderDrawer();
    expect(screen.queryByRole("button", { name: "Discard all" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "More actions" }));
    await user.click(
      screen.getByRole("menuitem", { name: "Discard all changes…" }),
    );
    expect(flow.onDiscard).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(flow.onDiscard).toHaveBeenCalled();
  });

  it("takes the yes for what's still waiting when Validate is pressed", async () => {
    const user = userEvent.setup();
    setFlow([
      change({ id: "tool:a", decision: "accepted" }),
      change({ id: "tool:b" }),
    ]);
    const { rerender } = renderDrawer();
    expect(
      screen.getByRole("button", { name: /^Validate/ }),
    ).not.toHaveAttribute("aria-disabled");
    await user.click(screen.getByRole("button", { name: /^Validate/ }));
    expect(decide.mock.lastCall[0].decisions).toEqual([
      { remaining: true, decision: "accepted" },
    ]);
    expect(flow.onValidate).not.toHaveBeenCalled();
    // Once the server has them, Validate runs on the review it now holds.
    setFlow([
      change({ id: "tool:a", decision: "accepted" }),
      change({ id: "tool:b", decision: "accepted" }),
    ]);
    rerender();
    expect(flow.onValidate).toHaveBeenCalledTimes(1);
  });

  it("holds Validate when every change is rejected", () => {
    setFlow([change({ decision: "rejected" })]);
    renderDrawer();
    expect(screen.getByRole("button", { name: /^Validate/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("validates the decided changes before offering Save", async () => {
    const user = userEvent.setup();
    setFlow([change({ decision: "accepted" })]);
    renderDrawer();
    expect(screen.queryByLabelText(/Name this version/)).toBeNull();
    expect(
      screen.getByText("Checks the changes before you save."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Validate/ }));
    expect(flow.onValidate).toHaveBeenCalled();
  });

  it("suggests a name from the first accepted change and saves with it", async () => {
    const user = userEvent.setup();
    setFlow(
      [change({ decision: "accepted", summary: "Refund window to 14 days" })],
      {
        canSaveValidated: true,
      },
    );
    renderDrawer();
    expect(screen.getByLabelText(/Name this version/)).toHaveValue(
      "Refund window to 14 days",
    );
    await user.click(screen.getByRole("button", { name: /^Save/ }));
    expect(flow.onSaveValidated).toHaveBeenCalledWith(
      "Refund window to 14 days",
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
    flow.onSaveValidated.mock.lastCall[1].onSuccess({
      // Kept as written has no reason: it isn't Active, but it runs.
      not_active: [
        { scenario_key: "a", reason: "not_validated" },
        { scenario_key: "b", reason: null },
      ],
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "1 scenario won't run yet. Their reasons are on the Scenarios tab.",
      { variant: "warning" },
    );
  });

  it("follows the decisions with the suggested name until the person types one", async () => {
    const user = userEvent.setup();
    const ready = { canSaveValidated: true };
    const refund = { id: "tool:a", summary: "Refunds in 14 days" };
    const hours = { id: "tool:b", summary: "Open at 9", decision: "accepted" };
    setFlow(
      [change({ ...refund, decision: "accepted" }), change(hours)],
      ready,
    );
    const { rerender } = renderDrawer();
    const field = () => screen.getByLabelText(/Name this version/);
    expect(field()).toHaveValue("Refunds in 14 days and 1 more");

    setFlow(
      [change({ ...refund, decision: "rejected" }), change(hours)],
      ready,
    );
    rerender();
    expect(field()).toHaveValue("Open at 9");

    await user.clear(field());
    await user.type(field(), "Mine");
    setFlow(
      [change({ ...refund, decision: "accepted" }), change(hours)],
      ready,
    );
    rerender();
    expect(field()).toHaveValue("Mine");

    // Discarded: the next set of changes starts from its own name.
    setFlow([], { open: false });
    rerender();
    setFlow([change(hours)], ready);
    rerender();
    expect(field()).toHaveValue("Open at 9");
  });

  it("drops an earlier refusal when the person decides", async () => {
    const user = userEvent.setup();
    setFlow([change()], { error: "Refused" });
    renderDrawer();
    await user.click(
      screen.getByRole("checkbox", { name: "Include Change refund" }),
    );
    expect(flow.clearRefusals).toHaveBeenCalled();
  });

  it("saves without Validate when the server doesn't ask for it", async () => {
    const user = userEvent.setup();
    setFlow(
      [change({ decision: "accepted", summary: "Refund window to 14 days" })],
      { needsValidate: false },
    );
    renderDrawer();
    expect(screen.queryByRole("button", { name: /^Validate/ })).toBeNull();
    expect(screen.getByLabelText(/Name this version/)).toHaveValue(
      "Refund window to 14 days",
    );
    await user.click(screen.getByRole("button", { name: /^Save/ }));
    expect(flow.onSave).toHaveBeenCalledWith(
      "Refund window to 14 days",
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
    expect(flow.onSaveValidated).not.toHaveBeenCalled();
  });

  it.each([true, false])(
    "holds Save, not Validate, while scenarios are validated (needs Validate: %s)",
    (needsValidate) => {
      setFlow([change({ decision: "accepted" })], {
        needsValidate,
        canSaveValidated: needsValidate,
        scenariosValidating: true,
      });
      const { unmount } = renderDrawer();
      expect(
        screen.getByRole("button", {
          name: /^Save.*Save waits until it finishes\./,
        }),
      ).toHaveAttribute("aria-disabled", "true");
      unmount();
      setFlow([change({ decision: "accepted" })], {
        scenariosValidating: true,
      });
      renderDrawer();
      expect(
        screen.getByRole("button", { name: /^Validate/ }),
      ).not.toHaveAttribute("aria-disabled");
    },
  );

  it.each([
    [false, false, /^Save/],
    [true, false, /^Validate/],
    [true, true, /^Save/],
  ])(
    "holds the draft action until source generation settles",
    async (needsValidate, canSaveValidated, action) => {
      setFlow([change({ decision: "accepted" })], {
        needsValidate,
        canSaveValidated,
      });
      renderDrawer({ sourceHold: "Source scenarios are still generating." });
      const control = screen.getByRole("button", { name: action });
      expect(control).toHaveAttribute("aria-disabled", "true");
      control.focus();
      await userEvent.keyboard("{Enter}");
      expect(flow.onValidate).not.toHaveBeenCalled();
      expect(flow.onSave).not.toHaveBeenCalled();
      expect(flow.onSaveValidated).not.toHaveBeenCalled();
    },
  );

  it("holds a validated Save until the version has a name", async () => {
    const user = userEvent.setup();
    setFlow([change({ decision: "accepted", summary: "Refund window" })], {
      canSaveValidated: true,
    });
    renderDrawer();
    const field = screen.getByLabelText("Name this version");
    expect(screen.getByRole("button", { name: /^Save/ })).not.toHaveAttribute(
      "aria-disabled",
    );
    await user.clear(field);
    expect(screen.getByRole("button", { name: /^Save/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("holds Save for a name over the limit", async () => {
    const user = userEvent.setup();
    setFlow([change({ decision: "accepted", summary: "" })], {
      canSaveValidated: true,
    });
    renderDrawer();
    const field = screen.getByLabelText(/Name this version/);
    await user.click(field);
    await user.paste("x".repeat(81));
    expect(field).toBeInvalid();
    expect(screen.getByRole("button", { name: /^Save/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("names the scenarios a failed validation needs changed", () => {
    setFlow([change({ decision: "accepted" })], {
      validationState: "failed",
      validationNote: "Validation failed. 2 scenarios need a change",
      failedScenarios: ["refund-a", "refund-b"],
    });
    renderDrawer();
    expect(
      screen.getByText(
        "Validation failed. 2 scenarios need a change: refund-a, refund-b",
      ),
    ).toBeInTheDocument();
  });

  it("offers a retry when the review won't load, not an empty list", async () => {
    const user = userEvent.setup();
    setFlow([], {
      review: undefined,
      reviewQuery: { isError: true, refetch: vi.fn() },
    });
    renderDrawer();
    expect(screen.queryByText(/Nothing waiting/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(flow.reviewQuery.refetch).toHaveBeenCalled();
  });

  it("holds a change's box while a kept change needs it", async () => {
    const user = userEvent.setup();
    setFlow([
      change({ id: "actor:a", kind: "actor", summary: "Added a" }),
      change({
        id: "scenario:s",
        kind: "scenario",
        summary: "Change s",
        depends_on: ["actor:a"],
      }),
    ]);
    renderDrawer();
    const needed = screen.getByRole("checkbox", { name: "Include Added a" });
    expect(needed).toHaveAttribute("aria-disabled", "true");
    await user.click(needed);
    expect(decide).not.toHaveBeenCalled();
    expect(
      screen.getByRole("checkbox", { name: "Include Change s" }),
    ).not.toHaveAttribute("aria-disabled");
  });

  it("says a shared source once, on the group heading", () => {
    const at = "2026-12-11T09:23:00Z";
    const sources = [{ origin: "chat", at }];
    setFlow([
      change({ id: "tool:a", summary: "Change a", sources }),
      change({ id: "tool:b", summary: "Change b", sources }),
    ]);
    renderDrawer();
    expect(screen.getAllByText(/^From the builder chat/)).toHaveLength(1);
  });

  it("lists every change in a long group, with no fold", () => {
    setFlow(
      Array.from({ length: 7 }, (_, i) =>
        change({ id: `tool:t${i}`, summary: `Change t${i}` }),
      ),
    );
    renderDrawer();
    expect(screen.getAllByTestId(/^change-/)).toHaveLength(7);
  });

  it("drops the verb and kind a group already says from a row's title", () => {
    setFlow([
      change({
        id: "scenario:s",
        kind: "scenario",
        action: "added",
        summary: "Add scenario refund_late",
      }),
    ]);
    renderDrawer();
    expect(screen.getByText("refund_late")).toBeVisible();
    expect(screen.queryByText("Add scenario refund_late")).toBeNull();
  });

  it.each([
    ["at the message it answered", [{ kind: "message", id: "m2" }], "m2"],
    ["when no message is named", undefined, undefined],
  ])("opens the chat beside it %s", async (_, used, messageId) => {
    const user = userEvent.setup();
    setFlow([change({ sources: [{ origin: "chat", used }] })]);
    const { onClose } = renderDrawer();
    await user.click(screen.getByRole("button", { name: "Open in chat" }));
    expect(focusBuilderChat).toHaveBeenCalledWith(messageId);
    expect(onClose).not.toHaveBeenCalled();
  });

  it.each([
    [
      "its name and row",
      { name: "o.csv", row: 7 },
      "From o.csv · row 7",
      "Open o.csv · row 7",
    ],
    ["no name yet", { row: null }, "From an imported file", "Open"],
  ])("shows a file source with %s", (_, file, line, link) => {
    const used = [{ kind: "file", id: "f-1", ...file }];
    setFlow([change({ sources: [{ origin: "manual", used }] })]);
    renderDrawer();
    expect(screen.getByText(line)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: link })).toBeInTheDocument();
  });

  it("holds Validate and Discard while the builder is working", async () => {
    setFlow([change({ decision: "accepted" })]);
    renderDrawer({ busy: true });
    expect(screen.getByRole("button", { name: /^Validate/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(
      screen.getByRole("menuitem", { name: "Discard all changes…" }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("shows validation warnings for kept_as_written and dropped scenarios before saving", () => {
    setFlow([change({ decision: "accepted" })], {
      canSaveValidated: true,
      validationState: "ready",
      droppedScenarios: ["refund_dup"],
      keptAsWrittenScenarios: [
        {
          key: "cancel_late",
          warning: "policy_conflict",
          warningText:
            "Kept as written: a model judged its expected outcome may contradict a cited rule.",
        },
      ],
    });
    renderDrawer();

    const alert = screen.getByTestId("validation-warnings");
    expect(alert).toHaveTextContent("Dropped during validation: refund_dup");
    expect(alert).toHaveTextContent("cancel_late: Kept as written");
  });

  // T-F1
  it("disables decision checkboxes and Validate while a decision request is in flight", () => {
    decideState.isPending = true;
    setFlow([change()]);
    renderDrawer();

    const groupBox = screen.getByRole("checkbox", {
      name: "Include all Tools",
    });
    const rowBox = screen.getByRole("checkbox", {
      name: "Include Change refund",
    });
    const validate = screen.getByRole("button", { name: "Validate 1 change" });
    expect(groupBox).toBeDisabled();
    expect(rowBox).toBeDisabled();
    expect(validate).toBeDisabled();
    expect(validate).toHaveAttribute("aria-busy", "true");

    fireEvent.click(groupBox);
    fireEvent.click(rowBox);
    fireEvent.click(validate);
    expect(decide).not.toHaveBeenCalled();
  });

  // T-F2
  it("shows an inline network alert with Try again when deciding fails to reach the server", () => {
    decideState.isError = true;
    decideState.error = {
      transportCode: "ERR_NETWORK",
      message: "Network Error",
    };
    decideState.variables = {
      decisions: [{ remaining: true, decision: "accepted" }],
    };
    setFlow([change()]);
    renderDrawer();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn't reach the server, so your decisions may not have been recorded. Try again.",
    );
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });

  // T-F3
  it("resets without re-submitting on Retry when the server already recorded all decisions", async () => {
    const user = userEvent.setup();
    decideState.isError = true;
    decideState.error = {
      transportCode: "ERR_NETWORK",
      message: "Network Error",
    };
    decideState.variables = {
      decisions: [{ remaining: true, decision: "accepted" }],
    };
    const refetch = vi.fn().mockResolvedValue({
      data: {
        drafts: { environment: { id: "d1", revision: 3 } },
        changes: [change({ decision: "accepted" })],
        counts: { total: 1, accepted: 1, rejected: 0, undecided: 0 },
      },
    });
    setFlow([change()], {
      reviewQuery: { isLoading: false, isError: false, refetch },
    });
    renderDrawer();

    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
    expect(decideReset).toHaveBeenCalled();
    expect(decide).not.toHaveBeenCalled();
  });

  // T-F4
  it("resends decisions with refetched revisions on Retry when changes remain undecided", async () => {
    const user = userEvent.setup();
    decideState.isError = true;
    decideState.error = {
      transportCode: "ERR_NETWORK",
      message: "Network Error",
    };
    decideState.variables = {
      decisions: [{ remaining: true, decision: "accepted" }],
    };
    const refetch = vi.fn().mockResolvedValue({
      data: {
        drafts: {
          suite: { id: "s1", revision: 3 },
          environment: { id: "e1", revision: 2 },
        },
        changes: [change({ decision: null })],
        counts: { total: 1, accepted: 0, rejected: 0, undecided: 1 },
      },
    });
    setFlow([change()], {
      reviewQuery: { isLoading: false, isError: false, refetch },
    });
    renderDrawer();

    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
    expect(decide).toHaveBeenCalledWith({
      expectedRevisions: { suite: 3, environment: 2 },
      decisions: [{ remaining: true, decision: "accepted" }],
    });
  });

  // T-F5
  it.each([
    [
      "draft_changed",
      "Someone changed these edits a moment ago; review them and save again",
    ],
    [
      "draft_busy",
      "These changes are being edited right now. Try again in a moment.",
    ],
    [
      "review_stale",
      "The changes moved since you reviewed them. Review them again.",
    ],
  ])(
    "renders readable copy for %s refusals instead of the raw error code",
    (code, expectedCopy) => {
      decideState.isError = true;
      decideState.error = { error: code, statusCode: 409 };
      setFlow([change()]);
      renderDrawer();

      const alert = screen.getByRole("alert");
      expect(alert).toHaveTextContent(expectedCopy);
      expect(alert).not.toHaveTextContent(code);
    },
  );

  // T-F6
  it("shows an inline refresh error with Try again when refetch fails with cached review data", async () => {
    const user = userEvent.setup();
    const refetch = vi.fn();
    setFlow([change()], {
      reviewQuery: { isLoading: false, isError: true, refetch },
    });
    renderDrawer();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn't refresh the changes. What's shown may be out of date.",
    );
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  // T-F7
  it("unlocks Validate once a rejected change is included again", () => {
    setFlow([change({ decision: "rejected" })]);
    const { rerender } = renderDrawer();
    expect(
      screen.getByRole("button", { name: /^Validate/ }),
    ).toHaveAttribute("aria-disabled", "true");

    setFlow([change({ decision: "accepted" })]);
    rerender();
    expect(
      screen.getByRole("button", { name: "Validate 1 change" }),
    ).not.toHaveAttribute("aria-disabled");
  });

  it("shows the server message rather than network copy for HTTP refusals that carry axios transportCode", () => {
    decideState.isError = true;
    decideState.error = {
      statusCode: 503,
      transportCode: "ERR_BAD_RESPONSE",
      error: "version_storage_unavailable",
      message: "Couldn't read this version from storage. Try again in a moment.",
    };
    setFlow([change()]);
    renderDrawer();

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(
      "Couldn't read this version from storage. Try again in a moment.",
    );
    expect(alert).not.toHaveTextContent("Couldn't reach the server");
  });

  it("disables decision and retry controls while Retry is refetching the review", async () => {
    const user = userEvent.setup();
    decideState.isError = true;
    decideState.error = {
      transportCode: "ERR_NETWORK",
      message: "Network Error",
    };
    decideState.variables = {
      decisions: [{ remaining: true, decision: "accepted" }],
    };
    let resolveRefetch;
    const refetch = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveRefetch = resolve;
        }),
    );
    setFlow([change()], {
      reviewQuery: { isLoading: false, isError: false, refetch },
    });
    renderDrawer();

    await user.click(screen.getByRole("button", { name: "Try again" }));

    const groupBox = screen.getByRole("checkbox", {
      name: "Include all Tools",
    });
    const rowBox = screen.getByRole("checkbox", {
      name: "Include Change refund",
    });
    const validate = screen.getByRole("button", { name: "Validate 1 change" });
    expect(groupBox).toBeDisabled();
    expect(rowBox).toBeDisabled();
    expect(validate).toBeDisabled();
    expect(screen.getByRole("button", { name: "Try again" })).toBeDisabled();

    fireEvent.click(rowBox);
    fireEvent.click(validate);
    expect(decide).not.toHaveBeenCalled();

    resolveRefetch({
      data: {
        drafts: { environment: { id: "d1", revision: 3 } },
        changes: [change({ decision: "accepted" })],
        counts: { total: 1, accepted: 1, rejected: 0, undecided: 0 },
      },
    });
    await vi.waitFor(() => expect(decideReset).toHaveBeenCalled());
  });

  it("says in the footer what Save makes and that past runs keep their version", () => {
    vi.mocked(useEnvironmentVersions).mockReturnValue({
      data: {
        defaults: { environment: { label: "v3" }, suite: { label: "v2" } },
      },
    });
    setFlow([
      change({ id: "rule:a", kind: "rule", key: "a", revalidate: ["s1"] }),
      change({ id: "rule:b", kind: "rule", key: "b", revalidate: ["s2"] }),
    ]);
    renderDrawer();
    expect(
      screen.getByText(
        "Environment spec edit → new version · 2 scenarios rechecked",
      ),
    ).toBeVisible();
    expect(screen.getByText("Runs on v3 stay on v3.")).toBeVisible();
  });

  it("lists the hand edits above the change groups", () => {
    setFlow([change()], {
      drafts: {
        environment: {
          id: "d1",
          revision: 3,
          handEdits: [
            {
              id: "0123456789abcdef0123456789abcdef",
              kind: "tool",
              op: "edit",
              summary: "Changed the effects of refund",
              at: "2026-12-22T09:00:00Z",
              by: "Asha",
            },
          ],
        },
      },
    });
    renderDrawer();
    const list = screen.getByRole("region", { name: "Edits by hand" });
    expect(
      within(list).getByText("Changed the effects of refund"),
    ).toBeVisible();
    const tools = screen.getByRole("region", { name: "Tools" });
    expect(
      list.compareDocumentPosition(tools) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});
