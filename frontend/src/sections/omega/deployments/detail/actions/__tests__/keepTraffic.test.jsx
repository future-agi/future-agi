import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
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
import { createAssertionMinter } from "../../../../shared/sessionAssertion";
import { deploymentKeys } from "../../../api/queries";
import { secondCopyProblem, switchoverOf } from "../../../lib/switchover";
import ActionError from "../ActionError";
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
// The release says that a switch never leaves a caller without an answer.
const release = vi.hoisted(() => ({ noDowntime: false }));
vi.mock("src/sections/omega/shell/useOmegaPart", () => ({
  useOmegaPart: (part) => part === "deploy_no_downtime" && release.noDowntime,
}));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  release.noDowntime = false;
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

/**
 * Open the page's question; `answers` are the replies to what it sends.
 * `exchange.fails` is what the sign-in step before each request fails with.
 */
async function open(kind, deployment, answers = []) {
  const sent = [];
  const exchange = { fails: null };
  let current = deployment;
  const answer = (body, init) => {
    sent.push({ body, key: headerOf(init, "Idempotency-Key") });
    const next = answers[Math.min(sent.length, answers.length) - 1];
    if (next === "lost") throw new TypeError("Failed to fetch");
    return next ?? [202, { deployment }];
  };
  const { api } = realApi(
    actionRouter({
      get: () => [200, { deployment: current }],
      rollback: answer,
      redeploy: answer,
    }),
    {
      mintAssertion: createAssertionMinter({
        post: async () => {
          if (exchange.fails) throw exchange.fails;
          return {
            data: {
              tokenType: "Bearer",
              accessToken: "omega_delegate_test",
              expiresIn: 45,
            },
          };
        },
      }),
    },
  );
  const { queryClient } = renderDeployments(<DeploymentDetailPage />, {
    api,
    route: `/dashboard/deployments/${ID}`,
  });
  await userEvent.click(await screen.findByTestId(`deployment-${kind}-btn`));
  const box = within(await screen.findByRole("dialog"));
  const choice = () => box.queryByRole("checkbox");
  return {
    api,
    box,
    exchange,
    sent,
    note: () => box.getByTestId("switchover-note"),
    choice,
    toggle: () => userEvent.click(choice()),
    confirm: () => userEvent.click(box.getByTestId(`confirm-${kind}`)),
    /** The page reads everything again. */
    read: () => act(() => queryClient.invalidateQueries()),
    /** The deployment changes on the server and the page reads it. */
    change: (next) => {
      current = next;
      act(() =>
        queryClient.setQueryData(
          deploymentKeys.one(workspace.currentWorkspaceId ?? "none", ID),
          next,
        ),
      );
    },
  };
}

