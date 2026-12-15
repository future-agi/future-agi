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

/**
 * The real deployments client over a fake EE: what the wizard sends is the
 * body EE parses, not the input handed to `api.create` (a mocked create never
 * runs createBody, so it cannot see what reaches EE).
 */
function fakeEngine(existing = null) {
  const creates = [];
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
    if (route === "/workspace/deployments") return [200, { deployments: [] }];
    if (route === "/workspace/credentials") return [200, { credentials: [] }];
    if (route.startsWith("/workspace/deployments/"))
      return [200, existing || queued];
    return [404, { error: { code: "not_found", message: "Not found." } }];
  });
  // The build log after Deploy is a stream; the tracker only needs it to open.
  api.logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
  return { api, creates };
}

async function deployFromReview() {
  await userEvent.click(screen.getByTestId("deploy-submit"));
}

describe("New deployment: the tracing choice reaches EE as revision 1's Observe setting (OME-1993)", () => {
  it("sends observe off when tracing is turned off on Source after Back, matching Review", async () => {
    const engine = fakeEngine();
    renderDeployments(<DeploymentNewPage />, {
      api: engine.api,
      route: "/dashboard/deployments/new",
    });

    // On, Continue, Back, then Off: the draft keeps the last choice.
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
    await deployFromReview();
    await waitFor(() => expect(engine.creates).toHaveLength(1));

    const [body] = engine.creates;
    expect(body.observe).toEqual({ enabled: false, captureContent: false });
    expect(body).not.toHaveProperty("tracing");
    expect(Object.keys(body.env).filter((k) => k.startsWith("FI_"))).toEqual(
      [],
    );
  });

  it("sends observe on without the relay's FI_PROJECT_NAME when tracing is on, matching Review", async () => {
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
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("preflight-tracing-checkbox")).toBeChecked();
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).toBeChecked();
    await userEvent.click(screen.getByTestId("wizard-continue"));

    expect(screen.getByTestId("deploy-review")).toHaveTextContent("On →");
    await deployFromReview();
    await waitFor(() => expect(engine.creates).toHaveLength(1));

    const [body] = engine.creates;
    expect(body.observe).toEqual({ enabled: true, captureContent: true });
    expect(body).not.toHaveProperty("tracing");
    expect(body.env).toMatchObject({
      FI_TRACING_ENABLED: "true",
      FI_SAMPLE_RATE: "1.0",
    });
    expect(body.env).not.toHaveProperty("FI_PROJECT_NAME");
  });
});

describe("A new revision of an existing deployment keeps its stored Observe setting (OME-1993)", () => {
  /** EE's observe view (env/observe.ts ObserveView) with a linked project. */
  const observeView = (setting) => ({
    projectName: "deploy/greeter",
    relay: "on",
    appliesFromRevision: 2,
    projectId: "proj-1",
    link: "linked",
    linkError: null,
    alertsDeferred: null,
    ...setting,
  });

  async function redeployUntouched(observe, reviewText) {
    const engine = fakeEngine(detailView({ observe }));
    renderDeployments(<DeploymentNewPage />, {
      api: engine.api,
      route: `/dashboard/deployments/new?deployment=${ID}`,
    });
    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(reviewText);
    await deployFromReview();
    await waitFor(() => expect(engine.creates).toHaveLength(1));
    return engine.creates[0];
  }

  it("shows and sends tracing off when it is stored off, though the Observe project is linked", async () => {
    const body = await redeployUntouched(
      observeView({ enabled: false, captureContent: false }),
      "Off ($0 zero-retention)",
    );
    expect(body.observe).toEqual({ enabled: false, captureContent: false });
  });

  it("keeps content capture off when tracing is stored on without content", async () => {
    const body = await redeployUntouched(
      observeView({ enabled: true, captureContent: false }),
      "On →",
    );
    expect(body.observe).toEqual({ enabled: true, captureContent: false });
  });
});
