import React from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../../../DeploymentDetailPage";
import {
  ID,
  detailView,
  realApi,
  renderDeployments,
  revisionView,
} from "../../../__tests__/helpers";
import { session, workspace } from "../../../__tests__/session-mock";
import { deploymentKeys } from "../../../api/queries";
import { secondCopyProblem, switchoverOf } from "../../../lib/switchover";
import { CONFLICT_COPY } from "../actionCopy";
import { actionRouter, eeError, headerOf } from "./actionFixtures";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

const GAP = "The agent gives no answers while revision";

/** What the server answers for an agent with a public address and one copy. */
const offered = (overrides = {}) =>
  detailView({
    url: "https://greeter--0123456789abcdef.agents.example.com",
    urlReach: "network",
    urlNote: null,
    revisions: [revisionView(2, { status: "live" }), revisionView(1)],
    scale: { min: 0, max: 2, generation: 1 },
    rollbackContinuity: "brief_interruption",
    keepTrafficOffer: true,
    ...overrides,
  });

/** Open the page's question; `answers` are the replies to what it sends. */
async function open(kind, deployment, answers = []) {
  const sent = [];
  const answer = (body, init) => {
    sent.push({ body, key: headerOf(init, "Idempotency-Key") });
    const next = answers[Math.min(sent.length, answers.length) - 1];
    if (next === "lost") throw new TypeError("Failed to fetch");
    return next ?? [202, { deployment }];
  };
  const { api } = realApi(
    actionRouter({
      get: () => [200, { deployment }],
      rollback: answer,
      redeploy: answer,
    }),
  );
  const { queryClient } = renderDeployments(<DeploymentDetailPage />, {
    api,
    route: `/dashboard/deployments/${ID}`,
  });
  await userEvent.click(await screen.findByTestId(`deployment-${kind}-btn`));
  const box = within(await screen.findByRole("dialog"));
  return {
    api,
    box,
    queryClient,
    sent,
    note: () => box.getByTestId("switchover-note"),
    choice: () => box.queryByRole("checkbox"),
    confirm: () => userEvent.click(box.getByTestId(`confirm-${kind}`)),
  };
}

