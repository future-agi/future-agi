import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import axios from "src/utils/axios";

import { useNavData } from "../config-navigation";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { useActiveLink } from "src/routes/hooks/use-active-link";
import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";

const authState = { user: null };

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

let queryClient;
afterEach(() => {
  cleanup();
  queryClient?.clear();
});

function renderNavigation(capabilities = { metrics_enabled: true }) {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  if (capabilities !== null) {
    queryClient.setQueryData(CAPABILITIES_QUERY_KEY, { data: capabilities });
  }
  return renderHook(() => useNavData(), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>{children}</MemoryRouter>
      </QueryClientProvider>
    ),
  });
}

function simulateItems(capabilities) {
  const { result } = renderNavigation(capabilities);
  return result.current.find((s) => s.subheader === "Environments").items;
}

function simulateTitles(capabilities) {
  return simulateItems(capabilities).map((item) => item.title);
}

const WITH_EPOCHS = {
  metrics_enabled: true,
  features: { fix_my_agent: { allowed: true } },
};

describe("Simulate menu", () => {
  beforeEach(() => {
    authState.user = { organization_role: "Owner" };
    axios.get.mockReset();
  });

  it("labels the section Environments, not the retired Simulate name", () => {
    const { result } = renderNavigation(WITH_EPOCHS);
    const subheaders = result.current.map((s) => s.subheader);
    expect(subheaders).toContain("Environments");
    expect(subheaders).not.toContain("Simulate");
  });

  it("keeps Evals in Build and places Metrics directly above Dashboards in Observe", () => {
    const { result } = renderNavigation();
    expect(result.current.find((s) => s.subheader === "BUILD").items).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          title: "Evals",
          path: "/dashboard/evaluations",
        }),
      ]),
    );
    const observe = result.current.find((s) => s.subheader === "OBSERVE");
    expect(
      observe.items.some((item) => /derived.metrics/i.test(item.title)),
    ).toBe(false);
    expect(observe.items.map((item) => item.title)).toEqual([
      "Tracing",
      "Error Feed",
      "Insights",
      "Tasks",
      "Users",
      "Annotations",
      "Alerts",
      "Metrics",
      "Dashboards",
    ]);
    const metrics = observe.items.find((item) => item.title === "Metrics");
    expect(metrics.path).toBe("/dashboard/metrics");
    expect(metrics.icon.props.icon).toBe("mdi:chart-line");
    expect(
      result.current
        .flatMap((section) => section.items)
        .filter((item) => item.title === "Metrics"),
    ).toHaveLength(1);
  });

  it.each([
    ["OFF", { metrics_enabled: false }],
    ["missing", {}],
  ])("omits Metrics when availability is %s", (_label, capabilities) => {
    const { result } = renderNavigation(capabilities);
    const observe = result.current.find((s) => s.subheader === "OBSERVE");
    expect(observe.items.map((item) => item.title)).toEqual([
      "Tracing",
      "Error Feed",
      "Insights",
      "Tasks",
      "Users",
      "Annotations",
      "Alerts",
      "Dashboards",
    ]);
    expect(
      result.current
        .flatMap((section) => section.items)
        .some((item) => item.path === "/dashboard/metrics"),
    ).toBe(false);
  });

  it("omits Metrics while the capability request is loading", async () => {
    let resolveCapabilities;
    axios.get.mockReturnValue(
      new Promise((resolve) => {
        resolveCapabilities = resolve;
      }),
    );
    const { result } = renderNavigation(null);
    const titles = () =>
      result.current
        .find((s) => s.subheader === "OBSERVE")
        .items.map((item) => item.title);
    expect(queryClient.getQueryState(CAPABILITIES_QUERY_KEY).status).toBe(
      "pending",
    );
    expect(titles()).not.toContain("Metrics");
    await act(async () => {
      resolveCapabilities({ data: { metrics_enabled: true } });
    });
    await waitFor(() =>
      expect(titles().slice(-2)).toEqual(["Metrics", "Dashboards"]),
    );
  });

  it("omits Metrics on a capability error even with cached ON data", async () => {
    axios.get.mockRejectedValue(new Error("Capabilities unavailable"));
    const { result } = renderNavigation();
    const titles = () =>
      result.current
        .find((s) => s.subheader === "OBSERVE")
        .items.map((item) => item.title);
    expect(titles()).toContain("Metrics");
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: CAPABILITIES_QUERY_KEY });
    });
    expect(queryClient.getQueryState(CAPABILITIES_QUERY_KEY).status).toBe(
      "error",
    );
    expect(queryClient.getQueryData(CAPABILITIES_QUERY_KEY)).toEqual({
      data: { metrics_enabled: true },
    });
    await waitFor(() => expect(titles()).not.toContain("Metrics"));
  });

  it("updates navigation when the shared capability cache changes", async () => {
    const { result } = renderNavigation({ metrics_enabled: false });
    const titles = () =>
      result.current
        .find((s) => s.subheader === "OBSERVE")
        .items.map((item) => item.title);
    expect(titles()).not.toContain("Metrics");
    act(() => {
      queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
        data: { metrics_enabled: true },
      });
    });
    await waitFor(() =>
      expect(titles().slice(-2)).toEqual(["Metrics", "Dashboards"]),
    );
    act(() => {
      queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
        data: { metrics_enabled: false },
      });
    });
    await waitFor(() => expect(titles()).not.toContain("Metrics"));
  });

  it("shows only Environments and RL training to an org restricted to Environments", () => {
    authState.user.restrict_simulate_to_environments = true;
    expect(simulateTitles()).toEqual(["Environments", "RL training"]);
  });

  it("lists Epochs right after Environments, opening the Epochs page", () => {
    expect(simulateTitles(WITH_EPOCHS)).toEqual([
      "Environments",
      "Epochs",
      "RL training",
      "Scenarios",
      "Run Simulation",
    ]);
    const epochs = simulateItems(WITH_EPOCHS).find(
      (item) => item.title === "Epochs",
    );
    expect(epochs.path).toBe("/dashboard/simulate/improvements");
  });

  it("shows Epochs to an org restricted to Environments", () => {
    authState.user.restrict_simulate_to_environments = true;
    expect(simulateTitles(WITH_EPOCHS)).toEqual([
      "Environments",
      "Epochs",
      "RL training",
    ]);
  });

  it.each([
    ["denied", { features: { fix_my_agent: { allowed: false } } }],
    ["missing", {}],
  ])("omits Epochs when the org's Epoch access is %s", (_label, caps) => {
    expect(simulateTitles(caps)).not.toContain("Epochs");
  });

  it.each([false, undefined])(
    "shows every Simulate page when the flag is %s",
    (flag) => {
      authState.user.restrict_simulate_to_environments = flag;
      expect(simulateTitles()).toEqual([
        "Environments",
        "RL training",
        "Scenarios",
        "Run Simulation",
      ]);
    },
  );
});

