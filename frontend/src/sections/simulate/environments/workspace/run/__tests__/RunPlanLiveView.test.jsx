import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { cleanup } from "@testing-library/react";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { LIVE_VIEW_FIXTURES } from "src/api/simulate-environments/__mocks__/liveView";
import {
  BLOCKER_EDITABLE_FIELD,
  READINESS_LINE_STATUS,
  RUN_SUBMIT_OUTCOME,
} from "../liveRunPlan.constants";
import {
  formatRunNotCreatedMessage,
  isRunNotCreatedError,
  isRunSubmitUnconfirmed,
} from "../runErrors";
import {
  hasConnectedAgent,
  isAgentConnectionPending,
} from "../hasConnectedAgent";

const { reset } = vi.hoisted(() => ({ reset: () => {} }));

const state = {
  liveViewAllowed: true,
  versions: undefined,
  plans: {},
  members: {},
  selection: undefined,
  report: undefined,
  patchError: null,
  recheckPending: false,
  recheckError: null,
  recheckData: undefined,
};
const recheckMutate = vi.fn((picks, opts) => {
  opts?.onSettled?.();
});

const planCalls = [];
const refetchPlan = vi.fn(() => Promise.resolve());
const refetchReadiness = vi.fn(() => Promise.resolve());
const patchBlockerMutateAsync = vi.fn(async () => {
  if (state.patchError) throw state.patchError;
  return { id: "env-1", settings: { agent: { config: {} } } };
});

vi.mock("src/hooks/useCapabilities", async (orig) => {
  const actual = await orig();
  return {
    ...actual,
    useCapabilities: () => ({
      data: {
        run_limits: { max_executions_per_run: 1000 },
        features: {
          [actual.CAPABILITY.SIMULATE_LIVE_VIEW]: {
            allowed: state.liveViewAllowed,
          },
        },
      },
    }),
    useFeatureAllowed: (featureId) => ({
      allowed:
        featureId === actual.CAPABILITY.SIMULATE_LIVE_VIEW
          ? state.liveViewAllowed
          : false,
      reasonCode: null,
      isLoading: false,
      isError: false,
    }),
  };
});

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
    useEnvironmentVersions: vi.fn((envId, { enabled } = {}) => ({
      data:
        enabled && state.versions
          ? actual.toVersions(state.versions)
          : undefined,
      isLoading: false,
      isError: false,
      error: null,
      refetch: vi.fn(),
    })),
    useRunPlan: vi.fn((envId, picks, options = {}) => {
      planCalls.push({ picks, ...options });
      if (!options.enabled) return { isLoading: false, isError: false };
      const plan = {
        warnings: [],
        blocked_tools: [],
        runnable: true,
        held_back: 0,
        ...state.plans[JSON.stringify(picks)],
      };
      return {
        data: plan,
        isLoading: false,
        isFetching: false,
        isError: false,
        refetch: refetchPlan,
      };
    }),
    useDrafts: vi.fn(() => ({ data: undefined })),
    useRetryAgentVersion: vi.fn(() => ({
      mutate: vi.fn(),
      reset,
      isPending: false,
    })),
    useSuiteMembers: vi.fn((envId, id) => ({
      data: state.members[id],
      isLoading: false,
      isError: false,
    })),
    useSuiteMembersPage: vi.fn((envId, id) => {
      const items = state.members[id];
      if (!items) return { isLoading: false, isError: false };
      return {
        data: { pages: [{ items, total: items.length }] },
        isLoading: false,
        isError: false,
        hasNextPage: false,
        isFetchingNextPage: false,
        fetchNextPage: vi.fn(),
        refetch: vi.fn(),
      };
    }),
  };
});

vi.mock("src/api/simulate-environments/readiness", () => ({
  useReadiness: vi.fn(() => ({
    data:
      state.report ??
      (state.selection ? { selection: state.selection } : undefined),
    isLoading: false,
    isError: false,
    refetch: refetchReadiness,
  })),
  useReadinessCases: vi.fn(() => ({ data: undefined })),
  useRecheck: vi.fn(() => ({
    mutate: recheckMutate,
    reset,
    isPending: state.recheckPending,
    isError: Boolean(state.recheckError),
    error: state.recheckError,
    data: state.recheckData,
  })),
  usePatchRunPlanBlocker: vi.fn(() => ({
    mutateAsync: patchBlockerMutateAsync,
    isPending: false,
  })),
  useRereadWhenDefaultsMove: () => {},
}));

