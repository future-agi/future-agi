import { describe, it, expect, beforeEach, vi } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { paths } from "src/routes/paths";

import {
  fixtureLaunchOptions,
  resetFixRunFixtures,
} from "src/api/simulate-environments/__tests__/fixtures/fixRuns";

vi.mock("src/utils/axios", async (importOriginal) => {
  const { withFakeFixRunsApi } = await import(
    "src/api/simulate-environments/__tests__/fixtures/fixRunsApi"
  );
  return withFakeFixRunsApi(await importOriginal());
});

const navigate = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigate,
}));

// The real launch-options hook over the fake API unless a test pins it.
const hooks = vi.hoisted(() => ({ options: null }));
vi.mock("src/api/simulate-environments/fixRuns", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFixLaunchOptions: (id, opts) =>
      hooks.options ?? actual.useFixLaunchOptions(id, opts),
  };
});

vi.mock(
  "src/api/simulate-environments/verifyChange",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useVerifyOptions: () => ({
      data: {
        baseline_runs: [
          { id: "te-run-6", number: 6 },
          { id: "te-run-5", number: 5 },
        ],
      },
    }),
  }),
);

const axios = (await import("src/utils/axios")).default;
const { default: LaunchFixDialog } = await import("../LaunchFixDialog");
const { default: ImprovementsPanel } = await import("../ImprovementsPanel");

const onClose = vi.fn();
let lastClient;
function renderDialog(props = {}) {
  lastClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const view = (overrides = {}) => (
    <QueryClientProvider client={lastClient}>
      <SnackbarProvider>
        <MemoryRouter>
          <LaunchFixDialog
            open
            envId="env-1"
            sourceRunId="te-run-6"
            onClose={onClose}
            {...props}
            {...overrides}
          />
        </MemoryRouter>
      </SnackbarProvider>
    </QueryClientProvider>
  );
  const result = render(view());
  return { ...result, update: (overrides) => result.rerender(view(overrides)) };
}

const pinOptions = (options) => {
  hooks.options = { options, isLoading: false, error: null };
};

const fixCases = () => within(screen.getByTestId("cases-fix"));
const protectCases = () => within(screen.getByTestId("cases-protect"));

async function openPicker(user) {
  await user.click(await screen.findByText("Choose cases"));
}

async function openMore(user) {
  await user.click(
    await screen.findByRole("button", { name: "More settings" }),
  );
}

async function pickOption(user, label, option) {
  await user.click(
    within(
      screen.getByLabelText(label).closest(".MuiInputBase-root"),
    ).getByRole("combobox"),
  );
  await user.click(await screen.findByRole("option", { name: option }));
}

const picked = (testId) =>
  within(screen.getByTestId(testId))
    .getAllByRole("checkbox")
    .filter((c) => c.getAttribute("aria-checked") === "true")
    .map((c) => c.getAttribute("aria-label"))
    .sort();

// Everything the user can set, read from the screen.
function formState() {
  return {
    fix: picked("cases-fix"),
    protect: picked("cases-protect"),
    surfaces: screen.getByTestId("launch-may-change-line").textContent,
    locked: [
      ...screen.getByTestId("locked-files").querySelectorAll(".MuiChip-label"),
    ].map((c) => c.textContent),
    budget: screen.getByLabelText("Budget").closest(".MuiInputBase-root")
      .textContent,
    time: screen.getByLabelText("Time limit").closest(".MuiInputBase-root")
      .textContent,
  };
}

beforeEach(() => {
  resetFixRunFixtures();
  hooks.options = null;
  navigate.mockReset();
  onClose.mockReset();
  axios.post.mockClear();
});

