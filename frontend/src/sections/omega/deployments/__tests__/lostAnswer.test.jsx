// An answer that got lost: the server may have done the work. A second press
// must not make a second one, and a secret that is shown once is gone with the
// answer that carried it.
import React from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { absoluteTime } from "../lib/format";
import {
  ID,
  detailView,
  fakeApi,
  questionIsRead,
  renderDeployments,
} from "./helpers";
import { session, workspace } from "./session-mock";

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

const LOST = "Your browser couldn't reach Omega.";
const lostAnswer = () =>
  new OmegaError({ state: OMEGA_STATE.UNAVAILABLE, message: LOST });
const refusal = () =>
  new OmegaError({
    state: OMEGA_STATE.REFUSED,
    status: 409,
    code: "limit_reached",
    message: "There are too many.",
  });

/** A server whose list is what `make` leaves in it. */
function serverOf(rows = []) {
  const list = { rows, unread: false };
  return {
    list,
    read: vi.fn(async () => {
      if (list.unread) throw lostAnswer();
      return [...list.rows];
    }),
  };
}

const RULE = {
  metric: "error_rate",
  threshold: 0.05,
  windowMinutes: 5,
  minCalls: 20,
};
const JOB = {
  schedule: "*/15 * * * *",
  method: "POST",
  path: "/cron/tick",
  timeoutMs: 30000,
  enabled: true,
};
const NOTIFY = {
  events: ["failed", "rolled_back"],
  notificationSubscriptionId: "sub-1",
};
const typeName = (testId) => async () =>
  userEvent.type(await screen.findByTestId(testId), "worker");

const THINGS = {
  "an alert": {
    section: "health",
    card: "settings-alerts",
    list: "listAlerts",
    create: "createAlert",
    button: "alert-create-btn",
    row: RULE,
    other: { ...RULE, threshold: 0.5 },
    made: "Deployment alert rule created.",
    keyed: true,
  },
  "a cron job": {
    section: "automation",
    card: "settings-cron-jobs",
    list: "listCronJobs",
    create: "createCronJob",
    button: "cron-create-btn",
    row: JOB,
    other: { ...JOB, path: "/other" },
    made: "Cron job created.",
    keyed: true,
  },
  "a notification rule": {
    section: "automation",
    card: "settings-notifications",
    list: "listNotifications",
    answer: (rows) => ({ rules: rows, targetKinds: null }),
    create: "createNotification",
    button: "notification-create-btn",
    fill: async () => {
      await userEvent.click(
        await screen.findByRole("combobox", { name: "Webhook subscription" }),
      );
      await userEvent.click(
        await screen.findByRole("option", { name: /PagerDuty/ }),
      );
    },
    row: NOTIFY,
    other: { ...NOTIFY, events: ["failed"] },
    made: "Deployment notification rule added.",
    keyed: true,
  },
  "an access key": {
    section: "access",
    card: "settings-access-keys",
    list: "listAccessKeys",
    answer: (rows) => ({ keys: rows }),
    create: "createAccessKey",
    button: "access-key-create-btn",
    fill: typeName("access-key-name-input"),
    row: { name: "worker" },
    other: { name: "somebody-elses" },
    made: 'The access key "worker" was made, but its secret did not reach this page and is not shown again. Rotate the key to get a new one.',
    keyed: true,
  },
  "a deploy hook": {
    section: "automation",
    card: "settings-deploy-hooks",
    list: "listDeployHooks",
    create: "createDeployHook",
    button: "deploy-hook-create-btn",
    fill: typeName("deploy-hook-name-input"),
    row: { name: "worker" },
    other: { name: "somebody-elses" },
    made: 'The deploy hook "worker" was made, but its address and token did not reach this page. Rotate it to get the address and a new token.',
    keyed: false,
  },
};

const confirm = async (testId) => {
  await userEvent.click(screen.getByTestId(testId));
  const submit = await screen.findByTestId(`${testId}-dialog-submit`);
  questionIsRead();
  await userEvent.click(submit);
};

