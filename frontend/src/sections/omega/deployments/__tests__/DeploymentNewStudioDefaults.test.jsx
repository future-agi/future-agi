import React from "react";
import PropTypes from "prop-types";
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import DeploymentNewPage from "../DeploymentNewPage";
import { DEFAULT_SCALING, DEFAULT_TRACING } from "../lib/scalingTracing";
import { settingsProblems } from "../lib/settingsForm";
import SettingsStep from "../new/SettingsStep";
import {
  ID,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
  summaryOf,
} from "./helpers";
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
// A plan whose replica limit is 2; without one the form starts at 1 to 1.
vi.mock("../lib/useDeploymentPlan", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentPlan: () => "developer",
}));

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.restoreAllMocks();
});

function ControlledSettings({ initialStudio = false, initialMin = 0 }) {
  const [value, setValue] = React.useState({
    name: "qa-dep-1",
    rows: [],
    secretRefs: [],
    studio: initialStudio,
    scaling: { ...DEFAULT_SCALING, minReplicas: initialMin },
    tracing: { ...DEFAULT_TRACING },
  });
  const checks = settingsProblems(value);
  return (
    <SettingsStep
      value={value}
      checks={checks}
      nameLocked={false}
      existing={null}
      onChange={setValue}
    />
  );
}

ControlledSettings.propTypes = {
  initialStudio: PropTypes.bool,
  initialMin: PropTypes.number,
};

describe("New deployment Studio & scale-to-zero reconciliation (C1194)", () => {
  it("defaults studio to false when minReplicas is 0 so an untouched sample create does not hit 409 studio_unreachable", async () => {
    const accepted = detailView({
      status: "queued",
      revision: 1,
      liveRevision: null,
      url: null,
      studioUrl: null,
    });
    const api = fakeApi({
      list: vi.fn(async () => []),
      create: vi.fn(async () => accepted),
    });

    renderDeployments(<DeploymentNewPage />, {
      api,
      route: "/dashboard/deployments/new",
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));

    const studioSwitch = screen.getByLabelText("Serve the Studio page");
    expect(studioSwitch).not.toBeChecked();
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(0);

    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("deploy-review")).toHaveTextContent(
      "Studio pageOff",
    );

    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));

    const [payload] = api.create.mock.calls[0];
    expect(payload.studio).toBe(false);
    expect(payload.scaling.minReplicas).toBe(0);
  });

  it("raises minReplicas to 1 with an explanatory note when enabling Studio while minReplicas is 0, and prevents lowering back to 0 with Studio on", async () => {
    renderDeployments(<ControlledSettings initialStudio={false} initialMin={0} />);

    const studioSwitch = screen.getByLabelText("Serve the Studio page");
    expect(studioSwitch).not.toBeChecked();
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(0);
    expect(screen.queryByTestId("studio-min-replicas-note")).toBeNull();

    // Turning Studio ON raises minReplicas from 0 to 1 and explains why.
    await userEvent.click(studioSwitch);
    expect(studioSwitch).toBeChecked();
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(1);
    const raiseNote = screen.getByTestId("studio-min-replicas-note");
    expect(raiseNote).toHaveTextContent(
      "Min replicas was raised to 1: the Studio page needs a replica that stays on.",
    );

    // Switching back to Scale to zero turns Studio off with a clear note.
    await userEvent.click(screen.getByTestId("scaling-mode-zero"));
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(0);
    expect(studioSwitch).not.toBeChecked();
    const offNote = screen.getByTestId("studio-min-replicas-note");
    expect(offNote).toHaveTextContent("The Studio page was turned off");
  });

  it("reconciles a redeploy base that has studio:true without scaling so minReplicas starts at 1", async () => {
    const api = fakeApi({
      get: vi.fn(async () =>
        detailView({
          scaling: undefined,
          revisions: [revisionView(2, { status: "live", studio: true })],
        }),
      ),
    });

    renderDeployments(<DeploymentNewPage />, {
      api,
      route: `/dashboard/deployments/new?deployment=${ID}`,
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));

    expect(screen.getByLabelText("Serve the Studio page")).toBeChecked();
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(1);
  });

  it("rejects the invalid studio:true + minReplicas:0 pair in settingsProblems as defense in depth", () => {
    const invalid = settingsProblems({
      name: "qa-dep-1",
      rows: [],
      secretRefs: [],
      studio: true,
      scaling: { ...DEFAULT_SCALING, minReplicas: 0 },
      tracing: { ...DEFAULT_TRACING },
    });
    expect(invalid.ok).toBe(false);
    expect(invalid.studioError).toMatch(/needs a replica that stays on/);

    const validOff = settingsProblems({
      name: "qa-dep-1",
      rows: [],
      secretRefs: [],
      studio: false,
      scaling: { ...DEFAULT_SCALING, minReplicas: 0 },
      tracing: { ...DEFAULT_TRACING },
      plan: "team",
    });
    expect(validOff.ok).toBe(true);
    expect(validOff.studioError).toBeNull();

    const validWarm = settingsProblems({
      name: "qa-dep-1",
      rows: [],
      secretRefs: [],
      studio: true,
      scaling: { ...DEFAULT_SCALING, minReplicas: 1 },
      tracing: { ...DEFAULT_TRACING },
      plan: "team",
    });
    expect(validWarm.ok).toBe(true);
    expect(validWarm.studioError).toBeNull();
  });

  it("syncs Source preflight tracing checkbox across Settings, Back/Continue, Review, and submitted payload", async () => {
    const accepted = detailView({
      status: "queued",
      revision: 1,
      liveRevision: null,
      url: null,
      studioUrl: null,
    });
    const api = fakeApi({
      list: vi.fn(async () => []),
      create: vi.fn(async () => accepted),
    });

    renderDeployments(<DeploymentNewPage />, {
      api,
      route: "/dashboard/deployments/new",
    });

    // Preflight tracing starts unchecked (matches Review default Off)
    const preflightTracing = await screen.findByTestId("preflight-tracing-checkbox");
    expect(preflightTracing).not.toBeChecked();

    // Check tracing on Source and pick sample
    await userEvent.click(preflightTracing);
    expect(preflightTracing).toBeChecked();
    await userEvent.click(screen.getByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));

    // Settings step reflects tracing ON from the shared draft and shows read-only server defaults for concurrency/idle
    expect(screen.getByTestId("tracing-enable-switch")).toBeChecked();
    expect(screen.queryByTestId("scaling-concurrency")).toBeNull();
    expect(screen.queryByTestId("scaling-idle-seconds")).toBeNull();

    // Navigate Back -> Source still shows tracing checked
    await userEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("preflight-tracing-checkbox")).toBeChecked();

    // Toggle OFF on Source -> Continue -> Settings & Review both show Off
    await userEvent.click(screen.getByTestId("preflight-tracing-checkbox"));
    await userEvent.click(screen.getByTestId("wizard-continue"));
    expect(screen.getByTestId("tracing-enable-switch")).not.toBeChecked();
    await userEvent.click(screen.getByTestId("wizard-continue"));
    const review = screen.getByTestId("deploy-review");
    expect(review).toHaveTextContent("Observe tracingOff");
    expect(review).toHaveTextContent("0–2 replicas");
    expect(review).not.toHaveTextContent("10/replica server default");
    expect(review).not.toHaveTextContent("300s server default");
    expect(review).not.toHaveTextContent("concurrent");

    // Deploy with tracing OFF -> passes create-time observe OFF directly to api.create (no post-create updateTracing)
    api.updateTracing = vi.fn(async () => accepted);
    await userEvent.click(screen.getByRole("button", { name: "Deploy" }));
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
    expect(api.create.mock.calls[0][0].observe).toEqual({
      enabled: false,
      captureContent: false,
    });
    expect(api.updateTracing).not.toHaveBeenCalled();
  });

  it("sends create-time observe ON directly on create without post-create updateTracing", async () => {
    const accepted = detailView({
      status: "queued",
      revision: 1,
      liveRevision: null,
      url: null,
      studioUrl: null,
    });
    const api = fakeApi({
      list: vi.fn(async () => []),
      create: vi.fn(async () => accepted),
    });
    api.updateTracing = vi.fn(async () => accepted);

    renderDeployments(<DeploymentNewPage />, {
      api,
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

    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(1));
    const [payload] = api.create.mock.calls[0];
    expect(payload.observe).toEqual({ enabled: true, captureContent: true });
    expect(payload).not.toHaveProperty("tracing");
    expect(api.updateTracing).not.toHaveBeenCalled();
  });
});

