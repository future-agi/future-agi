import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  jev: {
    available: true,
    mode: "managed",
    payer: "future_agi_credits",
    isLoading: false,
    reason: null,
    settingsPath: "/dashboard/settings/ai-providers?provider=typesafe",
  },
  estimate: null,
  inHub: false,
  deleteFn: vi.fn(() => Promise.resolve({ data: { status: true } })),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: vi.fn(() => Promise.resolve({ data: { status: true, result: [] } })),
      post: vi.fn(() =>
        Promise.resolve({ data: { status: true, result: {} } }),
      ),
      delete: (...args) => state.deleteFn(...args),
    },
  };
});
vi.mock("../useJevAvailability", () => ({
  useJevAvailability: () => state.jev,
}));
vi.mock("../page/askPopulation", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useAskScope: () => ({
      estimate: state.estimate,
      ids: null,
      handedOver: false,
      topic: null,
      tooMany: false,
      fallback: false,
      counting: false,
      filters: [],
      search: undefined,
      datePreset: "7D",
      label: "Past 7D",
      isLoading: false,
      isUpdating: false,
      isError: false,
      refusal: null,
      refetch: vi.fn(),
      sample: { size: null, estimate: null, updating: false },
    }),
    usePresetCounts: () => ({}),
  };
});
vi.mock("src/sections/insights-hub/hubContext", () => ({
  useInsightsHub: () => ({
    inHub: state.inHub,
    unitWord: "session",
    unitKnown: true,
  }),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: null, isLoading: false }),
}));
vi.mock("src/sections/projects/runPermission", () => ({
  VIEWER_CANT_RUN: "Viewers can't start runs.",
  useCanStartRuns: () => true,
}));
vi.mock("src/sections/projects/ScopeFilterBar", () => ({
  default: () => null,
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { declaredApiErrorCode } from "src/utils/apiErrorProperties";
import { useDeleteApiKey } from "src/hooks/use-delete-api-key";
import { decisionModelsQueryKey } from "src/api/evaluations/decision-models";
import { liveReadKey } from "src/sections/topics/explore/live/liveApi";
import { costLine } from "src/sections/develop-detail/Experiment/costEstimateModel";
import { routeDecision } from "src/sections/common/DecisionJudges/decisionModels";
import {
  AskKeyMissing,
  AskNoCredits,
  AskRefused,
  askError,
} from "../useInstantEval";
import AskComposer from "../page/AskComposer";
import KeepAnswering from "../results/KeepAnswering";

const BASE_ESTIMATE = {
  population: 120,
  population_is_lower_bound: false,
  confirm_rows: 1000,
  max_rows: 10000,
  default_sample_size: null,
  credits_per_answer: 0.1,
  credit_check: { blocked: false, credits_left: 50 },
  choices: [
    {
      sample_size: null,
      rows_to_read: 120,
      seconds_estimate: 30,
      needs_confirm: false,
      allowed: true,
    },
  ],
};

function Providers({ children, client }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <AuthContext.Provider
          value={{ authenticated: true, user: { id: "u1" } }}
        >
          {children}
        </AuthContext.Provider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}
Providers.propTypes = {
  children: PropTypes.node,
  client: PropTypes.object.isRequired,
};

const makeClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });

beforeEach(() => {
  vi.clearAllMocks();
  state.inHub = false;
  state.jev = {
    available: true,
    mode: "managed",
    payer: "future_agi_credits",
    isLoading: false,
    reason: null,
    settingsPath: "/dashboard/settings/ai-providers?provider=typesafe",
  };
  state.estimate = { ...BASE_ESTIMATE };
});

describe("Jev managed gateway fallback — error handling", () => {
  it.each([
    [402, "JEV_CREDITS_EXHAUSTED"],
    [402, "MANAGED_CREDITS_EXHAUSTED"],
    [402, "MANAGED_CREDITS_INSUFFICIENT"],
    [402, "INSUFFICIENT_CREDITS"],
    [402, "BALANCE_EXHAUSTED"],
    [402, "AGENT_BUDGET_EXHAUSTED"],
    [402, "BUDGET_EXCEEDED"],
    [402, "ORG_BUDGET_EXCEEDED"],
    [403, "BUDGET_PAUSED"],
    [429, "USAGE_PAUSED"],
  ])(
    "maps %s %s without credits_estimate to AskNoCredits (never AskKeyMissing)",
    (statusCode, errorCode) => {
      const mapped = askError({
        statusCode,
        code: errorCode,
        result: {
          error_code: errorCode,
          message: "Not enough Future AGI credits left.",
        },
      });
      expect(mapped).toBeInstanceOf(AskNoCredits);
      expect(mapped).not.toBeInstanceOf(AskKeyMissing);
      expect(mapped.code).toBe(errorCode);
      expect(mapped.message).toBe("Not enough Future AGI credits left.");
    },
  );

  it("maps 403 JEV_MANAGED_DENIED to AskRefused (not AskKeyMissing)", () => {
    const mapped = askError({
      statusCode: 403,
      code: "JEV_MANAGED_DENIED",
      result: {
        error_code: "JEV_MANAGED_DENIED",
        message: "Managed AI models are disabled for this org.",
      },
    });
    expect(mapped).toBeInstanceOf(AskRefused);
    expect(mapped).not.toBeInstanceOf(AskKeyMissing);
    expect(mapped.message).toBe("Managed AI models are disabled for this org.");
  });

  it("declares JEV_CREDITS_EXHAUSTED and JEV_MANAGED_DENIED in telemetry error codes", () => {
    expect(declaredApiErrorCode("JEV_CREDITS_EXHAUSTED")).toBe(
      "JEV_CREDITS_EXHAUSTED",
    );
    expect(declaredApiErrorCode("JEV_MANAGED_DENIED")).toBe(
      "JEV_MANAGED_DENIED",
    );
  });
});

describe("Jev managed gateway fallback — Ask & KeepAnswering copy", () => {
  it("shows Future AGI credits copy in AskComposer when managed and enables Ask without a TypeSafe key", () => {
    const client = makeClient();
    state.estimate = {
      ...BASE_ESTIMATE,
      credential_mode: "managed",
      payer: "future_agi_credits",
    };
    render(
      <Providers client={client}>
        <AskComposer
          projectId="p1"
          unit="sessions"
          scope={{ unit: "sessions", dateOption: "7D", filters: [] }}
          onScopeChange={vi.fn()}
          onAsk={vi.fn()}
        />
      </Providers>,
    );
    expect(
      screen.getByText(
        /Every answer is billed as one eval run plus model usage from your Future AGI credits\./,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/TypeSafe bills its tokens/)).toBeNull();
    expect(
      screen.getByRole("button", { name: /Ask Jev about 120 sessions/ }),
    ).toBeEnabled();
    client.clear();
  });

  it("keeps BYOK own-key copy in AskComposer when estimate reports BYOK", () => {
    const client = makeClient();
    state.jev = {
      available: true,
      mode: "byok",
      payer: "own_provider_key",
      isLoading: false,
      reason: null,
    };
    state.estimate = {
      ...BASE_ESTIMATE,
      credential_mode: "byok",
      payer: "own_provider_key",
    };
    render(
      <Providers client={client}>
        <AskComposer
          projectId="p1"
          unit="sessions"
          scope={{ unit: "sessions", dateOption: "7D", filters: [] }}
          onScopeChange={vi.fn()}
          onAsk={vi.fn()}
        />
      </Providers>,
    );
    expect(
      screen.getByText(
        /Every answer is billed as one eval run; TypeSafe bills its tokens to your own key\./,
      ),
    ).toBeInTheDocument();
    client.clear();
  });

  it("shows Future AGI credits copy in KeepAnswering when managed is true", () => {
    const client = makeClient();
    render(
      <Providers client={client}>
        <KeepAnswering
          projectId="3f6c2b1a-8d4e-4c5f-9a7b-1e2d3c4b5a69"
          run={{
            items: [
              {
                configId: "c1",
                question: "Did the user get help?",
                answerType: "yes_no",
                labels: ["Yes", "No"],
              },
            ],
            scopeFilters: [],
          }}
          navigate={vi.fn()}
          billed
          managed
        />
      </Providers>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Keep answering new traces" }),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Every answer is billed as one eval run plus model usage from your Future AGI credits\./,
    );
    expect(screen.getByRole("alert")).not.toHaveTextContent(/TypeSafe bills/);
    client.clear();
  });
});

describe("Jev managed gateway fallback — DecisionJudges, Experiment cost & cache invalidation", () => {
  it("allows managed routing only for TypeSafe Jev in routeDecision while keeping non-Jev models BYOK-only", () => {
    const jevBody = {
      model: "typesafe/jev-latest",
      state: { output: "ok" },
      questions: { q1: { type: "noul", prompt: "Good?" } },
    };
    const okManaged = routeDecision({
      route: "/v1/systemone",
      body: jevBody,
      keyedProviders: [],
      managedProviders: ["typesafe"],
    });
    expect(okManaged.error).toBeUndefined();
    expect(okManaged.billing_mode).toBe("managed");

    const pplxBody = {
      model: "perplexity/pplx-decider-v1.1-27b",
      state: { output: "ok" },
      questions: { q1: { type: "noul", prompt: "Good?" } },
    };
    const refusedPplx = routeDecision({
      route: "/v1/systemone",
      body: pplxBody,
      keyedProviders: [],
      managedProviders: ["typesafe", "perplexity"],
    });
    expect(refusedPplx.error?.code).toBe("decision_provider_not_configured");
  });

  it("reports Future AGI credits for managed Jev judges in costLine while keeping BYOK decision judges unchanged", () => {
    const promptConfig = [
      {
        targetType: "prompt",
        model: [{ value: "gpt-4o-mini" }],
        promptName: "A",
      },
    ];
    const managedResult = costLine({
      promptConfig,
      rows: 100,
      trials: 1,
      evals: [
        {
          eval_type: "llm",
          model: "typesafe/jev-latest",
          credential_mode: "managed",
          payer: "future_agi_credits",
        },
      ],
    });
    expect(managedResult.story.judges).toContain(
      "typesafe/jev-latest bills your Future AGI credits",
    );
    expect(managedResult.story.judges).not.toContain("no Future AGI credits");

    const byokResult = costLine({
      promptConfig,
      rows: 100,
      trials: 1,
      evals: [
        {
          eval_type: "llm",
          model: "perplexity/pplx-decider-v1.1-27b",
        },
      ],
    });
    expect(byokResult.story.judges).toContain(
      "perplexity/pplx-decider-v1.1-27b bills your own provider key, no Future AGI credits",
    );
  });

  it("invalidates decision-models, ask-estimate, and Topics pricing queries when deleting a provider key", async () => {
    const client = makeClient();
    const pricingKey = liveReadKey("pricing", { project_id: "proj-1" });
    client.setQueryData(pricingKey, { billed: true, per_1k: { ask: 0.6 } });
    client.setQueryData(decisionModelsQueryKey, []);
    client.setQueryData(["ask-estimate", "proj-1"], { population: 10 });
    const spy = vi.spyOn(client, "invalidateQueries");

    const { result, unmount } = renderHook(() => useDeleteApiKey(), {
      wrapper: ({ children }) => (
        <Providers client={client}>{children}</Providers>
      ),
    });
    act(() => {
      result.current.setOpenDeleteModal({ id: "key-1", type: "normal" });
    });
    await act(async () => {
      result.current.handleDeleteApiKey();
    });
    expect(spy).toHaveBeenCalledWith({ queryKey: decisionModelsQueryKey });
    expect(spy).toHaveBeenCalledWith({ queryKey: ["ask-estimate"] });
    const predicateCall = spy.mock.calls.find(
      ([arg]) => typeof arg?.predicate === "function",
    );
    expect(predicateCall).toBeTruthy();
    expect(predicateCall[0].predicate({ queryKey: pricingKey })).toBe(true);
    expect(
      predicateCall[0].predicate({
        queryKey: liveReadKey("overview", { project_id: "proj-1" }),
      }),
    ).toBe(false);
    unmount();
    client.clear();
  });
});
