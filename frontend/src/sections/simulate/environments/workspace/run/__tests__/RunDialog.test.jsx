import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

// Mutations keep one reset across renders, as React Query's do.
const { reset } = vi.hoisted(() => ({ reset: () => {} }));

// Each hook is stubbed; tests set what the server answered.
const state = {
  versions: undefined,
  versionsError: undefined,
  plans: {},
  members: {},
  drafts: null,
  // The readiness selection for the picks.
  selection: undefined,
  fixRun: null,
  capabilities: { run_limits: { max_executions_per_run: 1000 } },
};
vi.mock("src/hooks/useCapabilities", async (orig) => ({
  ...(await orig()),
  useCapabilities: () => ({ data: state.capabilities }),
}));
const PLAN_OK = {
  warnings: [],
  blocked_tools: [],
  runnable: true,
  held_back: 0,
};
const planCalls = [];
const refetchPlan = vi.fn();
const refetchMembers = vi.fn();
const membersCalls = [];
const refetchVersions = vi.fn();
vi.mock("src/api/persona/persona", async (orig) => ({
  ...(await orig()),
  useGetPersonasPaginated: () => ({ data: undefined }),
}));

vi.mock("src/api/simulate-environments/versions", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/versions",
  );
  return {
    ...actual,
    // A suite version's count is its members', as the server counts them.
    useEnvironmentVersions: vi.fn((envId, { enabled } = {}) => ({
      data:
        enabled && state.versions
          ? actual.toVersions({
              ...state.versions,
              suite: (state.versions.suite || []).map((one) =>
                Array.isArray(state.members[one.id])
                  ? { ...one, scenario_count: state.members[one.id].length }
                  : one,
              ),
            })
          : undefined,
      isLoading: enabled && !state.versions && !state.versionsError,
      isError: Boolean(state.versionsError),
      error: state.versionsError,
      refetch: refetchVersions,
    })),
    // A plan is its data, `{ loading: true }` or `{ error }`.
    useRunPlan: vi.fn(
      (envId, picks, { enabled, scenarioKeys, excludeKeys, split } = {}) => {
        planCalls.push({ picks, enabled, scenarioKeys, excludeKeys, split });
        // A split's plan is `state.plans["split:<split>"]` over the picks' own.
        const plan = {
          ...PLAN_OK,
          ...state.plans[JSON.stringify(picks)],
          ...(split ? state.plans[`split:${split}`] : {}),
        };
        if (!enabled) return { isLoading: false, isError: false };
        if (plan.loading) return { isLoading: true, isError: false };
        if (plan.error) {
          return {
            isLoading: false,
            isError: true,
            error: plan.error,
            refetch: refetchPlan,
          };
        }
        return { data: plan, isLoading: false, isError: false };
      },
    ),
    useDrafts: vi.fn((envId, { enabled } = {}) => ({
      data: enabled && state.drafts ? actual.toDrafts(state.drafts) : undefined,
    })),
    useRetryAgentVersion: vi.fn(() => ({
      mutate: vi.fn(),
      reset,
      isPending: false,
    })),
    // One page of `state.members[id]`, searched and narrowed to a split's plan keys as the server does;
    // `state.members[id] === "error"` fails that version's read.
    useSuiteMembersPage: vi.fn((envId, id, { search = "", split } = {}) => {
      membersCalls.push({ id, search, split });
      if (state.members[id] === "error")
        return { isLoading: false, isError: true, refetch: refetchMembers };
      if (!state.members[id]) return { isLoading: true, isError: false };
      const splitKeys = split && state.plans[`split:${split}`]?.scenario_keys;
      const items = state.members[id].filter(
        (one) =>
          (!splitKeys || splitKeys.includes(one.scenario_key)) &&
          (!search ||
            [one.scenario_key, one.name].some((text) =>
              String(text || "").includes(search),
            )),
      );
      return {
        data: { pages: [{ items, total: items.length, next: null }] },
        isLoading: false,
        isError: false,
        hasNextPage: false,
        fetchNextPage: vi.fn(),
        isFetchingNextPage: false,
      };
    }),
  };
});

// The readiness report is `state.report`, else a report holding only `state.selection`.
vi.mock("src/api/simulate-environments/readiness", () => ({
  // `state.readinessError` is the server's refusal of the selection.
  useReadiness: vi.fn(() =>
    state.readinessError
      ? { isLoading: false, isError: true, error: state.readinessError }
      : {
          data:
            state.report ??
            (state.selection ? { selection: state.selection } : undefined),
          isLoading: false,
          isError: false,
        },
  ),
  useReadinessCases: vi.fn((envId, { enabled } = {}) => ({
    data: enabled ? state.cases : undefined,
  })),
  useRecheck: vi.fn(() => ({ mutate: vi.fn(), reset, isPending: false })),
  usePatchRunPlanBlocker: vi.fn(() => ({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
  })),
  useRereadWhenDefaultsMove: () => {},
}));
vi.mock("src/api/simulate-environments/readinessFix", () => ({
  fixIsActive: (run) => Boolean(run?.active),
  useFixRun: () => ({ data: state.fixRun }),
  useStartGroupFix: () => ({ mutate: vi.fn(), reset, isPending: false }),
}));

const { default: RunDialog } = await import("../RunDialog");
const { useReadiness, useRecheck } = await import(
  "src/api/simulate-environments/readiness"
);

const ENV = { id: "env-1", versioning: { enabled: true } };
const item = (overrides) => ({
  status: "active",
  is_default: false,
  ...overrides,
});
const VERSIONS = {
  agent: [
    item({ id: "a5", label: "v5", status: "draft" }),
    item({ id: "a4", label: "v4", is_default: true, pickable: true }),
    item({ id: "a3", label: "v3", pickable: true }),
    item({ id: "a2", label: "v2", status: "discarded" }),
    // Older than versioning: listed as active, but the server won't run it.
    item({ id: "a1", label: "v1", preflight_status: "legacy" }),
  ],
  environment: [
    item({ id: "e2", label: "v2", is_default: true }),
    item({ id: "e1", label: "v1" }),
    item({ id: "e0", label: "v0", status: "discarded" }),
  ],
  suite: [
    item({ id: "s3", label: "v3", is_default: true }),
    item({ id: "s2", label: "v2" }),
  ],
};
const members = (...keys) => keys.map((key) => ({ scenario_key: key }));
// Every version the run resolves to, defaults included.
const DEFAULTS = { agent: "a4", environment: "e2", suite: "s3" };
const resolved = (picks = {}) => ({ ...DEFAULTS, ...picks });
const refusal = (error, message, extra = {}) => ({
  statusCode: 422,
  error,
  message,
  ...extra,
});

const renderDialog = (props = {}) => {
  const onSubmit = vi.fn();
  const dialog = () => (
    <RunDialog
      open
      env={ENV}
      scenarioIds={["k1", "k2"]}
      trials={1}
      onClose={vi.fn()}
      onSubmit={onSubmit}
      {...props}
    />
  );
  const { rerender, unmount } = render(dialog());
  return { onSubmit, rerender: () => rerender(dialog()), unmount };
};

const pickOption = async (user, picker, option) => {
  await user.click(screen.getByRole("combobox", { name: picker }));
  await user.click(screen.getByRole("option", { name: option }));
};
// The plan's scenario list says how many of the picked it runs.
const checklistCount = (n) => {
  const count = screen.getByTestId("run-scenarios-count");
  expect(count).toHaveTextContent(new RegExp(`^${n} of `));
  return count;
};
// Run waits until a changed pick of scenarios has been asked about.
const waitForRun = () => waitFor(() => expect(runButton()).toBeEnabled());
const runButton = () => screen.getByTestId("run-submit");
// The field a picker sits in, helper text included.
const field = (name) =>
  screen.getByRole("combobox", { name }).closest(".MuiFormControl-root");

