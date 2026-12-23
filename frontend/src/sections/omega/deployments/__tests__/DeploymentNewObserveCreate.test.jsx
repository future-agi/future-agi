import React from "react";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { ID, detailView, realApi, renderDeployments } from "./helpers";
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

function fakeEngine(existing = null) {
  const creates = [];
  const observePuts = [];
  const queued = detailView({
    status: "queued",
    revision: 1,
    liveRevision: null,
    url: null,
    studioUrl: null,
  });
  const { api } = realApi((route, init = {}) => {
    const method = String(init.method || "GET").toUpperCase();
    if (route === "/workspace/deployments" && method === "POST") {
      creates.push(JSON.parse(init.body));
      return [202, { deployment: queued }];
    }
    if (route.endsWith("/observe") && method === "PUT") {
      observePuts.push(JSON.parse(init.body));
      return [200, { deployment: queued }];
    }
    if (route === "/workspace/deployments") return [200, { deployments: [] }];
    if (route === "/workspace/credentials") return [200, { credentials: [] }];
    if (route.startsWith("/workspace/deployments/"))
      return [200, existing || queued];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, creates, observePuts };
}

describe("New deployment wizard create-time observe configuration", () => {
  it("sends observe off on POST create when tracing is turned off after Back, matching Review", async () => {
    const engine = fakeEngine();
    renderDeployments(<DeploymentNewPage />, {
      api: engine.api,
      route: "/dashboard/deployments/new",
    });

    await userEvent.click(
      await screen.findByTestId("preflight-tracing-checkbox"),
    );
    await userEvent.click(screen.getByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).toBeChecked();

    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    await userEvent.click(screen.getByTestId("preflight-tracing-checkbox"));
    expect(screen.getByTestId("preflight-tracing-checkbox")).not.toBeChecked();

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).not.toBeChecked();
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(
      "Off ($0 zero-retention)",
    );

    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(1));

    const body = engine.creates[0];
    expect(body.observe).toEqual({ enabled: false, captureContent: false });
    expect(body).not.toHaveProperty("tracing");
    expect(body.env).not.toHaveProperty("FI_TRACING_ENABLED");
    expect(body.env).not.toHaveProperty("FI_PROJECT_NAME");
    expect(engine.observePuts).toHaveLength(0);
  });

  it("sends observe on and non-reserved OTLP env vars on POST create when tracing is enabled", async () => {
    const engine = fakeEngine();
    renderDeployments(<DeploymentNewPage />, {
      api: engine.api,
      route: "/dashboard/deployments/new",
    });

    await userEvent.click(
      await screen.findByTestId("preflight-tracing-checkbox"),
    );
    await userEvent.click(screen.getByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).toBeChecked();
    await userEvent.click(screen.getByTestId("wizard-continue"));

    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(1));

    const body = engine.creates[0];
    expect(body.observe).toEqual({ enabled: true, captureContent: true });
    expect(body).not.toHaveProperty("tracing");
    expect(body.env).toMatchObject({
      FI_TRACING_ENABLED: "true",
      FI_SAMPLE_RATE: "1.0",
    });
    expect(body.env).not.toHaveProperty("FI_PROJECT_NAME");
    expect(engine.observePuts).toHaveLength(0);
  });

  it("preserves stored observe off on redeploy even when an Observe link already exists", async () => {
    const existing = detailView({
      redeploy: { keepEnv: true },
      observe: {
        projectName: "deploy/greeter",
        enabled: false,
        captureContent: false,
        relay: "on",
        appliesFromRevision: 1,
        projectId: "proj-existing",
        link: "linked",
        linkError: null,
        alertsDeferred: null,
      },
    });
    const engine = fakeEngine(existing);
    renderDeployments(<DeploymentNewPage />, {
      api: engine.api,
      route: `/dashboard/deployments/new?deployment=${ID}`,
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    expect(screen.getByTestId("preflight-tracing-checkbox")).not.toBeChecked();

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).not.toBeChecked();
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(
      "Off ($0 zero-retention) · stays as it is",
    );

    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(1));

    // EE keeps the stored setting of a create that leaves `observe` out.
    expect(engine.creates[0]).not.toHaveProperty("observe");
    expect(engine.observePuts).toHaveLength(0);
  });

  it("preserves stored captureContent=false on redeploy when tracing is on", async () => {
    const existing = detailView({
      redeploy: { keepEnv: true },
      observe: {
        projectName: "deploy/greeter",
        enabled: true,
        captureContent: false,
        relay: "on",
        appliesFromRevision: 1,
        projectId: "proj-existing",
        link: "linked",
        linkError: null,
        alertsDeferred: null,
      },
    });
    const engine = fakeEngine(existing);
    renderDeployments(<DeploymentNewPage />, {
      api: engine.api,
      route: `/dashboard/deployments/new?deployment=${ID}`,
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    expect(screen.getByTestId("preflight-tracing-checkbox")).toBeChecked();

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).toBeChecked();
    // Off and on again: the switch must not turn content capture on.
    await userEvent.click(screen.getByTestId("tracing-enable-switch"));
    await userEvent.click(screen.getByTestId("tracing-enable-switch"));
    await userEvent.click(screen.getByTestId("wizard-continue"));

    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(engine.creates).toHaveLength(1));

    expect(engine.creates[0]).not.toHaveProperty("observe");
    expect(engine.observePuts).toHaveLength(0);
  });
});
