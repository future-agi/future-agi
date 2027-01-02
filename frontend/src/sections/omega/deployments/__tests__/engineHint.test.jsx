import React from "react";
import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import {
  DEPLOY_ENGINE_GUIDE,
  DEPLOYMENTS_OFF_TEXT,
  ENGINE_REQUIRED_REASON,
  ENGINE_SETTINGS,
  MEMBER_HINT,
  deploymentsOffHint,
} from "../lib/engineHint";
import { renderDeployments, fakeApi, realApi } from "./helpers";
import { session, workspace } from "./session-mock";

// OME-1654: a 503 deployments_unavailable shows owners and admins the set-up
// step and tells everyone else whom to ask; no role reads operator settings.
const auth = { role: "Owner" };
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

const { default: DeploymentsListPage } = await import("../DeploymentsListPage");
const { CreateError } = await import("../new/DeployStep");
const { hostedStatus } = await import(
  "src/sections/omega/agents/list/SourceStatus"
);

const ENGINE_REFUSAL = {
  error: {
    code: "deployments_unavailable",
    message:
      "Project deployments are not available here: this hosted control plane runs them only on a dedicated deployment engine, and none is configured.",
    reason: ENGINE_REQUIRED_REASON,
  },
};

const off = (fields = {}) =>
  new OmegaError({
    state: "unavailable",
    status: 503,
    code: "deployments_unavailable",
    message: "Deployments aren't turned on for this workspace.",
    ...fields,
  });

const listFailing = (error) =>
  fakeApi({
    list: vi.fn(async () => {
      throw error;
    }),
  });

const OLD_PRIVATE_POINTERS = [
  /deploy\/selfhost\/README\.md/,
  /OMEGA_DEPLOYMENTS_PREVIEW/,
  /INSTALLATION\.md/,
];

function expectNoOldPointers(text) {
  OLD_PRIVATE_POINTERS.forEach((pattern) => expect(text).not.toMatch(pattern));
}

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("deploymentsOffHint", () => {
  it("is null for any other failure", () => {
    expect(
      deploymentsOffHint(
        new OmegaError({ state: "unavailable", status: 503 }),
        { canManage: true },
      ),
    ).toBeNull();
  });

  it("tells a member whom to ask, never the settings", () => {
    expect(
      deploymentsOffHint(off({ reason: ENGINE_REQUIRED_REASON }), {
        canManage: false,
      }),
    ).toBe(MEMBER_HINT);
    expect(deploymentsOffHint(off())).toBe(MEMBER_HINT);
  });

  it("gives an admin the engine step when EE names the reason (top level or detail)", () => {
    for (const error of [
      off({ reason: ENGINE_REQUIRED_REASON }),
      off({ detail: { reason: ENGINE_REQUIRED_REASON } }),
    ]) {
      const { unmount } = render(
        <p>{deploymentsOffHint(error, { canManage: true })}</p>,
      );
      const step = screen.getByTestId("deploy-engine-step");
      ENGINE_SETTINGS.forEach((name) => expect(step).toHaveTextContent(name));
      expect(step).toHaveTextContent("DOCKER_HOST");
      expect(step).toHaveTextContent("restart Omega EE");
      expect(screen.getByTestId("deploy-engine-guide")).toHaveAttribute(
        "href",
        DEPLOY_ENGINE_GUIDE,
      );
      expectNoOldPointers(step.textContent);
      unmount();
    }
  });

  it("points an admin at the guide, without a step, when the reason is unknown", () => {
    render(<p>{deploymentsOffHint(off(), { canManage: true })}</p>);
    const pointer = screen.getByTestId("deploy-engine-pointer");
    expect(pointer).toHaveTextContent("self-hosting guide");
    ENGINE_SETTINGS.forEach((name) =>
      expect(pointer).not.toHaveTextContent(name),
    );
    expect(screen.queryByTestId("deploy-engine-step")).toBeNull();
    expect(screen.getByTestId("deploy-engine-guide")).toHaveAttribute(
      "href",
      DEPLOY_ENGINE_GUIDE,
    );
  });
});

