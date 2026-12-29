import React, { useState } from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const WEBHOOK = { kind: "webhook", state: "ready" };
const SLACK = {
  kind: "slack",
  state: "ready",
  channels: [
    { id: "C1", name: "ops" },
    { id: "C2", name: "releases" },
  ],
};
const EMAIL = {
  kind: "email",
  state: "ready",
  recipients: [
    { accountId: "acc-1", email: "ada@example.com" },
    { accountId: "acc-2", email: "grace@example.com" },
  ],
};
const off = (kind) => ({ kind, state: "unavailable" });

const show = async ({
  targetKinds = [WEBHOOK, SLACK, EMAIL],
  rules = [],
  subscriptions = async () => [
    { id: "sub-1", name: "PagerDuty", channel: "webhook" },
  ],
  answer,
  ready = /^notification-(nobody|kind-select)$/,
} = {}) => {
  const api = fakeApi({
    listCronJobs: async () => [],
    listDeployHooks: async () => [],
    listRunNotices: async () => ({ notices: [], nextCursor: null }),
    listNotifications: answer ?? (async () => ({ rules, targetKinds })),
    listAlertNotificationTargets: subscriptions,
    createNotification: vi.fn(async () => ({ id: "notif-9" })),
  });
  let draw;
  function Page() {
    const [now, setNow] = useState(null);
    draw = setNow;
    return (
      <>
        {now && "Drawn again"}
        <DeploymentEnvSecretsPane
          deployment={detailView({ liveRevision: 1, ...now })}
        />
      </>
    );
  }
  renderDeployments(<Page />, {
    api,
    route: `/dashboard/deployments/${ID}/settings?section=automation`,
  });
  const card = within(await screen.findByTestId("settings-notifications"));
  await card.findByTestId(ready);
  return { api, card, draw: (next) => act(() => draw(next)) };
};

const choose = async (card, field, ...options) => {
  await userEvent.click(card.getByRole("combobox", { name: field }));
  for (const name of options)
    await userEvent.click(await screen.findByRole("option", { name }));
  await userEvent.keyboard("{Escape}");
};

const add = async (card, api) => {
  await userEvent.click(card.getByTestId("notification-create-btn"));
  await waitFor(() => expect(api.createNotification).toHaveBeenCalledTimes(1));
  return api.createNotification.mock.calls[0][1];
};