describe("Keep answering calls during a switch", () => {
  // The second copy has its own data: an agent that saves its own must not get
  // one because somebody only confirmed the question.
  it.each([
    ["rollback", 1, { expectedRevision: 2 }],
    ["redeploy", 2, { revisionId: 2, expectedRevision: 2 }],
  ])(
    "%s offers it switched off: only confirming asks for no second copy",
    async (kind, revision, plain) => {
      const q = await open(kind, offered());
      expect(q.choice()).not.toBeChecked();
      expect(q.choice()).toBeEnabled();
      expect(q.note()).toHaveTextContent(`${GAP} ${revision} starts`);

      await q.confirm();
      await waitFor(() => expect(q.sent).toHaveLength(1));
      expect(q.sent[0].body).toEqual(plain);
    },
  );

  it.each(["rollback", "redeploy"])(
    "%s says what a second copy means before a person switches it on",
    async (kind) => {
      const q = await open(kind, offered());
      expect(q.choice()).toHaveAccessibleName(
        "Keep answering new conversations and runs",
      );
      const says = (text) =>
        expect(q.choice()).toHaveAccessibleDescription(
          expect.stringContaining(text),
        );
      says(
        "It has its own data: it does not know what the agent saved on its disk, and what it saves is not seen by the first copy.",
      );
      says("Leave this off if the agent keeps files or notes of its own.");
      says("It counts as usage while it runs");
      says("it can stay on for some time after the switch");
      says(
        "Messages in conversations that are already open can fail for a short time.",
      );
      says(
        "Calls of LangGraph clients, A2A, MCP and your own routes, and calls to the agent's store, wait while the first copy is replaced, and fail after 30 seconds.",
      );
    },
  );

  it.each([
    [
      "rollback",
      "Revision 2 keeps answering new conversations and runs until revision 1 is ready.",
      { expectedRevision: 2 },
    ],
    [
      "redeploy",
      "New conversations and runs keep getting answers while it starts.",
      { revisionId: 2, expectedRevision: 2 },
    ],
  ])(
    "%s asks for it once a person switches it on",
    async (kind, sentence, plain) => {
      const q = await open(kind, offered());
      await q.toggle();
      expect(q.choice()).toBeChecked();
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
    "%s with it switched on and off again asks for no second copy",
    async (kind, revision, plain) => {
      const q = await open(kind, offered());
      await q.toggle();
      await q.toggle();
      expect(q.choice()).not.toBeChecked();
      expect(q.note()).toHaveTextContent(`${GAP} ${revision} starts`);

      await q.confirm();
      await waitFor(() => expect(q.sent).toHaveLength(1));
      expect(q.sent[0].body).toEqual(plain);
    },
  );

  // The second copy is not started again there, so what it accepted during the
  // switch could not be opened afterwards.
  it.each([
    ["rollback", 1, { expectedRevision: 2 }],
    ["redeploy", 2, { revisionId: 2, expectedRevision: 2 }],
  ])(
    "%s of an agent limited to one copy: not offered and not asked for, although the server could",
    async (kind, revision, plain) => {
      const q = await open(
        kind,
        offered({ scale: { min: 1, max: 1, generation: 1 } }),
      );
      expect(q.choice()).toBeNull();
      expect(q.note()).toHaveTextContent(`${GAP} ${revision} starts`);

      await q.confirm();
      await waitFor(() => expect(q.sent).toHaveLength(1));
      expect(q.sent[0].body).toEqual(plain);
    },
  );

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
    ["the number of copies is not known", { scale: undefined }],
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

  it.each([
    [
      "this agent is still interrupted",
      "brief_interruption",
      `${GAP} 1 starts`,
    ],
    ["the server says nothing", undefined, "keeps serving until revision 1"],
  ])(
    "a release without interruptions, and %s",
    async (_, rollbackContinuity, sentence) => {
      release.noDowntime = true;
      const q = await open(
        "rollback",
        offered({
          scale: { min: 1, max: 1, generation: 1 },
          rollbackContinuity,
        }),
      );
      expect(q.note()).toHaveTextContent(sentence);
    },
  );

  it("two running copies: says that calls are answered, with nothing to choose", async () => {
    const q = await open(
      "rollback",
      offered({ rollbackContinuity: "continuous", keepTrafficOffer: false }),
    );
    expect(q.choice()).toBeNull();
    expect(q.note()).toHaveTextContent(
      "New conversations and runs keep getting answers: more than one copy is running",
    );
    expect(q.note()).toHaveTextContent(
      "Calls of LangGraph clients, A2A, MCP and your own routes wait while the first one is replaced.",
    );
  });

  const PLAIN = {
    rollback: { expectedRevision: 2 },
    redeploy: { revisionId: 2, expectedRevision: 2 },
  };
  it.each([
    [
      "rollback",
      "limit_reached",
      409,
      "A second replica could not be started.",
    ],
    ["rollback", "internal", 500, "Replica 1 failed to start."],
    [
      "redeploy",
      "limit_reached",
      409,
      "A second replica could not be started.",
    ],
  ])(
    "%s: a second copy that cannot start (%s): says that nothing changed, and goes on without it",
    async (kind, code, status, message) => {
      const deployment = offered();
      const q = await open(kind, deployment, [
        eeError(status, code, message),
        [202, { deployment }],
      ]);
      await q.toggle();
      await q.confirm();
      const error = await q.box.findByTestId("action-error");
      expect(error).toHaveTextContent(
        "A second copy of the agent could not be started, so nothing was changed. Try again later, or switch the choice above off to go on without a second copy.",
      );
      expect(error).not.toHaveTextContent(CONFLICT_COPY);
      expect(within(error).queryByRole("button")).toBeNull();
      expect(q.sent).toHaveLength(1);

      await q.toggle();
      expect(q.box.queryByTestId("action-error")).toBeNull();
      await q.confirm();
      await waitFor(() => expect(q.sent).toHaveLength(2));
      expect(q.sent[1].body).toEqual(PLAIN[kind]);
      expect(q.sent[1].key).not.toBe(q.sent[0].key);
    },
  );

  it.each(["rollback", "redeploy"])(
    "%s: an offer that no longer holds is no failed start, and points at nothing that is gone",
    async (kind) => {
      const q = await open(kind, offered(), [
        eeError(
          400,
          "validation",
          "Traffic cannot be kept flowing: this deployment runs at most one replica. Nothing was changed; send the request without keepTraffic.",
        ),
      ]);
      await q.toggle();
      await q.confirm();
      const error = await q.box.findByTestId("action-error");
      q.change(
        offered({
          name: "greeter-with-one-copy",
          scale: { min: 0, max: 1, generation: 2 },
          keepTrafficOffer: false,
        }),
      );
      await screen.findAllByText("greeter-with-one-copy");
      expect(q.choice()).toBeNull();
      expect(error).toHaveTextContent(
        "This agent cannot run a second copy for the switch any more, so nothing was changed. Refresh to see what it can do now.",
      );
      expect(error).not.toHaveTextContent(/keepTraffic|replica|choice above/);
      await userEvent.click(
        within(error).getByRole("button", { name: "Refresh" }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(q.sent).toHaveLength(1);
    },
  );

  // The choice changes nothing about it: the same refusal comes without one.
  it.each([true, false])(
    "someone else changed the deployment (second copy: %s): says only that",
    async (withSecondCopy) => {
      const q = await open("rollback", offered(), [
        eeError(409, "revision_conflict", "Revision 3 is live."),
      ]);
      if (withSecondCopy) await q.toggle();
      await q.confirm();
      const error = await q.box.findByTestId("action-error");
      expect(q.sent[0].body.keepTraffic).toBe(
        withSecondCopy ? true : undefined,
      );
      expect(
        within(error).getByRole("button", { name: "Refresh" }),
      ).toBeVisible();
      expect(error.textContent).toBe(`${CONFLICT_COPY}Refresh`);
    },
  );

  it.each(["rollback", "redeploy"])(
    "%s: a second copy that starts slowly is no failure, and nothing is sent again",
    async (kind) => {
      const q = await open(kind, offered(), [
        eeError(504, "omega_remote_timeout", "Upstream timed out."),
      ]);
      await q.toggle();
      await q.confirm();
      const answer = await q.box.findByTestId("action-error");
      expect(answer).toHaveTextContent(
        "The second copy needs more time to start. The switch goes on by itself once it runs, and this page can take a minute to show it.",
      );
      expect(answer).toHaveClass("MuiAlert-outlinedInfo");
      expect(answer).not.toHaveTextContent("isn't responding");
      expect(
        within(answer).queryByRole("button", { name: "Try again" }),
      ).toBeNull();
      expect(q.sent).toHaveLength(1);

      await userEvent.click(
        within(answer).getByRole("button", { name: "Refresh" }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(q.sent).toHaveLength(1);
    },
  );

  it("pressed again while the first switch is still starting: says that a change is running, with and without the choice", async () => {
    const busy = eeError(
      409,
      "deployment_busy",
      "A deployment operation is still running.",
    );
    const q = await open("rollback", offered(), [
      eeError(504, "omega_remote_timeout", "Upstream timed out."),
      busy,
      busy,
    ]);
    await q.toggle();
    await q.confirm();
    await q.box.findByText(/needs more time to start/);

    await q.confirm();
    const second = await q.box.findByText(
      /A change to this deployment is still running, so this one was not started/,
    );
    expect(second).not.toHaveTextContent("choice above");
    expect(q.box.getByRole("button", { name: "Refresh" })).toBeVisible();

    await q.toggle();
    await q.confirm();
    await waitFor(() => expect(q.sent).toHaveLength(3));
    const third = await q.box.findByTestId("action-error");
    expect(third).toHaveTextContent("A deployment operation is still running.");
    expect(third).not.toHaveTextContent(CONFLICT_COPY);
    await userEvent.click(
      within(third).getByRole("button", { name: "Refresh" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(q.sent).toHaveLength(3);
  });

  const TIMED_OUT = eeError(504, "omega_remote_timeout", "Upstream timed out.");
  const BUSY = eeError(
    409,
    "deployment_busy",
    "A deployment operation is still running.",
  );
  /** The change that the server shows once it has begun: `seq` 2 was the last. */
  const began = (action, revision, status = "deploying") => ({
    status: status === "deploying" ? "deploying" : "live",
    operation: { seq: 3, action, revision, by: "acc_1", status },
  });

  it.each([
    ["rollback", "rollback", 1, "deploying", "Rolling back to revision 1"],
    ["rollback", "rollback", 1, "live", "Rolled back to revision 1"],
    ["redeploy", "restart", 2, "deploying", "Redeploying revision 2"],
    ["redeploy", "restart", 2, "live", "Revision 2 is redeployed"],
    ["redeploy", "restart", 2, "failed", "Redeploying revision 2 failed"],
  ])(
    "%s: a question without an answer closes when the deployment shows the change (%s %s, %s)",
    async (kind, action, revision, status, news) => {
      const q = await open(kind, offered(), [TIMED_OUT]);
      await q.toggle();
      await q.confirm();
      await q.box.findByText(/needs more time to start/);

      // Read again while the second copy still starts: nothing new to tell.
      q.change(offered({ name: "greeter-waits" }));
      await screen.findAllByText("greeter-waits");
      expect(screen.getByRole("dialog")).toBeVisible();

      q.change(offered(began(action, revision, status)));
      expect(await screen.findByText(news)).toBeInTheDocument();
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(q.sent).toHaveLength(1);
    },
  );

  it.each([
    ["the answer got lost", ["lost"]],
    ["a second press was refused", [TIMED_OUT, BUSY]],
  ])("closes in the same way after %s", async (_, answers) => {
    const q = await open("redeploy", offered(), answers);
    await q.toggle();
    for (let i = 0; i < answers.length; i += 1) {
      await q.confirm();
      await waitFor(() => expect(q.sent).toHaveLength(i + 1));
      await q.box.findByTestId("action-error");
    }
    q.change(offered(began("restart", 2)));
    await screen.findByText("Redeploying revision 2");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("says that the deployment changed when another change began instead", async () => {
    const q = await open("redeploy", offered(), [TIMED_OUT]);
    await q.toggle();
    await q.confirm();
    await q.box.findByText(/needs more time to start/);
    q.change(offered(began("pause", 2, "live")));
    await q.box.findByText(CONFLICT_COPY);
    expect(q.box.queryByText(/needs more time to start/)).toBeNull();
    expect(screen.getByRole("dialog")).toBeVisible();
  });

  it("goes on saying why a refused request was refused while the other change runs", async () => {
    const q = await open("redeploy", offered(), [BUSY]);
    await q.confirm();
    await q.box.findByTestId("action-error");
    q.change(offered({ name: "greeter-busy", ...began("rollback", 1) }));
    await screen.findAllByText("greeter-busy");
    expect(q.box.getByTestId("action-error")).toHaveTextContent(
      "A deployment operation is still running.",
    );
  });

  it("nothing closes or changes before a person has sent something", async () => {
    const q = await open("redeploy", offered());
    q.change(offered({ name: "greeter-new", ...began("restart", 2) }));
    await screen.findAllByText("greeter-new");
    expect(screen.getByRole("dialog")).toBeVisible();
    expect(q.box.queryByTestId("action-error")).toBeNull();
  });

  const ofThree = (live, overrides) =>
    offered({
      liveRevision: live,
      revisions: [3, 2, 1].map((n) =>
        revisionView(n, { status: n === live ? "live" : "superseded" }),
      ),
      ...overrides,
    });
  /** The change that the server shows after another request of anybody. */
  const nextLive = (live, name = "greeter-moved") => ({
    ...ofThree(live, { name }),
    ...began("rollback", live, "live"),
  });

  // Another revision goes live while the question is open: the server would
  // refuse the press, because the question names the revision of before.
  it.each([
    ["rollback", 1, "Roll back to revision 2?"],
    ["redeploy", 2, "Redeploy revision 3?"],
  ])(
    "%s asks about the same revision, and says so when another one went live",
    async (kind, after, title) => {
      const q = await open(kind, ofThree(3));
      expect(q.box.getByRole("heading")).toHaveTextContent(title);
      q.change(nextLive(after));
      expect(await q.box.findByTestId("action-error")).toHaveTextContent(
        CONFLICT_COPY,
      );
      expect(q.box.getByRole("heading")).toHaveTextContent(title);
      expect(q.box.getByTestId(`confirm-${kind}`)).toBeDisabled();
      if (kind === "rollback") {
        expect(screen.getByRole("dialog")).toHaveTextContent(
          "Revision 3 is no longer live.",
        );
        expect(screen.getByRole("dialog")).toHaveTextContent(
          "Changes from live revision 3 to revision 2",
        );
      }
      await userEvent.click(q.box.getByRole("button", { name: "Refresh" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(q.sent).toHaveLength(0);
    },
  );

  it("a roll back question closes when somebody else has done it", async () => {
    const q = await open("rollback", ofThree(3));
    q.change(nextLive(2));
    expect(
      await screen.findByText("Revision 2 is live already"),
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(q.sent).toHaveLength(0);
  });

  // A new decision takes the message away. The change goes on all the same.
  it.each([
    ["the choice of a redeploy", "redeploy", "restart", 2],
    ["the choice of a roll back", "rollback", "rollback", 1],
    ["the reason of a roll back", "rollback", "rollback", 1],
  ])(
    "goes on watching after another decision about %s",
    async (what, kind, action, revision) => {
      const q = await open(kind, offered(), [TIMED_OUT]);
      await q.toggle();
      await q.confirm();
      await q.box.findByText(/needs more time to start/);
      if (what.includes("reason"))
        await userEvent.type(q.box.getByRole("textbox"), "x");
      else await q.toggle();
      expect(q.box.queryByTestId("action-error")).toBeNull();
      q.change(offered(began(action, revision)));
      await screen.findByText(
        kind === "redeploy"
          ? "Redeploying revision 2"
          : "Rolling back to revision 1",
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(q.sent).toHaveLength(1);
    },
  );

  it("still knows the first request when the second one never left", async () => {
    const q = await open("redeploy", offered(), [TIMED_OUT]);
    await q.toggle();
    await q.confirm();
    await q.box.findByText(/needs more time to start/);
    q.exchange.fails = { statusCode: 504 };
    await q.confirm();
    await q.box.findByText(/This request was not sent/);
    q.change(offered(began("restart", 2)));
    await screen.findByText("Redeploying revision 2");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("does not take the change of another revision for its own", async () => {
    const q = await open("rollback", ofThree(3), [TIMED_OUT]);
    await q.toggle();
    await q.confirm();
    await q.box.findByText(/needs more time to start/);
    q.change({ ...ofThree(3), ...began("rollback", 1) });
    await q.box.findByText(CONFLICT_COPY);
    expect(screen.queryByText("Rolling back to revision 2")).toBeNull();
    expect(screen.getByRole("dialog")).toBeVisible();
  });

  it("shows a change that failed as an error", async () => {
    const q = await open("rollback", offered(), [TIMED_OUT]);
    await q.toggle();
    await q.confirm();
    await q.box.findByText(/needs more time to start/);
    q.change(offered(began("rollback", 1, "failed")));
    const news = await screen.findByText("Rolling back to revision 1 failed");
    expect(news.closest(".notistack-MuiContent-error")).not.toBeNull();
  });

  it("no longer says that another change runs once that one has ended", async () => {
    const q = await open("redeploy", offered(), [BUSY]);
    await q.confirm();
    await q.box.findByTestId("action-error");
    q.change(offered(began("pause", 2)));
    expect(q.box.getByTestId("action-error")).toBeVisible();
    q.change(offered(began("pause", 2, "live")));
    await waitFor(() =>
      expect(q.box.queryByTestId("action-error")).toBeNull(),
    );
    expect(q.box.getByTestId("confirm-redeploy")).toBeEnabled();
  });

  it("a lost answer is not sent again by itself, because the switch may be under way", async () => {
    const q = await open("rollback", offered(), ["lost"]);
    await q.toggle();
    await q.confirm();
    const error = await q.box.findByTestId("action-error");
    expect(error).toHaveTextContent("the switch may be under way");
    expect(
      within(error).getByRole("button", { name: "Refresh" }),
    ).toBeVisible();
    expect(q.sent).toHaveLength(1);
  });

  // The sign-in step before the request fails: the server never heard of it.
  it.each([
    ["rollback", "answers 504", { statusCode: 504 }],
    ["rollback", "is cut off", new Error("Network Error")],
    ["redeploy", "answers 504", { statusCode: 504 }],
    ["redeploy", "is cut off", new Error("Network Error")],
  ])(
    "%s when the sign-in step %s: says that nothing was sent, and sends it on Try again",
    async (kind, _, failure) => {
      const q = await open(kind, offered());
      await q.toggle();
      q.exchange.fails = failure;
      await q.confirm();
      const error = await q.box.findByTestId("action-error");
      expect(error).toHaveTextContent(
        "This request was not sent, so it changed nothing.",
      );
      expect(error).toHaveClass("MuiAlert-outlinedError");
      expect(error).not.toHaveTextContent(/goes on by itself|under way/);
      expect(q.sent).toHaveLength(0);

      q.exchange.fails = null;
      await userEvent.click(
        within(error).getByRole("button", { name: "Try again" }),
      );
      await waitFor(() => expect(q.sent).toHaveLength(1));
      expect(q.sent[0].body.keepTraffic).toBe(true);
    },
  );

  // Omega wants a recent check that it's this person: the request did not leave.
  const TOO_OLD = {
    statusCode: 401,
    code: "omega_reauthentication_required",
  };
  const NEEDS = "Future AGI needs a recent check that it's you";
  const confirmIn = (alert) =>
    within(alert).getByRole("button", {
      name: "Confirm it's you",
      // The dialog to confirm with has opened over the question.
      hidden: true,
    });
  const MAY_BE =
    "An earlier request got no answer, so the change may be under way.";

  it.each(["rollback", "redeploy"])(
    "%s that has to wait for a sign-in check: says that nothing was sent, and sends it once",
    async (kind) => {
      const q = await open(kind, offered());
      await q.toggle();
      q.exchange.fails = TOO_OLD;
      await q.confirm();
      const error = await q.box.findByTestId("action-error");
      expect(error).toHaveTextContent(NEEDS);
      expect(error).not.toHaveTextContent(MAY_BE);
      expect(error).not.toHaveTextContent(/goes on by itself|under way/);
      expect(confirmIn(error)).toBeInTheDocument();
      expect(q.sent).toHaveLength(0);

      // Confirmed, here or in another tab: the next key is given out.
      q.exchange.fails = null;
      await q.read();
      fireEvent.click(
        await within(q.box.getByTestId("action-error")).findByRole("button", {
          name: "Try again",
          hidden: true,
        }),
      );
      await waitFor(() => expect(q.sent).toHaveLength(1));
      expect(q.sent[0].body.keepTraffic).toBe(true);
    },
  );

  it.each(["rollback", "redeploy"])(
    "%s that has to wait for it after a lost answer: never says that nothing changed",
    async (kind) => {
      const q = await open(kind, offered(), [TIMED_OUT]);
      await q.toggle();
      await q.confirm();
      await q.box.findByText(/needs more time to start/);
      q.exchange.fails = TOO_OLD;
      await q.confirm();
      await waitFor(() =>
        expect(q.box.getByTestId("action-error")).toHaveTextContent(NEEDS),
      );
      const error = q.box.getByTestId("action-error");
      expect(error).toHaveTextContent(MAY_BE);
      expect(error).not.toHaveTextContent(/changed nothing|not sent/);
      expect(confirmIn(error)).toBeInTheDocument();

      q.exchange.fails = null;
      await q.read();
      const after = within(q.box.getByTestId("action-error"));
      expect(
        await after.findByRole("button", { name: "Refresh", hidden: true }),
      ).toBeInTheDocument();
      expect(
        after.queryByRole("button", { name: "Try again", hidden: true }),
      ).toBeNull();
      expect(q.box.getByTestId("action-error")).toHaveTextContent(MAY_BE);
      expect(q.sent).toHaveLength(1);
    },
  );

  it("a refusal because of another change is an answer: a sign-in check after it warns of nothing", async () => {
    const q = await open("redeploy", offered(), [BUSY]);
    await q.confirm();
    await q.box.findByTestId("action-error");
    q.change(offered(began("pause", 2)));
    q.change(offered(began("pause", 2, "live")));
    await waitFor(() => expect(q.box.queryByTestId("action-error")).toBeNull());
    q.exchange.fails = TOO_OLD;
    await q.confirm();
    const error = await q.box.findByTestId("action-error");
    expect(error).toHaveTextContent(NEEDS);
    expect(error).not.toHaveTextContent(MAY_BE);
  });

  it("while the second copy starts, the button says so and the question stays as it was sent", async () => {
    const q = await open("rollback", offered());
    q.api.rollback = vi.fn(() => new Promise(() => {}));
    await q.toggle();
    await q.confirm();
    expect(q.box.getByTestId("confirm-rollback")).toHaveTextContent(
      "Starting a second copy…",
    );

    // The server now counts two copies. The name shows that the page has drawn
    // that answer; before, the question is the old one in any case.
    q.change(
      offered({
        name: "greeter-with-two-copies",
        rollbackContinuity: "continuous",
        keepTrafficOffer: false,
      }),
    );
    await screen.findAllByText("greeter-with-two-copies");
    expect(q.choice()).toBeChecked();
    expect(q.choice()).toBeDisabled();
    expect(q.note()).toHaveTextContent(
      "Revision 2 keeps answering new conversations and runs until revision 1 is ready.",
    );
  });
});

describe("What a refused or unknown second copy means", () => {
  it.each([
    ["another change runs", { code: "deployment_busy", status: 409 }, false],
    ["it changed", { code: "revision_conflict", status: 409 }, false],
    ["the copy is slow", { code: "omega_remote_timeout", status: 504 }, true],
  ])("no Refresh where nothing would happen: %s", (_, error, copy) => {
    const view = (onRefresh) => (
      <ActionError
        error={error}
        kind="redeploy"
        withSecondCopy={copy}
        onRefresh={onRefresh}
      />
    );
    const { rerender } = render(view());
    expect(screen.getByTestId("action-error")).toBeVisible();
    expect(screen.queryByRole("button")).toBeNull();
    rerender(view(vi.fn()));
    expect(screen.getByRole("button", { name: "Refresh" })).toBeVisible();
  });

  it("points at the choice only while it is on screen", () => {
    const refused = { code: "limit_reached", status: 409 };
    expect(secondCopyProblem(refused, true).message).toContain("choice above");
    expect(secondCopyProblem(refused, false)).toEqual({
      message:
        "A second copy of the agent could not be started, so nothing was changed. Try again later.",
    });
  });

  it.each([
    ["no answer", { code: "network_error", status: null }],
    [
      "a gateway that lost the server",
      { code: "omega_remote_unreachable", status: 502 },
    ],
    ["a 502 from something in between", { code: null, status: 502 }],
    ["a 504 from something in between", { code: null, status: 504 }],
  ])("%s: the switch may be under way", (_, error) => {
    expect(secondCopyProblem(error)).toEqual({
      refresh: true,
      message: expect.stringContaining("the switch may be under way"),
    });
  });

  it.each([
    ["session_exchange_unavailable", 504],
    ["session_exchange_unavailable", 502],
    ["session_exchange_unavailable", null],
    ["session_exchange_throttled", 429],
    ["invalid_session_exchange_response", null],
  ])("sign-in failed (%s, %s): nothing was sent", (code, status) => {
    expect(
      secondCopyProblem({ code, status, message: "In its own words." }),
    ).toEqual({
      retry: true,
      message:
        "This request was not sent, so it changed nothing. In its own words.",
    });
  });

  it("other refusals keep their own words", () => {
    expect(secondCopyProblem(null)).toBeNull();
    for (const [code, status] of [
      ["revision_conflict", 409],
      ["forbidden", 403],
      ["session_ended", 401],
      ["omega_gateway_draining", 503],
      ["omega_issuer_unavailable", 502],
    ])
      expect(secondCopyProblem({ code, status })).toBeNull();
  });

  it("no deployment yet promises nothing", () => {
    expect(switchoverOf(undefined)).toBe("gap");
  });
});