vi.mock("src/api/simulate-environments/readinessFix", () => ({
  fixIsActive: () => false,
  useFixRun: () => ({ data: null }),
  useStartGroupFix: () => ({ mutate: vi.fn(), reset, isPending: false }),
}));

const { default: RunDialog } = await import("../RunDialog");

const ENV = {
  id: "env-1",
  name: "Customer Support Line",
  versioning: { enabled: true },
};

const VERSIONS = {
  agent: [
    {
      id: "a1",
      label: "v4",
      status: "active",
      is_default: true,
      pickable: true,
    },
    {
      id: "a2",
      label: "v5",
      status: "active",
      is_default: false,
      pickable: true,
    },
  ],
  environment: [{ id: "e1", label: "v3", status: "active", is_default: true }],
  suite: [{ id: "s1", label: "v1", status: "active", is_default: true }],
};

const renderDialog = (props = {}) => {
  const onSubmit = vi.fn();
  const onFindSubmittedRun = vi.fn();
  const onOpenRunsTab = vi.fn();
  const onOpenAgentVersions = vi.fn();
  const result = render(
    <RunDialog
      open
      env={ENV}
      trials={3}
      onClose={vi.fn()}
      onSubmit={onSubmit}
      onFindSubmittedRun={onFindSubmittedRun}
      onOpenRunsTab={onOpenRunsTab}
      onOpenAgentVersions={onOpenAgentVersions}
      {...props}
    />,
  );
  return {
    ...result,
    onSubmit,
    onFindSubmittedRun,
    onOpenRunsTab,
    onOpenAgentVersions,
  };
};

