import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { failure } from "src/sections/omega/shared/omegaClient";
import {
  OmegaError,
  describeBody,
  stateForStatus,
} from "src/sections/omega/shared/omegaStates";

import { resetAccessTokensForTests } from "../../../lib/accessTokens";
import {
  ID,
  detailView,
  realApi,
  renderDeployments,
} from "../../../__tests__/helpers";
import { session, workspace } from "../../../__tests__/session-mock";
import {
  actionRouter,
  eeError,
  eeStoppedDetail,
  headerOf,
  revisionsWithIds,
  stoppedDetail,
} from "./actionFixtures";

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

const { default: DeploymentDetailPage } = await import(
  "../../../DeploymentDetailPage"
);

const route = `/dashboard/deployments/${ID}/overview`;
const CONFLICT = "This deployment changed; refresh and try again";

const liveWithIds = (o = {}) =>
  detailView({ revisions: revisionsWithIds(), ...o });

// The copy a customer reads for an EE refusal, built the way the shared client
// builds it, so the test follows the mapping rather than restating it.
const mapped = (status, body) => {
  const { code, message, reason, detail } = describeBody(body);
  return new OmegaError(
    failure({
      status,
      code,
      reason,
      detail,
      serverMessage: message,
      fallbackState: stateForStatus(status),
    }),
  );
};

/** A page over the real client and a tiny stateful EE. */
function setup({ initial = liveWithIds(), ...handlers } = {}) {
  const state = { detail: initial };
  const calls = { get: 0 };
  const router = actionRouter({
    get: () => {
      calls.get += 1;
      return [200, state.detail];
    },
    ...handlers,
  });
  const { api, fetchImpl } = realApi((r, init) => router(r, init));
  const view = renderDeployments(<DeploymentDetailPage />, { api, route });
  const posts = () =>
    fetchImpl.mock.calls
      .filter(([, init]) => (init?.method || "GET") === "POST")
      .map(([url, init]) => ({
        path: String(url).split("/").pop(),
        body: init.body ? JSON.parse(init.body) : undefined,
        key: headerOf(init, "Idempotency-Key"),
        init,
      }));
  return { state, calls, api, fetchImpl, posts, ...view };
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  auth.role = "Owner";
  resetAccessTokensForTests();
});

const open = async (testId) => {
  await userEvent.click(await screen.findByTestId(testId));
  return screen.findByRole("dialog");
};