describe("Deployments list with no engine (OME-1654)", () => {
  it("shows an owner the exact engine step from EE's 503 through the real client", async () => {
    const { api } = realApi(() => [503, ENGINE_REFUSAL]);
    renderDeployments(<DeploymentsListPage />, { api });
    const state = await screen.findByTestId("deployment-error-state");
    expect(
      within(state).getByText("Deployments aren't enabled here"),
    ).toBeInTheDocument();
    const step = within(state).getByTestId("deploy-engine-step");
    ENGINE_SETTINGS.forEach((name) => expect(step).toHaveTextContent(name));
    expect(within(state).getByTestId("deploy-engine-guide")).toHaveAttribute(
      "href",
      DEPLOY_ENGINE_GUIDE,
    );
    expectNoOldPointers(state.textContent);
  });

  it("shows an admin the guide when EE gives no reason", async () => {
    auth.role = "Admin";
    renderDeployments(<DeploymentsListPage />, { api: listFailing(off()) });
    const state = await screen.findByTestId("deployment-error-state");
    expect(
      within(state).getByTestId("deploy-engine-pointer"),
    ).toBeInTheDocument();
    expectNoOldPointers(state.textContent);
  });

  it("tells a member to ask an owner or admin, with no settings or links", async () => {
    auth.role = "Member";
    const { api } = realApi(() => [503, ENGINE_REFUSAL]);
    renderDeployments(<DeploymentsListPage />, { api });
    const state = await screen.findByTestId("deployment-error-state");
    expect(within(state).getByText(MEMBER_HINT)).toBeInTheDocument();
    expect(within(state).queryByTestId("deploy-engine-step")).toBeNull();
    expect(within(state).queryByTestId("deploy-engine-guide")).toBeNull();
    ENGINE_SETTINGS.forEach((name) =>
      expect(state).not.toHaveTextContent(name),
    );
    expectNoOldPointers(state.textContent);
  });
});

describe("New deployment: a refused deploy (OME-1654)", () => {
  it("gives an owner the engine step under the error", () => {
    render(<CreateError error={off({ reason: ENGINE_REQUIRED_REASON })} />);
    const alert = screen.getByTestId("deploy-error");
    expect(alert).toHaveTextContent("Deployments aren't enabled here");
    expect(within(alert).getByTestId("deploy-engine-step")).toBeInTheDocument();
  });

  it("gives a member only whom to ask", () => {
    auth.role = "Member";
    render(<CreateError error={off({ reason: ENGINE_REQUIRED_REASON })} />);
    const alert = screen.getByTestId("deploy-error");
    expect(alert).toHaveTextContent(MEMBER_HINT);
    expect(within(alert).queryByTestId("deploy-engine-step")).toBeNull();
  });

  it("warns that the deployment may have started when sign-in expires during deploy", () => {
    render(
      <CreateError
        error={
          new OmegaError({
            state: "unavailable",
            status: null,
            code: "network_error",
            signInExpired: true,
          })
        }
      />,
    );
    const alert = screen.getByTestId("deploy-error");
    expect(alert).toHaveTextContent("Your sign-in to this site has expired");
    expect(alert).toHaveTextContent(
      "The deployment may have started all the same: look in the list first.",
    );
    expect(
      within(alert).getByRole("button", { name: "Reload page" }),
    ).toBeInTheDocument();
  });
});

describe("Agents tab: hosted agents when Deployments are off (OME-1654)", () => {
  const failed = (error) => ({ isError: true, error });

  it("says Deployments are off, with the step for an admin", () => {
    const status = hostedStatus(
      failed(off({ reason: ENGINE_REQUIRED_REASON })),
      { canManage: true },
    );
    expect(status.text).toBe(DEPLOYMENTS_OFF_TEXT);
    expect(status.retry).toBe(true);
    render(<p>{status.hint}</p>);
    expect(screen.getByTestId("deploy-engine-step")).toBeInTheDocument();
  });

  it("gives a member whom to ask", () => {
    const status = hostedStatus(failed(off()));
    expect(status.text).toBe(DEPLOYMENTS_OFF_TEXT);
    expect(status.hint).toBe(MEMBER_HINT);
  });

  it("keeps the plain retry line for any other failure", () => {
    const status = hostedStatus(
      failed(new OmegaError({ state: "unavailable", status: 503 })),
      { canManage: true },
    );
    expect(status).toEqual({
      source: "hosted",
      text: "Hosted agents couldn't load.",
      retry: true,
    });
  });
});

describe("Deployments Set up state when no engine is configured", () => {
  it("labels the Deployments frame Set up and offers a Set up action for owners", async () => {
    auth.role = "Owner";
    const { api } = realApi(() => [503, ENGINE_REFUSAL]);
    renderDeployments(<DeploymentsListPage />, { api });
    const state = await screen.findByTestId("deployment-error-state");
    const frame = screen.getByTestId("omega-tab-deployments");
    expect(within(frame).getAllByText("Set up").length).toBeGreaterThanOrEqual(
      2,
    );
    const setupCta = within(state).getByTestId("deploy-engine-setup");
    expect(setupCta).toHaveTextContent("Set up");
    expect(setupCta).toHaveAttribute("href", DEPLOY_ENGINE_GUIDE);
  });

  it("labels the Deployments frame Set up without exposing a setup link to members", async () => {
    auth.role = "Member";
    const { api } = realApi(() => [503, ENGINE_REFUSAL]);
    renderDeployments(<DeploymentsListPage />, { api });
    const state = await screen.findByTestId("deployment-error-state");
    const frame = screen.getByTestId("omega-tab-deployments");
    expect(within(frame).getByText("Set up")).toBeInTheDocument();
    expect(within(state).queryByTestId("deploy-engine-setup")).toBeNull();
  });
});
