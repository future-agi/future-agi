// The way from a deployment to the Slack workspace of the team: the card that
// says who is told, and the page that connects one.
import React, { Suspense } from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { matchRoutes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { dashboardRoutes } from "src/routes/sections/dashboard";

import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared/omegaStates";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import {
  ID,
  detailView,
  questionIsRead,
  realApi,
  renderDeployments,
} from "./helpers";
import { session, workspace } from "./session-mock";

const person = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => person,
  useAuthContext: () => person,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ ...workspace, currentWorkspaceDisplayName: "Harbor" }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const PAGE = "/dashboard/settings/integrations/deployment-slack";
const SLACK = "/workspace/notifications/slack";
const TOKEN = "xoxb-made-up-token-1234";
const NONE = { connected: false };
const ACME = { connected: true, teamId: "T1", teamName: "Acme" };
const CHANNELS = [{ id: "C1", name: "ops" }];
const TOO_OLD = () =>
  new OmegaError({
    state: OMEGA_STATE.REAUTH,
    status: 401,
    code: "omega_reauthentication_required",
  });
const refusal = (status, code, detail) => [
  status,
  { error: { code, message: "words of the server", detail } },
];

beforeEach(() => {
  person.role = "Owner";
  window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: "1" };
});
afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  vi.useRealTimers();
});

/** The page at its address; `answers` by method, each `[status, body]`. */
async function openPage(answers = {}, search = "") {
  const calls = [];
  // What the sign-in step before each request fails with.
  const exchange = { fails: null };
  const all = {
    GET: () => [200, NONE],
    channels: () => [200, { channels: CHANNELS }],
    ...answers,
  };
  const { api } = realApi(
    async (path, init) => {
      calls.push({ method: init.method, path, body: init.body });
      return path === `${SLACK}/channels` ? all.channels() : all[init.method]();
    },
    {
      mintAssertion: async () => {
        if (exchange.fails) throw exchange.fails;
        return { token: "t" };
      },
    },
  );
  const { route } = matchRoutes(dashboardRoutes({}, null, {}), PAGE).at(-1);
  expect(route.path).toBe("integrations/deployment-slack");
  renderDeployments(<Suspense>{route.element.props.children}</Suspense>, {
    api,
    route: `/dashboard/deployments${search}`,
  });
  return {
    calls,
    exchange,
    sent: (method) => calls.filter((call) => call.method === method),
  };
}
const paste = async (value) => {
  await userEvent.type(await screen.findByTestId("slack-token"), value);
  await userEvent.click(screen.getByTestId("slack-save"));
};

