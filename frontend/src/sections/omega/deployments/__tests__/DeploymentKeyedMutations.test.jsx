import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../DeploymentDetailPage";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import RevisionsTab from "../detail/RevisionsTab";
import {
  CONFLICT_COPY,
  SCALE_CONFLICT_COPY,
} from "../detail/actions/actionCopy";
import {
  actionRouter,
  eeError,
  headerOf,
} from "../detail/actions/__tests__/actionFixtures";
import {
  ID,
  detailView,
  realApi,
  renderDeployments,
  revisionView,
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

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("Keyed deployment mutations and conflict handling", () => {
  it("top-bar Redeploy uses keyed api.redeploy with {revisionId, expectedRevision} and surfaces 409 revision_conflict refresh prompt", async () => {
    const first = detailView({
      liveRevision: 2,
      revision: 2,
      scale: { min: 0, max: 5, generation: 1 },
    });
    const refreshed = detailView({
      liveRevision: 3,
      revision: 3,
      revisions: [
        revisionView(3, { status: "live" }),
        revisionView(2),
        revisionView(1),
      ],
    });
    let getCalls = 0;
    const redeployCalls = [];

    const { api } = realApi(
      actionRouter({
        get: () => {
          getCalls += 1;
          return [200, { deployment: getCalls === 1 ? first : refreshed }];
        },
        redeploy: (body, init) => {
          redeployCalls.push({
            body,
            key: headerOf(init, "Idempotency-Key"),
          });
          return eeError(409, "revision_conflict", "Revision changed");
        },
      }),
    );

    renderDeployments(<DeploymentDetailPage />, {
      api,
      route: `/dashboard/deployments/${ID}`,
    });

    await userEvent.click(await screen.findByTestId("deployment-redeploy-btn"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Redeploy revision 2?");
    // The switch stops the serving container first, so the dialog says so.
    expect(within(dialog).getByTestId("switchover-note")).toHaveTextContent(
      "The agent is without service for about 3 seconds while revision 2 starts",
    );

    await userEvent.click(within(dialog).getByTestId("confirm-redeploy"));

    await waitFor(() => expect(redeployCalls).toHaveLength(1));
    expect(redeployCalls[0].body).toEqual({
      revisionId: 2,
      expectedRevision: 2,
    });
    expect(redeployCalls[0].key).toMatch(/^fa-dep-redeploy-/);

    const err = await within(dialog).findByTestId("action-error");
    expect(err).toHaveTextContent(CONFLICT_COPY);
    await userEvent.click(within(err).getByRole("button", { name: "Refresh" }));

    await waitFor(() => expect(getCalls).toBeGreaterThanOrEqual(2));
    await waitFor(() =>
      expect(screen.getByTestId("live-revision")).toHaveTextContent("3"),
    );
  });

  it("top-bar Rollback posts to revisions/{n}/rollback with {expectedRevision, reason?} + Idempotency-Key and handles 409 revision_conflict", async () => {
    const dep = detailView({
      liveRevision: 2,
      revision: 2,
      revisions: [revisionView(2, { status: "live" }), revisionView(1)],
    });
    const refreshed = detailView({
      liveRevision: 3,
      revision: 3,
      revisions: [
        revisionView(3, { status: "live" }),
        revisionView(2),
        revisionView(1),
      ],
    });
    let getCalls = 0;
    const rollbackCalls = [];

    const { api } = realApi(
      actionRouter({
        get: () => {
          getCalls += 1;
          return [200, { deployment: getCalls === 1 ? dep : refreshed }];
        },
        rollback: (body, init, { revision }) => {
          rollbackCalls.push({
            revision,
            body,
            key: headerOf(init, "Idempotency-Key"),
          });
          if (rollbackCalls.length === 1) {
            return eeError(409, "revision_conflict", "Changed");
          }
          return [200, { deployment: refreshed }];
        },
      }),
    );

    renderDeployments(<DeploymentDetailPage />, {
      api,
      route: `/dashboard/deployments/${ID}`,
    });

    await userEvent.click(await screen.findByTestId("deployment-rollback-btn"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Roll back to revision 1?");

    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "Latency regression",
    );
    await userEvent.click(within(dialog).getByTestId("confirm-rollback"));

    await waitFor(() => expect(rollbackCalls).toHaveLength(1));
    expect(rollbackCalls[0]).toEqual({
      revision: 1,
      body: { expectedRevision: 2, reason: "Latency regression" },
      key: expect.stringMatching(/^fa-dep-rollback-/),
    });

    const err = await within(dialog).findByTestId("action-error");
    expect(err).toHaveTextContent(CONFLICT_COPY);
    await userEvent.click(within(err).getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(getCalls).toBeGreaterThanOrEqual(2));
  });

  it("Revisions inspector rollback uses keyed revisions/{n}/rollback via RollbackDialog and handles 409", async () => {
    const dep = detailView({
      liveRevision: 2,
      revisions: [revisionView(2, { status: "live" }), revisionView(1)],
    });
    const rollbackCalls = [];
    const { api } = realApi(
      actionRouter({
        get: () => [200, { deployment: dep }],
        rollback: (body, init, { revision }) => {
          rollbackCalls.push({
            revision,
            body,
            key: headerOf(init, "Idempotency-Key"),
          });
          return eeError(409, "revision_conflict", "Revision changed");
        },
      }),
    );

    renderDeployments(<RevisionsTab deployment={dep} />, { api });
    await userEvent.click(screen.getByTestId("rollback"));
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByTestId("confirm-rollback"));

    await waitFor(() => expect(rollbackCalls).toHaveLength(1));
    expect(rollbackCalls[0]).toEqual({
      revision: 1,
      body: { expectedRevision: 2 },
      key: expect.stringMatching(/^fa-dep-rollback-/),
    });
    expect(await within(dialog).findByTestId("action-error")).toHaveTextContent(
      CONFLICT_COPY,
    );
  });

  it("Settings Scaling reads deployment.scale (ignoring deployment.scaling), disables Save when scale absent, and hides editable concurrency/idle fields", () => {
    const depWithoutScale = detailView({
      scale: undefined,
      scaling: {
        minReplicas: 2,
        maxReplicas: 9,
        concurrencyPerReplica: 25,
        idleScaleToZeroSeconds: 120,
      },
    });
    const updateScaling = vi.fn();

    renderDeployments(
      <DeploymentEnvSecretsPane deployment={depWithoutScale} />,
      { api: { updateScaling } },
    );

    // Must NOT read deployment.scaling (defaults to 0..5, not 2..9)
    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(0);
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(5);
    expect(screen.queryByTestId("scaling-concurrency")).toBeNull();
    expect(screen.queryByTestId("scaling-idle-seconds")).toBeNull();
    expect(screen.getByTestId("scaling-unavailable-note")).toBeInTheDocument();

    // Even after editing bounds, Save stays disabled without deployment.scale
    fireEvent.change(screen.getByTestId("scaling-max-replicas"), {
      target: { value: "8" },
    });
    expect(screen.getByTestId("scaling-save-btn")).toBeDisabled();
    expect(updateScaling).not.toHaveBeenCalled();
  });

  it("Settings Scaling Save sends strict {min, max, expectedGeneration} with Idempotency-Key and handles 409 scale_conflict refresh", async () => {
    const initial = detailView({
      scale: { min: 1, max: 4, generation: 7 },
    });
    const refreshed = detailView({
      scale: { min: 1, max: 6, generation: 8 },
    });
    const requests = [];
    let getCalls = 0;

    const { api } = realApi((route, init = {}) => {
      const method = (init.method || "GET").toUpperCase();
      if (route === `/workspace/deployments/${ID}` && method === "GET") {
        getCalls += 1;
        return [200, { deployment: refreshed }];
      }
      if (
        route === `/workspace/deployments/${ID}/scaling` &&
        method === "PUT"
      ) {
        const body = JSON.parse(init.body);
        requests.push({
          route,
          method,
          body,
          key: headerOf(init, "Idempotency-Key"),
        });
        if (requests.length === 1) {
          return eeError(409, "scale_conflict", "Generation mismatch");
        }
        return [
          200,
          {
            deployment: {
              ...refreshed,
              scale: { min: body.min, max: body.max, generation: 9 },
            },
          },
        ];
      }
      return [404, { error: { code: "not_found", message: "Not found" } }];
    });

    renderDeployments(
      <DeploymentEnvSecretsPane deployment={initial} plan="team" />,
      { api },
    );

    expect(screen.getByTestId("scaling-min-replicas")).toHaveValue(1);
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(4);
    expect(screen.getByTestId("scaling-save-btn")).toBeDisabled();

    fireEvent.change(screen.getByTestId("scaling-max-replicas"), {
      target: { value: "10" },
    });
    expect(screen.getByTestId("scaling-save-btn")).toBeEnabled();
    await userEvent.click(screen.getByTestId("scaling-save-btn"));

    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].route).toBe(`/workspace/deployments/${ID}/scaling`);
    expect(requests[0].method).toBe("PUT");
    expect(requests[0].body).toEqual({
      min: 1,
      max: 10,
      expectedGeneration: 7,
    });
    expect(Object.keys(requests[0].body).sort()).toEqual([
      "expectedGeneration",
      "max",
      "min",
    ]);
    expect(requests[0].key).toMatch(/^fa-dep-scaling-/);

    const err = await screen.findByTestId("scaling-save-error");
    expect(err).toHaveTextContent(SCALE_CONFLICT_COPY);
    await userEvent.click(screen.getByTestId("scaling-refresh-btn"));

    await waitFor(() => expect(getCalls).toBe(1));
    await waitFor(() =>
      expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(6),
    );

    // Stay inside the Team plan's 10-replica cap, which the form enforces.
    fireEvent.change(screen.getByTestId("scaling-max-replicas"), {
      target: { value: "9" },
    });
    await userEvent.click(screen.getByTestId("scaling-save-btn"));

    await waitFor(() => expect(requests).toHaveLength(2));
    expect(requests[1].body).toEqual({
      min: 1,
      max: 9,
      expectedGeneration: 8,
    });
    expect(requests[1].key).toMatch(/^fa-dep-scaling-/);
    expect(requests[1].key).not.toBe(requests[0].key);
  });
});
