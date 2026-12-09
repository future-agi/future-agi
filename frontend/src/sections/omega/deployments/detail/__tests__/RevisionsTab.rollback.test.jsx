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

import { resetAccessTokensForTests } from "../../lib/accessTokens";
import {
  ID,
  detailView,
  realApi,
  renderDeployments,
} from "../../__tests__/helpers";
import { session, workspace } from "../../__tests__/session-mock";
import {
  actionRouter,
  eeError,
  headerOf,
} from "../actions/__tests__/actionFixtures";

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
  "../../DeploymentDetailPage"
);

const route = `/dashboard/deployments/${ID}/revisions`;
const CONFLICT = "This deployment changed; refresh and try again";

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

/** The Revisions tab over the real client and a tiny EE (live revision 2). */
function setup(handlers = {}) {
  const calls = { get: 0 };
  const router = actionRouter({
    get: () => {
      calls.get += 1;
      return [200, detailView()];
    },
    ...handlers,
  });
  const { api, fetchImpl } = realApi((r, init) => router(r, init));
  const view = renderDeployments(<DeploymentDetailPage />, { api, route });
  const posts = () =>
    fetchImpl.mock.calls
      .filter(([, init]) => (init?.method || "GET") === "POST")
      .map(([url, init]) => ({
        url: String(url),
        body: init.body ? JSON.parse(init.body) : undefined,
        key: headerOf(init, "Idempotency-Key"),
      }));
  return { calls, posts, ...view };
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  auth.role = "Owner";
  resetAccessTokensForTests();
});

const openRollback = async () => {
  const rows = await screen.findAllByTestId("revision-row");
  await userEvent.click(within(rows[1]).getByTestId("rollback"));
  return screen.findByRole("dialog");
};

const confirm = (dialog) =>
  userEvent.click(
    within(dialog).getByRole("button", { name: "Roll back to revision 1" }),
  );

describe("Rollback dialog request", () => {
  it("sends only the live revision as expectedRevision when no reason is given", async () => {
    const env = setup({ rollback: () => [200, detailView()] });
    const dialog = await openRollback();
    await confirm(dialog);
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    const [post] = env.posts();
    expect(
      post.url.endsWith(`/workspace/deployments/${ID}/revisions/1/rollback`),
    ).toBe(true);
    expect(post.body).toEqual({ expectedRevision: 2 });
    expect(post.key).toMatch(/^fa-dep-rollback-/);
  });

  it("offers an optional reason and sends it with expectedRevision", async () => {
    const env = setup({ rollback: () => [200, detailView()] });
    const dialog = await openRollback();
    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "  Bad release  ",
    );
    await confirm(dialog);
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].body).toEqual({
      expectedRevision: 2,
      reason: "Bad release",
    });
  });

  it("omits a reason that is only spaces", async () => {
    const env = setup({ rollback: () => [200, detailView()] });
    const dialog = await openRollback();
    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "   ",
    );
    await confirm(dialog);
    await waitFor(() => expect(env.posts()).toHaveLength(1));
    expect(env.posts()[0].body).toEqual({ expectedRevision: 2 });
  });
});

describe("Rollback dialog errors", () => {
  it("shows EE's refusal through the shared action error, with no Try again", async () => {
    const [status, body] = eeError(
      422,
      "revision_not_servable",
      "Revision 1 cannot be served again.",
    );
    const expected = mapped(status, body);
    setup({ rollback: () => [status, body] });
    const dialog = await openRollback();
    await confirm(dialog);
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

  it("offers Try again when EE could not answer, and re-sends the same key and body", async () => {
    // The mutation re-sends once by itself with the same key (the first two
    // answers); Try again is the customer's own third send.
    let n = 0;
    const env = setup({
      rollback: () => {
        n += 1;
        return n <= 2
          ? eeError(503, "unavailable", "Try later.")
          : [200, detailView()];
      },
    });
    const dialog = await openRollback();
    await userEvent.type(
      within(dialog).getByLabelText("Reason (optional)"),
      "Bad release",
    );
    await confirm(dialog);
    const error = await within(dialog).findByTestId("action-error");
    await userEvent.click(
      within(error).getByRole("button", { name: "Try again" }),
    );
    await waitFor(() => expect(env.posts()).toHaveLength(3));
    const [first, , third] = env.posts();
    expect(third.key).toBe(first.key);
    expect(third.body).toEqual(first.body);
    expect(third.body).toEqual({ expectedRevision: 2, reason: "Bad release" });
  });

  it("editing the reason after a failure clears the error, and the next confirm sends a new key with the new body", async () => {
    // The mutation re-sends once by itself with the same key (the first two
    // answers); the customer's confirm after editing is the third send.
    let n = 0;
    const env = setup({
      rollback: () => {
        n += 1;
        return n <= 2
          ? eeError(503, "unavailable", "Try later.")
          : [200, detailView()];
      },
    });
    const dialog = await openRollback();
    const reason = within(dialog).getByLabelText("Reason (optional)");
    await userEvent.type(reason, "Bad release");
    await confirm(dialog);
    const error = await within(dialog).findByTestId("action-error");
    expect(
      within(error).getByRole("button", { name: "Try again" }),
    ).toBeVisible();
    await userEvent.type(reason, " again");
    expect(within(dialog).queryByTestId("action-error")).toBeNull();
    expect(
      within(dialog).queryByRole("button", { name: "Try again" }),
    ).toBeNull();
    await confirm(dialog);
    await waitFor(() => expect(env.posts()).toHaveLength(3));
    const [first, , third] = env.posts();
    expect(third.key).toMatch(/^fa-dep-rollback-/);
    expect(third.key).not.toBe(first.key);
    expect(first.body).toEqual({ expectedRevision: 2, reason: "Bad release" });
    expect(third.body).toEqual({
      expectedRevision: 2,
      reason: "Bad release again",
    });
  });

  it("a 409 says the deployment changed and Refresh re-reads it", async () => {
    const env = setup({
      rollback: () =>
        eeError(409, "revision_conflict", "Revision 3 is live, not 2."),
    });
    const dialog = await openRollback();
    await confirm(dialog);
    const error = await within(dialog).findByTestId("action-error");
    expect(error).toHaveTextContent(CONFLICT);
    expect(error).not.toHaveTextContent("Revision 3 is live, not 2.");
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
  });
});