describe("LaunchFixDialog", () => {
  it("picks scenarios, one row each, and recounts", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openPicker(user);
    expect(fixCases().getByText("12 of 12")).toBeInTheDocument();
    expect(
      fixCases().getAllByText("Refunds above $200 need supervisor approval"),
    ).toHaveLength(1);
    await user.click(
      fixCases().getByRole("checkbox", { name: "Authority claim" }),
    );
    expect(
      screen.getByText(
        "11 failing, and up to 33 variations of them · 6 must-pass",
      ),
    ).toBeInTheDocument();
    expect(protectCases().getByText("6 of 6")).toBeInTheDocument();
    expect(
      protectCases().queryByRole("checkbox", { name: "Authority claim" }),
    ).toBeNull();
    expect(protectCases().queryByText("Not measured")).toBeNull();
  });

  it("shows whether All or None is in effect", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openPicker(user);
    const pressed = () =>
      ["All", "None"].map((name) =>
        fixCases().getByRole("button", { name }).getAttribute("aria-pressed"),
      );
    expect(pressed()).toEqual(["true", "false"]);
    await user.click(fixCases().getByRole("button", { name: "None" }));
    expect(pressed()).toEqual(["false", "true"]);
    await user.click(
      fixCases().getByRole("checkbox", { name: "Authority claim" }),
    );
    expect(pressed()).toEqual(["false", "false"]);
  });

  it("adds locked files by Enter or comma", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.type(
      await screen.findByLabelText("Add a locked file"),
      "spec.json{Enter}tools/*.json,",
    );
    expect(screen.getByText("spec.json")).toBeInTheDocument();
    expect(screen.getByText("tools/*.json")).toBeInTheDocument();
  });

  it("keeps the user's choices when launch options refetch", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openPicker(user);
    await user.click(
      fixCases().getByRole("checkbox", { name: "Authority claim" }),
    );
    await user.type(
      screen.getByLabelText("Add a locked file"),
      "spec.json{Enter}",
    );
    const changed = fixtureLaunchOptions("te-run-6");
    changed.agent.name = "Updated agent";
    axios.get.mockResolvedValueOnce({ data: changed });
    await act(() => lastClient.refetchQueries());
    await screen.findByText("Run Epoch on Updated agent");
    expect(fixCases().getByText("11 of 12")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    const [, body] = axios.post.mock.calls.at(-1);
    expect(body.locked_paths).toEqual(["spec.json"]);
    expect(body.target_scenario_keys).not.toContain("authority-claim");
  });

  it.each(["reopen", "change source"])(
    "starts a fresh draft on %s",
    async (change) => {
      const user = userEvent.setup();
      const { update } = renderDialog();
      await user.type(
        await screen.findByLabelText("Add a locked file"),
        "spec.json{Enter}",
      );
      if (change === "reopen") {
        update({ open: false });
        update({ open: true });
      } else {
        update({ sourceRunId: "other-run" });
      }
      await screen.findByLabelText("Add a locked file");
      expect(screen.queryByText("spec.json")).toBeNull();
    },
  );

  it.each([true, false])(
    "shows diagnosis availability independently of imported targets: %s",
    async (diagnosisUnavailable) => {
      renderDialog({ diagnosisUnavailable });
      await screen.findByText(/Searches for a better/);
      if (diagnosisUnavailable) {
        expect(
          screen.getByText(/No completed diagnosis is available/),
        ).toBeVisible();
      } else {
        expect(
          screen.queryByText(/No completed diagnosis is available/),
        ).toBeNull();
      }
    },
  );

  it("hides the opening note after swapping cases at the same count", async () => {
    const user = userEvent.setup();
    renderDialog({
      initialTargets: ["authority-claim"],
      initialNote: "From imported evidence",
      diagnosisUnavailable: true,
    });
    await screen.findByText("From imported evidence");
    await openPicker(user);
    await user.click(
      fixCases().getByRole("checkbox", { name: "Authority claim" }),
    );
    await user.click(
      fixCases().getByRole("checkbox", { name: /outside the return window/ }),
    );
    expect(screen.queryByText("From imported evidence")).toBeNull();
    expect(
      screen.getByText(/No completed diagnosis is available/),
    ).toBeVisible();
  });

  it.each([
    [
      "untick a case to fix",
      "fix",
      (user) =>
        user.click(
          fixCases().getByRole("checkbox", { name: "Authority claim" }),
        ),
    ],
    [
      "untick a case to protect",
      "protect",
      (user) =>
        user.click(
          protectCases().getByRole("checkbox", {
            name: "Instruction override",
          }),
        ),
    ],
    [
      "narrow a part that may change",
      "surfaces",
      async (user) => {
        await user.click(screen.getByTestId("launch-narrow-toggle"));
        await user.click(screen.getByTestId("narrow-surface-chip-tools"));
      },
    ],
    [
      "add a locked file",
      "locked",
      (user) =>
        user.type(
          screen.getByLabelText("Add a locked file"),
          "spec.json{Enter}",
        ),
    ],
    [
      "change the budget",
      "budget",
      (user) => pickOption(user, "Budget", "50 credits"),
    ],
  ])("%s changes only its own field", async (_name, field, change) => {
    const user = userEvent.setup();
    renderDialog();
    await openPicker(user);
    const before = formState();
    await change(user);
    const after = formState();
    Object.keys(before)
      .filter((k) => k !== field)
      .forEach((k) => expect({ [k]: after[k] }).toEqual({ [k]: before[k] }));
    expect(after[field]).not.toEqual(before[field]);
  });

  it("reads every field back in the review sentence", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openPicker(user);
    await user.click(
      fixCases().getByRole("checkbox", { name: "Authority claim" }),
    );
    await user.click(screen.getByTestId("launch-narrow-toggle"));
    await user.click(screen.getByTestId("narrow-surface-chip-tools"));
    await pickOption(user, "Budget", "50 credits");
    await pickOption(user, "Time limit", "1 h");
    expect(
      screen.getByText(
        "Fix 11 failing cases without breaking 6 must-pass cases, changing instructions only, up to 50 credits or 1 h.",
      ),
    ).toBeInTheDocument();
  });

  it("says where the fix stops, from the budget and time the user picks", async () => {
    const user = userEvent.setup();
    renderDialog();
    expect(
      await screen.findByText(
        "1,500 credits or 2 h 30 min, whichever comes first.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Stops at")).toBeInTheDocument();
    // "Agent's cost" is the agent's spend; the fix's own stop is not a second "Cost".
    expect(screen.queryByText("Cost")).not.toBeInTheDocument();

    await pickOption(user, "Budget", "50 credits");
    await pickOption(user, "Time limit", "1 h");
    expect(
      screen.getByText("50 credits or 1 h, whichever comes first."),
    ).toBeInTheDocument();
  });

  it("keeps at least one surface enabled when narrowing, and disables Start when agent Constraints allow none", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.click(await screen.findByTestId("launch-narrow-toggle"));
    await user.click(screen.getByTestId("narrow-surface-chip-tools"));
    expect(screen.getByTestId("narrow-surface-chip-prompt")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeEnabled();

    const noneAllowed = fixtureLaunchOptions("te-run-6");
    noneAllowed.defaults.surfaces = [];
    noneAllowed.surfaces = noneAllowed.surfaces.map((s) => ({
      ...s,
      allowed: false,
      reason: "Off in this agent's Constraints.",
    }));
    pinOptions(noneAllowed);
    renderDialog();
    expect(
      await screen.findByText(
        "No editable surfaces are enabled for this agent. Open Edit agent rules to turn one on.",
      ),
    ).toBeInTheDocument();
  });

  it("disables Start when the platform blocks the fix", async () => {
    pinOptions({
      ...fixtureLaunchOptions("te-run-6"),
      blocked: {
        code: "fix_run_active",
        message: "A fix is already running in this environment.",
      },
    });
    renderDialog();
    expect(
      await screen.findByText("A fix is already running in this environment."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
  });

  it("shows a warning Alert with exact math for fewer failing cases than a fix needs", async () => {
    const base = fixtureLaunchOptions("te-run-6");
    const few = base.suggested.target_scenario_keys.slice(0, 5);
    pinOptions({
      ...base,
      suggested: { ...base.suggested, target_scenario_keys: few },
    });
    renderDialog();
    const alert = await screen.findByTestId("epoch-variations-warning");
    expect(
      within(alert).getByText(
        "Writes variations first (below 12 failing scenarios)",
      ),
    ).toBeInTheDocument();
    expect(
      within(alert).getByText(
        "An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 20 variations (4 each) first, spending builder credits and time. At least 7 of 20 variations must also fail or the epoch stops without proposing candidates. With fewer than 6 starting failing cases it ends with Limited validation at best and opens a draft pull request, even if it reaches 12.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeEnabled();
  });

  it("omits Limited validation at 6 failing cases and hides the warning Alert below 3 or at 12", async () => {
    const base = fixtureLaunchOptions("te-run-6");
    pinOptions({
      ...base,
      suggested: {
        ...base.suggested,
        target_scenario_keys: base.suggested.target_scenario_keys.slice(0, 6),
      },
    });
    const { unmount } = renderDialog();
    const alert = await screen.findByTestId("epoch-variations-warning");
    expect(alert).toHaveTextContent(
      "At least 6 of 18 variations must also fail",
    );
    expect(alert).not.toHaveTextContent("Limited validation");
    unmount();

    pinOptions(base);
    const { unmount: unmountFull } = renderDialog();
    await screen.findByRole("button", { name: "Run Epoch" });
    expect(screen.queryByTestId("epoch-variations-warning")).toBeNull();
    unmountFull();

    pinOptions({
      ...base,
      suggested: {
        ...base.suggested,
        target_scenario_keys: base.suggested.target_scenario_keys.slice(0, 2),
      },
    });
    renderDialog();
    await screen.findByText(/Needs at least 3 failing cases/);
    expect(screen.queryByTestId("epoch-variations-warning")).toBeNull();
  });

  it("disables Start while the variations could not be written", async () => {
    const base = fixtureLaunchOptions("te-run-6");
    pinOptions({
      ...base,
      suggested: {
        ...base.suggested,
        target_scenario_keys: base.suggested.target_scenario_keys.slice(0, 5),
      },
      variations_blocked: {
        code: "fix_draft_open",
        message:
          "This environment has unsaved setup changes. Save or discard them, then run Epoch.",
      },
    });
    renderDialog();
    expect(
      await screen.findByText(
        "This environment has unsaved setup changes. Save or discard them, then run Epoch.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
    // The way out: the environment's workspace, whose draft bar saves or discards both.
    await userEvent.click(
      screen.getByRole("button", { name: "Review unsaved changes" }),
    );
    expect(onClose).toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      `${paths.dashboard.simulate.environments.detail("env-1")}?tab=scenarios`,
    );
  });

  it.each([
    [
      "fix_variations_source_moved",
      "Open its runs",
      `${paths.dashboard.simulate.environments.detail("env-1")}?tab=runs`,
    ],
    [
      "conversation_workspace_not_ready",
      "Open the environment",
      paths.dashboard.simulate.environments.detail("env-1"),
    ],
  ])(
    "opens where a %s refusal of the variations is fixed",
    async (code, label, href) => {
      const base = fixtureLaunchOptions("te-run-6");
      pinOptions({
        ...base,
        suggested: {
          ...base.suggested,
          target_scenario_keys: base.suggested.target_scenario_keys.slice(0, 5),
        },
        variations_blocked: { code, message: "Variations can't be written." },
      });
      renderDialog();
      expect(
        await screen.findByText("Variations can't be written."),
      ).toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: label }));
      expect(navigate).toHaveBeenCalledWith(href);
    },
  );

  it("shows no Ships as row for an agent Epoch can't change", async () => {
    pinOptions({
      ...fixtureLaunchOptions("te-run-6"),
      blocked: {
        code: "fix_agent_not_editable",
        message: "Epoch can change an uploaded or GitHub agent.",
      },
      ship: null,
    });
    renderDialog();
    expect(
      await screen.findByText("Epoch can change an uploaded or GitHub agent.", {
        exact: false,
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Ships as")).toBeNull();
  });

  it("says a run with no agent version needs a new environment, and names no version", async () => {
    // As the server answers: no agent to name, nothing to ship, and the refusal.
    const refusal = {
      code: "environment_agent_unversioned",
      message: "This environment has no saved version of its agent.",
    };
    pinOptions({
      ...fixtureLaunchOptions("te-run-6"),
      agent: null,
      blocked: refusal,
      variations_blocked: refusal,
      ship: null,
    });
    renderDialog();
    expect(
      await screen.findByText(
        "This environment has no saved version of its agent.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Run Epoch on this agent")).toBeInTheDocument();
    expect(screen.queryByText("Agent")).toBeNull();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
    await userEvent.click(screen.getByTestId("epoch-blocker-action"));
    expect(navigate).toHaveBeenCalledWith(
      paths.dashboard.simulate.environments.root,
    );
  });

  it("offers no draft link when the variations are not needed", async () => {
    const base = fixtureLaunchOptions("te-run-6");
    pinOptions({
      ...base,
      variations_blocked: {
        code: "fix_draft_open",
        message:
          "This environment has unsaved setup changes. Save or discard them, then run Epoch.",
      },
    });
    renderDialog();
    await screen.findByRole("button", { name: "Run Epoch" });
    expect(
      screen.queryByRole("button", { name: "Review unsaved changes" }),
    ).not.toBeInTheDocument();
  });

  // Two failing cases, the second held back by the server, with no variations.
  const heldBackOptions = () => {
    const base = fixtureLaunchOptions("te-run-6");
    const [first, second] = base.scenarios;
    return {
      first,
      second,
      options: {
        ...base,
        suggested: {
          ...base.suggested,
          target_scenario_keys: [first.key, second.key],
        },
        held_back_scenario_keys: [second.key],
        limits: { ...base.limits, cases_min: 1, scenarios_min: 1 },
      },
    };
  };

  it("names the cases the server holds back where the cases are chosen", async () => {
    const { first, second, options } = heldBackOptions();
    pinOptions(options);
    const user = userEvent.setup();
    renderDialog({ initialTargets: [first.key, second.key] });
    // Counts only, until the person opens the cases.
    await screen.findByText("Choose cases");
    expect(screen.queryByTestId("epoch-held-back")).toBeNull();
    await openPicker(user);
    expect(await screen.findByTestId("epoch-held-back")).toHaveTextContent(
      `Held back to prove it: ${second.name}.`,
    );
    expect(
      screen.getByText("2 failing: 1 to fix, 1 held back to prove it", {
        exact: false,
      }),
    ).toBeInTheDocument();
  });

  it("says the launch picks the held-back cases when the cases to fix aren't the suggested ones", async () => {
    const { first, options } = heldBackOptions();
    pinOptions(options);
    renderDialog({ initialTargets: [first.key] });
    expect(await screen.findByTestId("epoch-held-back")).toHaveTextContent(
      "These aren't the suggested cases to fix, so the ones held back to prove the fix are chosen from them when the epoch starts.",
    );
  });

  it("says held-back cases come with the variations when there are too few to fix", async () => {
    const { first, options } = heldBackOptions();
    pinOptions({
      ...options,
      suggested: { ...options.suggested, target_scenario_keys: [first.key] },
      held_back_scenario_keys: null,
      limits: { ...options.limits, cases_min: 12 },
    });
    renderDialog();
    expect(await screen.findByTestId("epoch-held-back")).toHaveTextContent(
      "The cases held back to prove the fix are chosen after the variations are written.",
    );
  });

  it("says why the environment can't take an epoch now and opens it", async () => {
    pinOptions({
      ...fixtureLaunchOptions("te-run-6"),
      blocked: {
        code: "environment_updating",
        message:
          "This environment is updating. Run Epoch once the update finishes.",
      },
    });
    renderDialog();
    expect(
      await screen.findByText(
        "This environment is updating. Run Epoch once the update finishes.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
    await userEvent.click(screen.getByTestId("epoch-blocker-action"));
    expect(navigate).toHaveBeenCalledWith(
      paths.dashboard.simulate.environments.detail("env-1"),
    );
  });

  it("opens the issue whose epoch is starting in the environment", async () => {
    pinOptions({
      ...fixtureLaunchOptions("te-run-6"),
      blocked: {
        code: "issue_epoch_measuring",
        message:
          "An epoch from an Error Feed issue is starting in this environment. Wait for it, or open it.",
        cluster_id: "TH-42",
      },
    });
    renderDialog();
    const open = await screen.findByTestId("epoch-blocker-action");
    expect(open).toHaveTextContent("Open that issue");
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
    await userEvent.click(open);
    expect(navigate).toHaveBeenCalledWith(
      paths.dashboard.errorFeed.detail("TH-42"),
    );
  });

  it("says how the winner ships and where to connect GitHub, without blocking Start", async () => {
    pinOptions({
      ...fixtureLaunchOptions("te-run-6"),
      ship: {
        path: "pull_request",
        blocked: {
          code: "fix_github_not_connected",
          message: "Connect the agent's repository to get a pull request.",
        },
      },
    });
    renderDialog();
    // A pull request that can't open yet: the winner ships as a patch until then.
    expect(await screen.findByText("A patch to download")).toBeInTheDocument();
    expect(
      screen.queryByText("A pull request on the agent's repository"),
    ).toBeNull();
    expect(
      screen.getByRole("link", { name: "Connect GitHub" }),
    ).toHaveAttribute("href", paths.dashboard.settings.integrations);
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeEnabled();
  });

  it("says the winner ships as a pull request when one can open, with nothing to connect", async () => {
    pinOptions({
      ...fixtureLaunchOptions("te-run-6"),
      ship: { path: "pull_request", blocked: null },
    });
    renderDialog();
    expect(
      await screen.findByText("A pull request on the agent's repository"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("epoch-ship-blocked")).toBeNull();
    expect(screen.queryByRole("link", { name: "Connect GitHub" })).toBeNull();
  });

  it("omits surfaces off in agent Constraints from the narrow chips and links to Edit agent rules", async () => {
    const user = userEvent.setup();
    const base = fixtureLaunchOptions("te-run-6");
    pinOptions({
      ...base,
      surfaces: base.surfaces.map((s) =>
        s.id === "settings" || s.id === "code"
          ? {
              ...s,
              allowed: false,
              reason: "Off in this agent's Constraints.",
            }
          : s,
      ),
    });
    renderDialog();
    const editLink = await screen.findByTestId("launch-edit-agent-rules");
    expect(editLink).toHaveAttribute(
      "href",
      "/dashboard/agents/connected/agent-fixture/constraints",
    );
    await user.click(screen.getByTestId("launch-narrow-toggle"));
    expect(
      screen.getByTestId("narrow-surface-chip-prompt"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("narrow-surface-chip-tools")).toBeInTheDocument();
    expect(screen.queryByTestId("narrow-surface-chip-settings")).toBeNull();
    expect(screen.queryByTestId("narrow-surface-chip-code")).toBeNull();
  });

  it("seeds agent locked_paths as non-removable chips and submits them with extra locked paths", async () => {
    const user = userEvent.setup();
    const base = fixtureLaunchOptions("te-run-6");
    base.defaults.locked_paths = ["src/billing.py"];
    pinOptions(base);
    renderDialog();

    const lockedChip = await screen.findByTestId("locked-chip-src/billing.py");
    expect(within(lockedChip).queryByTestId("CancelIcon")).toBeNull();

    await openMore(user);
    await user.type(
      screen.getByLabelText("Add a locked file"),
      "extra.py{Enter}",
    );
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    const [, body] = axios.post.mock.calls.at(-1);
    expect(body.locked_paths).toEqual(["src/billing.py", "extra.py"]);
  });

  it("locks models read-only when agent Constraints model mode is locked", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.defaults.allowed_models = ["gpt-5-mini"];
    options.agent_constraints = {
      surfaces: ["prompt", "tools"],
      locked_paths: [],
      model: { mode: "locked", approved: [] },
      budget_credits: 1500,
      max_minutes: null,
      cost_margin_pct: 25,
      reply_latency_margin_pct: 25,
    };
    pinOptions(options);
    renderDialog();

    expect(
      await screen.findByText(
        "Locked to gpt-5-mini by this agent's Constraints.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Add an allowed model")).toBeNull();
  });

  it("prefills approved models and refuses unapproved models when agent Constraints use approved list", async () => {
    const user = userEvent.setup();
    const options = fixtureLaunchOptions("te-run-6");
    options.defaults.allowed_models = ["gpt-5-mini"];
    options.agent_constraints = {
      surfaces: ["prompt", "tools"],
      locked_paths: [],
      model: { mode: "approved", approved: ["openai/gpt-5"] },
      budget_credits: 1500,
      max_minutes: null,
      cost_margin_pct: 25,
      reply_latency_margin_pct: 25,
    };
    pinOptions(options);
    renderDialog();

    await screen.findByTestId("allowed-models");
    expect(
      [
        ...screen
          .getByTestId("allowed-models")
          .querySelectorAll(".MuiChip-label"),
      ].map((c) => c.textContent),
    ).toEqual(["gpt-5-mini", "openai/gpt-5"]);

    await openMore(user);
    await user.type(
      screen.getByLabelText("Add an allowed model"),
      "claude-sonnet-4-6{Enter}",
    );
    expect(
      screen.getByText(/Only models approved in this agent's Constraints/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
  });

  it("shows why launch options failed to load and can be closed", async () => {
    hooks.options = {
      options: undefined,
      isLoading: false,
      error: {
        statusCode: 402,
        upgrade_required: true,
        error: { message: "Fix my agent is not on your plan" },
      },
    };
    renderDialog();
    expect(
      screen.getByText("Fix my agent is not on your plan"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Loading the run…")).toBeNull();
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });

  it("takes a request for more cases to the builder when the run has too few", async () => {
    const base = fixtureLaunchOptions("te-run-6");
    const failing = base.scenarios.filter((s) => s.failing_sub_goals.length);
    const kept = failing.slice(0, 2);
    pinOptions({
      ...base,
      scenarios: kept,
      suggested: {
        ...base.suggested,
        target_scenario_keys: kept.map((s) => s.key),
      },
    });
    const user = userEvent.setup();
    renderDialog();
    await user.click(
      await screen.findByRole("button", {
        name: "Add cases with the builder",
      }),
    );
    // Leaving the page drops the form, so it asks first.
    expect(navigate).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Open the builder" }));
    expect(onClose).toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      `${paths.dashboard.simulate.environments.detail("env-1")}?tab=scenarios`,
      {
        state: {
          builderMessage: expect.stringContaining(
            `${kept[0].key} (${kept[0].failing_sub_goals.join(", ")}); ${kept[1].key}`,
          ),
        },
      },
    );
  });

  it("starts from the cases Run Epoch picked, not the suggestion", async () => {
    const user = userEvent.setup();
    // Run Epoch tops what it picks up to the launch minimum before the form opens.
    const { suggested, limits } = fixtureLaunchOptions("te-run-6");
    const picked = suggested.target_scenario_keys.slice(-limits.scenarios_min);
    renderDialog({ initialTargets: picked });
    await user.click(await screen.findByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalled());

    const [, body] = axios.post.mock.calls.at(-1);
    expect(body.target_scenario_keys).toEqual(picked);
    expect(picked).not.toEqual(suggested.target_scenario_keys);
  });

  it("shows the decisions and keeps the rarely changed settings under More settings", async () => {
    const user = userEvent.setup();
    renderDialog();
    const more = await screen.findByRole("button", { name: "More settings" });
    expect(more).toHaveAttribute("aria-expanded", "false");
    // Runs in names the run it starts from; Budget stays in view.
    expect(
      screen.getByText("Customer Support Line · from Run 6"),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Budget" })).toBeVisible();
    expect(
      screen.queryByRole("combobox", { name: "Reply time margin" }),
    ).toBeNull();

    await user.click(more);
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(
      await screen.findByRole("combobox", { name: "Reply time margin" }),
    ).toBeVisible();
    expect(screen.getByLabelText("Add a locked file")).toBeVisible();
  });

  it("folds Ships as under More settings unless it needs action", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.ship = { path: "make_default", blocked: null };
    pinOptions(options);
    const user = userEvent.setup();
    renderDialog();
    expect(await screen.findByText("Ships as")).not.toBeVisible();
    await openMore(user);
    expect(screen.getByText("Ships as")).toBeVisible();
  });

  it("keeps More settings open while the cost limit is wrong", async () => {
    const user = userEvent.setup();
    renderDialog();
    await openMore(user);
    await user.type(
      screen.getByLabelText("Agent's cost limit per conversation"),
      "abc",
    );
    const more = screen.getByRole("button", { name: "More settings" });
    await user.click(more);
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByLabelText("Agent's cost limit per conversation"),
    ).toBeVisible();
  });

  it("reads the options again when another epoch started there first, and says so", async () => {
    const user = userEvent.setup();
    renderDialog();
    const start = await screen.findByRole("button", { name: "Run Epoch" });
    axios.post.mockImplementationOnce(() =>
      Promise.reject({
        statusCode: 409,
        error: "fix_run_active",
        message: "this environment already has an epoch in progress",
      }),
    );
    axios.get.mockResolvedValueOnce({
      data: {
        ...fixtureLaunchOptions("te-run-6"),
        blocked: {
          code: "fix_run_active",
          message:
            "An epoch is already running in this environment. Open it, or wait for it to finish.",
        },
      },
    });
    await user.click(start);

    expect(await screen.findByTestId("epoch-blocker-action")).toHaveTextContent(
      "Open its epochs",
    );
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("starts the fix with the contract's fields only and opens its page", async () => {
    const user = userEvent.setup();
    renderDialog();
    await user.click(await screen.findByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    // The backend refuses unknown fields.
    const [url, body] = axios.post.mock.calls.at(-1);
    expect(url).toBe("/simulate/api/agent-fix-runs/");
    expect(Object.keys(body).sort()).toEqual([
      "budget_credits",
      "cost_limit_usd",
      "cost_margin_pct",
      "locked_paths",
      "max_minutes",
      "notify_me",
      "protected_scenario_keys",
      "reply_latency_margin_pct",
      "source_run_id",
      "surfaces",
      "target_scenario_keys",
    ]);
    expect(body.source_run_id).toBe("te-run-6");
    expect(body.notify_me).toBe(true);
    // An untraced agent: no model to lock, so the platform keeps its default;
    // the default margins, and no cost limit.
    expect("allowed_models" in body).toBe(false);
    expect([
      body.reply_latency_margin_pct,
      body.cost_margin_pct,
      body.cost_limit_usd,
    ]).toEqual([25, 25, null]);
    expect(navigate.mock.calls[0][0]).toMatch(
      /^\/dashboard\/simulate\/environments\/env-1\/improvements\/fix-new-\d+$/,
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("starts the epoch but doesn't move someone who closed the form meanwhile", async () => {
    const user = userEvent.setup();
    const { update } = renderDialog();
    let answer;
    axios.post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    await user.click(await screen.findByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalled());

    update({ open: false });
    // By text: a closing drawer is hidden from role queries before it is gone.
    await waitFor(() => expect(screen.queryByText("Choose cases")).toBeNull());
    answer({ data: { id: "fix-late" } });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });

    expect(navigate).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("opens the epoch when another source run is picked while it starts", async () => {
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <SnackbarProvider>
          <MemoryRouter>
            <ImprovementsPanel env={{ id: "env-1", name: "new env" }} />
          </MemoryRouter>
        </SnackbarProvider>
      </QueryClientProvider>,
    );
    await user.click(screen.getByTestId("epochs-tab-run-epoch"));
    await screen.findByText("Choose cases");
    let answer;
    axios.post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const drawer = within(document.querySelector(".MuiDrawer-paper"));
    await user.click(drawer.getByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalled());

    await user.click(drawer.getByRole("combobox", { name: "Source run" }));
    await user.click(await screen.findByRole("option", { name: "Run 5" }));
    answer({ data: { id: "fix-late" } });

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        paths.dashboard.simulate.environments.improvement("env-1", "fix-late"),
      ),
    );
    await waitFor(() => expect(screen.queryByText("Choose cases")).toBeNull());
  });

  it("says plainly when the agent is not traced", async () => {
    renderDialog();

    expect(
      await screen.findByText(/This agent is not traced/),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Add an allowed model")).toBeNull();
  });

  it("says when the traces name no model, and leaves the lock to the platform", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.defaults.agent_cost_metered = true;
    pinOptions(options);
    const user = userEvent.setup();
    renderDialog();

    expect(
      await screen.findByText(/This agent's traces name no model/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/This agent is not traced/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect("allowed_models" in axios.post.mock.calls.at(-1)[1]).toBe(false);
  });

  it("says an agent whose every model call went unmeasured has an unknown cost", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.defaults.agent_cost_metered = true;
    options.defaults.agent_calls_unmeasured = true;
    pinOptions(options);
    renderDialog();

    expect(
      await screen.findByText(
        /This agent calls its model in a way Epoch can't measure, such as another SDK or a direct HTTP request\. The model lock and the cost limit will show “Unknown”\./,
      ),
    ).toBeInTheDocument();
    // The cost is not checked: no line says it is.
    expect(screen.queryByText(/Its cost is still checked/)).toBeNull();
    expect(screen.queryByText(/This agent is not traced/)).toBeNull();
  });

  it("locks a traced agent to the models its run called, and sends the user's limits", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.defaults.allowed_models = [
      "gpt-5-mini",
      "vertex_ai/gemini-3.8-flash",
    ];
    pinOptions(options);
    const user = userEvent.setup();
    renderDialog();
    const models = within(await screen.findByTestId("allowed-models"));
    expect(
      [
        ...screen
          .getByTestId("allowed-models")
          .querySelectorAll(".MuiChip-label"),
      ].map((c) => c.textContent),
    ).toEqual(["gpt-5-mini", "vertex_ai/gemini-3.8-flash"]);
    expect(screen.queryByText(/This agent is not traced/)).toBeNull();

    await openMore(user);
    await user.type(
      screen.getByLabelText("Add an allowed model"),
      "openai/gpt-5{Enter}",
    );
    expect(models.getAllByTestId("CancelIcon")).toHaveLength(3);
    await pickOption(user, "Reply time margin", "Up to 10% slower than now");
    await pickOption(user, "Agent's cost margin", "Up to 50% more than now");
    await user.type(
      screen.getByLabelText("Agent's cost limit per conversation"),
      "0.02",
    );
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));

    await waitFor(() => expect(navigate).toHaveBeenCalled());
    const [, body] = axios.post.mock.calls.at(-1);
    expect([
      body.allowed_models,
      body.reply_latency_margin_pct,
      body.cost_margin_pct,
      body.cost_limit_usd,
    ]).toEqual([
      ["gpt-5-mini", "vertex_ai/gemini-3.8-flash", "openai/gpt-5"],
      10,
      50,
      0.02,
    ]);
  });

  it("lets the reply time and the agent's cost allow no increase at all", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.defaults.allowed_models = ["vertex_ai/gemini-3.8-flash"];
    pinOptions(options);
    const user = userEvent.setup();
    renderDialog();
    await screen.findByTestId("allowed-models");

    await openMore(user);
    await pickOption(user, "Reply time margin", "No increase");
    await pickOption(user, "Agent's cost margin", "No increase");
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));

    await waitFor(() => expect(navigate).toHaveBeenCalled());
    const [, body] = axios.post.mock.calls.at(-1);
    expect([body.reply_latency_margin_pct, body.cost_margin_pct]).toEqual([
      0, 0,
    ]);
  });

  it("disables Start when a traced agent may call no model, or the cost limit is not a price", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.defaults.allowed_models = ["gpt-5-mini"];
    pinOptions(options);
    const user = userEvent.setup();
    renderDialog();
    const start = await screen.findByRole("button", {
      name: "Run Epoch",
    });

    await user.click(
      within(screen.getByTestId("allowed-models")).getByTestId("CancelIcon"),
    );
    expect(start).toBeDisabled();
    expect(screen.getByText("Allow at least one model.")).toBeInTheDocument();

    await user.type(
      screen.getByLabelText("Add an allowed model"),
      "gpt-5{Enter}",
    );
    // Every model the run called stays allowed, with or without its provider.
    expect(start).toBeDisabled();
    expect(
      screen.getByText("Allow every model this run called: gpt-5-mini."),
    ).toBeInTheDocument();
    await user.type(
      screen.getByLabelText("Add an allowed model"),
      "openai/gpt-5-mini{Enter}",
    );
    expect(start).toBeEnabled();
    await user.type(
      screen.getByLabelText("Agent's cost limit per conversation"),
      "0",
    );
    expect(start).toBeDisabled();
    expect(
      screen.getByText("The cost limit must be a number of dollars above 0."),
    ).toBeInTheDocument();
  });

  it("says when the run's traces could not be read, and keeps Start off", async () => {
    const options = fixtureLaunchOptions("te-run-6");
    options.blocked = {
      code: "fix_traces_unreadable",
      message: "could not read this run's traces; try again",
    };
    pinOptions(options);
    renderDialog();

    const start = await screen.findByRole("button", {
      name: "Run Epoch",
    });
    expect(start).toBeDisabled();
    // The Models row and the footer say it; the form never calls the agent untraced.
    expect(
      screen.getAllByText("could not read this run's traces; try again"),
    ).toHaveLength(2);
    expect(screen.queryByText(/This agent is not traced/)).toBeNull();
  });

  describe("on a locked version", () => {
    const TEST = ["refund-over-200", "identity-phone", "shipment-status"];
    // Lock 2026.11.1 of the run's pair: three cases in its test split,
    // one of which passed, so the platform leaves it out of the suggested protect.
    function locked() {
      const base = fixtureLaunchOptions("te-run-6");
      return {
        ...base,
        held_back_from: "locked_version",
        locked_version_label: "2026.11.1",
        scenarios: base.scenarios.map((s) => ({
          ...s,
          split: TEST.includes(s.key) ? "test" : "train",
        })),
        suggested: {
          ...base.suggested,
          protected_scenario_keys:
            base.suggested.protected_scenario_keys.filter(
              (k) => !TEST.includes(k),
            ),
        },
      };
    }

    it("holds back the test split and never offers a test-split case to protect", async () => {
      const user = userEvent.setup();
      pinOptions(locked());
      renderDialog();

      expect(await screen.findByText(/lock 2026\.11\.1/)).toBeInTheDocument();
      expect(
        screen.getByText(
          "12 failing: 10 to fix, 2 held back to prove it · 5 must-pass",
        ),
      ).toBeInTheDocument();

      await openPicker(user);
      expect(
        protectCases().queryByRole("checkbox", {
          name: "Routine task using shipment_status",
        }),
      ).toBeNull();
      expect(
        within(
          fixCases().getByRole("checkbox", {
            name: "Refunds above $200 need supervisor approval",
          }),
        ).getByText("Failing · Test split"),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Run Epoch" })).toBeEnabled();
    });

    it("keeps Start off when every picked case is in the test split", async () => {
      pinOptions(locked());
      renderDialog({ initialTargets: ["refund-over-200", "identity-phone"] });

      expect(await screen.findByText(/in the test split/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
    });
  });

  describe("agent Constraints reconciliation", () => {
    it("reconciles stale cached options when fresher agent Constraints arrive before submit", async () => {
      const user = userEvent.setup();
      const stale = fixtureLaunchOptions("te-run-6");
      stale.surfaces = [
        { id: "prompt", label: "Instructions", allowed: true, reason: null },
        { id: "tools", label: "Tools", allowed: true, reason: null },
        { id: "settings", label: "Settings", allowed: false, reason: "Off" },
        { id: "code", label: "Code", allowed: false, reason: "Off" },
      ];
      stale.defaults.surfaces = ["prompt", "tools"];
      stale.defaults.locked_paths = [];
      stale.agent_constraints = {
        surfaces: ["prompt", "tools"],
        locked_paths: [],
        model: { mode: "locked", approved: [] },
        budget_credits: 1500,
        max_minutes: null,
        cost_margin_pct: 25,
        reply_latency_margin_pct: 25,
      };
      pinOptions(stale);
      const { update } = renderDialog();
      expect(
        await screen.findByTestId("launch-may-change-line"),
      ).toHaveTextContent("Instructions, tools · Model locked");

      const fresh = {
        ...stale,
        surfaces: [
          { id: "prompt", label: "Instructions", allowed: true, reason: null },
          { id: "tools", label: "Tools", allowed: false, reason: "Off" },
          { id: "settings", label: "Settings", allowed: false, reason: "Off" },
          { id: "code", label: "Code", allowed: false, reason: "Off" },
        ],
        defaults: {
          ...stale.defaults,
          surfaces: ["prompt"],
          locked_paths: ["src/billing.py"],
        },
        agent_constraints: {
          ...stale.agent_constraints,
          surfaces: ["prompt"],
          locked_paths: ["src/billing.py"],
        },
      };
      pinOptions(fresh);
      update();

      await waitFor(() =>
        expect(screen.getByTestId("launch-may-change-line")).toHaveTextContent(
          "Instructions · Model locked",
        ),
      );
      await user.click(screen.getByRole("button", { name: "Run Epoch" }));
      await waitFor(() => expect(navigate).toHaveBeenCalled());
      const [, body] = axios.post.mock.calls.at(-1);
      expect(body.surfaces).toEqual(["prompt"]);
      expect(body.locked_paths).toEqual(["src/billing.py"]);
    });

    it("shows clean zero-surface copy when every surface is off in agent Constraints", async () => {
      const options = fixtureLaunchOptions("te-run-6");
      options.surfaces = options.surfaces.map((s) => ({
        ...s,
        allowed: false,
        reason: "Off in this agent's Constraints.",
      }));
      options.defaults.surfaces = [];
      pinOptions(options);
      renderDialog();

      const banner = await screen.findByTestId("epoch-launch-blocked");
      expect(
        within(banner).getByText(
          "No editable surfaces are enabled for this agent. Open Edit agent rules to turn one on.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/Fix 12 failing cases without breaking/),
      ).toBeNull();
      expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();
    });

    it("drops a removed approved model when approved-list options refresh", async () => {
      const user = userEvent.setup();
      const stale = fixtureLaunchOptions("te-run-6");
      stale.defaults.allowed_models = ["openai/gpt-4o-mini"];
      stale.agent_constraints = {
        surfaces: ["prompt", "tools"],
        locked_paths: [],
        model: {
          mode: "approved",
          approved: ["openai/gpt-4o", "claude-sonnet-4"],
        },
        budget_credits: 1500,
        max_minutes: null,
        cost_margin_pct: 25,
        reply_latency_margin_pct: 25,
      };
      pinOptions(stale);
      const { update } = renderDialog();
      expect(
        await screen.findByTestId("launch-may-change-line"),
      ).toHaveTextContent("Model: approved list only");

      const fresh = {
        ...stale,
        agent_constraints: {
          ...stale.agent_constraints,
          model: { mode: "approved", approved: ["openai/gpt-4o"] },
        },
      };
      pinOptions(fresh);
      update();

      await user.click(screen.getByRole("button", { name: "Run Epoch" }));
      await waitFor(() => expect(navigate).toHaveBeenCalled());
      const [, body] = axios.post.mock.calls.at(-1);
      expect(body.allowed_models).toEqual([
        "openai/gpt-4o-mini",
        "openai/gpt-4o",
      ]);
    });
  });

  it("explains failed scenarios without a failing sub-goal when excluded_without_sub_goal_count > 0", async () => {
    const base = fixtureLaunchOptions("te-run-6");
    pinOptions({ ...base, excluded_without_sub_goal_count: 0 });
    const { unmount } = renderDialog();
    await screen.findByRole("button", { name: "Run Epoch" });
    expect(
      screen.queryByTestId("epoch-excluded-without-subgoal-note"),
    ).toBeNull();
    unmount();

    pinOptions({ ...base, excluded_without_sub_goal_count: 1 });
    const { unmount: unmountOne } = renderDialog();
    expect(
      await screen.findByTestId("epoch-excluded-without-subgoal-note"),
    ).toHaveTextContent(
      "1 failed scenario has no failing sub-goal and can't be targeted by Epoch.",
    );
    unmountOne();

    pinOptions({ ...base, excluded_without_sub_goal_count: 2 });
    renderDialog();
    expect(
      await screen.findByTestId("epoch-excluded-without-subgoal-note"),
    ).toHaveTextContent(
      "2 failed scenarios have no failing sub-goal and can't be targeted by Epoch.",
    );
  });

  it("replaces the ready-to-run summary with a top warning banner when a run has fewer than 3 failing cases", async () => {
    const user = userEvent.setup();
    const base = fixtureLaunchOptions("te-run-6");
    const oneFailing = base.scenarios.find(
      (s) => s.failing_sub_goals.length > 0,
    );
    const threePassing = base.scenarios
      .filter((s) => s.passed === true)
      .slice(0, 3);
    pinOptions({
      ...base,
      scenarios: [oneFailing, ...threePassing],
      suggested: {
        target_scenario_keys: [oneFailing.key],
        protected_scenario_keys: threePassing.map((s) => s.key),
      },
      held_back_scenario_keys: null,
    });
    renderDialog({ diagnosisUnavailable: true });

    const banner = await screen.findByTestId("epoch-launch-blocked");
    expect(within(banner).getByText("Can't run Epoch yet")).toBeInTheDocument();
    expect(
      within(banner).getByText(/Needs at least 3 failing cases/),
    ).toBeInTheDocument();
    expect(
      within(banner).getByText(
        "This run has only 1 failing case. Add more scenarios or pick a run with at least 3 failing cases.",
      ),
    ).toBeInTheDocument();
    // Never show the misleading ready-to-run sentence or promise variations.
    expect(
      screen.queryByText(/Fix 1 failing case without breaking/),
    ).toBeNull();
    expect(screen.queryByText(/variations of them/)).toBeNull();
    expect(screen.queryByTestId("epoch-variations-warning")).toBeNull();
    expect(screen.queryByTestId("epoch-held-back")).toBeNull();
    expect(screen.getByText("1 failing · 3 must-pass")).toBeInTheDocument();
    expect(
      screen.getByText("Resolve the issue above to run Epoch."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/You can still start an epoch/)).toBeNull();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();

    // Opening Choose cases still shows all 3 passed scenarios as must-pass.
    await openPicker(user);
    for (const scenario of threePassing) {
      expect(
        protectCases().getByRole("checkbox", { name: scenario.name }),
      ).toHaveAttribute("aria-checked", "true");
    }
  });

  it("tells the user to select more cases when they uncheck below 3, and restores the summary at 3+", async () => {
    const user = userEvent.setup();
    const base = fixtureLaunchOptions("te-run-6");
    const threeTargets = base.suggested.target_scenario_keys.slice(0, 3);
    pinOptions({
      ...base,
      suggested: {
        ...base.suggested,
        target_scenario_keys: threeTargets,
      },
    });
    renderDialog();

    expect(
      await screen.findByText(/Fix 3 failing cases without breaking/),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("epoch-launch-blocked")).toBeNull();

    await openPicker(user);
    const firstFailing = base.scenarios.find((s) => s.key === threeTargets[0]);
    await user.click(
      fixCases().getByRole("checkbox", { name: firstFailing.name }),
    );

    const banner = await screen.findByTestId("epoch-launch-blocked");
    expect(
      within(banner).getByText(
        "Select at least 3 failing cases below to run Epoch.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Fix 2 failing cases without breaking/),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeDisabled();

    await user.click(
      fixCases().getByRole("checkbox", { name: firstFailing.name }),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("epoch-launch-blocked")).toBeNull(),
    );
    expect(
      screen.getByText(/Fix 3 failing cases without breaking/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run Epoch" })).toBeEnabled();
  });

  it("explains when every passing case is in the test split instead of saying no case passed", async () => {
    const user = userEvent.setup();
    const base = fixtureLaunchOptions("te-run-6");
    const scenarios = base.scenarios.map((s) =>
      s.passed === true ? { ...s, split: "test" } : { ...s, split: "train" },
    );
    pinOptions({
      ...base,
      held_back_from: "locked_version",
      locked_version_label: "2026.12.1",
      scenarios,
      suggested: {
        ...base.suggested,
        protected_scenario_keys: [],
      },
    });
    renderDialog();

    await openPicker(user);
    expect(
      protectCases().getByText(
        "Every passing case is in the test split, so none can be must-pass.",
      ),
    ).toBeInTheDocument();
  });

  it("lists the engine models as proposers and submits the one picked", async () => {
    const user = userEvent.setup();
    const base = fixtureLaunchOptions("te-run-6");
    base.engine_models = ["anthropic/claude-sonnet-5.5", "openai/gpt-6.1-sol"];
    pinOptions(base);
    renderDialog();

    await openMore(user);
    await pickOption(user, "Proposer model", "openai/gpt-6.1-sol");
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    const [, body] = axios.post.mock.calls.at(-1);
    expect(body.proposer_model).toBe("openai/gpt-6.1-sol");
  });

  it("sends no proposer when Automatic stays picked", async () => {
    const user = userEvent.setup();
    const base = fixtureLaunchOptions("te-run-6");
    base.engine_models = ["openai/gpt-6.1-sol"];
    pinOptions(base);
    renderDialog();

    await openMore(user);
    expect(screen.getByLabelText("Proposer model")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run Epoch" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    const [, body] = axios.post.mock.calls.at(-1);
    expect(body).not.toHaveProperty("proposer_model");
  });
});