describe("Insights hub nav item", () => {
  const HUB_DENIED = {
    metrics_enabled: true,
    features: {
      insights: { allowed: false },
      instant_eval: { allowed: false },
    },
  };
  const HUB_ALLOWED = {
    metrics_enabled: true,
    features: {
      insights: { allowed: true },
      instant_eval: { allowed: true },
    },
  };
  const observeItems = (result) =>
    result.current.find((s) => s.subheader === "OBSERVE").items;
  const hubItem = (result) =>
    observeItems(result).find((item) => item.title === "Insights");

  beforeEach(() => {
    authState.user = { organization_role: "Owner" };
    axios.get.mockReset();
  });

  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setInsightsHubOverride(null);
    setTopicsTabOverride(null);
  });

  it("is hidden while the insightsHub flag is off", () => {
    setInsightsHubOverride(false);
    const { result } = renderNavigation();
    expect(hubItem(result)).toBeUndefined();
  });

  it("follows Error Feed and opens the hub when the flag is on", () => {
    setInsightsHubOverride(true);
    const { result } = renderNavigation(HUB_ALLOWED);
    expect(observeItems(result).map((item) => item.title)).toEqual([
      "Tracing",
      "Error Feed",
      "Insights",
      "Tasks",
      "Users",
      "Annotations",
      "Alerts",
      "Metrics",
      "Dashboards",
    ]);
    expect(hubItem(result).path).toBe("/dashboard/insights");
    expect(hubItem(result).icon.props.icon).toBe("solar:chart-2-linear");
    expect(hubItem(result).info).toBeUndefined();
  });

  it.each([
    [false, "Ask and Insights tabs for every project"],
    [true, "Topics, Ask and Insights tabs for every project"],
  ])(
    "says what the hub holds in a tooltip, not a caption (topicsTab %s)",
    (topics, tooltip) => {
      setInsightsHubOverride(true);
      setTopicsTabOverride(topics);
      const { result } = renderNavigation(HUB_ALLOWED);
      expect(hubItem(result).tooltip).toBe(tooltip);
      expect(hubItem(result).caption).toBeUndefined();
    },
  );

  it.each([
    ["on", true, ["Insights"]],
    ["off", false, []],
  ])(
    "gives a tooltip to the hub item only (insightsHub flag %s)",
    (_label, hubOn, expected) => {
      setInsightsHubOverride(hubOn);
      setTopicsTabOverride(true);
      const { result } = renderNavigation(HUB_ALLOWED);
      const withTooltip = result.current
        .flatMap((section) => section.items)
        .filter((item) => item.tooltip)
        .map((item) => item.title);
      expect(withTooltip).toEqual(expected);
    },
  );

  it("lights up on hub pages only, never with Tracing", () => {
    setInsightsHubOverride(true);
    const { result } = renderNavigation();
    const tracingPath = observeItems(result)[0].path;
    const hubPath = hubItem(result).path;
    const active = (pathname) =>
      renderHook(() => [useActiveLink(tracingPath), useActiveLink(hubPath)], {
        wrapper: ({ children }) => (
          <MemoryRouter initialEntries={[pathname]}>{children}</MemoryRouter>
        ),
      }).result.current;
    expect(active("/dashboard/insights/p1/reports")).toEqual([false, true]);
    expect(active("/dashboard/observe/p1/insights")).toEqual([true, false]);
  });

  it("carries the Enterprise mark when both hub features are denied", () => {
    setInsightsHubOverride(true);
    const { result } = renderNavigation(HUB_DENIED);
    expect(hubItem(result).info.type).toBe(EnterpriseMark);
  });

  it.each([
    ["Insights", "instant_eval"],
    ["Instant eval", "insights"],
  ])(
    "has no mark while one hub feature still works (only %s denied)",
    (_denied, allowedFeature) => {
      setInsightsHubOverride(true);
      const { result } = renderNavigation({
        ...HUB_DENIED,
        features: {
          ...HUB_DENIED.features,
          [allowedFeature]: { allowed: true },
        },
      });
      expect(hubItem(result).info).toBeUndefined();
    },
  );

  it("has no mark while capabilities load", () => {
    setInsightsHubOverride(true);
    axios.get.mockReturnValue(new Promise(() => {}));
    const { result } = renderNavigation(null);
    expect(queryClient.getQueryState(CAPABILITIES_QUERY_KEY).status).toBe(
      "pending",
    );
    expect(hubItem(result).info).toBeUndefined();
  });

  it("has no mark after a failed capability read", async () => {
    setInsightsHubOverride(true);
    axios.get.mockRejectedValue(new Error("Capabilities unavailable"));
    const { result } = renderNavigation(null);
    await waitFor(() =>
      expect(queryClient.getQueryState(CAPABILITIES_QUERY_KEY).status).toBe(
        "error",
      ),
    );
    expect(hubItem(result).info).toBeUndefined();
  });
});