describe("Actions card", () => {
  it("shows the live status and the action buttons for a live deployment", async () => {
    setup();
    const card = await screen.findByTestId("actions-card");
    expect(within(card).getByText("Actions")).toBeVisible();
    expect(screen.getByTestId("actions-status")).toHaveTextContent("Live");
    expect(screen.getByTestId("action-stop")).toBeEnabled();
    expect(screen.getByTestId("action-stop")).toHaveTextContent(
      "Stop deployment",
    );
    expect(screen.getByTestId("action-restart")).toHaveTextContent(
      "Restart revision 2",
    );
    expect(screen.getByTestId("action-redeploy")).toHaveTextContent(
      "Redeploy revision 2",
    );
    expect(screen.queryByTestId("action-resume")).toBeNull();
  });

  it("shows who stopped a stopped deployment and offers Resume instead of Restart", async () => {
    setup({ initial: stoppedDetail({ revisions: revisionsWithIds() }) });
    expect(await screen.findByTestId("actions-status")).toHaveTextContent(
      "Stopped",
    );
    expect(screen.getByTestId("stopped-by")).toHaveTextContent(
      /^Stopped by Ada Admin /,
    );
    expect(screen.getByTestId("stopped-reason")).toHaveTextContent(
      "Reason: Paused for maintenance",
    );
    expect(screen.getByTestId("action-resume")).toHaveTextContent(
      "Resume deployment",
    );
    expect(screen.queryByTestId("action-restart")).toBeNull();
    expect(screen.queryByTestId("action-redeploy")).toBeNull();
    expect(screen.getByTestId("endpoint-stopped")).toHaveTextContent(
      "Stopped: requests to this URL are refused until it is resumed.",
    );
    expect(screen.getByTestId("operation-stopped-by")).toHaveTextContent(
      /^Stopped by Ada Admin /,
    );
  });

  it("reads Stopped, not Live, for a stopped deployment that keeps its live status", async () => {
    setup({ initial: eeStoppedDetail({ revisions: revisionsWithIds() }) });
    expect(await screen.findByTestId("actions-status")).toHaveTextContent(
      /^Stopped$/,
    );
    expect(screen.getByTestId("stopped-by")).toHaveTextContent(
      /^Stopped by Ada Admin /,
    );
  });

  it("offers Resume and no Restart for a stopped deployment that keeps its live status", async () => {
    setup({ initial: eeStoppedDetail({ revisions: revisionsWithIds() }) });
    expect(
      await screen.findByRole("button", { name: "Resume deployment" }),
    ).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Restart revision 3" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Redeploy revision 3" }),
    ).toBeNull();
  });

  it("offers no Redeploy for a deployment with no live revision", async () => {
    setup({ initial: liveWithIds({ status: "failed", liveRevision: null }) });
    await screen.findByTestId("actions-card");
    expect(screen.queryByRole("button", { name: /^Redeploy/ })).toBeNull();
    expect(screen.queryByTestId("action-redeploy")).toBeNull();
  });

  it("disables Stop on an already stopped deployment and says why", async () => {
    setup({ initial: stoppedDetail({ revisions: revisionsWithIds() }) });
    const stop = await screen.findByTestId("action-stop");
    expect(stop).toBeDisabled();
    expect(screen.getByTestId("stop-disabled-reason")).toHaveTextContent(
      "Already stopped.",
    );
  });

  it("disables Stop and Redeploy while an operation is running", async () => {
    setup({ initial: liveWithIds({ status: "deploying" }) });
    expect(await screen.findByTestId("action-stop")).toBeDisabled();
    expect(screen.getByTestId("stop-disabled-reason")).toHaveTextContent(
      "Wait for the current operation to finish.",
    );
    expect(screen.getByTestId("action-redeploy")).toBeDisabled();
    expect(screen.getByTestId("redeploy-busy-reason")).toHaveTextContent(
      "Wait for the current operation to finish.",
    );
    expect(screen.getByTestId("action-stop")).toHaveAttribute(
      "aria-describedby",
      screen.getByTestId("stop-disabled-reason").id,
    );
  });

  it("says who stopped it without a blank name or time when EE leaves them out", async () => {
    setup({
      initial: stoppedDetail({
        revisions: revisionsWithIds(),
        stopped: { at: null, by: null, reason: null },
      }),
    });
    expect(await screen.findByTestId("stopped-by")).toHaveTextContent(
      /^Stopped$/,
    );
    expect(screen.getByTestId("operation-stopped-by")).toHaveTextContent(
      /^Stopped$/,
    );
    expect(screen.queryByTestId("stopped-reason")).toBeNull();
  });

  it("disables the buttons for a member and explains the role", async () => {
    auth.role = "Member";
    setup();
    expect(await screen.findByTestId("actions-role-note")).toHaveTextContent(
      "Only workspace admins can stop, resume, restart or redeploy.",
    );
    expect(screen.getByTestId("action-stop")).toBeDisabled();
    expect(screen.getByTestId("action-restart")).toBeDisabled();
    expect(screen.getByTestId("action-redeploy")).toBeDisabled();
  });

  it("shows no role note to an admin", async () => {
    setup();
    await screen.findByTestId("actions-card");
    expect(screen.queryByTestId("actions-role-note")).toBeNull();
  });
});