describe("RunDialog live view enhancements (LV-F12)", () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    state.liveViewAllowed = true;
    state.versions = VERSIONS;
    state.plans = {};
    state.members = {
      s1: Array.from({ length: 62 }, (_, index) => ({
        scenario_key: `scenario-${index + 1}`,
      })),
    };
    state.selection = undefined;
    state.report = undefined;
    state.patchError = null;
    state.recheckPending = false;
    state.recheckError = null;
    state.recheckData = undefined;
    planCalls.length = 0;
    refetchPlan.mockClear();
    refetchReadiness.mockClear();
    patchBlockerMutateAsync.mockClear();
    recheckMutate.mockClear();
  });

  it("keeps flag-off behavior completely unchanged when simulate.liveView is disabled", () => {
    state.liveViewAllowed = false;
    state.plans["{}"] = {
      conversations: 186,
      readiness_lines: [
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.UNTESTED,
          detail: "No run of this agent stopped yet.",
        },
      ],
      blockers: [
        {
          code: "runtime_native_command_missing",
          field: BLOCKER_EDITABLE_FIELD.START_COMMAND,
          message: "No start command configured for this agent.",
          fix: "Add the start command.",
        },
      ],
    };

    renderDialog({
      error: {
        statusCode: 503,
        ...LIVE_VIEW_FIXTURES.runNotCreated503,
      },
      submitOutcome: {
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotencyKey: "idem-1",
      },
    });

    expect(planCalls.at(-1).trials).toBe(3);
    expect(screen.queryByTestId("run-plan-conversations")).toBeNull();
    expect(screen.queryByTestId("run-plan-checks")).toBeNull();
    expect(screen.queryByTestId("run-submit-not-created")).toBeNull();
    expect(screen.queryByTestId("run-submit-unconfirmed")).toBeNull();
    expect(screen.getByRole("heading", { name: "Run plan" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
  });

  it("displays conversations count, readiness lines, Run N scenarios, and omits estimate/spend cap (D5)", () => {
    state.plans["{}"] = {
      runnable: true,
      held_back: 0,
      conversations: 186,
      readiness_lines: [
        {
          check: "start",
          status: READINESS_LINE_STATUS.SUPPORTED,
          detail: "Agent starts cleanly.",
        },
        {
          check: "tool_routing",
          status: READINESS_LINE_STATUS.PARTIAL,
          detail: "Tools act in your Vapi account.",
        },
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.UNTESTED,
          detail: "No run of this agent stopped yet.",
        },
      ],
      blockers: [],
    };

    renderDialog({ trials: 3 });

    expect(planCalls.at(-1)).toMatchObject({ enabled: true, trials: 3 });
    expect(screen.getByTestId("run-plan-conversations")).toHaveTextContent(
      "3 × 62 scenarios = 186 conversations",
    );
    expect(
      screen.getByTestId("run-plan-readiness-line-start"),
    ).toHaveTextContent("Starts and replies: Supported");
    expect(
      screen.getByTestId("run-plan-readiness-line-tool_routing"),
    ).toHaveTextContent("Tools wired to the test world: Partial");
    expect(
      screen.getByTestId("run-plan-readiness-line-cancel"),
    ).toHaveTextContent("Run can be stopped: Untested");
    expect(
      screen.getByRole("heading", { name: "Run 62 scenarios" }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Run 62 scenarios" }),
    ).toBeEnabled();

    expect(screen.queryByText(/estimated cost/i)).toBeNull();
    expect(screen.queryByText(/spend cap/i)).toBeNull();
    expect(screen.queryByText(/stop at/i)).toBeNull();
  });

  it("uses the runnable count after holds, never the pre-hold count", () => {
    state.members = {
      s1: Array.from({ length: 10 }, (_, idx) => ({
        scenario_key: `s${idx + 1}`,
        name: `Scenario ${idx + 1}`,
      })),
    };
    state.selection = {
      requested: 10,
      running: 6,
      held_back: {
        count: 4,
        keys: ["s1", "s2", "s3", "s4"],
        names: { s1: "Refund outside window" },
        by_key: { s1: "tool_not_on_agent" },
      },
    };
    state.plans["{}"] = {
      runnable: true,
      held_back: 4,
      conversations: 18,
      readiness_lines: [
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.SUPPORTED,
          detail: "Sandbox stops cleanly.",
        },
      ],
      blockers: [],
    };

    renderDialog({ trials: 3 });

    expect(screen.getByTestId("run-plan-conversations")).toHaveTextContent(
      "3 × 6 scenarios = 18 conversations",
    );
    expect(screen.queryByText(/Runs all 10 scenarios/)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Run 6 scenarios" }),
    ).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Run 10 scenarios" }),
    ).toBeNull();
  });

  it("renders inline start_command blocker, disables Run 0 scenarios, patches single field, and refetches plan", async () => {
    const user = userEvent.setup();
    state.plans["{}"] = {
      ...LIVE_VIEW_FIXTURES.runPlanExtended,
      runnable: false,
      conversations: 0,
      blockers: [
        {
          code: "runtime_native_command_missing",
          field: BLOCKER_EDITABLE_FIELD.START_COMMAND,
          message: "No start command configured for this agent.",
          fix: "Add the command that starts your agent server, then save and re-check.",
        },
      ],
    };

    renderDialog({ trials: 3 });

    expect(screen.queryByText(/Runs all 62 scenarios/)).toBeNull();
    const runBtn = screen.getByRole("button", { name: "Run 0 scenarios" });
    expect(runBtn).toBeDisabled();
    expect(screen.queryByTestId("run-blocked")).toBeNull();
    expect(
      screen.getByText(
        "Only this value changes; everything else on the agent keeps its value. Saving checks the pair again.",
      ),
    ).toBeVisible();

    const saveBtn = screen.getByRole("button", { name: "Save and re-check" });
    expect(saveBtn).toBeDisabled();

    const input = screen.getByRole("textbox", { name: "Start command" });
    await user.type(input, "  python -m rebooking_agent.server  ");
    expect(saveBtn).toBeEnabled();

    await user.click(saveBtn);
    await waitFor(() =>
      expect(patchBlockerMutateAsync).toHaveBeenCalledWith({
        field: BLOCKER_EDITABLE_FIELD.START_COMMAND,
        value: "python -m rebooking_agent.server",
      }),
    );
    expect(refetchPlan).toHaveBeenCalledTimes(1);
    expect(refetchReadiness).toHaveBeenCalledTimes(1);
  });

  it("pre-fills session_id blocker and surfaces PATCH errors without losing input", async () => {
    const user = userEvent.setup();
    state.plans["{}"] = {
      runnable: false,
      conversations: 0,
      readiness_lines: [],
      blockers: [
        {
          code: "continuity_session_id_missing",
          field: BLOCKER_EDITABLE_FIELD.SESSION_ID,
          message: "The conversation resets every turn.",
          fix: "Add the session id field on the agent.",
        },
      ],
    };
    state.patchError = { statusCode: 400, detail: "Invalid session field." };

    renderDialog({ trials: 2 });

    const input = screen.getByRole("textbox", { name: "Session ID field" });
    expect(input).toHaveValue("session_id");
    expect(
      screen.getByRole("button", { name: "Run 0 scenarios" }),
    ).toBeDisabled();

    await user.clear(input);
    await user.type(input, "conversation_id");
    await user.click(screen.getByRole("button", { name: "Save and re-check" }));

    expect(
      await screen.findByTestId("run-plan-blocker-error-session_id"),
    ).toHaveTextContent("Invalid session field.");
    expect(input).toHaveValue("conversation_id");
    expect(refetchPlan).not.toHaveBeenCalled();
  });

  it("renders non-editable blockers without an input field and keeps Run 0 scenarios disabled", async () => {
    const user = userEvent.setup();
    state.plans["{}"] = {
      runnable: false,
      conversations: 0,
      readiness_lines: [],
      blockers: [
        {
          code: "engine_unsupported",
          field: null,
          message: "This agent runtime is not supported in hosted sandboxes.",
          fix: "Update the agent runtime in agent versions.",
        },
      ],
    };

    const { onOpenAgentVersions } = renderDialog({ trials: 1 });

    expect(
      within(screen.getByTestId("run-plan-checks")).queryByRole("textbox"),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "Run 0 scenarios" }),
    ).toBeDisabled();
    await user.click(
      screen.getByRole("button", { name: "Open agent versions" }),
    );
    expect(onOpenAgentVersions).toHaveBeenCalledTimes(1);
  });

  it("deduplicates LV-B11 cancel readiness detail prefixes cleanly", () => {
    state.plans["{}"] = {
      runnable: true,
      held_back: 0,
      conversations: 62,
      readiness_lines: [
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.UNTESTED,
          detail:
            "Run can be stopped: untested — No run of this agent stopped yet.",
        },
      ],
      blockers: [],
    };

    renderDialog({ trials: 1 });

    const cancelLine = screen.getByTestId("run-plan-readiness-line-cancel");
    expect(cancelLine).toHaveTextContent(
      "Run can be stopped: UntestedNo run of this agent stopped yet.",
    );
    expect(cancelLine.textContent.match(/Run can be stopped/gi)).toHaveLength(
      1,
    );
  });

  it("posts capabilities/recheck with selected version picks, disables Run while checking, and surfaces errors", async () => {
    const user = userEvent.setup();
    state.report = {
      validation: { state: "ready" },
      areas: [{ id: "start_and_message", rows: ["start"] }],
      rows: [
        {
          id: "start",
          area: "start_and_message",
          status: "supported",
          measured: true,
        },
      ],
    };
    state.plans[JSON.stringify({ agent: "a2" })] = {
      runnable: true,
      held_back: 0,
      conversations: 62,
      readiness_lines: [
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.UNTESTED,
          detail: "No run of this agent stopped yet.",
        },
      ],
      blockers: [],
    };

    const { rerender } = renderDialog({
      trials: 1,
      initialPicks: { agent: "a2" },
    });

    const recheckBtn = screen.getByRole("button", { name: "Re-check" });
    await user.click(recheckBtn);

    expect(recheckMutate).toHaveBeenCalledWith(
      { agent: "a2" },
      expect.objectContaining({ onSettled: expect.any(Function) }),
    );
    expect(refetchPlan).toHaveBeenCalled();

    state.recheckPending = true;
    rerender(
      <RunDialog
        open
        env={ENV}
        trials={1}
        initialPicks={{ agent: "a2" }}
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        request={1}
      />,
    );
    await waitFor(() =>
      expect(screen.getByTestId("run-submit")).toBeDisabled(),
    );
    expect(
      within(screen.getByTestId("ready-to-run")).getByRole("button", {
        name: "Checking…",
      }),
    ).toBeDisabled();

    state.recheckPending = false;
    state.recheckError = { detail: "Pair check temporarily throttled." };
    rerender(
      <RunDialog
        open
        env={ENV}
        trials={1}
        initialPicks={{ agent: "a2" }}
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        request={1}
      />,
    );
    expect(
      screen.getByText(/Pair check temporarily throttled\./),
    ).toBeVisible();
  });

  it("renders one integrated Ready to run panel when both run-plan fields and capabilities areas are populated", async () => {
    const user = userEvent.setup();
    state.report = {
      validation: { state: "ready" },
      fix_groups: true,
      areas: [
        { id: "start_and_message", rows: ["start"] },
        { id: "tool_binding", rows: ["tool_routing"] },
        { id: "reset", rows: ["reset"] },
        { id: "evidence", rows: ["state", "files"] },
      ],
      rows: [
        {
          id: "start",
          area: "start_and_message",
          status: "blocked",
          measured: true,
          reason: "No start command configured.",
          fix: { type: "agent_version" },
          fix_group: "needs_you",
        },
        {
          id: "tool_routing",
          area: "tool_binding",
          status: "blocked",
          measured: true,
          affected: { count: 4 },
          reason: "issue_refund still points at production.",
          fix: { type: "builder_chat" },
          fix_group: "builder",
          fix_action: { selectable: true },
        },
        {
          id: "reset",
          area: "reset",
          status: "partial",
          measured: true,
          reason: "The agent may remember earlier attempts.",
        },
        {
          id: "state",
          area: "evidence",
          status: "supported",
          measured: true,
        },
      ],
    };
    state.plans["{}"] = {
      runnable: false,
      held_back: 62,
      conversations: 0,
      readiness_lines: [
        {
          check: "tool_routing",
          status: READINESS_LINE_STATUS.BLOCKED,
          detail: "issue_refund still points at production.",
        },
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.UNTESTED,
          detail:
            "Run can be stopped: untested — No run of this agent stopped yet.",
        },
      ],
      blockers: [
        {
          code: "runtime_native_command_missing",
          field: BLOCKER_EDITABLE_FIELD.START_COMMAND,
          message: "No start command — we don't guess one from a file name.",
          fix: "Add the start command on the agent.",
        },
      ],
    };

    renderDialog({ trials: 3 });

    // Strictly ONE readiness panel (titled "Can't start" while blocked) and ONE Re-check button.
    expect(screen.getAllByTestId("ready-to-run")).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Re-check" })).toHaveLength(1);
    expect(screen.getByTestId("ready-to-run")).toHaveTextContent(
      "Can't start · 2 blockers to fix",
    );

    // Inline start_command blocker AND capability Builder chat recovery AND cancel line coexist in one box.
    expect(
      screen.getByRole("textbox", { name: "Start command" }),
    ).toBeVisible();
    expect(screen.getByText(/Builder chat can fix/)).toBeVisible();
    expect(
      screen.getByTestId("run-plan-readiness-line-cancel"),
    ).toHaveTextContent("Run can be stopped: Untested");
    expect(screen.getByText(/World resets: Partial/)).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Re-check" }));
    expect(recheckMutate).toHaveBeenCalledWith({}, expect.any(Object));
  });

  it("deduplicates by exact check id rather than broad area, preserving message and multiple evidence checks", () => {
    state.report = {
      validation: { state: "ready" },
      areas: [
        { id: "start_and_message", rows: ["start"] },
        { id: "evidence", rows: ["state"] },
      ],
      rows: [
        {
          id: "start",
          area: "start_and_message",
          status: "supported",
          measured: true,
        },
        {
          id: "state",
          area: "evidence",
          status: "partial",
          measured: true,
          reason: "The world's records are checked.",
        },
        {
          id: "files",
          area: "evidence",
          status: "partial",
          measured: true,
          reason: "The world's records are checked.",
        },
      ],
    };
    state.plans["{}"] = {
      runnable: true,
      held_back: 0,
      conversations: 186,
      readiness_lines: [
        {
          check: "start",
          status: READINESS_LINE_STATUS.SUPPORTED,
          detail: "Agent starts cleanly.",
        },
        {
          check: "message",
          status: READINESS_LINE_STATUS.UNAVAILABLE,
          detail: "A voice check places no call, so replies aren't checked.",
        },
        {
          check: "state",
          status: READINESS_LINE_STATUS.PARTIAL,
          detail: "The world's records are checked.",
        },
        {
          check: "audio",
          status: READINESS_LINE_STATUS.SUPPORTED,
          detail: "Call recordings are captured.",
        },
        {
          check: "files",
          status: READINESS_LINE_STATUS.PARTIAL,
          detail: "Only workspace artifacts are captured.",
        },
        {
          check: "hidden_material",
          status: READINESS_LINE_STATUS.UNAVAILABLE,
          detail: "Hidden prompts are visible to the agent.",
        },
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.UNTESTED,
          detail: "No run of this agent stopped yet.",
        },
      ],
      blockers: [],
    };

    renderDialog({ trials: 3 });

    expect(screen.getAllByText(/^Ready to run$/)).toHaveLength(1);
    // Exact matches already shown in capabilities (start in Also ready, state in limits) are not duplicated.
    expect(screen.queryByTestId("run-plan-readiness-line-start")).toBeNull();
    expect(screen.queryByTestId("run-plan-readiness-line-state")).toBeNull();
    expect(screen.getByText(/Also ready: Starts and replies/)).toBeVisible();
    expect(screen.getByText(/Evidence the checks need: Partial/)).toBeVisible();
    // Distinct checks sharing the same broad capability areas remain visible with their own statuses & details.
    expect(
      screen.getByTestId("run-plan-readiness-line-message"),
    ).toHaveTextContent(
      "One-turn messages: UnavailableA voice check places no call, so replies aren't checked.",
    );
    expect(
      screen.getByTestId("run-plan-readiness-line-audio"),
    ).toHaveTextContent(
      "Call recordings: SupportedCall recordings are captured.",
    );
    expect(
      screen.getByTestId("run-plan-readiness-line-files"),
    ).toHaveTextContent(
      "Files the agent writes: PartialOnly workspace artifacts are captured.",
    );
    expect(
      screen.getByTestId("run-plan-readiness-line-hidden_material"),
    ).toHaveTextContent(
      "Answers hidden from the agent: UnavailableHidden prompts are visible to the agent.",
    );
    expect(
      screen.getByTestId("run-plan-readiness-line-cancel"),
    ).toHaveTextContent("Run can be stopped: Untested");
  });

  it("displays separate per-call timeout, turn budget, and job run limit without mislabeling job duration (F23/D5)", () => {
    state.plans["{}"] = {
      runnable: true,
      held_back: 0,
      conversations: 186,
      readiness_lines: [
        {
          check: "cancel",
          status: READINESS_LINE_STATUS.UNTESTED,
          detail: "No run of this agent stopped yet.",
        },
      ],
      blockers: [],
    };

    // Voice with explicit voice_call_timeout_seconds + whole-job max_duration_seconds (max_turns: null).
    const { rerender } = renderDialog({
      trials: 3,
      executionLimits: {
        callTimeoutSeconds: 600,
        maxTurns: null,
        jobMaxDurationSeconds: 3600,
      },
    });

    const limitsRow = screen.getByTestId("run-plan-limits");
    expect(limitsRow).toHaveTextContent("Limits");
    expect(limitsRow).toHaveTextContent("10 min a call · 1 hr run limit");
    expect(screen.queryByText(/estimated cost/i)).toBeNull();
    expect(screen.queryByText(/spend cap/i)).toBeNull();

    // Voice without explicit call timeout: never labels job ceiling as per-call.
    rerender(
      <RunDialog
        open
        env={ENV}
        trials={3}
        executionLimits={{
          callTimeoutSeconds: null,
          maxTurns: null,
          jobMaxDurationSeconds: 3600,
        }}
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        request={1}
      />,
    );
    expect(screen.getByTestId("run-plan-limits")).toHaveTextContent(
      "1 hr run limit",
    );
    expect(screen.getByTestId("run-plan-limits")).not.toHaveTextContent(
      /a call|a conversation/i,
    );

    // Chat backend shape: max_turns + whole-job max_duration_seconds, never "a conversation".
    rerender(
      <RunDialog
        open
        env={ENV}
        trials={3}
        executionLimits={{
          callTimeoutSeconds: null,
          maxTurns: 12,
          jobMaxDurationSeconds: 3600,
        }}
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        request={1}
      />,
    );
    expect(screen.getByTestId("run-plan-limits")).toHaveTextContent(
      "12 turns · 1 hr run limit",
    );
    expect(screen.getByTestId("run-plan-limits")).not.toHaveTextContent(
      /a call|a conversation/i,
    );
  });

  it("shows honest error banner and Try again button on 503 run_not_created (T12)", async () => {
    const user = userEvent.setup();
    state.plans["{}"] = {
      runnable: true,
      conversations: 186,
      readiness_lines: [],
      blockers: [],
    };

    const { onSubmit } = renderDialog({
      trials: 3,
      error: {
        statusCode: 503,
        ...LIVE_VIEW_FIXTURES.runNotCreated503,
      },
    });

    const banner = screen.getByTestId("run-submit-not-created");
    expect(banner).toHaveTextContent(/No run created/);
    expect(banner).toHaveTextContent(/Nothing was charged\./);

    const tryAgainButton = screen.getByRole("button", { name: "Try again" });
    expect(tryAgainButton).toBeEnabled();
    await user.click(tryAgainButton);
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("shows amber unconfirmed banner, disables Run button, and calls Find submitted run (T13)", async () => {
    const user = userEvent.setup();
    state.plans["{}"] = {
      runnable: true,
      conversations: 186,
      readiness_lines: [],
      blockers: [],
    };

    const { onFindSubmittedRun, onOpenRunsTab } = renderDialog({
      trials: 3,
      submitOutcome: {
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotencyKey:
          LIVE_VIEW_FIXTURES.runSubmitUnconfirmed202.idempotency_key,
      },
      findSubmittedRunError: { statusCode: 404, detail: "Not found." },
    });

    const banner = screen.getByTestId("run-submit-unconfirmed");
    expect(banner).toHaveTextContent("Couldn't confirm the run started");
    expect(banner).toHaveTextContent(
      "No run found for that submission yet. Check Runs or try again.",
    );

    expect(
      screen.getByRole("button", { name: "Run 62 scenarios" }),
    ).toBeDisabled();

    await user.click(
      within(banner).getByRole("button", { name: "Find submitted run" }),
    );
    expect(onFindSubmittedRun).toHaveBeenCalledWith(
      LIVE_VIEW_FIXTURES.runSubmitUnconfirmed202.idempotency_key,
    );

    await user.click(within(banner).getByRole("button", { name: "Open Runs" }));
    expect(onOpenRunsTab).toHaveBeenCalledTimes(1);
  });
});