describe("RunDialog", () => {
  beforeEach(() => {
    state.versions = VERSIONS;
    state.plans = {};
    state.members = { s3: members("k1", "k2", "k3"), s2: members("k1", "k9") };
    planCalls.length = 0;
    state.drafts = null;
    state.versionsError = undefined;
    state.selection = undefined;
    state.readinessError = undefined;
    state.fixRun = null;
    state.capabilities = { run_limits: { max_executions_per_run: 1000 } };
  });

  it("asks the plan about the scenarios this run takes", () => {
    renderDialog();
    expect(planCalls.at(-1)).toMatchObject({
      enabled: true,
      scenarioKeys: ["k1", "k2"],
    });
  });

  it.each([1, 20])(
    "shows the adapted proof's runnable count and reasons with %s repeats, and submits only those cases",
    async (trials) => {
      const user = userEvent.setup();
      const keys = Array.from({ length: 100 }, (_, index) => `k${index + 1}`);
      const held = keys.slice(2);
      state.members = { s3: members(...keys) };
      state.plans["{}"] = {
        calls: 2 * trials,
        trials,
        scenario_keys: keys.slice(0, 2),
        held_back: 98,
        selection: {
          running: 2,
          held_back: {
            count: 98,
            keys: held,
            by: { scenario_unscorable: 98 },
            by_key: Object.fromEntries(
              held.map((key) => [key, "scenario_unscorable"]),
            ),
            reason_by_key: { k3: "The agent has no refund tool" },
          },
          reasons: { scenario_unscorable: "Cannot be scored with this agent" },
        },
      };
      const { onSubmit } = renderDialog({
        env: { ...ENV, composition: { suite: {} } },
        scenarioIds: undefined,
        trials,
      });
      expect(checklistCount(2)).toHaveTextContent("2 of 100 will run");
      expect(screen.getByTestId("run-held-back")).toHaveTextContent(
        "98 scenarios",
      );
      expect(runButton()).toHaveTextContent("Run 2 scenarios");
      expect(useReadiness.mock.lastCall[2].enabled).toBe(false);
      await user.click(
        screen.getByRole("button", {
          name: /Cannot be scored with this agent/,
        }),
      );
      expect(
        screen.getByText("The agent has no refund tool"),
      ).toBeInTheDocument();
      await user.click(runButton());
      expect(onSubmit.mock.lastCall[1]).toEqual(["k1", "k2"]);
    },
  );

  it("disables Run when the adapted proof holds every selected case", () => {
    state.plans["{}"] = {
      calls: 0,
      trials: 1,
      scenario_keys: [],
      held_back: 2,
      runnable: false,
      blocked_code: "all_cases_blocked",
      selection: {
        running: 0,
        held_back: {
          count: 2,
          keys: ["k1", "k2"],
          by: { scenario_unscorable: 2 },
          by_key: { k1: "scenario_unscorable", k2: "scenario_unscorable" },
        },
        reasons: { scenario_unscorable: "Cannot be scored with this agent" },
      },
    };
    renderDialog({ env: { ...ENV, composition: { suite: {} } } });
    expect(checklistCount(0)).toHaveTextContent("0 of 3 will run");
    expect(runButton()).toBeDisabled();
    expect(screen.getByTestId("run-held-back")).toHaveTextContent(
      "2 scenarios",
    );
  });

  it("says in one line that a runnable plan's blocked tool has its calls blocked, with its scenarios under Details", async () => {
    const user = userEvent.setup();
    state.plans["{}"] = {
      blocked_tools: [
        {
          tool: "issue_refund",
          scenarios: [{ key: "k1", name: "Refund a late ride" }],
        },
      ],
      held_back: 0,
    };
    renderDialog();

    const line = screen.getByTestId("run-blocked-tool");
    expect(line).toHaveTextContent(
      "issue_refund reaches production, so this test blocks its calls",
    );
    expect(line).not.toHaveTextContent("held back");
    expect(
      within(line).getByText(/Scenarios that use it: Refund a late ride\./),
    ).not.toBeVisible();
    await user.click(within(line).getByRole("button", { name: "Details" }));
    expect(
      within(line).getByText(
        "Blocked: issue_refund reaches production, so this test blocks its calls. Serve it from the agent's tools service or remove it. Scenarios that use it: Refund a late ride.",
      ),
    ).toBeVisible();
    expect(screen.queryByTestId("run-blocked")).toBeNull();
    expect(runButton()).toBeEnabled();
  });

  it("does not start a run the plan says cannot run, and says which tools block it", () => {
    state.plans["{}"] = {
      blocked_tools: [
        { tool: "issue_refund", scenarios: [{ key: "k1", name: "Refund" }] },
      ],
      held_back: 1,
      runnable: false,
      blocked_code: "production_only",
    };
    renderDialog({ scenarioIds: ["k1"] });

    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "Every selected scenario needs issue_refund, which this test blocks. Serve it from the agent's tools service or remove it, then run again.",
    );
    expect(runButton()).toBeDisabled();
  });

  it("asks the plan for the blocked tools even with versioning off, and shows them", () => {
    state.versions = undefined;
    state.versionsError = {
      statusCode: 404,
      error: "versioning_disabled",
      message: "versioning is off",
    };
    state.plans["{}"] = {
      blocked_tools: [{ tool: "issue_refund", scenarios: [] }],
      held_back: 0,
    };
    renderDialog({ env: { ...ENV, versioning: { enabled: false } } });

    expect(planCalls.at(-1).enabled).toBe(true);
    expect(screen.getByTestId("run-blocked-tool")).toHaveTextContent(
      "issue_refund reaches production, so this test blocks its calls",
    );
  });

  it("shows no blocked line when the plan blocks nothing", () => {
    renderDialog();
    expect(screen.queryByTestId("run-blocked-tool")).toBeNull();
  });

  it("pre-selects the defaults and offers only active versions", async () => {
    const user = userEvent.setup();
    renderDialog();

    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v2 (default)");
    expect(
      screen.getByRole("combobox", { name: "Scenarios" }),
    ).toHaveTextContent("v3 (default)");

    await user.click(screen.getByRole("combobox", { name: "Environment" }));
    const options = within(screen.getByRole("listbox")).getAllByRole("option");
    expect(options.map((one) => one.textContent)).toEqual([
      "v2 (default)",
      "v1",
    ]);
  });

  it("offers no older release-backed version of an environment started from a ready one", async () => {
    // A chat edit made scenarios v2; runs play only the release it describes.
    state.versions = {
      ...VERSIONS,
      suite: [
        item({ id: "s2", label: "v2", is_default: true, origin: "release" }),
        item({ id: "s1", label: "v1", origin: "release", pickable: false }),
      ],
    };
    const user = userEvent.setup();
    renderDialog();

    await user.click(screen.getByRole("combobox", { name: "Scenarios" }));
    const options = within(screen.getByRole("listbox")).getAllByRole("option");
    expect(options.map((one) => one.textContent)).toEqual(["v2 (default)"]);
  });

  it("offers the agent versions that can run, the default pre-selected", async () => {
    const user = userEvent.setup();
    renderDialog();
    const agent = screen.getByRole("combobox", { name: "Agent" });
    expect(agent).toHaveTextContent("v4 (default)");

    await user.click(agent);
    const options = within(screen.getByRole("listbox")).getAllByRole("option");
    // A draft or a version older than versioning can't run: listed greyed with why; a discarded one isn't listed.
    expect(options.map((one) => one.textContent)).toEqual([
      "v4 (default)",
      "v3",
      "v5 · Can't be run yet",
      "v1 · Can't be run yet",
    ]);
    expect(options.map((one) => one.getAttribute("aria-disabled"))).toEqual([
      null,
      null,
      "true",
      "true",
    ]);
  });

  it("sends the agent version only when the user changed it", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog();

    await pickOption(user, "Agent", "v3");
    expect(planCalls.at(-1).picks).toEqual({ agent: "a3" });
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenLastCalledWith(
      { agent: "a3" },
      ["k1", "k2"],
      resolved({ agent: "a3" }),
      null,
      null,
      undefined,
    );

    await pickOption(user, "Agent", "v4 (default)");
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      ["k1", "k2"],
      DEFAULTS,
      null,
      null,
      undefined,
    );
  });

  it("requires a successful version lookup and keeps the source agent on retry", async () => {
    const user = userEvent.setup();
    state.versions = undefined;
    state.versionsError = { statusCode: 503 };
    const props = {
      open: true,
      env: ENV,
      initialPicks: { agent: "a3" },
      onSubmit: vi.fn(),
      onClose: vi.fn(),
    };
    const { rerender } = render(<RunDialog {...props} />);
    expect(runButton()).toBeDisabled();
    expect(props.onSubmit).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetchVersions).toHaveBeenCalledOnce();
    state.versionsError = undefined;
    state.versions = VERSIONS;
    rerender(<RunDialog {...props} />);
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "v3",
    );
    await user.click(runButton());
    expect(props.onSubmit).toHaveBeenCalledWith(
      { agent: "a3" },
      undefined,
      resolved({ agent: "a3" }),
      null,
      null,
      undefined,
    );
  });

  it("pre-selects a re-run's agent version", () => {
    const { onSubmit } = renderDialog({ initialPicks: { agent: "a3" } });
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "v3",
    );
    expect(planCalls.at(-1).picks).toEqual({ agent: "a3" });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("sends nothing when the defaults are kept", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog();
    expect(planCalls.at(-1)).toMatchObject({ picks: {}, enabled: true });

    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenCalledWith(
      {},
      ["k1", "k2"],
      DEFAULTS,
      null,
      null,
      undefined,
    );
  });

  it("sends only the versions the user changed", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog();

    await pickOption(user, "Environment", "v1");
    expect(planCalls.at(-1).picks).toEqual({ environment: "e1" });
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenLastCalledWith(
      { environment: "e1" },
      ["k1", "k2"],
      resolved({ environment: "e1" }),
      null,
      null,
      undefined,
    );

    await pickOption(user, "Scenarios", "v2");
    await pickOption(user, "Environment", "v2 (default)");
    await waitForRun();
    await user.click(screen.getByRole("button", { name: "Run" }));
    // The picks go as they are: the server names any the picked suite lacks.
    expect(onSubmit).toHaveBeenLastCalledWith(
      { suite: "s2" },
      ["k1", "k2"],
      resolved({ suite: "s2" }),
      null,
      null,
      undefined,
    );
  });

  it("shows the warnings and offers Run anyway", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ environment: "e1" })] = {
      warnings: [
        {
          code: "suite_unproved",
          message: "Suite v3 hasn't been proved against environment v1",
          piece: "suite",
        },
        {
          code: "bundle_cache_miss",
          message: "The first run of this combination prepares it",
          piece: null,
        },
      ],
    };
    const { onSubmit } = renderDialog();
    expect(screen.getByRole("button", { name: "Run" })).toBeInTheDocument();
    expect(screen.queryByTestId("run-warning")).toBeNull();

    await pickOption(user, "Environment", "v1");
    expect(screen.getAllByTestId("run-warning")).toHaveLength(2);
    expect(
      screen.getByText("Suite v3 hasn't been proved against environment v1"),
    ).toBeInTheDocument();

    // Warnings never block.
    await user.click(screen.getByRole("button", { name: "Run anyway" }));
    expect(onSubmit).toHaveBeenCalledWith(
      { environment: "e1" },
      ["k1", "k2"],
      resolved({ environment: "e1" }),
      null,
      null,
      undefined,
    );
  });

  it("keeps the disabled submit CTA as Run instead of Run anyway when blocked despite warnings", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ environment: "e1" })] = {
      runnable: false,
      blocked_tools: [
        {
          tool: "issue_refund",
          scenarios: [{ key: "k1", name: "Refund a late ride" }],
        },
      ],
      warnings: [
        {
          code: "suite_unproved",
          message: "Suite v3 hasn't been proved against environment v1",
          piece: "suite",
        },
      ],
    };
    renderDialog();

    await pickOption(user, "Environment", "v1");
    expect(screen.getAllByTestId("run-warning")).toHaveLength(1);
    expect(runButton()).toBeDisabled();
    expect(runButton()).toHaveTextContent("Run");
    expect(runButton()).not.toHaveTextContent("Run anyway");
  });

  it("keeps the disabled submit CTA as Run instead of Run anyway when 0 scenarios are selected", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ environment: "e1" })] = {
      warnings: [
        {
          code: "suite_unproved",
          message: "Suite v3 hasn't been proved against environment v1",
          piece: "suite",
        },
      ],
    };
    renderDialog({ scenarioIds: [] });

    await pickOption(user, "Environment", "v1");
    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "Pick at least one scenario to run.",
    );
    expect(runButton()).toBeDisabled();
    expect(runButton()).toHaveTextContent("Run");
    expect(runButton()).not.toHaveTextContent("Run anyway");
  });

  it("keeps Run off while the versions are being checked", () => {
    state.plans[JSON.stringify({})] = { loading: true };
    renderDialog();
    const region = screen.getByTestId("run-plan");
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(
      within(region).getByRole("progressbar", {
        name: "Checking these versions and what the run would block…",
      }),
    ).toBeInTheDocument();
    expect(runButton()).toBeDisabled();
    expect(runButton()).toHaveTextContent("Checking…");
  });

  it("explains a refused plan inline and keeps Run off", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ environment: "e1" })] = {
      error: refusal(
        "version_not_runnable",
        "These versions haven't been run together yet",
      ),
    };
    renderDialog();

    await pickOption(user, "Environment", "v1");
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "These versions haven't been run together yet",
    );
    expect(screen.queryByTestId("run-plan-failed")).toBeNull();
    expect(runButton()).toBeDisabled();
    // A refusal is an answer: Run doesn't read as still checking.
    expect(runButton()).not.toHaveTextContent("Checking…");

    // Back at the defaults the plan resolves again.
    await pickOption(user, "Environment", "v2 (default)");
    expect(screen.queryByTestId("run-error")).toBeNull();
    expect(runButton()).toBeEnabled();
  });

  it("explains a conflicting plan inline", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ suite: "s2" })] = {
      error: { statusCode: 409, message: "This suite version is changing" },
    };
    renderDialog();

    await pickOption(user, "Scenarios", "v2");
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "This suite version is changing",
    );
    expect(runButton()).toBeDisabled();
  });

  it("shows a refused pick under the picker the refusal names", async () => {
    const user = userEvent.setup();
    const message = "This environment version can't be picked";
    state.plans[JSON.stringify({ environment: "e1" })] = {
      error: refusal("version_not_pickable", message, {
        piece: "environment",
      }),
    };
    renderDialog();

    await pickOption(user, "Environment", "v1");
    expect(within(field("Environment")).getByText(message)).toBeInTheDocument();
    expect(within(field("Scenarios")).queryByText(message)).toBeNull();
    expect(screen.queryByTestId("run-error")).toBeNull();
    expect(runButton()).toBeDisabled();
  });

  it("leaves a plan that failed on the server to a note with Try again and lets the run start", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ environment: "e1" })] = {
      error: { statusCode: 503, message: "busy" },
    };
    const { onSubmit } = renderDialog();

    await pickOption(user, "Environment", "v1");
    expect(screen.getByTestId("run-plan-failed")).toHaveTextContent(
      "Couldn't check these versions and what the run would block. The run can still start; a blocked one is refused.",
    );
    expect(screen.queryByTestId("run-error")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetchPlan).toHaveBeenCalled();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenCalled();
  });

  it("pre-selects a re-run's versions and counts only those off the default", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({
      initialPicks: { environment: "e1", suite: "s3" },
    });

    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v1");
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenCalledWith(
      { environment: "e1" },
      ["k1", "k2"],
      resolved({ environment: "e1" }),
      null,
      null,
      undefined,
    );
    expect(screen.queryByTestId("rerun-fallback")).toBeNull();
  });

  it("keeps a re-run's versions when their plan failed on the server", () => {
    const rerunPicks = { environment: "e1", suite: "s2" };
    const key = JSON.stringify(rerunPicks);
    state.plans[key] = { error: { statusCode: 503, message: "busy" } };
    const props = {
      open: true,
      env: ENV,
      scenarioIds: ["k1"],
      initialPicks: rerunPicks,
      onClose: vi.fn(),
      onSubmit: vi.fn(),
    };
    const { rerender } = render(<RunDialog {...props} />);

    const environment = () =>
      screen.getByRole("combobox", { name: "Environment" });
    expect(environment()).toHaveTextContent("v1");
    expect(screen.queryByTestId("rerun-fallback")).toBeNull();
    expect(runButton()).toBeEnabled();

    // No longer checking: a later refusal is explained, not swapped for the
    // defaults.
    state.plans[key] = {
      error: refusal("version_not_runnable", "Not run together yet"),
    };
    rerender(<RunDialog {...props} />);
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "Not run together yet",
    );
    expect(environment()).toHaveTextContent("v1");
    expect(screen.queryByTestId("rerun-fallback")).toBeNull();
  });

  it("starts a re-run of a run that has versions once versioning is off, naming none", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({
      env: { ...ENV, versioning: { enabled: false } },
      initialPicks: { agent: "a3", environment: "e1", suite: "s2" },
    });

    expect(runButton()).toBeEnabled();
    expect(runButton()).toHaveTextContent("Run");
    await user.click(runButton());
    expect(onSubmit).toHaveBeenCalledWith(
      {},
      ["k1", "k2"],
      {},
      null,
      null,
      undefined,
    );
  });

  it("falls back to the defaults for a re-run version no longer active", () => {
    renderDialog({ initialPicks: { environment: "e0", suite: "s2" } });
    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v2 (default)");
    expect(
      screen.getByRole("combobox", { name: "Scenarios" }),
    ).toHaveTextContent("v3 (default)");
    expect(planCalls.at(-1).picks).toEqual({});
    expect(screen.getByTestId("rerun-fallback")).toHaveTextContent(
      "That run's versions can't run now. Use the current defaults instead?",
    );
  });

  it("falls back to the default agent only for a re-run agent version no longer active", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({
      initialPicks: { agent: "a2", environment: "e1", suite: "s2" },
    });
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "v4 (default)",
    );
    // The run's environment and scenario versions are still valid: kept.
    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v1");
    expect(
      screen.getByRole("combobox", { name: "Scenarios" }),
    ).toHaveTextContent("v2");
    expect(planCalls.at(-1).picks).toEqual({ environment: "e1", suite: "s2" });
    expect(screen.getByTestId("rerun-fallback")).toHaveTextContent(
      "That run's agent version can't run now. Use the current default agent instead?",
    );
    expect(runButton()).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Use these versions" }),
    );
    await user.click(runButton());
    const kept = { environment: "e1", suite: "s2" };
    expect(onSubmit).toHaveBeenCalledWith(
      kept,
      ["k1", "k2"],
      resolved(kept),
      null,
      null,
      undefined,
    );
  });

  it("keeps a pre-change run's other versions when its agent can't be picked", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({
      initialPicks: { agent: "a1", environment: "e1", suite: "s2" },
    });
    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "v4 (default)",
    );
    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v1");
    expect(screen.getByTestId("rerun-fallback")).toHaveTextContent(
      "That run's agent version can't run now. Use the current default agent instead?",
    );
    expect(runButton()).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Use these versions" }),
    );
    await user.click(runButton());
    const kept = { environment: "e1", suite: "s2" };
    expect(onSubmit).toHaveBeenCalledWith(
      kept,
      ["k1", "k2"],
      resolved(kept),
      null,
      null,
      undefined,
    );
  });

  it("drops only the agent when the server refuses a re-run's agent pick", async () => {
    const user = userEvent.setup();
    const rerunPicks = { agent: "a3", environment: "e1", suite: "s2" };
    state.plans[JSON.stringify(rerunPicks)] = {
      error: refusal(
        "version_not_pickable",
        "This older agent version can't be run on its own",
        { piece: "agent" },
      ),
    };
    const { onSubmit } = renderDialog({ initialPicks: rerunPicks });

    expect(screen.getByRole("combobox", { name: "Agent" })).toHaveTextContent(
      "v4 (default)",
    );
    expect(
      screen.getByRole("combobox", { name: "Scenarios" }),
    ).toHaveTextContent("v2");
    expect(planCalls.at(-1).picks).toEqual({ environment: "e1", suite: "s2" });
    expect(screen.getByTestId("rerun-fallback")).toHaveTextContent(
      "That run's agent version can't run now. Use the current default agent instead?",
    );
    expect(screen.queryByTestId("run-error")).toBeNull();
    expect(runButton()).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Use these versions" }),
    );
    await user.click(runButton());
    const kept = { environment: "e1", suite: "s2" };
    expect(onSubmit).toHaveBeenCalledWith(
      kept,
      ["k1", "k2"],
      resolved(kept),
      null,
      null,
      undefined,
    );
  });

  it("falls back to every default when the kept versions are refused too", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ environment: "e1", suite: "s2" })] = {
      error: refusal("version_not_runnable", "Not run together yet"),
    };
    const { onSubmit } = renderDialog({
      initialPicks: { agent: "a2", environment: "e1", suite: "s2" },
    });
    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v2 (default)");
    expect(screen.getByTestId("rerun-fallback")).toHaveTextContent(
      "That run's versions can't run now. Use the current defaults instead?",
    );
    expect(screen.queryByTestId("run-error")).toBeNull();
    expect(runButton()).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Use these versions" }),
    );
    await waitForRun();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenCalledWith(
      {},
      ["k1", "k2"],
      DEFAULTS,
      null,
      null,
      undefined,
    );
  });

  it("falls back to the defaults when a re-run's versions are refused", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ environment: "e1", suite: "s2" })] = {
      error: refusal("version_not_runnable", "Not run together yet"),
    };
    const { onSubmit } = renderDialog({
      initialPicks: { environment: "e1", suite: "s2" },
    });

    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v2 (default)");
    expect(screen.getByTestId("rerun-fallback")).toBeInTheDocument();
    expect(screen.queryByTestId("run-error")).toBeNull();
    expect(runButton()).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Use these versions" }),
    );
    await waitForRun();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenCalledWith(
      {},
      ["k1", "k2"],
      DEFAULTS,
      null,
      null,
      undefined,
    );

    // Picking again drops the note.
    await pickOption(user, "Environment", "v1");
    expect(screen.queryByTestId("rerun-fallback")).toBeNull();
  });

  it("explains on first open that the defaults can't run and keeps Run off", () => {
    // An unsealed default pair while building is off.
    state.plans[JSON.stringify({})] = {
      error: refusal(
        "version_not_runnable",
        "These versions haven't been run together yet",
      ),
    };
    renderDialog();
    expect(planCalls.at(-1)).toMatchObject({ picks: {}, enabled: true });
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "These versions haven't been run together yet",
    );
    expect(screen.queryByTestId("run-plan-failed")).toBeNull();
    expect(runButton()).toBeDisabled();
  });

  it("shows a refusal of the defaults for a re-run that pinned nothing", () => {
    state.plans[JSON.stringify({})] = {
      error: refusal("version_not_runnable", "Not run together yet"),
    };
    renderDialog({
      initialPicks: { environment: undefined, suite: undefined },
    });
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "Not run together yet",
    );
    expect(screen.queryByTestId("rerun-fallback")).toBeNull();
    expect(runButton()).toBeDisabled();
  });

  it("shows a refusal that carries only a detail", async () => {
    const user = userEvent.setup();
    state.plans[JSON.stringify({ suite: "s2" })] = {
      error: { statusCode: 409, detail: "Environment is busy" },
    };
    renderDialog();
    await pickOption(user, "Scenarios", "v2");
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "Environment is busy",
    );
  });

  it("asks the plan about a whole-suite run without listing its scenarios", () => {
    renderDialog({ scenarioIds: undefined });
    expect(planCalls.at(-1).scenarioKeys).toBeNull();
  });

  it("runs all of another suite's scenarios when that suite is picked", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({ scenarioIds: undefined });
    expect(checklistCount(3)).toBeInTheDocument();

    await pickOption(user, "Scenarios", "v2");
    expect(checklistCount(2)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenCalledWith(
      { suite: "s2" },
      undefined,
      resolved({ suite: "s2" }),
      null,
      null,
      undefined,
    );
  });

  it("keeps run-all on the server's list for the default suite with versioning off", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({
      scenarioIds: undefined,
      env: { id: "env-1" },
    });
    // With versioning off, version pickers are hidden and no server list count is promised.
    expect(screen.queryByRole("combobox", { name: "Scenarios" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenCalledWith(
      {},
      undefined,
      {},
      null,
      null,
      undefined,
    );
  });

  it("runs the default suite's own scenarios with versioning on, even before the drafts are known", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({ scenarioIds: undefined });
    expect(checklistCount(3)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(onSubmit).toHaveBeenCalledWith(
      {},
      undefined,
      DEFAULTS,
      null,
      null,
      undefined,
    );
  });

  it("runs only the scenarios left ticked in the plan's list", async () => {
    const user = userEvent.setup();
    const onScenarioIdsChange = vi.fn();
    const { onSubmit } = renderDialog({
      scenarioIds: undefined,
      onScenarioIdsChange,
    });
    await user.click(screen.getByRole("checkbox", { name: /k2/ }));
    expect(checklistCount(2)).toBeInTheDocument();
    // The whole suite but the unticked one: the scenarios table follows, and the run names only the one left out.
    expect(onScenarioIdsChange).toHaveBeenCalledWith(undefined, ["k2"]);
    await waitForRun();
    expect(planCalls.at(-1).excludeKeys).toEqual(["k2"]);
    await user.click(runButton());
    expect(onSubmit).toHaveBeenCalledWith({}, undefined, DEFAULTS, null, null, [
      "k2",
    ]);

    // Every one ticked again is the whole suite: no list goes out, so its size has no cap.
    await user.click(screen.getByRole("checkbox", { name: /k2/ }));
    await waitForRun();
    expect(planCalls.at(-1).scenarioKeys).toBeNull();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      undefined,
      DEFAULTS,
      null,
      null,
      undefined,
    );
  });

  it("asks the plan once about quick ticks, not about each one", async () => {
    const user = userEvent.setup();
    renderDialog({ scenarioIds: undefined });
    await user.click(screen.getByRole("checkbox", { name: /k1/ }));
    await user.click(screen.getByRole("checkbox", { name: /k2/ }));
    await waitForRun();
    // Two of three left out: the one left to run is the shorter list, so it goes by name.
    const asked = planCalls.map((call) =>
      JSON.stringify([call.scenarioKeys, call.excludeKeys]),
    );
    expect(asked).toContain(JSON.stringify([["k3"], null]));
    // The pick between the two ticks was never sent.
    expect(asked).not.toContain(JSON.stringify([null, ["k1"]]));
  });

  it("keeps Run off once every scenario is unticked", async () => {
    const user = userEvent.setup();
    renderDialog();
    // Some ticked: the header ticks every one first, then none.
    const every = screen.getByRole("checkbox", {
      name: "Select every scenario that can run",
    });
    await user.click(every);
    await user.click(every);
    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "Pick at least one scenario to run.",
    );
    expect(runButton()).toBeDisabled();
  });

  it("shows the full suite total as denominator when 1 of 60 scenarios is selected", () => {
    state.members = {
      s3: members(...Array.from({ length: 60 }, (_, i) => `k${i + 1}`)),
    };
    renderDialog({ scenarioIds: ["k1"] });
    expect(screen.getByTestId("run-scenarios-count")).toHaveTextContent(
      "1 of 60 will run",
    );
  });

  it("says unsaved changes aren't part of the run", () => {
    state.drafts = { environment: { id: "ed" }, suite: null, set_aside: [] };
    renderDialog();
    expect(screen.getByTestId("run-drafts-note")).toHaveTextContent(
      "Unsaved changes aren't part of this run. Save them first to include them.",
    );
  });

  it("says nothing about unsaved changes when there are none", () => {
    state.drafts = { environment: null, suite: null, set_aside: [] };
    renderDialog();
    expect(screen.queryByTestId("run-drafts-note")).toBeNull();
  });

  it("keeps Run off when the server counts more calls than one run may make", () => {
    state.plans["{}"] = { calls: 220, max_executions: 200, trials: 20 };
    renderDialog({ scenarioIds: undefined, trials: 20 });
    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "A run allows up to 200 calls; 11 × 20 is 220. Select fewer scenarios or lower the repeats.",
    );
    expect(runButton()).toBeDisabled();
  });

  it("keeps Run off and says why when the scenarios times the repeats pass the server's limit", () => {
    const keys = Array.from({ length: 51 }, (_, i) => `k${i + 1}`);
    state.members.s3 = members(...keys);
    renderDialog({ scenarioIds: keys, trials: 20 });
    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "A run allows up to 1,000 calls; 51 × 20 is 1,020. Select fewer scenarios or lower the repeats.",
    );
    expect(runButton()).toBeDisabled();
  });

  it("lets the trials be typed over, showing the error and keeping Run off until it is a whole number", async () => {
    const user = userEvent.setup();
    const onTrialsChange = vi.fn();
    renderDialog({ trials: 12, onTrialsChange });
    const field = screen.getByRole("spinbutton", {
      name: "Trials per scenario",
    });
    await user.clear(field);
    expect(field).toHaveValue(null);
    expect(
      screen.getByText("Use a whole number from 1 to 20"),
    ).toBeInTheDocument();
    expect(runButton()).toBeDisabled();
    await user.type(field, "7");
    expect(field).toHaveValue(7);
    expect(onTrialsChange).toHaveBeenLastCalledWith(7);
    expect(screen.queryByText("Use a whole number from 1 to 20")).toBeNull();
  });

  it("lets a run of exactly the server's limit start", () => {
    const keys = Array.from({ length: 50 }, (_, i) => `k${i + 1}`);
    state.members.s3 = members(...keys);
    renderDialog({ scenarioIds: keys, trials: 20 });
    expect(screen.queryByTestId("run-blocked")).not.toBeInTheDocument();
    expect(runButton()).toBeEnabled();
  });

  it("lets a run of 220 start when the server allows 1000", () => {
    const keys = Array.from({ length: 11 }, (_, i) => `k${i + 1}`);
    state.members.s3 = members(...keys);
    renderDialog({ scenarioIds: keys, trials: 20 });
    expect(screen.queryByTestId("run-blocked")).not.toBeInTheDocument();
    expect(runButton()).toBeEnabled();
  });

  it("follows a deployment that lowers the limit", () => {
    state.capabilities = { run_limits: { max_executions_per_run: 100 } };
    const keys = Array.from({ length: 6 }, (_, i) => `k${i + 1}`);
    state.members.s3 = members(...keys);
    renderDialog({ scenarioIds: keys, trials: 20 });
    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "A run allows up to 100 calls; 6 × 20 is 120. Select fewer scenarios or lower the repeats.",
    );
  });

  it("leaves the size to the server when it doesn't say its limit", () => {
    state.capabilities = {};
    const keys = Array.from({ length: 51 }, (_, i) => `k${i + 1}`);
    state.members.s3 = members(...keys);
    renderDialog({ scenarioIds: keys, trials: 20 });
    expect(screen.queryByTestId("run-blocked")).not.toBeInTheDocument();
  });

  it("collapses to its edge tab and keeps the picks mounted", async () => {
    const user = userEvent.setup();
    const onCollapsedChange = vi.fn();
    const props = {
      open: true,
      env: ENV,
      scenarioIds: ["k1"],
      onClose: vi.fn(),
      onCollapsedChange,
    };
    const { rerender } = render(<RunDialog {...props} />);
    await pickOption(user, "Environment", "v1");
    await user.click(screen.getByRole("button", { name: "Collapse run plan" }));
    expect(onCollapsedChange).toHaveBeenCalledWith(true);
    rerender(<RunDialog {...props} collapsed />);
    expect(screen.queryByRole("combobox", { name: "Environment" })).toBeNull();
    rerender(<RunDialog {...props} collapsed={false} />);
    expect(
      screen.getByRole("combobox", { name: "Environment" }),
    ).toHaveTextContent("v1");
  });

  it("gives focus back when closed, and stays when asked for again as it slides shut", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const plan = (request) => (
      <>
        <button type="button">Run simulation</button>
        {request && (
          <RunDialog
            open
            env={ENV}
            scenarioIds={["k1"]}
            onClose={onClose}
            request={request}
          />
        )}
      </>
    );
    const { rerender } = render(plan());
    const opener = screen.getByRole("button", { name: "Run simulation" });
    await user.click(opener);
    rerender(plan(1));
    await waitFor(() => expect(opener).not.toHaveFocus());
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(opener).toHaveFocus();
    rerender(plan(2));
    await new Promise((resolve) => {
      setTimeout(resolve, 400);
    });
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeVisible();
  });

  it("closes on Escape from inside the plan, not from the rest of the page", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(
      <>
        <input aria-label="Reply to the builder" />
        <p>An earlier message</p>
        <RunDialog open env={ENV} scenarioIds={["k1"]} onClose={onClose} />
      </>,
    );
    // It takes focus as it opens.
    await waitFor(() =>
      expect(screen.getByRole("complementary")).toContainElement(
        document.activeElement,
      ),
    );
    await user.click(screen.getByLabelText("Reply to the builder"));
    await user.keyboard("{Escape}");
    await user.click(screen.getByText("An earlier message"));
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("combobox", { name: "Environment" }));
    // The first Escape is the open list's.
    await user.keyboard("{Escape}");
    await new Promise((resolve) => {
      setTimeout(resolve, 400);
    });
    expect(onClose).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });

  it("keeps a pick of the default pinned when the default moves, while Fix is off", async () => {
    const user = userEvent.setup();
    const props = { open: true, env: ENV, scenarioIds: ["k1"] };
    const { rerender } = render(<RunDialog {...props} />);
    await pickOption(user, "Environment", "v1");
    await pickOption(user, "Environment", "v2 (default)");
    state.versions = {
      ...VERSIONS,
      environment: [
        item({ id: "e3", label: "v3", is_default: true }),
        item({ id: "e2", label: "v2" }),
      ],
    };
    rerender(<RunDialog {...props} />);
    const picker = screen.getByRole("combobox", { name: "Environment" });
    expect(picker).toHaveTextContent("v2");
    expect(picker).not.toHaveTextContent("v3");
  });

  it("says why Run is off when the picked suite has no scenarios", async () => {
    const user = userEvent.setup();
    state.members.s2 = [];
    renderDialog({ scenarioIds: undefined });
    await pickOption(user, "Scenarios", "v2");
    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "v2 has no scenarios to run.",
    );
    expect(runButton()).toBeDisabled();
  });

  it("shows the server's word on picks the picked suite lacks, keeps Run off and runs none, and starts again from all", async () => {
    const user = userEvent.setup();
    const onScenarioIdsChange = vi.fn();
    state.readinessError = {
      error: "scenario_selection_unknown",
      message: "k2 is not in this scenario version",
    };
    renderDialog({ onScenarioIdsChange });
    const note = screen.getByTestId("run-unknown-picks");
    expect(note).toHaveTextContent("k2 is not in this scenario version");
    expect(runButton()).toBeDisabled();
    expect(screen.getByTestId("run-scenarios-count")).toHaveTextContent(
      /^0 of/,
    );
    await user.click(
      within(note).getByRole("button", { name: "Select all scenarios" }),
    );
    expect(onScenarioIdsChange).toHaveBeenLastCalledWith(undefined, []);
  });
  it("explains a refused run inline", () => {
    renderDialog({
      error: {
        statusCode: 422,
        error: "version_not_runnable",
        message: "These versions haven't been run together yet",
      },
    });
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "These versions haven't been run together yet",
    );
  });

  it("shows a version that can't be picked at the picker it names", async () => {
    const user = userEvent.setup();
    const error = refusal(
      "version_not_pickable",
      "This suite version can't be picked for this environment",
      { piece: "suite" },
    );
    renderDialog({ error });
    expect(screen.queryByTestId("run-error")).toBeNull();
    expect(
      within(field("Scenarios")).getByText(
        "This suite version can't be picked for this environment",
      ),
    ).toBeInTheDocument();
    expect(
      within(field("Environment")).queryByText(/can't be picked/),
    ).toBeNull();

    // Changing a pick clears it.
    await pickOption(user, "Scenarios", "v2");
    expect(
      screen.queryByText(
        "This suite version can't be picked for this environment",
      ),
    ).toBeNull();
  });

  it("shows an agent version that can't be picked at the agent field", () => {
    renderDialog({
      error: refusal(
        "version_not_pickable",
        "Only the environment's current agent version can be picked for now",
        { piece: "agent" },
      ),
    });
    expect(
      within(field("Agent")).getByText(
        "Only the environment's current agent version can be picked for now",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("run-error")).toBeNull();
  });

  it("explains a refusal naming no picker inline", () => {
    renderDialog({
      error: refusal(
        "version_not_pickable",
        "Versions can't be picked for this environment",
        { piece: null },
      ),
    });
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "Versions can't be picked for this environment",
    );
  });

  it("explains a reused request key inline", () => {
    renderDialog({
      error: {
        statusCode: 409,
        error: "idempotency_key_reused",
        message: "This request was already sent with other versions",
      },
    });
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "This request was already sent with other versions",
    );
  });

  it.each([
    [
      "pair_validating",
      "These versions are being checked together. Run them once the check ends.",
    ],
    [
      "pair_failed",
      "These versions failed their check together. Fix them and check again.",
    ],
  ])(
    "explains a %s refusal inline in our words when the server sends none",
    (code, text) => {
      renderDialog({ error: { statusCode: 409, error: code } });
      expect(screen.getByTestId("run-error")).toHaveTextContent(text);
    },
  );

  it.each([
    [
      "pair_validating",
      "These versions are being checked together. Run them again when the check ends, at the latest in 45 minutes.",
    ],
    [
      "pair_failed",
      "These versions failed their check together: the agent did not pass this environment's checks. Fix them, or check again from Ready to run.",
    ],
  ])("shows the server's reason and wait for a %s refusal", (code, message) => {
    renderDialog({ error: { statusCode: 409, error: code, message } });
    expect(screen.getByTestId("run-error")).toHaveTextContent(message);
  });

  it("explains in place that every selected case is held back, with the server's reasons", () => {
    const message =
      "No run was created: every selected case is held back (Controlled tool routing: Called, but the test world never received it: get_deal). Fix it, or select cases it does not hold back.";
    renderDialog({
      error: { statusCode: 409, error: "all_cases_blocked", message },
    });
    expect(screen.getByTestId("run-error")).toHaveTextContent(message);
  });

  it("leaves other failures to the snackbar", () => {
    renderDialog({ error: { statusCode: 500, message: "boom" } });
    expect(screen.queryByTestId("run-error")).toBeNull();
  });

  it("sends the seed as typed, with no check of its own", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog();
    expect(screen.getByRole("textbox", { name: "Random seed" })).toBeVisible();
    expect(
      screen.getByText(
        "Use the same number to get the same variations in every run. Leave empty for new variations each time.",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "About the random seed" }),
    ).toBeInTheDocument();
    await user.type(screen.getByTestId("run-seed"), "abc");
    expect(screen.getByTestId("run-seed")).toHaveValue("");
    await user.type(screen.getByTestId("run-seed"), " 9223372036854775808 ");
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      ["k1", "k2"],
      DEFAULTS,
      "9223372036854775808",
      null,
      undefined,
    );
  });

  it("shows the server's refusal of a seed under the seed, and lets the run go again once the seed changes", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    const refused = {
      statusCode: 400,
      code: "invalid_seed",
      attr: "seed",
      message: "seed: A seed is a whole number from 0 to 2^63 - 1.",
      details: { seed: ["A seed is a whole number from 0 to 2^63 - 1."] },
    };
    render(
      <RunDialog
        open
        env={ENV}
        scenarioIds={["k1", "k2"]}
        trials={1}
        initialSeed="-4"
        onClose={vi.fn()}
        onSubmit={onSubmit}
        error={refused}
      />,
    );
    const seed = screen.getByTestId("run-seed");
    expect(seed).toBeVisible();
    expect(seed).toHaveAccessibleDescription(
      "A seed is a whole number from 0 to 2^63 - 1.",
    );
    // Said once, under the seed, never as the dialog's own error.
    expect(screen.queryByText(/^seed: /)).toBeNull();
    expect(runButton()).toBeDisabled();
    await user.clear(seed);
    await user.type(seed, "42");
    expect(seed).not.toHaveAccessibleDescription(/2\^63/);
    await waitFor(() => expect(runButton()).toBeEnabled());
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      ["k1", "k2"],
      DEFAULTS,
      "42",
      null,
      undefined,
    );
  });

  it("starts a re-run from its run's seed, exactly, past what a JavaScript number holds", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({ initialSeed: "7902065059689103066" });
    expect(screen.getByTestId("run-seed")).toHaveValue("7902065059689103066");
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      ["k1", "k2"],
      DEFAULTS,
      "7902065059689103066",
      null,
      undefined,
    );
  });
});