describe("Stop and resume", () => {
  it("stop sends the reason, then re-reads the deployment and shows it stopped", async () => {
    const env = setup({
      stop: () => {
        env.state.detail = stoppedDetail({ revisions: revisionsWithIds() });
        return [200, env.state.detail];
      },
    });
    const dialog = await open("action-stop");
    expect(within(dialog).getByText("Stop greeter?")).toBeVisible();
    expect(
      within(dialog).getByText(
        "Revision 2 of greeter stops serving. Requests to its URL are refused until it is resumed.",
      ),
    ).toBeVisible();
    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "Paused for maintenance",
    );
    const getsBefore = env.calls.get;
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    const [post] = env.posts();
    expect(post.path).toBe("stop");
    expect(post.body).toEqual({ reason: "Paused for maintenance" });
    expect(post.key).toBeTruthy();
    await waitFor(() => expect(env.calls.get).toBeGreaterThan(getsBefore));
    expect(await screen.findByText("Stopped greeter")).toBeVisible();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await screen.findByTestId("actions-status")).toHaveTextContent(
      "Stopped",
    );
    expect(screen.getByTestId("endpoint-stopped")).toBeVisible();
    expect(screen.getByTestId("stopped-by")).toHaveTextContent(
      "Stopped by Ada Admin",
    );
    expect(screen.getByTestId("operation-stopped-by")).toHaveTextContent(
      /^Stopped by Ada Admin 5 min ago$/,
    );
    expect(screen.getByTestId("operation-stopped-reason")).toHaveTextContent(
      "Reason: Paused for maintenance",
    );
  });

  it("stop with no reason sends an empty body", async () => {
    const env = setup({
      stop: () => {
        env.state.detail = stoppedDetail({ revisions: revisionsWithIds() });
        return [200, env.state.detail];
      },
    });
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].body).toEqual({});
  });

  it("cancel closes the dialog without calling EE", async () => {
    const env = setup();
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Cancel" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(env.posts()).toHaveLength(0);
  });

  it("resume sends the reason, re-reads, and shows the deployment live again", async () => {
    const env = setup({
      initial: stoppedDetail({ revisions: revisionsWithIds() }),
      resume: () => {
        env.state.detail = liveWithIds();
        return [200, env.state.detail];
      },
    });
    const dialog = await open("action-resume");
    expect(within(dialog).getByText("Resume greeter?")).toBeVisible();
    expect(
      within(dialog).getByText("greeter starts serving again."),
    ).toBeVisible();
    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "Back to normal",
    );
    const getsBefore = env.calls.get;
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Resume deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].path).toBe("resume");
    expect(env.posts()[0].body).toEqual({ reason: "Back to normal" });
    await waitFor(() => expect(env.calls.get).toBeGreaterThan(getsBefore));
    expect(await screen.findByText("Resuming greeter")).toBeVisible();
    await waitFor(() =>
      expect(screen.getByTestId("actions-status")).toHaveTextContent("Live"),
    );
    expect(screen.queryByTestId("endpoint-stopped")).toBeNull();
    expect(screen.queryByTestId("action-resume")).toBeNull();
  });
});

describe("Restart and redeploy", () => {
  it("restart sends the live revision as expectedRevision and re-reads", async () => {
    const env = setup({ restart: () => [200, { restarted: true }] });
    const dialog = await open("action-restart");
    expect(within(dialog).getByText("Restart revision 2?")).toBeVisible();
    expect(
      within(dialog).getByText(
        "Revision 2 restarts with the same bundle and settings.",
      ),
    ).toBeVisible();
    expect(within(dialog).queryByLabelText("Reason (optional)")).toBeNull();
    const getsBefore = env.calls.get;
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Restart revision 2" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].path).toBe("restart");
    expect(env.posts()[0].body).toEqual({ expectedRevision: 2 });
    expect(env.posts()[0].key).toBeTruthy();
    await waitFor(() => expect(env.calls.get).toBeGreaterThan(getsBefore));
    expect(await screen.findByText("Restarting revision 2")).toBeVisible();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  // Redeploy's revisionId is the live revision number, not a string id.
  it("redeploy sends the live revision number as revisionId and expectedRevision, then shows the refetched status", async () => {
    const env = setup({
      redeploy: () => {
        env.state.detail = liveWithIds({ status: "deploying" });
        return [200, { accepted: true }];
      },
    });
    const dialog = await open("action-redeploy");
    expect(within(dialog).getByText("Redeploy revision 2?")).toBeVisible();
    expect(
      within(dialog).getByText(
        "Revision 2 is built and deployed again from the same bundle and settings.",
      ),
    ).toBeVisible();
    expect(within(dialog).queryByLabelText("Reason (optional)")).toBeNull();
    const getsBefore = env.calls.get;
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Redeploy revision 2" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].path).toBe("redeploy");
    expect(env.posts()[0].body).toEqual({
      revisionId: 2,
      expectedRevision: 2,
    });
    await waitFor(() => expect(env.calls.get).toBeGreaterThan(getsBefore));
    expect(await screen.findByText("Redeploying revision 2")).toBeVisible();
    await waitFor(() =>
      expect(screen.getByTestId("actions-status")).toHaveTextContent(
        "Deploying",
      ),
    );
  });

  // The "no revision id" disabled path is gone: a revision is addressed by its number.
  it("redeploy is offered enabled when the revisions carry no string id, and sends the number", async () => {
    const env = setup({
      initial: detailView(),
      redeploy: () => [200, { accepted: true }],
    });
    const dialog = await open("action-redeploy");
    expect(within(dialog).queryByTestId("redeploy-disabled-reason")).toBeNull();
    expect(
      within(dialog).queryByText("Refresh the page to redeploy this revision."),
    ).toBeNull();
    const confirm = within(dialog).getByRole("button", {
      name: "Redeploy revision 2",
    });
    expect(confirm).toBeEnabled();
    await userEvent.click(confirm);
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].body).toEqual({ revisionId: 2, expectedRevision: 2 });
  });
});