describe("New deployment whose answer was lost", () => {
  it("repeats the same request when the name is in use since", async () => {
    const lost = new OmegaError({ state: "unavailable", status: 503 });
    const api = fakeApi({
      list: vi.fn(async () => []),
      create: vi.fn(async () => {
        throw lost;
      }),
    });
    const { queryClient } = renderDeployments(<DeploymentNewPage />, {
      api,
      route: "/dashboard/deployments/new",
    });
    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    const name = screen.getByTestId("deployment-name");
    await userEvent.clear(name);
    await userEvent.type(name, "greeter");
    await userEvent.click(screen.getByTestId("wizard-continue"));
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await screen.findByTestId("deploy-error", {}, { timeout: 5000 });
    const before = api.create.mock.calls.length;
    expect(api.get).not.toHaveBeenCalled();

    // The server had made it: the list has the name now, and the page reads it.
    const made = detailView();
    api.list.mockImplementation(async () => [summaryOf(made)]);
    api.create.mockImplementation(async () => made);
    await act(() => queryClient.invalidateQueries());
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(screen.queryByTestId("review-outdated")).toBeNull();
    await userEvent.click(screen.getByTestId("deploy-submit"));
    await waitFor(() => expect(api.create).toHaveBeenCalledTimes(before + 1));

    const [input, { idempotencyKey }] = api.create.mock.calls[0];
    expect(input.name).toBe("greeter");
    expect(input.observe).toEqual({ enabled: false, captureContent: false });
    expect(idempotencyKey).toBeTruthy();
    expect(api.create.mock.calls.at(-1)).toEqual(api.create.mock.calls[0]);
  }, 15000);
});