describe("RunDialog split of a locked version", () => {
  // The default pair (e2, s3) is locked as version 2026.11.1; e1 with s3 was
  // locked once and unlocked.
  const lockedVersion = (overrides) => ({
    id: "r1",
    label: "2026.11.1",
    environment_version_id: "e2",
    suite_version_id: "s3",
    locked_at: "2026-11-20T09:00:00Z",
    unlocked_at: null,
    train: 3,
    test: 2,
    ...overrides,
  });
  const LOCKED_VERSIONS = [
    lockedVersion(),
    lockedVersion({
      id: "r0",
      label: "2026.10.1",
      environment_version_id: "e1",
      unlocked_at: "2026-11-01T09:00:00Z",
    }),
  ];
  const splitPicker = () => screen.queryByRole("combobox", { name: "Split" });
  const SPLIT_PLANS = {
    "split:train": { scenario_keys: ["k1", "k2", "k3"] },
    "split:test": { scenario_keys: ["k1", "k2"] },
  };

  beforeEach(() => {
    state.versions = { ...VERSIONS, locked_versions: LOCKED_VERSIONS };
    // Each split's plan names its scenarios; the list shows only those.
    state.plans = SPLIT_PLANS;
    state.members = { s3: members("k1", "k2", "k3"), s2: members("k1", "k9") };
    planCalls.length = 0;
    state.drafts = null;
    state.versionsError = undefined;
  });

  it("offers no split when the environment has no locked version", () => {
    state.versions = VERSIONS;
    renderDialog({ scenarioIds: undefined });
    expect(splitPicker()).toBeNull();
  });

  it("runs a sealed release split without authored readiness or an empty agent picker", async () => {
    const user = userEvent.setup();
    state.versions = { ...state.versions, agent: [] };
    state.plans = { ...SPLIT_PLANS, "split:test": { scenario_keys: ["k1"] } };
    const { onSubmit } = renderDialog({
      env: { ...ENV, composition: { suite: {} } },
      scenarioIds: undefined,
    });
    expect(screen.queryByRole("combobox", { name: "Agent" })).toBeNull();
    await user.click(splitPicker());
    await user.click(
      screen.getByRole("option", { name: "Test split · 2 scenarios" }),
    );
    expect(useReadiness.mock.lastCall[2].enabled).toBe(false);
    expect(runButton()).toBeEnabled();
    await user.click(runButton());
    expect(onSubmit.mock.lastCall[4]).toBe("test");
  });

  it("offers no split when the picked versions are unlocked", async () => {
    const user = userEvent.setup();
    renderDialog({ scenarioIds: undefined });
    await pickOption(user, "Environment", "v1");
    // e1 with s3 was unlocked: its split is no longer offered.
    expect(splitPicker()).toBeNull();
  });

  it("offers the locked version's splits with their sizes, all scenarios first", async () => {
    const user = userEvent.setup();
    renderDialog({ scenarioIds: undefined });
    expect(splitPicker()).toHaveTextContent("All scenarios");
    await user.click(splitPicker());
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual([
      "All scenarios",
      "Train split · 3 scenarios",
      "Test split · 2 scenarios",
    ]);
  });

  it("runs a whole split without listing its scenarios", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({ scenarioIds: undefined, trials: 3 });

    await pickOption(user, "Split", "Test split · 2 scenarios");
    expect(planCalls.at(-1)).toMatchObject({
      picks: {},
      scenarioKeys: null,
      split: "test",
    });
    expect(
      screen.getByText("Runs the test split of lock 2026.11.1: 2 scenarios."),
    ).toBeInTheDocument();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      undefined,
      DEFAULTS,
      null,
      "test",
      undefined,
    );
  });

  it("asks the plan with no split until one is picked", () => {
    renderDialog({ scenarioIds: undefined });
    expect(planCalls.at(-1).split).toBeNull();
  });

  it("keeps Run off for an empty split", async () => {
    const user = userEvent.setup();
    state.versions = {
      ...VERSIONS,
      locked_versions: [lockedVersion({ test: 0 })],
    };
    renderDialog({ scenarioIds: undefined });
    await pickOption(user, "Split", "Test split · 0 scenarios");
    expect(screen.getByTestId("run-blocked")).toHaveTextContent(
      "The test split has no scenarios to run.",
    );
    expect(runButton()).toBeDisabled();
  });

  it("asks readiness about the split's scenarios, as the plan names them", async () => {
    const user = userEvent.setup();
    state.plans = { "split:test": { scenario_keys: ["k2", "k3"] } };
    renderDialog({ scenarioIds: undefined });

    await pickOption(user, "Split", "Test split · 2 scenarios");

    expect(useReadiness.mock.lastCall[2]).toMatchObject({
      keys: ["k2", "k3"],
      enabled: true,
    });
  });

  it("asks no readiness for a split until the plan names its scenarios", async () => {
    const user = userEvent.setup();
    state.plans = { "split:test": { loading: true } };
    renderDialog({ scenarioIds: undefined });

    await pickOption(user, "Split", "Test split · 2 scenarios");

    expect(useReadiness.mock.lastCall[2].enabled).toBe(false);
  });

  it("counts the split's scenarios the run can play now", async () => {
    const user = userEvent.setup();
    state.plans = { "split:test": { scenario_keys: ["k3"] } };
    renderDialog({ scenarioIds: undefined });

    await pickOption(user, "Split", "Test split · 2 scenarios");

    expect(
      screen.getByText("Runs the test split of lock 2026.11.1: 1 scenario."),
    ).toBeInTheDocument();
  });

  it("keeps Run off when the plan refuses an empty split", async () => {
    const user = userEvent.setup();
    const message =
      "The test split of lock 2026.11.1 has no scenario this run can play.";
    state.plans = { "split:test": { error: refusal("split_empty", message) } };
    renderDialog({ scenarioIds: undefined });

    await pickOption(user, "Split", "Test split · 2 scenarios");

    expect(screen.getByTestId("run-error")).toHaveTextContent(message);
    expect(runButton()).toBeDisabled();
  });

  it("drops the split when the picked versions are not locked", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({ scenarioIds: undefined });
    await pickOption(user, "Split", "Train split · 3 scenarios");

    await pickOption(user, "Environment", "v1");
    expect(splitPicker()).toBeNull();
    expect(planCalls.at(-1).split).toBeNull();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      { environment: "e1" },
      undefined,
      resolved({ environment: "e1" }),
      null,
      null,
      undefined,
    );
  });

  it("runs a split whole, its list locked, and sets aside the picks until All scenarios", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({ scenarioIds: ["k1", "k3"] });
    await pickOption(user, "Split", "Test split · 2 scenarios");
    expect(screen.queryByRole("checkbox", { name: /k3/ })).toBeNull();
    for (const key of ["k1", "k2"]) {
      const row = screen.getByRole("checkbox", { name: key });
      expect(row).toBeChecked();
      expect(row).toBeDisabled();
    }
    expect(screen.getByTestId("run-split-picks")).toHaveTextContent(
      "Only the test split's scenarios run, so this list is locked and your 2 picked scenarios aren't used. Pick All scenarios to choose them again.",
    );
    expect(planCalls.at(-1)).toMatchObject({
      scenarioKeys: null,
      split: "test",
    });
    await waitForRun();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      undefined,
      DEFAULTS,
      null,
      "test",
      undefined,
    );

    await pickOption(user, "Split", "All scenarios");
    expect(screen.getByRole("checkbox", { name: "k3" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "k2" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "k2" })).toBeEnabled();
  });

  it("offers a retry when the scenarios or the split's scenarios can't be read", async () => {
    const user = userEvent.setup();
    state.plans = { ...SPLIT_PLANS, "split:test": { error: new Error("500") } };
    renderDialog({ scenarioIds: undefined });
    await pickOption(user, "Split", "Test split · 2 scenarios");
    expect(screen.queryByTestId("run-scenarios")).toBeNull();
    const failed = screen.getByTestId("run-split-failed");
    expect(failed).toHaveTextContent(
      "Couldn't load the scenarios in the test split.",
    );
    await user.click(within(failed).getByRole("button", { name: "Try again" }));
    expect(refetchPlan).toHaveBeenCalled();

    state.members = { s3: "error" };
    await pickOption(user, "Split", "All scenarios");
    await user.click(
      within(screen.getByTestId("run-members-failed")).getByRole("button", {
        name: "Try again",
      }),
    );
    expect(refetchMembers).toHaveBeenCalled();
  });

  it("pre-selects a re-run's split", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({
      initialPicks: { environment: "e2", suite: "s3", split: "test" },
    });
    expect(splitPicker()).toHaveTextContent("Test split · 2 scenarios");
    expect(screen.queryByTestId("rerun-split-fallback")).toBeNull();
    await waitForRun();
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      {},
      undefined,
      DEFAULTS,
      null,
      "test",
      undefined,
    );
  });

  it("says when a re-run's versions are unlocked and runs without its split", async () => {
    const user = userEvent.setup();
    const { onSubmit } = renderDialog({
      initialPicks: { environment: "e1", suite: "s3", split: "test" },
    });
    expect(splitPicker()).toBeNull();
    expect(screen.getByTestId("rerun-split-fallback")).toHaveTextContent(
      "That run's versions are unlocked now, so this run doesn't use its split.",
    );
    await user.click(runButton());
    expect(onSubmit).toHaveBeenLastCalledWith(
      { environment: "e1" },
      ["k1", "k2"],
      resolved({ environment: "e1" }),
      null,
      null,
      undefined,
    );
  });

  it("explains a refused split inline", () => {
    renderDialog({
      error: refusal(
        "split_scenario_outside",
        "k1 is not in the test split of lock 2026.11.1.",
      ),
    });
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "k1 is not in the test split of lock 2026.11.1.",
    );
  });

  it("explains a split the versions can't take inline", () => {
    renderDialog({
      error: refusal(
        "split_needs_locked_version",
        "Lock these versions to run their train or test split.",
      ),
    });
    expect(screen.getByTestId("run-error")).toHaveTextContent(
      "Lock these versions to run their train or test split.",
    );
  });

  it("names a version by its number and its name in the pickers", () => {
    state.versions = {
      ...VERSIONS,
      environment: [
        item({
          id: "e2",
          label: "v2",
          name: "Refunds 14 days",
          is_default: true,
        }),
      ],
    };
    renderDialog();
    expect(
      screen.getByText("v2 · Refunds 14 days (default)"),
    ).toBeInTheDocument();
  });

  describe("RunDialog run plan", () => {
    const selection = (overrides = {}) => ({
      requested: 2,
      running: 1,
      held_back: {
        count: 1,
        keys: ["k2"],
        names: { k2: "Refund twice" },
        by: { not_validated: 1 },
        by_key: { k2: "not_validated" },
        reason_by_key: { k2: "Not proved on these versions yet" },
        truncated: false,
      },
      // A case's own lifecycle row has words in `reasons` but no `held_by` entry: that lists report rows only.
      reasons: { not_validated: "Not proved on these versions yet" },
      held_by: [],
      ...overrides,
    });
    beforeEach(() => {
      state.versions = VERSIONS;
      state.plans = {};
      state.members = { s3: members("k1", "k2", "k3") };
      state.selection = undefined;
      state.report = undefined;
      state.cases = undefined;
    });

    it("says how many run, groups the held ones by reason, and runs that many", async () => {
      const user = userEvent.setup();
      state.selection = selection();
      renderDialog();
      expect(screen.getByTestId("readiness-summary")).toHaveTextContent(
        "1 of 2 will run",
      );
      const held = within(screen.getByTestId("run-held-back"));
      expect(held.getByText("1 scenario")).toBeInTheDocument();
      await user.click(
        held.getByRole("button", { name: /Not validated on these versions/ }),
      );
      expect(held.getByText("Refund twice")).toBeInTheDocument();
      expect(
        held.getByText("Not proved on these versions yet"),
      ).toBeInTheDocument();
      // Held ones fold out of the list, never ticked.
      expect(screen.getByTestId("run-scenarios-count")).toHaveTextContent(
        "1 of 3 will run · 1 held back",
      );
      expect(runButton()).toHaveTextContent("Run 1 scenario");
    });

    it("narrows the held-back group to a search's matches, and says when every match is held", async () => {
      const user = userEvent.setup();
      state.selection = selection();
      renderDialog();
      const list = within(screen.getByTestId("run-scenarios"));
      await user.type(list.getByRole("textbox", { name: /search/i }), "k2");
      await waitFor(() =>
        expect(
          list.getByText(
            "Every match is held back or can't run here. See below.",
          ),
        ).toBeInTheDocument(),
      );
      expect(list.getByTestId("run-scenarios-held")).toHaveTextContent(
        "Held back · 1",
      );
      // The header still counts every pick against the suite total.
      expect(screen.getByTestId("run-scenarios-count")).toHaveTextContent(
        "1 of 3 will run · 1 held back",
      );

      await user.clear(list.getByRole("textbox", { name: /search/i }));
      await user.type(list.getByRole("textbox", { name: /search/i }), "k1");
      await waitFor(() =>
        expect(list.queryByTestId("run-scenarios-held")).toBeNull(),
      );
      expect(list.getByRole("checkbox", { name: "k1" })).toBeInTheDocument();
    });

    it("keeps a scenario whose tool reaches production in the run, saying its calls are blocked", () => {
      state.plans[JSON.stringify({})] = {
        blocked_tools: [
          { tool: "issue_refund", scenarios: [{ key: "k2", name: "k2" }] },
        ],
        runnable: true,
      };
      renderDialog({ scenarioIds: undefined });
      const list = within(screen.getByTestId("run-scenarios"));
      expect(list.getByRole("checkbox", { name: "k2" })).toBeChecked();
      expect(
        list.getByText("Calls to issue_refund are blocked"),
      ).toBeInTheDocument();
      expect(list.queryByTestId("run-scenarios-cant-run")).toBeNull();
    });

    it("lists them as can't run only when the backend refuses the run", () => {
      state.plans[JSON.stringify({})] = {
        blocked_tools: [
          { tool: "issue_refund", scenarios: [{ key: "k2", name: "k2" }] },
        ],
        runnable: false,
      };
      renderDialog({ scenarioIds: ["k2"] });
      const list = within(screen.getByTestId("run-scenarios"));
      expect(list.getByTestId("run-scenarios-cant-run")).toHaveTextContent(
        "Can't run",
      );
      expect(list.queryByText("Calls to issue_refund are blocked")).toBeNull();
      expect(runButton()).toBeDisabled();
    });

    it("counts nothing from the last answer once every scenario is unticked", async () => {
      const user = userEvent.setup();
      state.selection = selection({
        requested: 3,
        running: 3,
        held_back: { count: 0, keys: [] },
      });
      renderDialog();
      expect(runButton()).toHaveTextContent("Run 3 scenarios");
      const every = screen.getByRole("checkbox", {
        name: "Select every scenario that can run",
      });
      await user.click(every);
      await user.click(every);
      expect(screen.getByTestId("run-scenarios-count")).toHaveTextContent(
        "0 of 3 will run",
      );
      await waitFor(() =>
        expect(runButton()).not.toHaveTextContent(/Run \d+ scenario/),
      );
    });

    it("gives each held scenario its own reason, not the ones joined for its row", async () => {
      const user = userEvent.setup();
      state.selection = selection({
        held_back: {
          count: 2,
          keys: ["k1", "k2"],
          names: {},
          by: { scenario_archived: 1, tool_routing: 1 },
          by_key: { k1: "scenario_archived", k2: "tool_routing" },
          reason_by_key: { k1: "Archived on 24 Nov" },
        },
        reasons: {
          scenario_archived: "Archived on 24 Nov; Archived on 20 Nov",
          tool_routing: "refund reaches production",
        },
      });
      renderDialog();
      const held = within(screen.getByTestId("run-held-back"));
      expect(held.getByText("refund reaches production")).toBeInTheDocument();
      await user.click(held.getByRole("button", { name: /^Archived/ }));
      expect(held.getByText("Archived on 24 Nov")).toBeInTheDocument();
      expect(held.queryByText(/20 Nov/)).toBeNull();
    });

    it("never shows a lifecycle row's joined reasons, and counts the ones the report doesn't name", () => {
      state.selection = selection({
        held_back: {
          count: 3,
          keys: ["k1"],
          names: {},
          by: { scenario_archived: 1, not_validated: 2 },
          by_key: { k1: "scenario_archived" },
        },
        reasons: {
          scenario_archived: "Archived on 24 Nov; Archived on 20 Nov",
          not_validated: "Not validated yet; In a draft",
        },
      });
      renderDialog();
      const held = within(screen.getByTestId("run-held-back"));
      expect(
        held.getByRole("button", { name: /^Archived 1 scenario/ }),
      ).toBeInTheDocument();
      expect(
        held.getByRole("button", {
          name: /^Not validated on these versions 2 scenarios/,
        }),
      ).toBeInTheDocument();
      expect(held.queryByText(/; /)).toBeNull();
    });

    it("words a held-back code the report sends no text for", () => {
      state.selection = selection({
        held_back: {
          count: 1,
          keys: ["k2"],
          names: { k2: "Refund twice" },
          by: { pair_failed: 1 },
          by_key: { k2: "pair_failed" },
        },
        reasons: {},
      });
      renderDialog();
      expect(
        screen.getByText("These versions failed their check together"),
      ).toBeInTheDocument();
    });

    it("gives the scenarios a failed check holds the reason a run is refused with", () => {
      state.selection = selection({
        held_back: {
          count: 1,
          keys: ["k2"],
          names: { k2: "Refund twice" },
          by: { pair_failed: 1 },
          by_key: { k2: "pair_failed" },
        },
        reasons: {
          pair_failed: "the agent did not pass this environment's checks",
        },
      });
      renderDialog();
      const held = within(screen.getByTestId("run-held-back"));
      expect(
        held.getByText("The agent did not pass this environment's checks"),
      ).toBeInTheDocument();
      expect(
        held.queryByText("These versions failed their check together"),
      ).not.toBeInTheDocument();
    });

    it("names five of a reason's scenarios, the rest one click away, and counts what the report leaves out", async () => {
      const user = userEvent.setup();
      const keys = ["a", "b", "c", "d", "e", "f"];
      state.selection = selection({
        held_back: {
          count: 8,
          keys,
          names: {},
          by: { not_validated: 6, proof_failed: 2 },
          by_key: Object.fromEntries(keys.map((key) => [key, "not_validated"])),
          truncated: true,
        },
        reasons: {},
      });
      renderDialog();
      const held = within(screen.getByTestId("run-held-back"));
      await user.click(held.getByRole("button", { name: /^Not validated/ }));
      expect(held.getByText("e")).toBeInTheDocument();
      expect(held.queryByText("f")).toBeNull();
      await user.click(held.getByRole("button", { name: "Show all 6" }));
      expect(held.getByText("f")).toBeInTheDocument();
      // A reason no listed scenario carries is still counted.
      await user.click(held.getByRole("button", { name: /^Its proof failed/ }));
      expect(held.getByText("and 2 more")).toBeInTheDocument();
    });

    it("puts the changed-since-proved warning under the Readiness row with every key one click away", async () => {
      const user = userEvent.setup();
      state.plans[JSON.stringify({})] = {
        warnings: [
          {
            code: "scenarios_need_revalidation",
            message: "Saved changes changed what 2 scenarios are graded on",
            piece: "suite",
            scenario_keys: ["case-1", "case-6"],
          },
        ],
      };
      renderDialog();
      const box = screen.getByTestId("run-changed-since-proved");
      expect(
        within(box).getByText(/changed what 2 scenarios are graded on/),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("run-warning")).toBeNull();
      await user.click(within(box).getByRole("button", { name: "Show which" }));
      expect(within(box).getByText("case-6")).toBeInTheDocument();
    });

    it("asks for readiness only once the selection has settled", () => {
      const readinessAsked = () => useReadiness.mock.lastCall[2].enabled;
      renderDialog({ scenarioIds: [] });
      expect(readinessAsked()).toBe(false);
      renderDialog();
      expect(readinessAsked()).toBe(true);
    });

    // The server caps a named list, and reads the picked version whole without one.
    it("names no scenarios to readiness for a run of them all", () => {
      renderDialog({ scenarioIds: undefined });
      expect(useReadiness.mock.lastCall[2].keys).toBeNull();
      renderDialog({ scenarioIds: ["k1"] });
      expect(useReadiness.mock.lastCall[2].keys).toEqual(["k1"]);
    });

    it("holds the run when every picked scenario is held back", () => {
      state.selection = selection({
        running: 0,
        held_back: {
          count: 2,
          keys: ["k1", "k2"],
          names: {},
          by: { not_validated: 2 },
        },
      });
      renderDialog();
      expect(
        screen.getByText(
          "Every picked scenario is held back, so nothing would run.",
        ),
      ).toBeInTheDocument();
      expect(runButton()).toBeDisabled();
    });

    it.each(["validate_first", "run_unvalidated"])(
      "lets the run through when every held scenario only waits on a check the server runs (%s)",
      (next) => {
        state.selection = selection({
          running: 0,
          next,
          held_back: {
            count: 2,
            keys: ["k1", "k2"],
            names: {},
            by: { not_validated: 2 },
          },
        });
        renderDialog();
        expect(
          screen.queryByText(
            "Every picked scenario is held back, so nothing would run.",
          ),
        ).toBeNull();
        expect(runButton()).toBeEnabled();
      },
    );

    // Shaped like a real report: a production-only tool holds every scenario back.
    const report = (validation = { state: "ready" }) => ({
      validation,
      answer: { kind: "blocked" },
      pairing: { evidence: "pair_certificate", agent_version: { id: "a1" } },
      computed_at: "2026-11-23T14:00:00Z",
      areas: [
        { id: "tool_binding", rows: ["tool_routing"] },
        { id: "cancellation", rows: ["cancel"] },
      ],
      rows: [
        {
          id: "tool_routing",
          area: "tool_binding",
          status: "blocked",
          measured: true,
          reason: "lookup_order reaches production",
          affected: { count: 2 },
          fix: {
            type: "production_only",
            category: "agent_version",
            action: "Upload a new agent version that serves lookup_order",
            would: "lookup_order runs in the test world",
            recheck: null,
          },
        },
        {
          id: "cancel",
          area: "cancellation",
          status: "supported",
          measured: true,
        },
      ],
      selection: selection(),
    });

    it("shows what holds the pair back and opens the agent's versions for a fix on the agent", async () => {
      const user = userEvent.setup();
      const onOpenAgentVersions = vi.fn();
      state.report = report();
      renderDialog({ onOpenAgentVersions });
      const section = within(screen.getByTestId("ready-to-run"));
      expect(section.getByText(/1 blocker to fix/)).toBeInTheDocument();
      expect(section.getByText("2 blocked")).toBeInTheDocument();
      expect(
        section.getByText("Also ready: Run can be stopped"),
      ).toBeInTheDocument();
      // The only blocker starts open, its fix showing.
      await user.click(
        section.getByRole("button", { name: "Open agent versions" }),
      );
      expect(onOpenAgentVersions).toHaveBeenCalledTimes(1);
    });

    it.each([
      ["validate_first", "Run will validate first", "not_run"],
      ["run_unvalidated", "Will run unvalidated", "check_unavailable"],
    ])(
      "aligns the readiness verdict and keeps the first fix secondary when Run is enabled (%s)",
      (next, expectedVerdict, validationState) => {
        state.report = {
          ...report({ state: validationState }),
          selection: selection({
            running: 0,
            next,
            held_back: {
              count: 2,
              keys: ["k1", "k2"],
              names: {},
              by: { not_validated: 2 },
            },
          }),
        };
        renderDialog({ onOpenAgentVersions: vi.fn() });
        const summary = screen.getByTestId("readiness-summary");
        expect(summary).toHaveTextContent(expectedVerdict);
        expect(summary).not.toHaveTextContent("Can't start");
        expect(runButton()).toBeEnabled();
        expect(
          within(screen.getByTestId("ready-to-run")).getByRole("button", {
            name: "Open agent versions",
          }),
        ).toHaveClass("MuiButton-outlined");
      },
    );

    it("promotes the first fix and says Can't start when running is 0 with no next step", () => {
      state.report = {
        ...report({ state: "ready" }),
        selection: selection({
          running: 0,
          next: null,
          held_back: {
            count: 2,
            keys: ["k1", "k2"],
            names: {},
            by: { tool_routing: 2 },
          },
        }),
      };
      renderDialog({ onOpenAgentVersions: vi.fn() });
      const summary = screen.getByTestId("readiness-summary");
      expect(summary).toHaveTextContent("Can't start");
      expect(runButton()).toBeDisabled();
      expect(
        within(screen.getByTestId("ready-to-run")).getByRole("button", {
          name: "Open agent versions",
        }),
      ).toHaveClass("MuiButton-contained");
    });

    it("keeps Can't start, Run disabled, and the first fix primary when the pair check failed even with next set", () => {
      state.report = {
        ...report({ state: "failed", error: null }),
        selection: selection({
          running: 0,
          next: "validate_first",
          held_back: {
            count: 2,
            keys: ["k1", "k2"],
            names: {},
            by: { not_validated: 2 },
          },
        }),
      };
      renderDialog({ onOpenAgentVersions: vi.fn() });
      const summary = screen.getByTestId("readiness-summary");
      expect(summary).toHaveTextContent("Can't start");
      expect(summary).toHaveTextContent("the last check failed");
      expect(runButton()).toBeDisabled();
      expect(
        within(screen.getByTestId("ready-to-run")).getByRole("button", {
          name: "Open agent versions",
        }),
      ).toHaveClass("MuiButton-contained");
    });

    it("says a re-check of versions already checked started nothing", () => {
      state.report = report();
      const answer = { data: { validation: { state: "ready", job_id: null } } };
      const idle = useRecheck.getMockImplementation();
      useRecheck.mockImplementation(() => ({ ...idle(), ...answer }));
      renderDialog();
      expect(
        screen.getByText(
          "Already checked with these versions, nothing to redo",
        ),
      ).toBeInTheDocument();
      useRecheck.mockImplementation(idle);
    });

    it("holds the run while the pair is checked, as the server would refuse it", () => {
      state.report = report({ state: "validating" });
      renderDialog();
      expect(
        screen.getByText(
          "Checking these versions · runs wait until it finishes",
        ),
      ).toBeInTheDocument();
      expect(runButton()).toBeDisabled();
    });

    it("leaves a pair_validating refusal to Ready to run, and drops it once the check ends", () => {
      state.report = report({ state: "validating" });
      const { rerender } = renderDialog({
        error: { statusCode: 409, error: "pair_validating" },
      });
      expect(screen.queryByTestId("run-error")).toBeNull();

      state.report = report();
      rerender();
      expect(screen.queryByTestId("run-error")).toBeNull();
      expect(runButton()).toBeEnabled();
    });

    describe("while the server offers Fix", () => {
      const offered = () => ({ ...report(), fix_groups: {} });
      const drafts = {
        environment: {
          id: "d1",
          parent: { id: "e2" },
          revision: 3,
          updated_at: "2026-11-12T10:00:00Z",
        },
        suite: null,
        set_aside: [],
      };

      it("follows the default again once the picker is put back on it", async () => {
        const user = userEvent.setup();
        state.report = offered();
        const props = { open: true, env: ENV, scenarioIds: ["k1"] };
        const { rerender } = render(<RunDialog {...props} />);
        await pickOption(user, "Environment", "v1");
        await pickOption(user, "Environment", "v2 (default)");
        state.versions = {
          ...VERSIONS,
          environment: [
            item({ id: "e3", label: "v3", is_default: true }),
            item({ id: "e2", label: "v2" }),
          ],
        };
        rerender(<RunDialog {...props} />);
        expect(
          screen.getByRole("combobox", { name: "Environment" }),
        ).toHaveTextContent("v3 (default)");
      });

      it("points unsaved changes to their review, and names a fix's own", async () => {
        const user = userEvent.setup();
        const onReviewChanges = vi.fn();
        state.report = offered();
        state.drafts = drafts;
        state.fixRun = {
          state: "done",
          draft: true,
          finished_at: "2026-11-12T10:01:00Z",
        };
        renderDialog({ onReviewChanges });
        const note = within(screen.getByTestId("run-drafts-note"));
        expect(
          note.getByText(/^The fixes are in unsaved changes/),
        ).toBeInTheDocument();
        await user.click(note.getByRole("button", { name: "Review changes" }));
        expect(onReviewChanges).toHaveBeenCalledTimes(1);
      });

      it("offers the version a fix saved over an older pick, with how many run on it", async () => {
        const user = userEvent.setup();
        state.report = offered();
        state.versions = {
          ...VERSIONS,
          environment: [
            item({ id: "e3", label: "v3", created_at: "2026-03-01" }),
            item({
              id: "e2",
              label: "v2",
              is_default: true,
              created_at: "2026-02-01",
            }),
            item({ id: "e1", label: "v1", created_at: "2026-01-01" }),
          ],
        };
        state.fixRun = {
          state: "done",
          saved: { environment: { id: "e3" }, suite: null },
        };
        renderDialog();
        await pickOption(user, "Environment", "v1");
        expect(screen.getByTestId("run-switch-environment")).toHaveTextContent(
          "The fixes are in environment v3. 1 of 2 will run there.",
        );
        await user.click(screen.getByRole("button", { name: "Switch to v3" }));
        expect(
          screen.getByRole("combobox", { name: "Environment" }),
        ).toHaveTextContent("v3");
        expect(screen.queryByTestId("run-switch-environment")).toBeNull();
      });

      it("renders prototype a10 Can't start and Held back summary over Run 0 scenarios when plan blockers hold the run", () => {
        state.plans[JSON.stringify({})] = {
          runnable: false,
          held_back: 4,
          conversations: 0,
          blocked_tools: [],
          warnings: [],
          blockers: [
            {
              code: "runtime_native_command_missing",
              field: "start_command",
              message: "No start command configured for this agent.",
              fix: "Add the command that starts your agent server, then save and re-check.",
            },
          ],
          readiness_lines: [
            {
              check: "start",
              status: "blocked",
              detail: "No start command configured for this agent.",
            },
            {
              check: "tool_routing",
              status: "untested",
              detail: "Waits on tool_discovery",
            },
          ],
        };
        state.report = {
          computed_at: "2026-12-05T00:00:00Z",
          validation: { state: "ready" },
          pairing: { evidence: "pair_certificate" },
          answer: { kind: "blocked" },
          selection: { requested: 4, running: 0 },
          areas: [
            { id: "start_and_message", status: "blocked", rows: ["start"] },
            {
              id: "tool_binding",
              status: "untested",
              rows: ["tool_discovery", "tool_routing"],
            },
          ],
          rows: [
            {
              id: "start",
              area: "start_and_message",
              status: "blocked",
              measured: true,
              reason: "Agent start-up check failed: Packaging",
              affected: { count: 4 },
              fix: { type: "preflight", action: "Fix packaging" },
            },
            {
              id: "tool_discovery",
              area: "tool_binding",
              status: "untested",
              measured: true,
              reason: "Waits on start",
              affected: { count: 4 },
            },
          ],
        };
        renderDialog({ liveViewEnabled: true });

        expect(
          screen.getByTestId("run-plan-cant-start-summary"),
        ).toHaveTextContent("Can't start");
        expect(
          screen.getByTestId("run-plan-held-back-summary"),
        ).toHaveTextContent("Held back · 4");
        expect(
          screen.getByRole("button", { name: "Run 0 scenarios" }),
        ).toBeDisabled();
        expect(screen.getByTestId("ready-to-run")).not.toHaveTextContent(
          "Ready to run",
        );
        expect(screen.getAllByText("Starts and replies")).toHaveLength(1);
        expect(
          screen.getAllByText(/Tools wired to the test world/),
        ).toHaveLength(1);
      });

      it("renders 202 unconfirmed and 503 not-created alerts in dedicated drawer banner with FAB right clearance", () => {
        const { unmount } = renderDialog({
          liveViewEnabled: true,
          submitOutcome: {
            code: "run_submit_unconfirmed",
            idempotencyKey: "idem-202",
          },
          onFindSubmittedRun: vi.fn(),
        });
        const banner = screen.getByTestId("run-plan-drawer-banner");
        const footer = screen.getByTestId("run-plan-drawer-footer");
        expect(banner).toContainElement(
          screen.getByTestId("run-submit-unconfirmed"),
        );
        expect(
          screen.getByRole("button", { name: "Find submitted run" }),
        ).toBeVisible();
        expect(footer).toBeVisible();
        unmount();

        renderDialog({
          liveViewEnabled: true,
          error: {
            statusCode: 503,
            code: "run_not_created",
            message: "The scheduler was unavailable before your run started.",
          },
        });
        expect(screen.getByTestId("run-plan-drawer-banner")).toContainElement(
          screen.getByTestId("run-submit-not-created"),
        );
      });
    });
  });

  it("renders trials and credit cap without version pickers when versioning is disabled", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();
    state.versions = undefined;
    state.plans["{}"] = {
      blocked_tools: [],
      held_back: 0,
      runnable: true,
      cost: {
        estimate_credits: "4.00",
        max_allowed: "50.00",
        default_limit: "50.00",
      },
    };

    renderDialog({
      env: { ...ENV, versioning: { enabled: false } },
      trials: 3,
      onSubmit,
    });

    expect(screen.queryByRole("combobox", { name: "Environment" })).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Agent" })).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Scenarios" })).toBeNull();
    expect(screen.getByText("Trials per scenario")).toBeInTheDocument();
    const capInput = screen.getByLabelText(/Stop at/i);
    await user.clear(capInput);
    await user.type(capInput, "25");

    await user.click(runButton());
    expect(onSubmit).toHaveBeenCalledTimes(1);
    const args = onSubmit.mock.calls[0];
    expect(args[0]).toEqual({});
    expect(args[6]).toBeUndefined();
    expect(args[7]).toBe(25);
  });
});