describe("Action errors", () => {
  it("shows EE's refusal through the shared mapping, with no Try again for a refusal", async () => {
    const [status, body] = eeError(
      422,
      "deployment_not_stoppable",
      "greeter has no running revision to stop.",
    );
    const expected = mapped(status, body);
    setup({ stop: () => [status, body] });
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    const error = await within(dialog).findByTestId("action-error");
    expect(error).toHaveTextContent(expected.message);
    if (expected.title) {
      expect(within(error).getByText(expected.title)).toBeVisible();
    }
    expect(
      within(error).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
    expect(within(error).queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.getByRole("dialog")).toBeVisible();
  });

  it("shows the mapped title and message for an EE role refusal", async () => {
    const [status, body] = eeError(403, "role_forbidden", "Forbidden.");
    const expected = mapped(status, body);
    expect(expected.title).toBeTruthy();
    setup({ stop: () => [status, body] });
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    const error = await within(dialog).findByTestId("action-error");
    expect(within(error).getByText(expected.title)).toBeVisible();
    expect(error).toHaveTextContent(expected.message);
    expect(
      within(error).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
  });

  it("offers Try again when EE could not answer", async () => {
    setup({ stop: () => eeError(503, "unavailable", "Try later.") });
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    const error = await within(dialog).findByTestId("action-error");
    expect(
      within(error).getByRole("button", { name: "Try again" }),
    ).toBeVisible();
  });

  it("does not retry by itself after a failure", async () => {
    const env = setup({
      stop: () => eeError(500, "internal", "Something broke."),
    });
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await within(dialog).findByTestId("action-error");
    await new Promise((r) => setTimeout(r, 200));
    expect(env.posts()).toHaveLength(1);
  });

  it.each([
    ["restart", "action-restart"],
    ["redeploy", "action-redeploy"],
  ])(
    "a 409 on %s says the deployment changed and Refresh re-reads it",
    async (kind, trigger) => {
      const env = setup({
        [kind]: () =>
          eeError(409, "revision_conflict", "Revision 3 is live, not 2."),
      });
      const dialog = await open(trigger);
      await userEvent.click(
        within(dialog).getByRole("button", {
          name: new RegExp(
            `^${kind === "restart" ? "Restart" : "Redeploy"} revision 2$`,
          ),
        }),
      );
      const error = await within(dialog).findByTestId("action-error");
      expect(error).toHaveTextContent(CONFLICT);
      expect(
        within(error).queryByRole("button", { name: "Try again" }),
      ).toBeNull();
      const getsBefore = env.calls.get;
      await userEvent.click(
        within(error).getByRole("button", { name: "Refresh" }),
      );
      await waitFor(() => expect(env.calls.get).toBeGreaterThan(getsBefore));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(env.posts()).toHaveLength(1);
    },
  );

  it("a 409 on stop is shown as the refusal, not as the changed-deployment copy", async () => {
    setup({
      stop: () =>
        eeError(409, "already_stopped", "greeter is already stopped."),
    });
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    const error = await within(dialog).findByTestId("action-error");
    expect(error).not.toHaveTextContent(CONFLICT);
    expect(
      within(error).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
    expect(within(error).queryByRole("button", { name: "Refresh" })).toBeNull();
  });
});

describe("Reason field", () => {
  it("caps the reason at 500 characters and counts them", async () => {
    const env = setup({
      stop: () => {
        env.state.detail = stoppedDetail({ revisions: revisionsWithIds() });
        return [200, env.state.detail];
      },
    });
    const dialog = await open("action-stop");
    const field = within(dialog).getByLabelText("Reason (optional)");
    expect(within(dialog).getByTestId("reason-counter")).toHaveTextContent(
      "0/500",
    );
    await userEvent.click(field);
    await userEvent.paste("x".repeat(510));
    expect(within(dialog).getByTestId("reason-counter")).toHaveTextContent(
      "500/500",
    );
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].body.reason).toHaveLength(500);
  });

  it("omits a reason that is only spaces", async () => {
    const env = setup({
      stop: () => {
        env.state.detail = stoppedDetail({ revisions: revisionsWithIds() });
        return [200, env.state.detail];
      },
    });
    const dialog = await open("action-stop");
    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "   ",
    );
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].body).toEqual({});
  });
});