describe("Who is told about a deployment", () => {
  it("sends an email to the members chosen by their address", async () => {
    const { api, card } = await show();
    await choose(card, "Send to", "Member email");
    await choose(card, "Members", "ada@example.com", "grace@example.com");

    expect(await add(card, api)).toEqual({
      kind: "email",
      events: ["failed", "rolled_back"],
      memberAccountIds: ["acc-1", "acc-2"],
    });
  });

  it("sends to a Slack channel chosen by its name", async () => {
    const { api, card } = await show();
    await choose(card, "Send to", "Slack channel");
    await choose(card, "Slack channel", "#releases");

    expect(await add(card, api)).toMatchObject({
      kind: "slack",
      slackChannelId: "C2",
    });
  });

  it("sends to a webhook subscription chosen by its name", async () => {
    const { api, card } = await show();
    await choose(card, "Webhook subscription", "PagerDuty (webhook)");

    expect(await add(card, api)).toEqual({
      events: ["failed", "rolled_back"],
      notificationSubscriptionId: "sub-1",
    });
  });

  it("offers Slack and email only where the server can send them", async () => {
    const { card } = await show({
      targetKinds: [WEBHOOK, off("slack"), off("email")],
    });
    await userEvent.click(card.getByRole("combobox", { name: "Send to" }));

    for (const kind of ["Slack channel", "Member email"])
      expect(
        screen.getByRole("option", {
          name: `${kind} (not available)`,
        }),
      ).toHaveAttribute("aria-disabled", "true");
  });

  it("says beside what can be used why the rest cannot", async () => {
    const { card } = await show({
      targetKinds: [
        WEBHOOK,
        { ...off("slack"), reason: "not_connected" },
        { ...off("email"), reason: "nobody_reachable" },
      ],
    });
    expect(card.getByTestId("notification-not-offered")).toHaveTextContent(
      /^Slack is not available: no Slack workspace is connected\. Email is not available: the server knows no email address of a member\.$/,
    );
  });

  it("says nothing of the kind when all can be used, and whose addresses are listed", async () => {
    const { card } = await show({ subscriptions: async () => [] });
    expect(card.queryByTestId("notification-not-offered")).toBeNull();
    await choose(card, "Send to", "Member email");
    expect(
      card.getByText(
        "Only members whose email address the server knows are listed.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    [
      "nobody has a known address",
      "email",
      "nobody_reachable",
      "Nobody gets these messages now. Email is not available: the server knows no email address of a member.",
    ],
    [
      "the server sends no mail",
      "email",
      undefined,
      "Nobody gets these messages now. Email is not available: the server sends no mail, or knows no email address of a member.",
    ],
    [
      "Slack is not connected",
      "slack",
      "not_connected",
      "Nobody gets these messages now. Slack is not available: no Slack workspace is connected.",
    ],
    ["only the channels did not come", "slack", "channels_not_listed", null],
    ["it can be sent", "email", "ready", null],
  ])(
    "says at a rule that is there when its messages reach nobody: %s",
    async (_, kind, reason, sentence) => {
      const { card } = await show({
        targetKinds: [WEBHOOK, SLACK, EMAIL].map((row) =>
          row.kind === kind && reason !== "ready"
            ? { ...off(kind), reason }
            : row,
        ),
        rules: [
          {
            id: "notif-1",
            events: ["failed"],
            notificationSubscriptionId: "sub-1",
          },
          {
            id: "notif-2",
            kind: "slack",
            events: ["failed"],
            slackChannelId: "C1",
          },
          {
            id: "notif-3",
            kind: "email",
            events: ["failed"],
            memberAccountIds: ["acc-1"],
          },
        ],
      });
      const told = card
        .queryAllByTestId(/^notification-not-told-/)
        .map((row) => row.textContent);
      expect(told).toEqual(sentence === null ? [] : [sentence]);
    },
  );

  it("starts with what can be used, and does not keep a target of another kind", async () => {
    const { api, card } = await show({ subscriptions: async () => [] });
    expect(card.getByRole("combobox", { name: "Send to" })).toHaveTextContent(
      "Slack channel",
    );
    await choose(card, "Slack channel", "#ops");
    await choose(card, "Send to", "Member email");
    await userEvent.click(card.getByTestId("notification-create-btn"));

    expect(card.getByTestId("notifications-error")).toHaveTextContent(
      "Choose where it goes and at least one event.",
    );
    expect(api.createNotification).not.toHaveBeenCalled();
  });

  it("says what is missing for the kind that has nothing to choose", async () => {
    const { card } = await show({ subscriptions: async () => [] });
    await choose(card, "Send to", "Webhook subscription");
    expect(card.getByTestId("notification-no-target")).toHaveTextContent(
      "You have no webhook subscription that is active and has a signing secret.",
    );
    expect(card.getByTestId("notification-create-btn")).toBeDisabled();
  });

  it("asks for nothing when nobody can be told, and says why", async () => {
    const { card } = await show({
      targetKinds: [WEBHOOK, { ...SLACK, channels: [] }, off("email")],
      subscriptions: async () => [],
    });
    expect(await card.findByTestId("notification-nobody")).toHaveTextContent(
      "Nobody can be told yet. You have no webhook subscription that is active and has a signing secret. Slack lists no channel: its app has to be connected, and invited to a channel. Email is not available: the server sends no mail, or knows no email address of a member. The app has no page yet to connect Slack for these messages or to add a webhook subscription.",
    );
    expect(card.queryByRole("combobox")).toBeNull();
    expect(card.queryByTestId("notification-create-btn")).toBeNull();
  });

  it("does not offer a member whose address is only a placeholder", async () => {
    const placeholder = {
      accountId: "acc-9",
      email: "member-0a1b2c3d-1@host.invalid",
    };
    const { card } = await show({
      targetKinds: [
        WEBHOOK,
        off("slack"),
        { ...EMAIL, recipients: [placeholder, EMAIL.recipients[0]] },
      ],
      subscriptions: async () => [],
    });
    await userEvent.click(card.getByRole("combobox", { name: "Members" }));
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["ada@example.com"]);
  });

  it("lets the ID be typed when the subscriptions cannot be listed", async () => {
    const { api, card } = await show({
      subscriptions: async () => {
        throw new Error("unavailable");
      },
    });
    await choose(card, "Send to", "Webhook subscription");
    await userEvent.type(
      card.getByRole("textbox", { name: "Webhook subscription ID" }),
      " sub-99 ",
    );

    expect(await add(card, api)).toMatchObject({
      notificationSubscriptionId: "sub-99",
    });
  });

  it("stops at the ten members one rule can have", async () => {
    const recipients = Array.from({ length: 11 }, (_, i) => ({
      accountId: `acc-${i}`,
      email: `m${i}@example.com`,
    }));
    const { card } = await show({
      targetKinds: [WEBHOOK, off("slack"), { ...EMAIL, recipients }],
      subscriptions: async () => [],
    });
    await userEvent.click(card.getByRole("combobox", { name: "Members" }));
    for (const { email } of recipients.slice(0, 10))
      await userEvent.click(screen.getByRole("option", { name: email }));

    expect(
      screen.getByRole("option", { name: "m10@example.com" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(card.getByText("Up to 10 members in one rule.")).toBeInTheDocument();
  });

  it("names the webhook and the events of a rule in words", async () => {
    const { card } = await show({
      rules: [
        {
          id: "notif-1",
          events: ["rolled_back", "model_spend.threshold", "base_updated"],
          notificationSubscriptionId: "sub-1",
        },
      ],
    });
    expect(card.getByTestId("notification-row-notif-1")).toHaveTextContent(
      "Webhook PagerDuty (webhook): rolled back, model spend near or at its limit, newer base image",
    );
  });

  it("finds a channel by a part of its name", async () => {
    const { api, card } = await show();
    await choose(card, "Send to", "Slack channel");
    await userEvent.type(
      card.getByRole("combobox", { name: "Slack channel" }),
      "rel",
    );
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["#releases"]);
    await userEvent.keyboard("{ArrowDown}{Enter}");
    expect(await add(card, api)).toMatchObject({ slackChannelId: "C2" });
  });

  it("tells two subscriptions of the same name apart", async () => {
    const { card } = await show({
      subscriptions: async () =>
        ["sub-aaa111", "sub-bbb222"].map((id) => ({
          id,
          name: "PagerDuty",
          channel: "webhook",
        })),
      rules: [
        {
          id: "notif-1",
          events: ["failed"],
          notificationSubscriptionId: "sub-bbb222",
        },
      ],
    });
    await userEvent.click(
      card.getByRole("combobox", { name: "Webhook subscription" }),
    );
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["PagerDuty (webhook) · aaa111", "PagerDuty (webhook) · bbb222"]);
    expect(card.getByTestId("notification-row-notif-1")).toHaveTextContent(
      "Webhook PagerDuty (webhook) · bbb222: failed",
    );
  });

  it("says that a list may go on after the last name", async () => {
    const channels = Array.from({ length: 200 }, (_, i) => ({
      id: `C${i}`,
      name: `team-${i}`,
    }));
    const { card } = await show({
      targetKinds: [WEBHOOK, { ...SLACK, channels }, EMAIL],
    });
    await choose(card, "Send to", "Slack channel");
    expect(
      card.getByText("The list ends here; there may be more."),
    ).toBeInTheDocument();
    const field = card.getByRole("combobox", { name: "Slack channel" });
    await userEvent.type(field, "zoe");
    expect(
      await screen.findByText("Not among the first 200 names"),
    ).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    await choose(card, "Send to", "Member email");
    expect(card.queryByText(/The list ends here/)).toBeNull();
    await userEvent.type(
      card.getByRole("combobox", { name: "Members" }),
      "zoe",
    );
    expect(await screen.findByText("No such name")).toBeInTheDocument();
  });

  it("says that a list of webhooks may go on too", async () => {
    const { card } = await show({
      subscriptions: async () =>
        Array.from({ length: 100 }, (_, i) => ({
          id: `sub-${i}`,
          name: `hook-${i}`,
          channel: "webhook",
        })),
    });
    expect(
      card.getByText("The list ends here; there may be more."),
    ).toBeInTheDocument();
  });

  // The page draws the card again with every reading of the deployment.
  it.each([
    ["Members", "Member email", "gra", "grace@example.com"],
    ["Slack channel", "Slack channel", "rel", "#releases"],
  ])(
    "keeps what is typed under %s when the page draws it again",
    async (field, kind, typed, name) => {
      const { card, draw } = await show();
      await choose(card, "Send to", kind);
      const box = card.getByRole("combobox", { name: field });
      await userEvent.type(box, typed);
      draw({ health: { status: "ok", httpStatus: 200, revision: 1 } });
      await screen.findByText("Drawn again");
      expect(box).toHaveValue(typed);
      expect(
        screen.getAllByRole("option").map((option) => option.textContent),
      ).toEqual([name]);
    },
  );

  it("does not say that nobody can be told while there is a rule", async () => {
    const { card } = await show({
      targetKinds: [WEBHOOK, off("slack"), off("email")],
      subscriptions: async () => [],
      rules: [
        {
          id: "notif-1",
          events: ["failed"],
          notificationSubscriptionId: "sub-of-a-colleague",
        },
      ],
    });
    const words = card.getByTestId("notification-nobody");
    expect(words).toHaveTextContent(
      /^There is nobody to choose for a new rule\. You have no webhook subscription that is active and has a signing secret\. Slack is not available\. Email/,
    );
    expect(words).not.toHaveTextContent("Nobody can be told");
  });

  // Slack took too long to answer an older server, which says no more then.
  it("does not say that Slack is not connected when the server gave no reason", async () => {
    const { card } = await show({
      targetKinds: [WEBHOOK, off("slack"), off("email")],
      subscriptions: async () => [],
    });
    const words = card.getByTestId("notification-nobody");
    expect(words).toHaveTextContent("Slack is not available. ");
    expect(words).not.toHaveTextContent(
      /no Slack workspace|Nobody can be told|connect Slack/,
    );
  });

  it("does not take a missing list for an empty one", async () => {
    const { card } = await show({
      targetKinds: [
        WEBHOOK,
        { kind: "slack", state: "ready" },
        { kind: "email", state: "ready" },
      ],
      subscriptions: async () => [],
    });
    const words = card.getByTestId("notification-nobody");
    expect(words).toHaveTextContent(
      "There is nobody to choose for a new rule. You have no webhook subscription that is active and has a signing secret. The server did not list the Slack channels. The server did not list the members who can get email.",
    );
    expect(words).not.toHaveTextContent(/knows no email|has to be connected/);
  });

  it("says so too beside a kind that can be used", async () => {
    const { card } = await show({
      targetKinds: [WEBHOOK, { kind: "slack", state: "ready" }, EMAIL],
    });
    await choose(card, "Send to", "Slack channel");
    expect(card.getByTestId("notification-no-target")).toHaveTextContent(
      "The server did not list the Slack channels.",
    );
  });

  it.each([
    [
      "only the channels did not come",
      "slack",
      "channels_not_listed",
      /^There is nobody to choose for a new rule\..* Slack did not send its list of channels\. Reload the page to try again\..* The app has no page yet to add a webhook subscription\.$/,
      /no Slack workspace|Nobody can be told|connect Slack/,
    ],
    [
      "no Slack workspace is connected",
      "slack",
      "not_connected",
      /^Nobody can be told yet\..* Slack is not available: no Slack workspace is connected\./,
      /list of channels/,
    ],
    [
      "nobody has a known address",
      "email",
      "nobody_reachable",
      /^Nobody can be told yet\..* Email is not available: the server knows no email address of a member\./,
      /sends no mail/,
    ],
    [
      "a reason that this page does not know",
      "email",
      "something_new",
      /^Nobody can be told yet\..* Email is not available: the server sends no mail, or knows no email address of a member\./,
      /something_new/,
    ],
  ])(
    "uses the server's reason: %s",
    async (_, kind, reason, sentence, neverSaid) => {
      const { card } = await show({
        targetKinds: [
          WEBHOOK,
          { ...off("slack"), reason: "not_connected" },
          off("email"),
        ].map((row) => (row.kind === kind ? { ...row, reason } : row)),
        subscriptions: async () => [],
      });
      const words = card.getByTestId("notification-nobody");
      expect(words).toHaveTextContent(sentence);
      expect(words).not.toHaveTextContent(neverSaid);
    },
  );

  it("claims nothing about Slack and email when the server did not say", async () => {
    const failing = async () => {
      throw Object.assign(new Error("Try again."), { status: 500 });
    };
    const { card } = await show({ answer: failing });
    expect(card.queryByText("No notification rules configured.")).toBeNull();
    await userEvent.click(card.getByRole("combobox", { name: "Send to" }));
    for (const kind of ["Slack channel", "Member email"])
      expect(
        screen.getByRole("option", { name: `${kind} (not known)` }),
      ).toHaveAttribute("aria-disabled", "true");
  });

  it("does not say that nobody can be told when the server did not say", async () => {
    const { card } = await show({
      targetKinds: undefined,
      answer: async () => ({ rules: [] }),
      subscriptions: async () => [],
    });
    expect(card.getByTestId("notification-nobody")).toHaveTextContent(
      "There is nobody to choose for a new rule. You have no webhook subscription that is active and has a signing secret. The server did not say whether Slack is available. The server did not say whether email is available.",
    );
  });

  it("shows the rules before the names of the subscriptions are there", async () => {
    let answer;
    const { card } = await show({
      rules: [
        {
          id: "notif-1",
          events: ["failed"],
          notificationSubscriptionId: "sub-1",
        },
      ],
      subscriptions: () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
      ready: "notification-row-notif-1",
    });
    const row = card.getByTestId("notification-row-notif-1");
    expect(row).toHaveTextContent(/^Webhook: failed/);
    expect(card.queryByTestId("notification-kind-select")).toBeNull();
    answer([{ id: "sub-1", name: "PagerDuty", channel: "webhook" }]);
    await waitFor(() =>
      expect(row).toHaveTextContent("Webhook PagerDuty (webhook): failed"),
    );
  });

  it("does not say that there are no rules while they are being read", async () => {
    let answer;
    const { card } = await show({
      answer: () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
      ready: "notification-rules-loading",
    });
    expect(card.queryByText("No notification rules configured.")).toBeNull();
    answer({ rules: [], targetKinds: [WEBHOOK, SLACK, EMAIL] });
    expect(
      await card.findByText("No notification rules configured."),
    ).toBeInTheDocument();
    expect(card.queryByTestId("notification-rules-loading")).toBeNull();
  });

  it.each([
    ["one who can", EMAIL, ["acc-1"], "Email to ada@example.com: failed"],
    [
      "some who cannot get it",
      EMAIL,
      ["acc-1", "acc-8", "acc-9"],
      "Email to ada@example.com, 2 members who cannot get email: failed",
    ],
    [
      "a placeholder address",
      {
        ...EMAIL,
        recipients: [{ accountId: "acc-9", email: "member-1@host.invalid" }],
      },
      ["acc-9"],
      "Email to a member who cannot get email: failed",
    ],
    [
      "an address that only looks like a placeholder",
      {
        ...EMAIL,
        recipients: [
          { accountId: "acc-9", email: "bo@mail.invalidity.example" },
        ],
      },
      ["acc-9"],
      "Email to bo@mail.invalidity.example: failed",
    ],
    ["no list", off("email"), ["acc-1", "acc-2"], "Email to 2 members: failed"],
    [
      "a list that was cut off",
      {
        ...EMAIL,
        recipients: Array.from({ length: 200 }, (_, i) => ({
          accountId: `acc-${i}`,
          email: `m${i}@example.com`,
        })),
      },
      ["acc-3", "acc-777"],
      "Email to m3@example.com, 1 more: failed",
    ],
  ])(
    "names the people of an email rule, never an account ID: %s",
    async (_, email, memberAccountIds, sentence) => {
      const { card } = await show({
        targetKinds: [WEBHOOK, SLACK, email],
        rules: [
          {
            id: "notif-1",
            kind: "email",
            events: ["failed"],
            memberAccountIds,
          },
        ],
      });
      expect(card.getByTestId("notification-row-notif-1")).toHaveTextContent(
        sentence,
      );
    },
  );
});
