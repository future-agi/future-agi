import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import axios, { endpoints } from "src/utils/axios";

import DeploymentNewPage from "../DeploymentNewPage";
import { useDeploymentPlan } from "../lib/useDeploymentPlan";
import { fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner" }));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

function PlanProbe({ overridePlan = null }) {
  const plan = useDeploymentPlan(overridePlan);
  return <div data-testid="resolved-plan">{plan}</div>;
}

PlanProbe.propTypes = {
  overridePlan: PropTypes.string,
};

function renderWithQuery(ui, { displayMode = "cloud" } = {}) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
    },
  });
  client.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: capabilitiesAnswer({ displayMode }),
  });
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node.isRequired };
  return render(ui, { wrapper: Wrapper });
}

let axiosGet;

beforeEach(() => {
  axiosGet = vi.spyOn(axios, "get");
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("useDeploymentPlan fail-safe resolution", () => {
  it("fails safe to developer while plans-and-addons is loading and resolves asynchronously to team", async () => {
    let resolveFetch;
    axiosGet.mockReturnValue(
      new Promise((resolve) => {
        resolveFetch = resolve;
      }),
    );

    renderWithQuery(<PlanProbe />);
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("developer");
    expect(axiosGet).toHaveBeenCalledWith(endpoints.settings.v2.plansAndAddons);

    resolveFetch({ data: { result: { current_plan: "team" } } });
    await waitFor(() =>
      expect(screen.getByTestId("resolved-plan")).toHaveTextContent("team"),
    );
  });

  it("fails safe to developer when plans-and-addons request errors", async () => {
    axiosGet.mockRejectedValue(new Error("network down"));

    renderWithQuery(<PlanProbe />);
    await waitFor(() => expect(axiosGet).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("developer");
  });

  it.each([
    ["null payload", { data: null }],
    ["empty object", { data: { result: {} } }],
    [
      "unrecognized plan string",
      { data: { result: { current_plan: "mystery-tier" } } },
    ],
    [
      "unrecognized is_current tier",
      {
        data: {
          result: { tiers: [{ key: "unknown_v9", is_current: true }] },
        },
      },
    ],
  ])("fails safe to developer on %s", async (_label, response) => {
    axiosGet.mockResolvedValue(response);

    renderWithQuery(<PlanProbe />);
    await waitFor(() => expect(axiosGet).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("developer");
  });

  it.each([
    ["developer", { current_plan: "developer" }, "developer"],
    ["dev alias", { plan_v2: "dev" }, "developer"],
    ["free alias", { plan: "free" }, "developer"],
    ["team", { current_plan: "team" }, "team"],
    ["pro alias", { plan: "pro" }, "team"],
    ["startup alias", { plan_v2: "startup" }, "team"],
    [
      "business",
      { tiers: [{ key: "business", is_current: true }] },
      "business",
    ],
    [
      "business_security alias",
      { current_plan: "business_security" },
      "business",
    ],
    ["pro_plus alias", { plan: "pro_plus" }, "business"],
    ["enterprise", { current_plan: "enterprise" }, "enterprise"],
    ["custom alias", { plan: "custom" }, "enterprise"],
    ["contract alias", { tier: "contract" }, "enterprise"],
  ])(
    "resolves %s from plans-and-addons payload",
    async (_label, payload, expected) => {
      axiosGet.mockResolvedValue({ data: { result: payload } });

      renderWithQuery(<PlanProbe />);
      await waitFor(() =>
        expect(screen.getByTestId("resolved-plan")).toHaveTextContent(expected),
      );
    },
  );

  it("honors explicit overridePlan without fetching and fails safe on unknown overridePlan", async () => {
    const { rerender } = renderWithQuery(<PlanProbe overridePlan="business" />);
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("business");
    expect(axiosGet).not.toHaveBeenCalled();

    rerender(<PlanProbe overridePlan="unknown-plan" />);
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("developer");
    expect(axiosGet).not.toHaveBeenCalled();

    axiosGet.mockResolvedValue({
      data: { result: { current_plan: "enterprise" } },
    });
    rerender(<PlanProbe overridePlan="   " />);
    await waitFor(() =>
      expect(screen.getByTestId("resolved-plan")).toHaveTextContent(
        "enterprise",
      ),
    );
    expect(axiosGet).toHaveBeenCalledTimes(1);
  });

  it("syncs untouched wizard default scaling from fail-safe 2 to 5 when workspace plan resolves to team", async () => {
    let resolvePlans;
    axiosGet.mockImplementation((url) => {
      if (url === endpoints.settings.v2.plansAndAddons) {
        return new Promise((resolve) => {
          resolvePlans = resolve;
        });
      }
      return Promise.resolve({
        data: { status: true, result: { projects: [] } },
      });
    });

    renderDeployments(<DeploymentNewPage />, {
      api: fakeApi({ list: vi.fn(async () => []) }),
      route: "/dashboard/deployments/new",
      displayMode: "cloud",
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));

    // While plans-and-addons is still pending, wizard fails safe to developer cap (2)
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(2);
    expect(screen.getByTestId("scaling-max-replicas")).toHaveAttribute(
      "max",
      "2",
    );

    // Once workspace resolves to team, untouched default scaling upgrades cleanly to 5 (cap 10)
    resolvePlans({ data: { result: { current_plan: "team" } } });
    await waitFor(() =>
      expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(5),
    );
    expect(screen.getByTestId("scaling-max-replicas")).toHaveAttribute(
      "max",
      "10",
    );
  });
});

describe("useDeploymentPlan on a self-hosted installation, which has no plans", () => {
  it.each(["oss", "oss_locked", "enterprise"])(
    "applies no Cloud plan and asks for none in %s mode",
    async (displayMode) => {
      axiosGet.mockRejectedValue(new Error("no such route"));

      renderWithQuery(<PlanProbe />, { displayMode });
      await waitFor(() =>
        expect(screen.getByTestId("resolved-plan")).toHaveTextContent(
          "self_hosted",
        ),
      );
      expect(axiosGet).not.toHaveBeenCalled();
    },
  );

  it("opens the wizard at 5 replicas, accepts 10 and refuses more than the engine's 16", async () => {
    axiosGet.mockResolvedValue({
      data: { status: true, result: { projects: [] } },
    });

    renderDeployments(<DeploymentNewPage />, {
      api: fakeApi({ list: vi.fn(async () => []) }),
      route: "/dashboard/deployments/new",
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));

    const max = () => screen.getByTestId("scaling-max-replicas");
    expect(max()).toHaveValue(5);
    expect(max()).toHaveAttribute("max", "16");
    expect(
      screen.getByText(
        "Up to 16 replicas. The deployment engine on this installation may set a lower limit.",
      ),
    ).toBeInTheDocument();

    fireEvent.change(max(), { target: { value: "10" } });
    expect(max()).toHaveValue(10);
    expect(screen.getByTestId("wizard-continue")).toBeEnabled();

    fireEvent.change(max(), { target: { value: "17" } });
    expect(screen.getByText("At most 16 replicas.")).toBeInTheDocument();
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();
  });
});
