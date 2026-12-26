import React from "react";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DEPLOYMENT_TIER_LIMITS } from "src/sections/settings/PricingV3/constants";
import axios from "src/utils/axios";

import DeploymentNewPage from "../DeploymentNewPage";
import ObserveTracingSection from "../components/ObserveTracingSection";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { normalizeTracing } from "../lib/scalingTracing";
import { detailView, fakeApi, realApi, renderDeployments } from "./helpers";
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

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("normalizeTracing captureContent preservation", () => {
  it("preserves boolean captureContent (false and true) and omits it when absent or non-boolean", () => {
    expect(
      normalizeTracing({
        enabled: true,
        projectId: "proj-1",
        projectName: "deploy/greeter",
        sampleRate: 0.1,
        captureContent: false,
      }),
    ).toEqual({
      enabled: true,
      projectId: "proj-1",
      projectName: "deploy/greeter",
      sampleRate: 0.1,
      captureContent: false,
    });

    expect(
      normalizeTracing({
        enabled: true,
        projectId: "proj-1",
        projectName: "deploy/greeter",
        sampleRate: 1,
        captureContent: true,
      }),
    ).toEqual({
      enabled: true,
      projectId: "proj-1",
      projectName: "deploy/greeter",
      sampleRate: 1,
      captureContent: true,
    });

    expect(normalizeTracing({ enabled: false, captureContent: false })).toEqual(
      {
        enabled: false,
        projectId: "",
        projectName: "",
        sampleRate: 1,
        captureContent: false,
      },
    );

    for (const nonBool of [undefined, null, "false", 0, 1]) {
      const normalized = normalizeTracing({
        enabled: true,
        projectId: "proj-1",
        captureContent: nonBool,
      });
      expect(normalized).not.toHaveProperty("captureContent");
    }
  });

  it("keeps stored captureContent=false when editing sampling in ObserveTracingSection", async () => {
    const onChange = vi.fn();
    renderDeployments(
      <ObserveTracingSection
        value={{
          enabled: true,
          projectId: "proj-existing",
          projectName: "deploy/greeter",
          sampleRate: 1,
          captureContent: false,
        }}
        onChange={onChange}
        deploymentName="greeter"
        projectsOverride={[
          { id: "proj-existing", name: "deploy/greeter" },
          { id: "proj-alt", name: "deploy/alt" },
        ]}
      />,
      { api: fakeApi() },
    );

    await userEvent.click(screen.getByTestId("tracing-sample-10%"));
    await waitFor(() => expect(onChange).toHaveBeenCalled());
    const lastCall = onChange.mock.calls[onChange.mock.calls.length - 1][0];
    expect(lastCall).toEqual(
      expect.objectContaining({
        enabled: true,
        projectId: "proj-existing",
        projectName: "deploy/greeter",
        sampleRate: 0.1,
        captureContent: false,
      }),
    );
  });

  it("preserves observeFallback boolean captureContent when primary tracing omits it", () => {
    const linkedObserve = {
      link: "linked",
      projectId: "proj-1",
      projectName: "deploy/greeter",
      enabled: true,
      captureContent: false,
    };

    expect(
      normalizeTracing(
        {
          enabled: true,
          projectId: "proj-1",
          projectName: "deploy/greeter",
          sampleRate: 1,
        },
        linkedObserve,
      ),
    ).toEqual({
      enabled: true,
      projectId: "proj-1",
      projectName: "deploy/greeter",
      sampleRate: 1,
      captureContent: false,
    });

    // Also preserve fallback boolean even when observeFallback omits link/projectId.
    expect(
      normalizeTracing(
        {
          enabled: true,
          projectId: "proj-1",
          projectName: "deploy/greeter",
          sampleRate: 0.1,
        },
        { enabled: true, captureContent: false },
      ),
    ).toEqual({
      enabled: true,
      projectId: "proj-1",
      projectName: "deploy/greeter",
      sampleRate: 0.1,
      captureContent: false,
    });

    expect(
      normalizeTracing(
        { enabled: true, projectId: "proj-1", sampleRate: 1 },
        { captureContent: true },
      ),
    ).toEqual({
      enabled: true,
      projectId: "proj-1",
      projectName: "",
      sampleRate: 1,
      captureContent: true,
    });

    // Primary boolean takes precedence over observeFallback.
    expect(
      normalizeTracing(
        { enabled: true, projectId: "proj-1", captureContent: true },
        { captureContent: false },
      ).captureContent,
    ).toBe(true);
    expect(
      normalizeTracing(
        { enabled: true, projectId: "proj-1", captureContent: false },
        { captureContent: true },
      ).captureContent,
    ).toBe(false);

    // Non-boolean primary falls back to boolean observeFallback; non-boolean fallback is omitted.
    expect(
      normalizeTracing(
        { enabled: true, projectId: "proj-1", captureContent: "false" },
        { captureContent: false },
      ).captureContent,
    ).toBe(false);
    for (const nonBool of [undefined, null, "false", 0, 1]) {
      const normalized = normalizeTracing(
        { enabled: true, projectId: "proj-1" },
        { captureContent: nonBool },
      );
      expect(normalized).not.toHaveProperty("captureContent");
    }
  });

  it("preserves observeFallback captureContent=false across detail reload and sample-rate PUT", async () => {
    vi.spyOn(axios, "get").mockResolvedValue({
      data: {
        status: true,
        result: {
          projects: [
            {
              id: "proj-existing",
              name: "deploy/greeter",
              project_type: "observe",
            },
          ],
        },
      },
    });

    const reloadedDeployment = detailView({
      tracing: {
        enabled: true,
        projectId: "proj-existing",
        projectName: "deploy/greeter",
        sampleRate: 1,
      },
      observe: {
        link: "linked",
        projectId: "proj-existing",
        projectName: "deploy/greeter",
        enabled: true,
        captureContent: false,
      },
    });

    const puts = [];
    let currentDeployment = reloadedDeployment;
    const { api } = realApi((route, init) => {
      if (
        init?.method === "PUT" &&
        route === `/workspace/deployments/${reloadedDeployment.id}/observe`
      ) {
        const body = JSON.parse(init.body);
        puts.push({ route, method: init.method, body });
        currentDeployment = {
          ...currentDeployment,
          tracing: {
            enabled: body.enabled,
            projectId: body.projectId,
            projectName: body.projectName,
            sampleRate: body.sampleRate,
          },
          observe: {
            ...currentDeployment.observe,
            captureContent: body.captureContent,
          },
        };
        return [200, { deployment: currentDeployment }];
      }
      return [200, currentDeployment];
    });

    renderDeployments(
      <DeploymentEnvSecretsPane deployment={reloadedDeployment} />,
      { api },
    );

    await userEvent.click(screen.getByTestId("tracing-sample-10%"));
    const saveBtn = screen.getByTestId("tracing-save-btn");
    await waitFor(() => expect(saveBtn).toBeEnabled());
    await userEvent.click(saveBtn);

    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toEqual({
      route: `/workspace/deployments/${reloadedDeployment.id}/observe`,
      method: "PUT",
      body: {
        enabled: true,
        projectId: "proj-existing",
        projectName: "deploy/greeter",
        sampleRate: 0.1,
        captureContent: false,
      },
    });

    // After the PUT reloads state (with tracing omitting captureContent and
    // observe carrying captureContent: false), a second sample-rate edit still
    // preserves the opt-out.
    await userEvent.click(screen.getByTestId("tracing-sample-1%"));
    await waitFor(() => expect(saveBtn).toBeEnabled());
    await userEvent.click(saveBtn);

    await waitFor(() => expect(puts).toHaveLength(2));
    expect(puts[1].body).toEqual({
      enabled: true,
      projectId: "proj-existing",
      projectName: "deploy/greeter",
      sampleRate: 0.01,
      captureContent: false,
    });
  });
});