describe("Keep answering calls during a switch", () => {
  it.each([
    [
      "rollback",
      "Revision 2 keeps answering new calls until revision 1 is ready.",
      { expectedRevision: 2 },
    ],
    [
      "redeploy",
      "New calls keep getting answers while it starts.",
      { revisionId: 2, expectedRevision: 2 },
    ],
  ])(
    "%s offers it switched on, and sends it",
    async (kind, sentence, plain) => {
      const q = await open(kind, offered());
      expect(q.choice()).toBeChecked();
      expect(q.choice()).toHaveAccessibleName(
        "Keep answering calls during the switch",
      );
      expect(q.choice()).toHaveAccessibleDescription(
        /second copy of the agent starts first.*It can stay on for some time after the switch/,
      );
      expect(q.note()).toHaveTextContent(sentence);

      await q.confirm();
      await waitFor(() => expect(q.sent).toHaveLength(1));
      expect(q.sent[0].body).toEqual({ ...plain, keepTraffic: true });
    },
  );

  it.each([
    ["rollback", 1, { expectedRevision: 2 }],
    ["redeploy", 2, { revisionId: 2, expectedRevision: 2 }],
  ])(
    "%s without it says that nobody gets an answer, and does not ask for it",
    async (kind, revision, plain) => {
      const q = await open(kind, offered());
      await userEvent.click(q.choice());
      expect(q.choice()).not.toBeChecked();
      expect(q.note()).toHaveTextContent(`${GAP} ${revision} starts`);

      await q.confirm();
      await waitFor(() => expect(q.sent).toHaveLength(1));
      expect(q.sent[0].body).toEqual(plain);
    },
  );

  it("an agent limited to one copy: the second one stops after the switch", async () => {
    const q = await open(
      "rollback",
      offered({ scale: { min: 1, max: 1, generation: 1 } }),
    );
    expect(q.choice()).toHaveAccessibleDescription(
      /It stops right after the switch\./,
    );
  });

  it.each([
    [
      "only the server itself can reach the agent, whatever is offered",
      { url: "http://127.0.0.1:55408", urlReach: "deployment-host" },
    ],
    [
      "only the server itself can reach the agent and two copies run",
      {
        url: "http://127.0.0.1:55408",
        urlReach: "deployment-host",
        rollbackContinuity: "continuous",
        keepTrafficOffer: false,
      },
    ],
    ["the server does not offer it", { keepTrafficOffer: false }],
    [
      "an older server says nothing about it",
      { rollbackContinuity: undefined, keepTrafficOffer: undefined },
    ],
  ])("is not offered when %s", async (_, facts) => {
    const q = await open("rollback", offered(facts));
    expect(q.choice()).toBeNull();
    expect(q.note()).toHaveTextContent(`${GAP} 1 starts`);

    await q.confirm();
    await waitFor(() => expect(q.sent).toHaveLength(1));
    expect(q.sent[0].body).toEqual({ expectedRevision: 2 });
  });

  it("two running copies: says that calls are answered, with nothing to choose", async () => {
    const q = await open(
      "rollback",
      offered({ rollbackContinuity: "continuous", keepTrafficOffer: false }),
    );
    expect(q.choice()).toBeNull();
    expect(q.note()).toHaveTextContent(
      "New calls keep getting answers: more than one copy is running",
    );
  });

  it("a second copy that cannot start: says that nothing changed, and goes on without it", async () => {
    const deployment = offered();
    const q = await open("rollback", deployment, [
      eeError(409, "limit_reached", "A second replica could not be started."),
      [202, { deployment }],
    ]);
    await q.confirm();
    const error = await q.box.findByTestId("action-error");
    expect(error).toHaveTextContent(
      "A second copy of the agent could not be started, so nothing was changed.",
    );
    expect(error).not.toHaveTextContent(CONFLICT_COPY);
    expect(within(error).queryByRole("button")).toBeNull();

    await userEvent.click(q.choice());
    expect(q.box.queryByTestId("action-error")).toBeNull();
    await q.confirm();
    await waitFor(() => expect(q.sent).toHaveLength(2));
    expect(q.sent[1].body).toEqual({ expectedRevision: 2 });
    expect(q.sent[1].key).not.toBe(q.sent[0].key);
  });

  it("someone else changed the deployment: says so, as without a second copy", async () => {
    const q = await open("rollback", offered(), [
      eeError(409, "revision_conflict", "Revision 3 is live."),
    ]);
    await q.confirm();
    expect(await q.box.findByTestId("action-error")).toHaveTextContent(
      CONFLICT_COPY,
    );
  });

  it("a lost answer is not sent again by itself, because the switch may be under way", async () => {
    const q = await open("rollback", offered(), ["lost"]);
    await q.confirm();
    const error = await q.box.findByTestId("action-error");
    expect(error).toHaveTextContent("the switch may be under way");
    expect(
      within(error).getByRole("button", { name: "Refresh" }),
    ).toBeVisible();
    expect(q.sent).toHaveLength(1);
  });

  it("while the second copy starts, the button says so and the question stays as it was sent", async () => {
    const q = await open("rollback", offered());
    q.api.rollback = vi.fn(() => new Promise(() => {}));
    await q.confirm();
    expect(q.box.getByTestId("confirm-rollback")).toHaveTextContent(
      "Starting a second copy…",
    );

    // The page keeps reading: the server now counts two copies.
    act(() =>
      q.queryClient.setQueryData(
        deploymentKeys.one(workspace.currentWorkspaceId ?? "none", ID),
        offered({ rollbackContinuity: "continuous", keepTrafficOffer: false }),
      ),
    );
    expect(q.choice()).toBeChecked();
    expect(q.choice()).toBeDisabled();
    expect(q.note()).toHaveTextContent(
      "Revision 2 keeps answering new calls until revision 1 is ready.",
    );
  });
});

describe("What a refused or unknown second copy means", () => {
  it.each([
    ["limit_reached", 409],
    ["validation", 400],
    ["internal", 500],
  ])("%s: nothing was changed", (code, status) => {
    expect(secondCopyProblem({ code, status })).toEqual({
      refresh: false,
      message: expect.stringContaining("nothing was changed"),
    });
  });

  it("another change running: look first", () => {
    expect(
      secondCopyProblem({ code: "deployment_busy", status: 409 }),
    ).toMatchObject({ refresh: true });
  });

  it("other refusals keep their own words", () => {
    expect(secondCopyProblem(null)).toBeNull();
    expect(
      secondCopyProblem({ code: "revision_conflict", status: 409 }),
    ).toBeNull();
    expect(secondCopyProblem({ code: "forbidden", status: 403 })).toBeNull();
  });

  it("no deployment yet promises nothing", () => {
    expect(switchoverOf(undefined)).toBe("gap");
  });
});
