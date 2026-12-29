// An answer that got lost: the server may have done the work. A second press
// must not make a second one, and a secret that is shown once is gone with the
// answer that carried it. The pages run on the real client, with a small server
// that does what the routes of the real one do.
import React from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createAssertionMinter } from "../../shared/sessionAssertion";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { forgetOpenWishesForTests } from "../detail/settings/useMake";
import { absoluteTime } from "../lib/format";
import {
  ID,
  detailView,
  questionIsRead,
  realApi,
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
const AGAIN = "Trying again on this page does not make a second one.";
const ago = (minutes) => new Date(Date.now() - minutes * 60_000).toISOString();
const refusal = (status, code, message) => [status, { error: { code, message } }];
const UNKNOWN = refusal(404, "not_found", "Not found.");
const RESTARTING = refusal(503, "omega_gateway_draining", "Restarting.");

const type = async (testId, words) => {
  const box = await screen.findByTestId(testId);
  await userEvent.clear(box);
  await userEvent.type(box, words);
};
const typeName = (testId) => () => type(testId, "worker");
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
const YOURS = "If nobody else made it, it is yours: rotate it to get";

/** `mine` is what the form asks for; `other` stood there before. */
const THINGS = {
  "an alert": {
    route: "alerts",
    list: (rows) => ({ alerts: rows }),
    section: "health",
    card: "settings-alerts",
    button: "alert-create-btn",
    mine: RULE,
    other: { ...RULE, threshold: 0.5 },
    otherShown: "error_rate > 0.5",
    almost: { ...RULE, minCalls: 7 },
    made: "Deployment alert rule created.",
    off: "are not enabled",
  },
  "a cron job": {
    route: "cron-jobs",
    list: (rows) => ({ jobs: rows }),
    section: "automation",
    card: "settings-cron-jobs",
    button: "cron-create-btn",
    mine: JOB,
    other: { ...JOB, path: "/other" },
    otherShown: "/other",
    almost: { ...JOB, enabled: false },
    made: "Cron job created.",
    off: "are not enabled",
  },
  "a notification rule": {
    route: "notifications",
    list: (rows) => ({ notifications: rows, targetKinds: null }),
    section: "automation",
    card: "settings-notifications",
    button: "notification-create-btn",
    fill: async () => {
      await userEvent.click(
        await screen.findByRole("combobox", { name: "Webhook subscription" }),
      );
      await userEvent.click(
        await screen.findByRole("option", { name: /PagerDuty/ }),
      );
    },
    mine: NOTIFY,
    other: { ...NOTIFY, events: ["succeeded"] },
    otherShown: "succeeded",
    almost: { ...NOTIFY, events: ["failed"] },
    made: "Deployment notification rule added.",
    off: "are not enabled",
  },
  "an access key": {
    route: "access-keys",
    list: (rows) => ({ keys: rows, restartRequired: false }),
    section: "access",
    card: "settings-access-keys",
    button: "access-key-create-btn",
    fill: typeName("access-key-name-input"),
    mine: { name: "worker" },
    other: { name: "older" },
    otherShown: "older",
    almost: { name: "worker-2" },
    made: `There is now an access key "worker", but its secret did not reach this page and is not shown again. ${YOURS} a new secret.`,
    repeated:
      'The access key "worker" was made, but its secret did not reach this page and is not shown again. Rotate it to get a new one.',
    off: "are not enabled",
  },
  "a deploy hook": {
    route: "deploy-hooks",
    list: (rows) => ({ hooks: rows }),
    section: "automation",
    card: "settings-deploy-hooks",
    button: "deploy-hook-create-btn",
    fill: typeName("deploy-hook-name-input"),
    mine: { name: "worker" },
    other: { name: "older" },
    otherShown: "older",
    almost: { name: "worker-2" },
    made: `There is now a deploy hook "worker", but its address and token did not reach this page. ${YOURS} the address and a new token.`,
    off: "are not enabled",
    noKeys: true,
  },
};
const KEYED = Object.entries(THINGS).filter(([, thing]) => !thing.noKeys);
const DATED = new Set(["cron-jobs", "access-keys", "deploy-hooks"]);

/**
 * `line`: "on", or "off" from the sign-in step on. `next` are the fates of the
 * next requests that change something: "lost" (done, no answer, and the
 * connection stays), "cut" (done, and the connection is gone), "never" (does
 * not arrive), an answer, or nothing. `reads` are answers to the next lists.
 */
function serverOf(thing) {
  const server = {
    line: "on",
    next: [],
    reads: [],
    posts: [],
    rows: [{ id: "row-0", createdAt: ago(600), ...thing.other }],
  };
  const receipts = new Map();
  const gone = () => {
    throw new TypeError("Failed to fetch");
  };
  const make = (key, body) => {
    const known = !thing.noKeys && receipts.get(key);
    if (known) return [200, thing.route === "access-keys" ? { key: known } : known];
    const row = {
      id: `row-${server.rows.length + receipts.size + 1}`,
      ...(DATED.has(thing.route) ? { createdAt: ago(0) } : {}),
      ...body,
    };
    server.rows = [...server.rows, row];
    receipts.set(key, row);
    if (thing.route === "access-keys")
      return [201, { key: row, secret: "omk_made_up" }];
    return thing.noKeys
      ? [201, { ...row, url: "https://hooks.test/1", token: "made-up" }]
      : [201, row];
  };
  const rotate = (key, id) => {
    const row = server.rows.find((one) => one.id === id);
    if (receipts.has(key)) return [200, { key: row }];
    Object.assign(row, {
      rotatedAt: ago(0),
      previousSecretExpiresAt: ago(-24 * 60),
    });
    receipts.set(key, row);
    return [200, { key: { ...row }, secret: "omk_rotated" }];
  };
  const answer = async (path, init) => {
    const [, what, id, verb] = path.split("?")[0].split("/").slice(3);
    const method = init?.method ?? "GET";
    if (what === "alerts" && id === "notification-targets")
      return [
        200,
        { targets: [{ id: "sub-1", name: "PagerDuty", channel: "webhook" }] },
      ];
    if (what !== thing.route) return UNKNOWN;
    if (method === "GET") {
      const read = server.reads.shift();
      if (read === "lost") gone();
      return read ?? [200, thing.list(server.rows.map((row) => ({ ...row })))];
    }
    if (method === "DELETE" || verb === "revoke") {
      server.rows = server.rows.filter((row) => row.id !== id);
      return [200, { deleted: id }];
    }
    const key = init.headers["Idempotency-Key"];
    const body = init.body ? JSON.parse(init.body) : {};
    server.posts.push({ key, body });
    const fate = server.next.shift();
    if (Array.isArray(fate)) return fate;
    if (fate === "never") gone();
    const done = verb === "rotate" ? rotate(key, id) : make(key, body);
    if (fate === "cut") server.line = "off";
    if (fate) gone();
    return done;
  };
  const mintAssertion = createAssertionMinter({
    post: async () => {
      if (server.line === "off") throw new Error("Network Error");
      return {
        data: {
          tokenType: "Bearer",
          accessToken: "omega_delegate_test",
          expiresIn: 45,
        },
      };
    },
  });
  return { server, ...realApi(answer, { mintAssertion }) };
}

async function open(thing, change = () => {}, before = serverOf(thing)) {
  const { server, api } = before;
  change(server);
  const view = renderDeployments(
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
  await waitFor(() => expect(card).not.toHaveTextContent("Loading"));
  const button = () => within(card).getByTestId(thing.button);
  return {
    server,
    card,
    /** Another part of the settings, and back. */
    comeBack: () => {
      view.unmount();
      return open(thing, () => {}, before);
    },
    press: async () => {
      await thing.fill?.();
      await userEvent.click(button());
      await waitFor(() => expect(button()).toBeEnabled(), { timeout: 5000 });
    },
    /** How often what the form asks for stands on the server. */
    made: () => server.rows.length - 1,
    keys: () => server.posts.map(({ key }) => key),
  };
}
const confirm = async (testId) => {
  await userEvent.click(screen.getByTestId(testId));
  const submit = await screen.findByTestId(`${testId}-dialog-submit`);
  questionIsRead();
  await userEvent.click(submit);
  vi.useRealTimers();
};

beforeEach(() => {
  forgetOpenWishesForTests();
  Object.assign(session, { state: "ready", code: null, message: null });
});
afterEach(() => {
  vi.useRealTimers();
});

describe.each(Object.entries(THINGS))("%s", (_, thing) => {
  it("is found in the list when only the answer was lost", async () => {
    const page = await open(thing, (server) => (server.next = ["lost"]));
    await page.press();
    expect(page.card).toHaveTextContent(thing.made);
    expect(page.card).not.toHaveTextContent(LOST);
    expect(page.made()).toBe(1);
  });

  it("stays askable when the connection breaks: the rows and the form are still there, and a second press makes no second one", async () => {
    const page = await open(thing, (server) => (server.next = ["cut"]));
    await page.press();
    expect(page.card).toHaveTextContent("It may be made all the same.");
    expect(page.card).not.toHaveTextContent(thing.off);
    expect(page.card).toHaveTextContent(thing.otherShown);
    page.server.line = "on";
    await page.press();
    expect(page.card).toHaveTextContent(thing.repeated ?? thing.made);
    expect(page.made()).toBe(1);
  });

  it("is not said to be made when the connection was gone before the press", async () => {
    const page = await open(thing);
    page.server.line = "off";
    await page.press();
    expect(page.card).not.toHaveTextContent(/may be made|not in the list/);
    expect(page.card).not.toHaveTextContent(thing.off);
    expect(page.card).toHaveTextContent(thing.otherShown);
    expect(page.server.posts).toHaveLength(0);
    page.server.line = "on";
    await page.press();
    expect(page.made()).toBe(1);
  });

  it("is not switched off by a server that restarts", async () => {
    const page = await open(thing);
    page.server.next = [RESTARTING];
    page.server.reads = [RESTARTING];
    await page.press();
    expect(page.card).not.toHaveTextContent(thing.off);
    expect(page.card).toHaveTextContent(thing.otherShown);
  });

  it("is said to be missing on this server only when the server says so", async () => {
    const page = open(thing, (server) => (server.reads = [UNKNOWN]));
    expect((await page).card).toHaveTextContent(thing.off);
  });

  it("is not said to be missing, or not there yet, when the first reading fails", async () => {
    const { card } = await open(thing, (server) => (server.reads = ["lost"]));
    expect(card).toHaveTextContent(LOST);
    expect(card).not.toHaveTextContent(thing.off);
    expect(card).not.toHaveTextContent(/^.*\bNo .*(yet|configured)\b/);
    expect(within(card).getByTestId(thing.button)).toBeEnabled();
  });

  it("is not taken for something that is almost the same", async () => {
    const page = await open(thing, (server) => (server.next = ["never"]));
    page.server.rows.push({ id: "row-7", createdAt: ago(0), ...thing.almost });
    await page.press();
    expect(page.card).toHaveTextContent(
      `${LOST} Check your connection and try again. It is not in the list so far.`,
    );
    expect(page.card).not.toHaveTextContent(thing.made);
  });

  if (DATED.has(thing.route))
    it("is not taken for an older one that came since, a colleague's or one by a slow clock", async () => {
      const page = await open(thing, (server) => (server.next = ["never"]));
      page.server.rows.push({ id: "row-8", createdAt: ago(60), ...thing.mine });
      await page.press();
      expect(page.card).toHaveTextContent(
        "The list has one like it now, from an earlier time by the server's clock: look whether it is yours before you try again.",
      );
      expect(page.card).not.toHaveTextContent(thing.made);
    });

  it("is still known after a look at another part of the settings", async () => {
    const first = await open(thing, (server) => (server.next = ["cut"]));
    await first.press();
    first.server.line = "on";
    const page = await first.comeBack();
    await page.press();
    expect(page.made()).toBe(1);
  });

  it("was not made when the server says that it does not have this any more", async () => {
    const page = await open(thing);
    page.server.next = [
      refusal(503, "this_unavailable", "Not available here."),
    ];
    await page.press();
    expect(page.card).not.toHaveTextContent(/may be made|not in the list/);
  });
});

describe.each(KEYED)("%s, asked for again", (_, thing) => {
  it.each([
    ["too many requests", refusal(429, "rate_limited", "Wait a little.")],
    ["a sign-in that was not confirmed", refusal(401, "unauthorized", "No.")],
  ])("keeps its key over a refusal for %s", async (__, answer) => {
    const page = await open(thing);
    page.server.next = ["lost", answer, answer];
    page.server.reads = ["lost"];
    await page.press();
    expect(page.card).toHaveTextContent(AGAIN);
    await page.press();
    page.server.next = [];
    await page.press();
    expect(new Set(page.keys()).size).toBe(1);
    expect(page.made()).toBe(1);
  });

  it("gets a new key once it was made", async () => {
    const page = await open(thing);
    await page.press();
    page.server.rows = page.server.rows.slice(0, 1);
    await page.press();
    expect(new Set(page.keys()).size).toBe(2);
    expect(page.made()).toBe(1);
  });

  it("is a new wish after the late one was seen and deleted", async () => {
    const page = await open(thing);
    page.server.next = ["never"];
    await page.press();
    expect(page.card).toHaveTextContent("It is not in the list so far.");
    // It was only slow; another change reads the list again and shows it.
    const [{ key, body }] = page.server.posts;
    page.server.rows.push({ id: "late", createdAt: ago(0), ...body });
    await confirm(
      {
        alerts: "alert-delete-row-0",
        "cron-jobs": "cron-delete-row-0",
        notifications: "notification-delete-row-0",
        "access-keys": "access-key-rotate-row-0",
      }[thing.route],
    );
    await waitFor(() =>
      expect(page.card.querySelector('[data-testid$="-row-late"]')).toBeTruthy(),
    );
    await confirm(
      {
        alerts: "alert-delete-late",
        "cron-jobs": "cron-delete-late",
        notifications: "notification-delete-late",
        "access-keys": "access-key-revoke-late",
      }[thing.route],
    );
    await waitFor(() =>
      expect(page.card.querySelector('[data-testid$="-row-late"]')).toBeNull(),
    );
    await page.press();
    expect(page.keys().at(-1)).not.toBe(key);
    expect(page.server.rows.at(-1)).toMatchObject(body);
  });
});

it("makes no second alert when another one is made in between", async () => {
  const page = await open(THINGS["an alert"]);
  page.server.next = ["lost"];
  page.server.reads = ["lost"];
  await page.press();
  await type("alert-threshold-input", "0.7");
  await page.press();
  await type("alert-threshold-input", "0.05");
  await page.press();
  const [first, between, again] = page.keys();
  // The list showed the first one meanwhile, so it was not sent again.
  expect(again).toBeUndefined();
  expect(between).not.toBe(first);
  expect(page.card).toHaveTextContent("Deployment alert rule created.");
  expect(page.server.rows.map((row) => row.threshold)).toEqual([0.5, 0.05, 0.7]);
});

it("knows a notification rule again when its events were ticked in another order", async () => {
  const page = await open(THINGS["a notification rule"]);
  page.server.next = ["lost"];
  page.server.reads = ["lost"];
  await page.press();
  const failed = within(page.card).getByRole("checkbox", { name: /^failed/i });
  await userEvent.click(failed);
  await userEvent.click(failed);
  await page.press();
  expect(new Set(page.keys()).size).toBe(1);
  expect(page.made()).toBe(1);
});

describe("a deploy hook, for which the server keeps no key", () => {
  const hook = THINGS["a deploy hook"];

  it("is looked for in the list before it is asked for again", async () => {
    const page = await open(hook);
    page.server.next = ["lost"];
    page.server.reads = ["lost"];
    await page.press();
    expect(page.card).toHaveTextContent(
      "Trying again on this page looks there first.",
    );
    await page.press();
    expect(page.card).toHaveTextContent(hook.made);
    expect(page.server.posts).toHaveLength(1);
  });

  it("is not asked for again while the list cannot be read", async () => {
    const page = await open(hook);
    page.server.next = ["lost"];
    page.server.reads = ["lost", "lost"];
    await page.press();
    await page.press();
    expect(page.card).toHaveTextContent("So nothing was sent. Try again.");
    expect(page.server.posts).toHaveLength(1);
  });

  it("is asked for again when it is not there", async () => {
    const page = await open(hook);
    page.server.next = ["never"];
    await page.press();
    await page.press();
    expect(page.server.posts).toHaveLength(2);
    expect(page.made()).toBe(1);
  });

  it("may have a new token after a rotation without an answer", async () => {
    const page = await open(hook);
    page.server.next = ["never"];
    await confirm("deploy-hook-rotate-row-0");
    expect(await screen.findByTestId("deploy-hooks-error")).toHaveTextContent(
      "Rotate it again to get one that works.",
    );
  });
});

describe("a new secret for an access key", () => {
  const ROTATE = "access-key-rotate-row-0";
  const words = async (fate, ...reads) => {
    const page = await open(THINGS["an access key"]);
    page.server.next = [fate];
    page.server.reads = reads;
    await confirm(ROTATE);
    const error = await screen.findByTestId("access-keys-error");
    return { page, error };
  };

  it("was made, but did not arrive", async () => {
    const { page, error } = await words("lost");
    expect(error).toHaveTextContent(
      /^"older" has a new secret, but it did not reach this page and is not shown again\. If nobody else made it, rotate the key again to get one\. Programs can go on with the one they had until \S.+; it stops at once when you rotate\.$/,
    );
    // The row and the message give the server's time in the same way.
    const until = absoluteTime(page.server.rows[0].previousSecretExpiresAt);
    expect(error).toHaveTextContent(`had until ${until}; it stops`);
    expect(screen.getByTestId("access-key-row-row-0")).toHaveTextContent(
      `Previous key valid until ${until}`,
    );
  });

  it("was not made", async () => {
    const { error } = await words("never");
    expect(error).toHaveTextContent(
      `The key has no new secret so far. ${AGAIN}`,
    );
  });

  it("does not become two when nobody knows, and it is asked for again", async () => {
    const { page, error } = await words("lost", "lost");
    expect(error).toHaveTextContent(
      `The key may have a new secret all the same. ${AGAIN}`,
    );
    await confirm(ROTATE);
    await waitFor(() =>
      expect(screen.getByTestId("access-keys-error")).toHaveTextContent(
        '"older" has a new secret, but it did not reach this page',
      ),
    );
    expect(new Set(page.keys()).size).toBe(1);
    // Now it is known: the next one is a new one, and arrives.
    await confirm(ROTATE);
    expect(await screen.findByText("omk_rotated")).toBeInTheDocument();
    expect(new Set(page.keys()).size).toBe(2);
  });

  it("was not asked for when the connection was gone before", async () => {
    const page = await open(THINGS["an access key"]);
    page.server.line = "off";
    await confirm(ROTATE);
    expect(await screen.findByTestId("access-keys-error")).not.toHaveTextContent(
      /new secret/,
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
  const { api } = realApi((path) =>
    path.endsWith(`/${thing.route}`)
      ? new Promise((resolve) => (answer = resolve))
      : UNKNOWN,
  );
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
  await waitFor(() => expect(answer).toBeDefined());
  expect(card).toHaveTextContent("Loading");
  expect(card).not.toHaveTextContent(none);
  await act(async () => answer([200, thing.list([])]));
  await waitFor(() => expect(card).toHaveTextContent(none));
});