describe("New deployment wizard Source step controls honesty", () => {
  it("keeps traceAI tracing interactive and synced across Source, Settings, and Review", async () => {
    const api = fakeApi({ list: vi.fn(async () => []) });
    renderDeployments(<DeploymentNewPage />, {
      api,
      route: "/dashboard/deployments/new",
    });

    const tracingBox = await screen.findByTestId("preflight-tracing-checkbox");
    expect(tracingBox).not.toBeChecked();

    // Only the wired traceAI tracing control is a checkbox; add-ons are informational.
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);

    // Enable tracing on Source, select sample project, and verify Settings + Review stay in sync.
    await userEvent.click(tracingBox);
    expect(tracingBox).toBeChecked();
    await userEvent.click(screen.getByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).toBeChecked();

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("deploy-review")).toHaveTextContent("On →");

    // Navigate back to Source, disable tracing, and verify Settings + Review reflect Off.
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    const tracingBoxBack = screen.getByTestId("preflight-tracing-checkbox");
    expect(tracingBoxBack).toBeChecked();

    await userEvent.click(tracingBoxBack);
    expect(tracingBoxBack).not.toBeChecked();

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).not.toBeChecked();

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(
      "Off ($0 zero-retention)",
    );
  });

  it("renders managed add-ons as informational plan/post-deploy capabilities without fake checkboxes", async () => {
    const api = fakeApi({ list: vi.fn(async () => []) });
    renderDeployments(<DeploymentNewPage />, {
      api,
      route: "/dashboard/deployments/new",
    });

    const panel = await screen.findByTestId("any-agent-framework-panel");
    expect(panel).toHaveTextContent(
      /Managed add-ons below are informational and configured by workspace plan or post-deploy/i,
    );

    const capabilities = screen.getByTestId("preflight-capabilities-info");
    expect(
      capabilities.querySelectorAll('input[type="checkbox"]'),
    ).toHaveLength(0);
    expect(capabilities).toHaveTextContent("Managed Memory (OMEGA_MEMORY_URL)");
    expect(capabilities).toHaveTextContent(
      "Managed Postgres + PgBouncer (DATABASE_URL)",
    );
    expect(capabilities).toHaveTextContent("Managed Redis / KV (REDIS_URL)");
    expect(capabilities).toHaveTextContent("Plan / post-deploy");
    expect(capabilities).toHaveTextContent("Post-deploy");
    expect(capabilities).toHaveTextContent("Built-in");
    expect(capabilities).toHaveTextContent("Workspace policy");
  });

  it("toggles the production tier limits table interactively with canonical DEPLOYMENT_TIER_LIMITS values", async () => {
    const api = fakeApi({ list: vi.fn(async () => []) });
    renderDeployments(<DeploymentNewPage />, {
      api,
      route: "/dashboard/deployments/new",
    });

    const toggleBtn = await screen.findByTestId("toggle-tier-limits");
    expect(toggleBtn).toHaveTextContent(/View production tier limits/i);
    expect(screen.queryByTestId("production-tier-limits-table")).toBeNull();

    await userEvent.click(toggleBtn);
    expect(toggleBtn).toHaveTextContent(/Hide tier limits/i);

    const table = screen.getByTestId("production-tier-limits-table");
    for (const key of ["developer", "team", "business", "enterprise"]) {
      const limits = DEPLOYMENT_TIER_LIMITS[key];
      expect(table).toHaveTextContent(limits.label);
      expect(table).toHaveTextContent(
        `${limits.minReplicas}→${limits.maxReplicas}`,
      );
      const expectedRunMax =
        limits.maxRunDurationHours === "unlimited"
          ? "Unlimited"
          : `${limits.maxRunDurationHours} hr`;
      expect(table).toHaveTextContent(expectedRunMax);
    }

    await userEvent.click(toggleBtn);
    expect(screen.queryByTestId("production-tier-limits-table")).toBeNull();
    expect(toggleBtn).toHaveTextContent(/View production tier limits/i);
  });
});
