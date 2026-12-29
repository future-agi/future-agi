import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

const state = {
  planCost: null as Record<string, unknown> | null,
};
const planArgs: Array<Record<string, unknown>> = [];

vi.mock("src/hooks/useCapabilities", async (orig) => ({
  ...(await orig()),
  useCapabilities: () => ({
    data: { run_limits: { max_executions_per_run: 1000 } },
  }),
}));

vi.mock("src/api/persona/persona", async (orig) => ({
  ...(await orig<typeof import("src/api/persona/persona")>()),
  useGetPersonasPaginated: () => ({ data: undefined }),
}));

vi.mock("src/api/simulate-environments/versions", async () => {
  const actual = await vi.importActual<
    typeof import("src/api/simulate-environments/versions")
  >("src/api/simulate-environments/versions");
  return {
    ...actual,
    useEnvironmentVersions: () => ({
      data: actual.toVersions({
        agent: [
          {
            id: "a1",
            label: "v1",
            status: "active",
            is_default: true,
            pickable: true,
          },
        ],
        environment: [
          { id: "e1", label: "v1", status: "active", is_default: true },
        ],
        suite: [
          {
            id: "s1",
            label: "v1",
            status: "active",
            is_default: true,
            scenario_count: 2,
          },
        ],
      }),
      isLoading: false,
      isError: false,
    }),
    useRunPlan: (
      _envId: string,
      _picks: unknown,
      opts: {
        enabled?: boolean;
        scenarioKeys?: string[] | null;
        split?: string | null;
        trials?: number;
      } = {},
    ) => {
      if (opts.enabled) planArgs.push(opts);
      return {
        data: opts.enabled
          ? {
              warnings: [],
              blocked_tools: [],
              runnable: true,
              held_back: 0,
              cost: state.planCost,
            }
          : undefined,
        isLoading: false,
        isError: false,
      };
    },
    useDrafts: () => ({ data: undefined }),
    useRetryAgentVersion: () => ({
      mutate: vi.fn(),
      reset: vi.fn(),
      isPending: false,
    }),
    useSuiteMembers: () => ({
      data: [{ scenario_key: "k1" }, { scenario_key: "k2" }],
      isLoading: false,
      isError: false,
    }),
    useSuiteMembersPage: () => ({
      data: {
        pages: [
          {
            items: [{ scenario_key: "k1" }, { scenario_key: "k2" }],
            total: 2,
            next: null,
          },
        ],
      },
      isLoading: false,
      isError: false,
      isPlaceholderData: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
      refetch: vi.fn(),
    }),
  };
});

vi.mock("src/api/simulate-environments/readiness", () => ({
  useReadiness: () => ({ data: undefined, isLoading: false, isError: false }),
  useReadinessCases: () => ({ data: undefined }),
  useRecheck: () => ({ mutate: vi.fn(), reset: vi.fn(), isPending: false }),
  useRereadWhenDefaultsMove: () => {},
}));

vi.mock("src/api/simulate-environments/readinessFix", () => ({
  fixIsActive: () => false,
  useFixRun: () => ({ data: null }),
  useStartGroupFix: () => ({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
  }),
}));

const { default: RunDialog } = await import("../RunDialog");

const ENV = {
  id: "env-1",
  name: "Refunds line",
  agentType: "voice",
  versioning: { enabled: true },
};

describe("RunDialog run budgets integration", () => {
  beforeEach(() => {
    planArgs.length = 0;
    state.planCost = {
      available: true,
      reason: null,
      low: 120,
      high: 240,
      per_call_low: 20,
      per_call_high: 40,
      basis_runs: 2,
      assumptions: [
        "From 2 earlier runs of this environment at standard rates.",
      ],
      max_allowed: 200,
    };
  });

  it("passes trials to useRunPlan, defaults Stop at to max_allowed, blocks higher values, and submits max_credits", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn();

    render(
      <RunDialog
        open
        env={ENV}
        scenarioIds={["k1", "k2"]}
        trials={3}
        onClose={vi.fn()}
        onSubmit={onSubmit}
      />,
    );

    expect(planArgs.at(-1)?.trials).toBe(3);

    const input = await screen.findByTestId("run-max-credits-input");
    await waitFor(() => expect(input).toHaveValue("200"));
    expect(screen.getByTestId("run-cost-covers")).toHaveTextContent(
      "Covers ~5 of 6 calls",
    );
    expect(screen.getByTestId("run-cost-total-calls")).toHaveTextContent("6");

    await user.clear(input);
    await user.type(input, "250");
    expect(screen.getByTestId("run-cost-error")).toHaveTextContent(
      "Cannot exceed the workspace maximum of 200 credits per run.",
    );
    expect(screen.getByRole("button", { name: /^Run$/ })).toBeDisabled();

    await user.clear(input);
    await user.type(input, "150");
    const runBtn = screen.getByRole("button", { name: /^Run$/ });
    expect(runBtn).toBeEnabled();
    await user.click(runBtn);

    expect(onSubmit).toHaveBeenCalledWith(
      {},
      ["k1", "k2"],
      { agent: "a1", environment: "e1", suite: "s1" },
      null,
      null,
      undefined,
      undefined,
      150,
    );
  });

  it("renders server 422 run_limit_over_policy inline inside the cost section", async () => {
    const RunDialogUntyped = RunDialog as React.ComponentType<{
      open: boolean;
      env: typeof ENV;
      scenarioIds: string[];
      trials: number;
      onClose: () => void;
      onSubmit: () => void;
      error?: {
        statusCode: number;
        error: string;
        message: string;
        max_allowed?: number;
      } | null;
    }>;
    render(
      <RunDialogUntyped
        open
        env={ENV}
        scenarioIds={["k1"]}
        trials={1}
        onClose={vi.fn()}
        onSubmit={vi.fn()}
        error={{
          statusCode: 422,
          error: "run_limit_over_policy",
          message:
            "Run limit cannot exceed the workspace maximum of 100 credits.",
          max_allowed: 100,
        }}
      />,
    );

    expect(await screen.findByTestId("run-cost-error")).toHaveTextContent(
      "Run limit cannot exceed the workspace maximum of 100 credits.",
    );
  });
});