describe("Idempotency-Key", () => {
  it("Try again re-sends the same key and the same body; a new click gets a new key", async () => {
    let attempts = 0;
    const env = setup({
      stop: () => {
        attempts += 1;
        return attempts < 3
          ? eeError(500, "internal", "Something broke.")
          : [200, stoppedDetail({ revisions: revisionsWithIds() })];
      },
    });
    let dialog = await open("action-stop");
    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "why",
    );
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await within(dialog).findByTestId("action-error");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Try again" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(2));
    const [first, second] = env.posts();
    expect(second.key).toBe(first.key);
    expect(second.body).toEqual(first.body);
    expect(second.body).toEqual({ reason: "why" });
    // The second attempt failed too (attempts === 2): the error is still up.
    await within(dialog).findByTestId("action-error");

    // A fresh click: close, reopen, send again.
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Cancel" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(3));
    expect(env.posts()[2].key).toBeTruthy();
    expect(env.posts()[2].key).not.toBe(first.key);
  });

  it("a second click on the confirm button in the same dialog sends a new key", async () => {
    const env = setup({
      stop: () => eeError(500, "internal", "Something broke."),
    });
    const dialog = await open("action-stop");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await within(dialog).findByTestId("action-error");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(2));
    const [first, second] = env.posts();
    expect(second.key).toBeTruthy();
    expect(second.key).not.toBe(first.key);
  });

  it("editing the reason after a failure clears the error, and the next send is a new click", async () => {
    const env = setup({
      stop: () => eeError(500, "internal", "Something broke."),
    });
    const dialog = await open("action-stop");
    const field = within(dialog).getByLabelText("Reason (optional)");
    await userEvent.type(field, "a");
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await within(dialog).findByTestId("action-error");
    await userEvent.type(field, "b");
    expect(within(dialog).queryByTestId("action-error")).toBeNull();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Stop deployment" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(2));
    const [first, second] = env.posts();
    expect(second.body).toEqual({ reason: "ab" });
    expect(second.key).not.toBe(first.key);
  });
});

describe("Request bodies", () => {
  it("never carry an actor, by or owner key", async () => {
    const env = setup({
      stop: () => [200, stoppedDetail({ revisions: revisionsWithIds() })],
      restart: () => [200, {}],
      redeploy: () => [200, {}],
    });
    for (const [trigger, button] of [
      ["action-restart", "Restart revision 2"],
      ["action-redeploy", "Redeploy revision 2"],
      ["action-stop", "Stop deployment"],
    ]) {
      const before = env.posts().length;
      const dialog = await open(trigger);
      await userEvent.click(
        within(dialog).getByRole("button", { name: button }),
      );
      await waitFor(() => expect(env.posts().length).toBe(before + 1));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    }
    expect(env.posts()).toHaveLength(3);
    for (const { body, init } of env.posts()) {
      for (const k of ["by", "actor", "owner"]) {
        expect(body ?? {}).not.toHaveProperty(k);
      }
      expect(String(init.body)).not.toMatch(/"(by|actor|owner)"/);
    }
  });
});