async function open(
  thing,
  { create, rows = [{ id: "row-0", ...thing.row }], ...more },
) {
  const server = serverOf(rows);
  const answer = thing.answer ?? ((listed) => listed);
  const api = fakeApi({
    listAlertNotificationTargets: async () => [
      { id: "sub-1", name: "PagerDuty", channel: "webhook" },
    ],
    [thing.list]: async () => answer(await server.read()),
    [thing.create]: vi.fn(async (...sent) => create(server.list, ...sent)),
    ...Object.fromEntries(
      Object.entries(more).map(([name, run]) => [
        name,
        vi.fn(async () => run(server.list)),
      ]),
    ),
  });
  renderDeployments(
    <DeploymentEnvSecretsPane
      deployment={detailView({
        url: "https://agent.example.com",
        liveRevision: 1,
      })}
    />,
    {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=${thing.section}`,
    },
  );
  const card = await screen.findByTestId(thing.card);
  await waitFor(() => expect(server.read).toHaveBeenCalled());
  await act(async () => {});
  await thing.fill?.();
  // The keys leave the page while they are read again, and the button with them.
  const button = () => within(card).findByTestId(thing.button);
  const settled = async () =>
    waitFor(async () => expect(await button()).toBeEnabled());
  const press = async () => {
    const reads = server.read.mock.calls.length;
    await userEvent.click(await button());
    await waitFor(() =>
      expect(server.read.mock.calls.length).toBeGreaterThan(reads),
    );
    await settled();
  };
  const keys = () =>
    api[thing.create].mock.calls.map(([, , options]) => options?.idempotencyKey);
  return { ...server, card, button, settled, press, keys };
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.useRealTimers();
});

describe.each(Object.entries(THINGS))("%s, when the answer is lost", (_, thing) => {
  it("is found in the list when it was made", async () => {
    const page = await open(thing, {
      create: (list) => {
        list.rows.push(
          { id: "row-1", ...thing.other },
          { id: "row-2", ...thing.row },
        );
        throw lostAnswer();
      },
    });
    await page.press();
    expect(page.card).toHaveTextContent(thing.made);
    expect(page.card).not.toHaveTextContent(LOST);
  });

  it("is not taken for what somebody else made meanwhile, nor for an earlier one", async () => {
    const page = await open(thing, {
      create: (list) => {
        list.rows.push({ id: "row-1", ...thing.other });
        throw lostAnswer();
      },
    });
    await page.press();
    expect(page.card).toHaveTextContent(
      `${LOST} It is not in the list so far.`,
    );
    expect(page.card).not.toHaveTextContent(thing.made);
  });

  it("may be made all the same when the list cannot be read either", async () => {
    const page = await open(thing, {
      create: (list) => {
        list.unread = true;
        throw lostAnswer();
      },
    });
    await page.press();
    expect(page.card).toHaveTextContent(
      `${LOST} It may be made all the same: reload the page and look before you try again.`,
    );
  });

  if (thing.keyed)
    it("carries the same key when it is asked for again, and only then", async () => {
      const answers = [lostAnswer(), refusal(), null];
      const page = await open(thing, {
        create: () => {
          const error = answers.shift();
          if (error) throw error;
          return { id: "row-9" };
        },
      });
      await page.press();
      await userEvent.click(await page.button());
      expect(await within(page.card).findByText("There are too many.")).toBeVisible();
      await page.settled();
      await page.press();
      const [first, second, third] = page.keys();
      expect(first).toMatch(/^fa-dep-/);
      expect(second).toBe(first);
      expect(third).not.toBe(first);
    });
});

describe("a secret that was in the lost answer only", () => {
  const thing = THINGS["an access key"];

  it("is not said to be shown when the repeat is answered without it", async () => {
    let lost = true;
    const page = await open(thing, {
      rows: [],
      create: (list) => {
        if (!lost) return { key: { id: "row-1", name: "worker" } };
        lost = false;
        list.unread = true;
        throw lostAnswer();
      },
    });
    await page.press();
    page.list.unread = false;
    page.list.rows.push({ id: "row-1", name: "worker" });
    await page.press();
    expect(page.card).toHaveTextContent(thing.made);
    expect(page.card).not.toHaveTextContent("Copy the secret now");
  });

  const IN_A_DAY = new Date(Date.now() + 86_400_000).toISOString();
  it.each([
    [
      "was made",
      { rotatedAt: "2026-12-24T10:00:00Z", previousSecretExpiresAt: IN_A_DAY },
      /^"worker" has a new secret, but it did not reach this page and is not shown again\. Rotate the key again to get one\. Programs can go on with the one they have until \S.+; it stops at once when you rotate\.$/,
    ],
    [
      "was made and the earlier one is over",
      { rotatedAt: "2026-12-24T10:00:00Z" },
      /not shown again\. Rotate the key again to get one\.$/,
    ],
    ["was not made", {}, /reach Omega\. The key has no new secret so far\.$/],
    ["is unknown", null, /The key may have a new secret all the same/],
  ])("says of a rotation whether it %s", async (_, after, words) => {
    await open(thing, {
      rows: [{ id: "key-1", name: "worker" }],
      rotateAccessKey: (list) => {
        if (after) list.rows = [{ ...list.rows[0], ...after }];
        else list.unread = true;
        throw lostAnswer();
      },
    });
    await confirm("access-key-rotate-key-1");
    expect(
      (await screen.findByTestId("access-keys-error")).textContent,
    ).toMatch(words);
    // The row and the message give the same time in the same way.
    if (after?.previousSecretExpiresAt)
      expect(screen.getByTestId("access-key-row-key-1")).toHaveTextContent(
        `Previous key valid until ${absoluteTime(IN_A_DAY)}`,
      );
  });

  it("says of a hook that its earlier token may be over", async () => {
    const hook = THINGS["a deploy hook"];
    await open(hook, {
      rows: [{ id: "hook-1", name: "worker" }],
      rotateDeployHook: () => {
        throw lostAnswer();
      },
    });
    await confirm("deploy-hook-rotate-hook-1");
    expect(await screen.findByTestId("deploy-hooks-error")).toHaveTextContent(
      "Rotate it again to get one that works.",
    );
  });
});

it.each([
  ["a cron job", "No scheduled cron jobs configured."],
  ["a deploy hook", "No deploy hooks created yet."],
  ["an access key", "No named access keys created yet."],
])("does not say that there is not %s before the list is read", async (name, none) => {
  const thing = THINGS[name];
  let answer;
  const api = fakeApi({
    [thing.list]: () => new Promise((_, reject) => (answer = reject)),
  });
  renderDeployments(
    <DeploymentEnvSecretsPane
      deployment={detailView({ url: "https://agent.example.com" })}
    />,
    {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=${thing.section}`,
    },
  );
  const card = await screen.findByTestId(thing.card);
  expect(card).toHaveTextContent("Loading");
  expect(card).not.toHaveTextContent(none);
  await act(async () => answer(lostAnswer()));
  await waitFor(() => expect(card).toHaveTextContent(LOST));
  expect(card).not.toHaveTextContent(none);
  expect(card).not.toHaveTextContent("Loading");
});