describe("The page that connects Slack for deployment messages", () => {
  it("connects a workspace with the token of a bot and shows its channels", async () => {
    let answer;
    const { sent } = await openPage({
      PUT: () =>
        new Promise((resolve) => {
          answer = () => resolve([200, ACME]);
        }),
    });
    expect(await screen.findByTestId("slack-state")).toHaveTextContent(
      "No Slack workspace is connected.",
    );
    expect(screen.getByTestId("slack-connection")).toHaveTextContent("Harbor");

    await paste(` ${TOKEN} `);
    // Gone from the page while the request is still on its way.
    expect(screen.getByTestId("slack-token")).toHaveValue("");
    await waitFor(() => expect(answer).toBeDefined());
    await act(async () => answer());

    expect(await screen.findByText("Connected to Acme.")).toBeInTheDocument();
    expect(await screen.findByText(/The app is in #ops\./)).toBeInTheDocument();
    expect(JSON.parse(sent("PUT")[0].body)).toEqual({ botToken: TOKEN });
    expect(sent("PUT")).toHaveLength(1);
    expect(document.body.innerHTML).not.toContain(TOKEN);
  });

  it("keeps the token out of session recordings and password managers", async () => {
    await openPage();
    const field = await screen.findByTestId("slack-token");
    expect(field).toHaveAttribute("type", "password");
    expect(field.closest("[data-sentry-block]")).not.toBeNull();
    expect(field).toHaveAttribute("autocomplete", "new-password");
    expect(field).toHaveAttribute("data-1p-ignore", "true");
    expect(field).toHaveAttribute("data-lpignore", "true");
    expect(screen.getByLabelText("Bot token")).toBe(field);
  });

  it("does not send a token that is not one of a bot", async () => {
    const { sent } = await openPage();
    await paste("xoxp-a-persons-own-token");
    expect(await screen.findByTestId("slack-error")).toHaveTextContent(
      "This is not a bot token.",
    );
    expect(sent("PUT")).toEqual([]);
    expect(screen.getByTestId("slack-token")).toHaveValue("");
  });

  it.each([
    [400, "slack_auth_refused", undefined, "Slack did not accept this token."],
    [
      400,
      "slack_scopes_refused",
      { scopes: ["files:read"] },
      "(now it also has files:read)",
    ],
    [
      502,
      "slack_unavailable",
      undefined,
      /^Slack did not answer\. Try again in a moment\.$/,
    ],
    [403, "session_required", undefined, "Only a person who is signed in"],
    [403, "role_forbidden", undefined, "Only owners and admins"],
  ])("says why it was refused: %s %s", async (status, code, detail, words) => {
    await openPage({ PUT: () => refusal(status, code, detail) });
    await paste(TOKEN);
    const error = await screen.findByTestId("slack-error");
    expect(error).toHaveTextContent(words);
    expect(error).not.toHaveTextContent("words of the server");
    expect(screen.getByTestId("slack-state")).toHaveTextContent("No Slack");
  });

  it("looks what is connected when no clear answer came", async () => {
    let now = NONE;
    await openPage({
      GET: () => [200, now],
      PUT: () => {
        now = ACME;
        return [502, {}];
      },
    });
    await paste(TOKEN);
    expect(await screen.findByText("Connected to Acme.")).toBeInTheDocument();
    expect(screen.getByTestId("slack-error")).toHaveTextContent(
      "The change may be made all the same",
    );
  });

  it("asks for a sign-in check that is too old, and for the token again: it is not kept", async () => {
    const { exchange, sent } = await openPage();
    await screen.findByTestId("slack-token");
    exchange.fails = TOO_OLD();
    await paste(TOKEN);
    const error = await screen.findByTestId("slack-error");
    expect(error).toHaveTextContent(
      "Future AGI needs a recent check that it's you. Confirm it's you, then try again. Paste the token again: it was not kept on this page.",
    );
    expect(error).not.toHaveTextContent("may be made all the same");
    expect(screen.getByTestId("slack-token")).toHaveValue("");
    expect(sent("PUT")).toEqual([]);
  });

  it("does not speak of a token when removing had to wait for that check", async () => {
    const { exchange, sent } = await openPage({ GET: () => [200, ACME] });
    await userEvent.click(await screen.findByTestId("slack-remove"));
    await screen.findByRole("dialog");
    questionIsRead();
    exchange.fails = TOO_OLD();
    await userEvent.click(screen.getByTestId("slack-remove-dialog-submit"));
    const error = await screen.findByTestId("slack-error");
    expect(error).toHaveTextContent("Confirm it's you, then try again.");
    expect(error).not.toHaveTextContent("Paste the token");
    expect(sent("DELETE")).toEqual([]);
  });

  it("asks before it removes the workspace, and says what stops", async () => {
    const { sent } = await openPage({
      GET: () => [200, ACME],
      DELETE: () => [200, NONE],
    });
    await userEvent.click(await screen.findByTestId("slack-remove"));
    const question = await screen.findByRole("dialog");
    expect(question).toHaveTextContent("Remove Acme?");
    expect(question).toHaveTextContent("No message about a deployment goes to");
    expect(sent("DELETE")).toEqual([]);
    questionIsRead();
    await userEvent.click(screen.getByTestId("slack-remove-dialog-submit"));
    await waitFor(() =>
      expect(screen.getByTestId("slack-state")).toHaveTextContent("No Slack"),
    );
    expect(sent("DELETE")).toHaveLength(1);
    expect(screen.queryByTestId("slack-remove")).toBeNull();
    expect(screen.queryByTestId("slack-channels")).toBeNull();
  });

  it("says when Slack no longer takes the stored token", async () => {
    await openPage({ GET: () => [200, { ...ACME, needsToken: true }] });
    expect(
      await screen.findByText(/Slack no longer accepts the stored token/),
    ).toBeInTheDocument();
  });

  it("shows a member which one is connected and whom to ask, and no form", async () => {
    person.role = "Member";
    const { calls } = await openPage({ GET: () => [200, ACME] });
    expect(await screen.findByText("Connected to Acme.")).toBeInTheDocument();
    expect(screen.getByTestId("slack-whom-to-ask")).toHaveTextContent(
      "Owners and admins of the organization connect and remove",
    );
    expect(screen.queryByTestId("slack-token")).toBeNull();
    expect(screen.queryByTestId("slack-remove")).toBeNull();
    // The channels are for owners and admins only.
    expect(calls.map(({ path }) => path)).toEqual([SLACK]);
  });

  it("says so when the workspace does not have the part it belongs to", async () => {
    await openPage({ GET: () => [404, { error: "product_not_admitted" }] });
    expect(await screen.findByTestId("slack-read-error")).toHaveTextContent(
      "Slack cannot be connected in this workspace",
    );
    expect(screen.queryByTestId("slack-token")).toBeNull();
  });

  it("leads back to the deployment, and only inside the app", async () => {
    await openPage(
      {},
      `?return_to=${encodeURIComponent("/dashboard/deployments/d1/settings?section=automation")}`,
    );
    expect(
      await screen.findByRole("link", { name: "Back to the deployment" }),
    ).toHaveAttribute(
      "href",
      "/dashboard/deployments/d1/settings?section=automation",
    );
  });

  it("does not lead to another site", async () => {
    await openPage({}, "?return_to=https%3A%2F%2Fevil.example%2F");
    expect(
      await screen.findByRole("link", { name: "Back to Integrations" }),
    ).toHaveAttribute("href", "/dashboard/settings/integrations");
  });
});

const RULE = {
  id: "n1",
  events: ["failed", "rolled_back"],
  notificationSubscriptionId: "sub-1",
};

/**
 * The card of a deployment; `slack` is what the server says of Slack now. A
 * list that is `held` says what was true when it was asked for.
 */
async function openCard(slack, { rules = [], targets = [] } = {}) {
  const state = { slack, rules, held: null, adding: null };
  const { api, fetchImpl } = realApi(async (path, { method }) => {
    if (method === "DELETE" && path.endsWith(`/notifications/${RULE.id}`)) {
      state.rules = [];
      return [200, {}];
    }
    if (method === "POST" && path.endsWith("/notifications")) {
      await state.adding;
      state.rules = [RULE];
      return [201, RULE];
    }
    if (path.endsWith("/notifications")) {
      const answer = [
        200,
        {
          notifications: state.rules,
          targetKinds: [
            { kind: "webhook", state: "ready" },
            state.slack,
            { kind: "email", state: "unavailable" },
          ],
        },
      ];
      await state.held;
      return answer;
    }
    if (path.endsWith("/notification-targets")) return [200, { targets }];
    return [404, { error: { code: "not_found" } }];
  });
  renderDeployments(
    <DeploymentEnvSecretsPane deployment={detailView({ liveRevision: 1 })} />,
    { api, route: `/dashboard/deployments/${ID}/settings?section=automation` },
  );
  const card = within(await screen.findByTestId("settings-notifications"));
  await (rules.length
    ? card.findByTestId(`notification-row-${RULE.id}`)
    : card.findByText("No notification rules configured."));
  return { state, card, fetchImpl };
}
const MISSING = {
  kind: "slack",
  state: "unavailable",
  reason: "not_connected",
};
const READY = { kind: "slack", state: "ready", channels: CHANNELS };

describe("The card that says who is told about a deployment", () => {
  it("leads an owner to the page that connects Slack, and back", async () => {
    const { card } = await openCard(MISSING);
    const link = await card.findByRole("link", { name: "Connect Slack" });
    expect(link).toHaveAttribute(
      "href",
      `${PAGE}?return_to=${encodeURIComponent(`/dashboard/deployments/${ID}/settings?section=automation`)}`,
    );
    expect(card.getByTestId("notification-nobody")).not.toHaveTextContent(
      "no page yet to connect Slack",
    );
  });

  it("tells a member whom to ask", async () => {
    person.role = "Member";
    const { card } = await openCard(MISSING);
    expect(
      await card.findByText(/Ask an owner or admin of the organization/),
    ).toBeInTheDocument();
    expect(card.queryByRole("link", { name: "Connect Slack" })).toBeNull();
  });

  it.each([
    ["when the person comes back to the window", () => fireEvent.focus(window)],
    [
      "when the person asks for it",
      () => userEvent.click(screen.getByTestId("notification-slack-look")),
    ],
  ])("lists the channels without a reload %s", async (_, come) => {
    const { state, card } = await openCard(MISSING);
    await card.findByTestId("notification-slack-look");
    state.slack = READY;
    await come();
    const field = await card.findByRole("combobox", { name: "Slack channel" });
    await userEvent.click(field);
    expect(
      await screen.findByRole("option", { name: "#ops" }),
    ).toBeInTheDocument();
    expect(card.queryByTestId("notification-slack-look")).toBeNull();
  });

  it("does not ask again at every focus once the channels are there", async () => {
    const { card, fetchImpl } = await openCard(READY);
    await card.findByRole("combobox", { name: "Slack channel" });
    const before = fetchImpl.mock.calls.length;
    fireEvent.focus(window);
    await act(async () => {});
    expect(fetchImpl.mock.calls).toHaveLength(before);
  });

  /** A look that began now; the function lets its answer come, and waits. */
  const beginLook = async ({ state, card }) => {
    let come;
    state.held = new Promise((resolve) => {
      come = resolve;
    });
    fireEvent.focus(window);
    const button = card.getByTestId("notification-slack-look");
    await waitFor(() => expect(button).toHaveTextContent("Looking…"));
    state.held = null;
    return async () => {
      come();
      await waitFor(() =>
        expect(button).toHaveTextContent("Look for Slack channels again"),
      );
    };
  };
  const TARGETS = [{ id: "sub-1", name: "PagerDuty", channel: "webhook" }];
  const chooseTarget = async (card) => {
    await userEvent.click(
      await card.findByRole("combobox", { name: "Webhook subscription" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: "PagerDuty (webhook)" }),
    );
  };

  it("keeps a rule that was added while an older look was on its way", async () => {
    const opened = await openCard(MISSING, { targets: TARGETS });
    const { card } = opened;
    await chooseTarget(card);
    const lateAnswer = await beginLook(opened);
    await userEvent.click(card.getByTestId("notification-create-btn"));
    expect(
      await card.findByText("Deployment notification rule added."),
    ).toBeInTheDocument();
    expect(
      await card.findByTestId("notification-row-n1"),
    ).toBeInTheDocument();

    await lateAnswer();
    expect(card.getByTestId("notification-row-n1")).toBeInTheDocument();
    expect(card.queryByText("No notification rules configured.")).toBeNull();
  });

  it("does not bring back a rule that was removed while an older look was on its way", async () => {
    const opened = await openCard(MISSING, { rules: [RULE], targets: TARGETS });
    const { card } = opened;
    await card.findByTestId("notification-slack-look");
    const lateAnswer = await beginLook(opened);
    await userEvent.click(card.getByTestId("notification-delete-n1"));
    await screen.findByRole("dialog");
    questionIsRead();
    await userEvent.click(
      screen.getByTestId("notification-delete-n1-dialog-submit"),
    );
    await card.findByText("No notification rules configured.");

    await lateAnswer();
    expect(card.queryByTestId("notification-row-n1")).toBeNull();
    expect(
      card.getByText("No notification rules configured."),
    ).toBeInTheDocument();
  });

  it("does not look while a rule is being added", async () => {
    const { state, card } = await openCard(MISSING, { targets: TARGETS });
    await chooseTarget(card);
    let added;
    state.adding = new Promise((resolve) => {
      added = resolve;
    });
    await userEvent.click(card.getByTestId("notification-create-btn"));
    expect(card.getByTestId("notification-slack-look")).toBeDisabled();
    added();
    expect(
      await card.findByTestId("notification-row-n1"),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(card.getByTestId("notification-slack-look")).toBeEnabled(),
    );
  });
});
