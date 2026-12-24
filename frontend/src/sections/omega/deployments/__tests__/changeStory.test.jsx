import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import RevisionsTab from "../detail/RevisionsTab";
import {
  ID,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
} from "./helpers";
import { session, workspace } from "./session-mock";

const people = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: {
    get: people.get,
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
    request: vi.fn(),
  },
  endpoints: { project: {} },
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner", user: { id: "user-me" } }),
}));
vi.mock("src/sections/omega/code/target", async (importOriginal) => ({
  ...(await importOriginal()),
  currentScope: () => ({ organizationId: "org-1", workspaceId: "ws-1" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const AT = {
  1: "2026-12-24T09:00:00.000Z",
  2: "2026-12-24T10:00:00.000Z",
  3: "2026-12-24T11:00:00.000Z",
};
const WHY = "Version 2 answers in the wrong language.";
const entry = (seq, action, revision, previousRevision, over) => ({
  seq,
  at: AT[seq],
  action,
  revision,
  previousRevision,
  outcome: "live",
  by: "acc_0123",
  ...over,
});
const HISTORY = [
  entry(1, "deploy", 1, null),
  entry(2, "deploy", 2, 1),
  entry(3, "rollback", 1, 2, { reason: WHY }),
];
/** The event the server writes when a change of the history ended. */
const eventFor = ({ at, action, revision, previousRevision, by }, over) => ({
  id: `${ID}:${at}`,
  at,
  actor: by,
  actorDisplayName: null,
  actorHostUserId: null,
  operation: action,
  revision,
  previousRevision,
  changes: null,
  ...over,
});
const CHANGES = {
  env: {
    added: ["DEFAULT_TEAM"],
    removed: ["DEFUALT_TEAM"],
    replaced: ["REGION"],
  },
  secretRefs: { added: ["CRM_KEY"], removed: [] },
  size: { from: "small", to: "medium" },
  studio: { from: false, to: true },
};

async function show({
  history = HISTORY,
  revisions,
  events,
  readsPeople,
} = {}) {
  people.get.mockReset();
  people.get.mockImplementation(
    readsPeople ??
      (async () => ({
        data: {
          total_pages: 1,
          results: [
            { id: "user-ada", name: "Ada Lovelace", email: "ada@example.com" },
            { id: "user-bo", name: "", email: "bo@example.com" },
          ],
        },
      })),
  );
  const read = vi.fn(events ?? (async () => ({ events: [] })));
  renderDeployments(
    <RevisionsTab
      deployment={detailView({
        liveRevision: 1,
        history,
        revisions: revisions ?? [
          revisionView(2, { status: "superseded" }),
          revisionView(1, { status: "live" }),
        ],
      })}
    />,
    { api: { ...fakeApi(), getActivityEvents: read } },
  );
  await waitFor(() => expect(read).toHaveBeenCalled());
  return read;
}
const makerOf = (action, revision) =>
  within(
    screen
      .getAllByTestId("history-entry")
      .find(
        (row) =>
          row.dataset.action === action &&
          row.dataset.revision === `${revision}`,
      ),
  ).queryByTestId("history-maker");
const rowOf = (revision) =>
  screen
    .getAllByTestId("revision-row")
    .find((row) => row.dataset.revision === `${revision}`);

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("Who made a change of a deployment, and why", () => {
  const withMaker = (over) => async () => ({
    events: HISTORY.map((item) => eventFor(item, over)),
  });

  it.each([
    ["the reader", { actorHostUserId: "user-me" }, "you"],
    ["a member with a name", { actorHostUserId: "user-ada" }, "Ada Lovelace"],
    ["a member without one", { actorHostUserId: "user-bo" }, "bo@example.com"],
    ["somebody the server names", { actorDisplayName: "Cy Park" }, "Cy Park"],
    [
      "somebody who left the organization",
      { actorHostUserId: "user-gone" },
      "somebody with access",
    ],
    ["an account nobody names", {}, "somebody with access"],
    ["an access key", { actor: "key_01" }, "an access key"],
    ["the server", { actor: "system:auto-rollback" }, "the server"],
  ])("names %s, and says the reason", async (_, over, who) => {
    await show({ events: withMaker(over) });
    await waitFor(() =>
      expect(makerOf("rollback", 1)).toHaveTextContent(
        new RegExp(`^By ${who}\\. Reason: ${WHY}$`),
      ),
    );
    expect(makerOf("deploy", 2)).toHaveTextContent(new RegExp(`^By ${who}$`));
    expect(screen.getByTestId("deployment-history")).not.toHaveTextContent(
      /acc_|key_01|system:|user-/,
    );
  });

  it("asks the organization for names only when somebody else made a change", async () => {
    await show({ events: withMaker({ actorHostUserId: "user-me" }) });
    await waitFor(() =>
      expect(makerOf("rollback", 1)).toHaveTextContent("By you"),
    );
    expect(people.get).not.toHaveBeenCalled();
  });

  it("looks for a name on the next page of members", async () => {
    await show({
      events: withMaker({ actorHostUserId: "user-zoe" }),
      readsPeople: async (_url, { params }) => ({
        data: {
          total_pages: 2,
          results:
            params.page === 2 ? [{ id: "user-zoe", name: "Zoe Last" }] : [],
        },
      }),
    });
    await waitFor(() =>
      expect(makerOf("rollback", 1)).toHaveTextContent("By Zoe Last"),
    );
  });

  it("says who asked for a cancel", async () => {
    const history = [
      HISTORY[0],
      entry(2, "deploy", 2, 1, { outcome: "cancelled" }),
    ];
    await show({
      history,
      events: async () => ({
        events: history.map((item) =>
          eventFor(item, { actorHostUserId: "user-ada" }),
        ),
      }),
    });
    await waitFor(() =>
      expect(makerOf("deploy", 2)).toHaveTextContent(
        /^Cancelled by Ada Lovelace$/,
      ),
    );
  });

  it.each([
    [
      "the activity cannot be read",
      async () => {
        throw new Error("Try again.");
      },
    ],
    [
      "an older server sends no user IDs",
      withMaker({ actorHostUserId: undefined }),
    ],
  ])(
    "still says the reason, and claims nothing about people, when %s",
    async (_, events) => {
      await show({ events });
      expect(makerOf("rollback", 1)).toHaveTextContent(
        new RegExp(`^Reason: ${WHY}$`),
      );
      expect(makerOf("deploy", 2)).toBeNull();
    },
  );
});

describe("Which settings a revision changed", () => {
  const deployed = (changes) => async () => ({
    events: HISTORY.map((item) =>
      eventFor(item, {
        changes:
          item.action === "deploy" && item.revision === 2 ? changes : null,
      }),
    ),
  });

  it("names each one in words, also one with only a new value", async () => {
    await show({ events: deployed(CHANGES) });
    await waitFor(() =>
      expect(
        within(rowOf(2)).getByTestId("revision-changes"),
      ).toHaveTextContent(
        /^Changed from revision 1: .*DEFAULT_TEAM added, REGION has a new value, DEFUALT_TEAM removed, CRM_KEY added \(secret\), size small to medium, Studio page on$/,
      ),
    );
    // The first revision changed nothing: there was none before it.
    expect(within(rowOf(1)).queryByTestId("revision-changes")).toBeNull();
  });

  it("names those it can see by itself without the activity", async () => {
    await show({
      revisions: [
        revisionView(2, {
          status: "superseded",
          env: { DEFAULT_TEAM: "[redacted]", REGION: "[redacted]" },
          secretRefs: ["CRM_KEY"],
        }),
        revisionView(1, {
          status: "live",
          env: { DEFUALT_TEAM: "[redacted]", REGION: "[redacted]" },
        }),
      ],
      events: async () => {
        throw new Error("Try again.");
      },
    });
    const words = within(rowOf(2)).getByTestId("revision-changes");
    expect(words).toHaveTextContent(
      "CRM_KEY added (secret), DEFAULT_TEAM added, DEFUALT_TEAM removed",
    );
    expect(words).not.toHaveTextContent("REGION");
  });

  it("says when an old revision went live again, not only when it was deployed", async () => {
    await show({
      revisions: [
        revisionView(2, { status: "superseded" }),
        revisionView(1, {
          status: "live",
          createdAt: new Date(Date.now() - 11 * 60_000).toISOString(),
          liveAt: new Date(Date.now() - 34_000).toISOString(),
        }),
      ],
    });
    expect(rowOf(1)).toHaveTextContent(
      "Went live just now · deployed 11 min ago",
    );
    expect(rowOf(2)).toHaveTextContent(/Deployed \d+ min ago|Deployed 1 h ago/);
  });

  // The server never shows a value, so an equal name says nothing about it.
  it("does not say that the settings match when only the names do", async () => {
    const same = { env: { REGION: "[redacted]" }, secretRefs: [] };
    const bundle = {
      sha256: "a".repeat(64),
      contentSha256: "c".repeat(64),
      size: 10,
      files: 4,
    };
    await show({
      revisions: [
        revisionView(2, { status: "superseded", ...same, bundle }),
        revisionView(1, { status: "live", ...same, bundle }),
      ],
    });
    await userEvent.click(within(rowOf(2)).getByTestId("revision-diff-toggle"));
    expect(screen.getByTestId("revision-diff-panel")).toHaveTextContent(
      "The values of variables are not shown here and can differ.",
    );
  });
});