describe("LV-F12 helper invariants", () => {
  it("classifies run_not_created and run_submit_unconfirmed accurately", () => {
    expect(
      isRunNotCreatedError({
        statusCode: 503,
        code: RUN_SUBMIT_OUTCOME.RUN_NOT_CREATED,
        detail: "Scheduler down.",
      }),
    ).toBe(true);
    expect(
      isRunNotCreatedError({ statusCode: 503, message: "generic busy" }),
    ).toBe(false);
    expect(
      formatRunNotCreatedMessage({
        detail: "The world service is unavailable.",
      }),
    ).toBe(
      "No run created: The world service is unavailable. Nothing was charged.",
    );
    expect(
      formatRunNotCreatedMessage({
        detail: "No run created: world down. Nothing was charged.",
      }),
    ).toBe("No run created: world down. Nothing was charged.");
    expect(
      isRunSubmitUnconfirmed({
        code: RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED,
        idempotency_key: "k1",
      }),
    ).toBe(true);
    expect(isRunSubmitUnconfirmed({ run_test_id: "rt1" })).toBe(false);
  });

  it("detects connected agents across backed, design, and client environments", () => {
    expect(
      hasConnectedAgent({
        backed: true,
        jobData: { job: { agent: { connector: "vapi" } } },
        detailData: null,
        env: {},
        envState: {},
      }),
    ).toBe(true);
    expect(
      hasConnectedAgent({
        backed: true,
        jobData: {
          job: { agent: null },
          credentials: { detected_connectors: [] },
        },
        detailData: { overview: { agent: null }, settings: { agent: null } },
        env: { testSubject: null },
        envState: { agent: { typeId: "auto" } },
      }),
    ).toBe(false);
    expect(
      hasConnectedAgent({
        backed: true,
        jobData: { job: { metadata: { design: { id: "d1" } } } },
        detailData: null,
        env: {},
        envState: {},
      }),
    ).toBe(false);
    expect(
      hasConnectedAgent({
        backed: false,
        env: {},
        envState: { agent: null },
        jobData: null,
        detailData: null,
      }),
    ).toBe(false);
    expect(
      isAgentConnectionPending({
        backed: true,
        jobData: {
          job: { agent: null },
          credentials: { detected_connectors: [] },
        },
        detailLoading: true,
      }),
    ).toBe(true);
    expect(
      isAgentConnectionPending({
        backed: true,
        jobData: { job: { agent: { connector: "vapi" } } },
        detailLoading: true,
      }),
    ).toBe(false);
  });
});
