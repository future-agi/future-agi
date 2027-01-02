import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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
  return <div data-testid="resolved-plan">{plan ?? "none"}</div>;
}

PlanProbe.propTypes = {
  overridePlan: PropTypes.string,
};

/** `mode` is what the server says it is; without one it is asked. */
function renderWithQuery(ui, { mode = "cloud" } = {}) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
    },
  });
  if (mode)
    client.setQueryData(["deployment-info"], { data: { result: { mode } } });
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

describe("useDeploymentPlan resolution", () => {
  it("names no plan while plans-and-addons is loading and resolves asynchronously to team", async () => {
    let resolveFetch;
    axiosGet.mockReturnValue(
      new Promise((resolve) => {
        resolveFetch = resolve;
      }),
    );

    renderWithQuery(<PlanProbe />);
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("none");
    expect(axiosGet).toHaveBeenCalledWith(endpoints.settings.v2.plansAndAddons);

    resolveFetch({ data: { result: { current_plan: "team" } } });
    await waitFor(() =>
      expect(screen.getByTestId("resolved-plan")).toHaveTextContent("team"),
    );
  });

  it.each([
    ["a failed request", () => Promise.reject(new Error("network down"))],
    ["a null payload", async () => ({ data: null })],
    ["an answer without a plan", async () => ({ data: { result: {} } })],
  ])("names no plan on %s, as on a self-hosted server", async (_label, get) => {
    axiosGet.mockImplementation(get);

    renderWithQuery(<PlanProbe />);
    await waitFor(() => expect(axiosGet).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("none");
  });

  it("does not ask a server that has no plans", async () => {
    axiosGet.mockImplementation(async (url) => {
      if (url === endpoints.settings.v2.deploymentInfo)
        return { data: { result: { mode: "oss" } } };
      throw new Error("There is no such page.");
    });
    renderWithQuery(<PlanProbe />, { mode: null });
    await waitFor(() => expect(axiosGet).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(axiosGet).toHaveBeenCalledTimes(1);
    expect(axiosGet).not.toHaveBeenCalledWith(
      endpoints.settings.v2.plansAndAddons,
    );
    expect(screen.getByTestId("resolved-plan")).toHaveTextContent("none");
  });

  it("asks a server that does not say what it is", async () => {
    axiosGet.mockImplementation(async (url) => {
      if (url === endpoints.settings.v2.deploymentInfo)
        throw Object.assign(new Error("Not now."), { statusCode: 404 });
      return { data: { result: { current_plan: "team" } } };
    });
    renderWithQuery(<PlanProbe />, { mode: null });
    await waitFor(
      () =>
        expect(screen.getByTestId("resolved-plan")).toHaveTextContent("team"),
      { timeout: 4000 },
    );
  });

  it.each([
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
    await waitFor(() =>
      expect(screen.getByTestId("resolved-plan")).toHaveTextContent(
        "developer",
      ),
    );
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

  it("moves the untouched default from the server's own 1 to 5 when the plan resolves to team", async () => {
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
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));

    // No limit is known yet, so none is shown as the customer's own.
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(1);
    expect(screen.getByTestId("scaling-max-replicas")).not.toHaveAttribute(
      "max",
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
  it.each(["oss", "ee"])(
    "applies no Cloud plan and asks for none in %s mode",
    async (mode) => {
      axiosGet.mockRejectedValue(new Error("no such route"));

      renderWithQuery(<PlanProbe />, { mode });
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(screen.getByTestId("resolved-plan")).toHaveTextContent("none");
      expect(axiosGet).not.toHaveBeenCalled();
    },
  );

  const openSettings = async (limits) => {
    // An answer without a plan.
    axiosGet.mockResolvedValue({
      data: { status: true, result: { projects: [] } },
    });
    renderDeployments(<DeploymentNewPage />, {
      api: fakeApi({
        list: vi.fn(async () => []),
        limits: vi.fn(async () => limits),
      }),
      route: "/dashboard/deployments/new",
    });
    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
  };
  const max = () => screen.getByTestId("scaling-max-replicas");

  it("opens the wizard at 5 replicas, accepts 10 and refuses more than the engine's 16", async () => {
    await openSettings({ maxReplicas: 16 });
    await waitFor(() => expect(max()).toHaveValue(5));
    expect(max()).toHaveAttribute("max", "16");
    expect(screen.getByText("This server allows up to 16")).toBeInTheDocument();

    fireEvent.change(max(), { target: { value: "10" } });
    expect(max()).toHaveValue(10);
    expect(screen.getByTestId("wizard-continue")).toBeEnabled();

    fireEvent.change(max(), { target: { value: "17" } });
    expect(
      screen.getByText("This server allows at most 16 replicas."),
    ).toBeInTheDocument();
    expect(screen.getByTestId("wizard-continue")).toBeDisabled();
  });

  it("accepts 10 replicas also when the engine does not say its limit", async () => {
    await openSettings({});
    fireEvent.change(max(), { target: { value: "10" } });
    expect(max()).toHaveValue(10);
    expect(screen.queryByText(/plan cap/i)).toBeNull();
    expect(screen.getByTestId("wizard-continue")).toBeEnabled();
  });
});
