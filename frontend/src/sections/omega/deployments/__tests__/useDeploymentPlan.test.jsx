import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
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
  return <div data-testid="resolved-plan">{plan}</div>;
}

PlanProbe.propTypes = {
  overridePlan: PropTypes.string,
};

function renderWithQuery(ui) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
    },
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
