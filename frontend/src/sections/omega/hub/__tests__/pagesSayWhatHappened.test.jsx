import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";

import official from "../__fixtures__/entry-official.json";
import meMaintainer from "../__fixtures__/me-maintainer.json";
import meUser from "../__fixtures__/me-user.json";
import review from "../__fixtures__/review-submission.json";
import rules from "../__fixtures__/rules.json";
import versions from "../__fixtures__/versions.json";
import HubBlocklistPage from "../HubBlocklistPage";
import HubBrowsePage from "../HubBrowsePage";
import HubEntryPage from "../HubEntryPage";
import HubPicksPage from "../HubPicksPage";
import HubPublishersPage from "../HubPublishersPage";
import HubSubmissionPage from "../HubSubmissionPage";
import ModerateMenu from "../components/ModerateMenu";
import { PublisherProfile } from "../components/PublisherSettings";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

// A Hub page says what happened: a full list is never called empty, an action
// that failed says so, one that cannot be undone asks first, and nobody who is
// signed in is told to sign in.

const API = "/omega-hub/v1";
const capabilities = [
  "get",
  "/api/capabilities/",
  capabilitiesAnswer({ parts: [] }),
];
const FAILED = { error: {} };
// A read that failed is tried again before the page says so.
const SLOW = { timeout: 8000 };
const sent = (method) => calls.filter((call) => call.method === method);

beforeEach(() => vi.stubEnv("VITE_OMEGA_CONSOLE", "1"));
afterEach(() => vi.unstubAllEnvs());

describe("Browse, at a page past the end", () => {
  // The server's own answer (omega_hub/api/base.py paginate): the total, with
  // no rows once the page number is past the last page.
  const serve = (total) =>
    respond([
      capabilities,
      [
        "get",
        `${API}/entries`,
        ({ config }) => {
          const page = Number(config.params.page) || 1;
          const size = config.params.page_size;
          const left = Math.max(0, Math.min(size, total - (page - 1) * size));
          return {
            count: total,
            results: Array.from({ length: left }, (_, i) => ({
              ...structuredClone(official),
              ref: `maker/entry-${page}-${i}`,
              name: `entry-${page}-${i}`,
              title: `Entry ${page}.${i}`,
            })),
            facets: { kinds: { agent: total } },
            sort: "new",
          };
        },
      ],
      ["get", `${API}/picks`, []],
      ["get", `${API}/tags`, []],
      ["get", `${API}/rules`, rules],
      ["get", `${API}/me`, meUser],
    ]);

  it("goes to the only page when all entries fit on one", async () => {
    serve(5);
    renderAt(<HubBrowsePage />, { at: "/dashboard/hub?page=2" });
    expect((await screen.findAllByTestId("hub-entry-card")).length).toBe(5);
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/dashboard\/hub$/,
    );
    expect(document.body).not.toHaveTextContent("The Hub has no entries");
  });

  it("goes to the last page, and keeps a search", async () => {
    serve(50);
    renderAt(<HubBrowsePage />, { at: "/dashboard/hub?q=entry&page=99" });
    expect((await screen.findAllByTestId("hub-entry-card")).length).toBe(2);
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/hub?q=entry&page=2",
    );
  });

  it("still calls an empty Hub empty", async () => {
    serve(0);
    renderAt(<HubBrowsePage />, { at: "/dashboard/hub?page=2" });
    expect(
      await screen.findByText("The Hub has no entries"),
    ).toBeInTheDocument();
  });
});

describe("Publishers", () => {
  const serve = (total) =>
    respond([
      capabilities,
      [
        "get",
        `${API}/publishers`,
        ({ config }) => {
          const page = Number(config.params.page) || 1;
          const size = config.params.page_size;
          const left = Math.max(0, Math.min(size, total - (page - 1) * size));
          return {
            count: total,
            results: Array.from({ length: left }, (_, i) => ({
              handle: `maker-${(page - 1) * size + i + 1}`,
              displayName: `Maker ${(page - 1) * size + i + 1}`,
              tier: "community",
              entryCount: 1,
              firstPublishedAt: "2026-11-11",
            })),
          };
        },
      ],
      ["get", `${API}/me`, meUser],
    ]);

  it("says how many there are and reaches the ones after the 60th", async () => {
    serve(67);
    renderAt(<HubPublishersPage />, { at: "/dashboard/hub/publishers" });
    expect((await screen.findAllByTestId("hub-publisher-row")).length).toBe(60);
    expect(screen.getByTestId("hub-publishers-count")).toHaveTextContent(
      "67 publishers",
    );
    fireEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    expect(await screen.findByText("Maker 67")).toBeInTheDocument();
    expect(screen.getAllByTestId("hub-publisher-row").length).toBe(7);
    expect(screen.getByTestId("location")).toHaveTextContent("?page=2");
  });

  it("a tier starts at its first page, and one page has no page buttons", async () => {
    serve(3);
    renderAt(<HubPublishersPage />, { at: "/dashboard/hub/publishers?page=4" });
    expect((await screen.findAllByTestId("hub-publisher-row")).length).toBe(3);
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/dashboard\/hub\/publishers$/,
    );
    expect(screen.queryByRole("button", { name: /page 1/ })).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "Verified publisher" }));
    expect(screen.getByTestId("location")).toHaveTextContent("?tier=verified");
  });
});

describe("Like, while it is not known who is looking", () => {
  const ENTRY = `${API}/entries/future-agi/first-agent`;
  const serve = (me) =>
    respond([
      capabilities,
      ["get", ENTRY, structuredClone(official)],
      ["get", `${ENTRY}/versions`, versions],
      ["get", `${ENTRY}/remixes`, []],
      ["get", `${API}/rules`, rules],
      me,
    ]);
  const open = () =>
    renderAt(<HubEntryPage />, {
      path: "/dashboard/hub/:publisher/:name/:tab?",
      at: "/dashboard/hub/future-agi/first-agent",
    });

  it("waits as Like, and never tells a signed-in person to sign in", async () => {
    let answer;
    serve([
      "get",
      `${API}/me`,
      () =>
        new Promise((resolve) => {
          answer = () => resolve(meUser);
        }),
    ]);
    open();
    const like = await screen.findByTestId("hub-like-button");
    expect(like).toHaveTextContent(/^Like/);
    expect(like).toBeDisabled();
    answer();
    await waitFor(() => expect(like).toBeEnabled());
  });

  it("says that the account did not load, and tries again", async () => {
    serve(["get", `${API}/me`, FAILED, 500]);
    open();
    const like = await screen.findByTestId("hub-like-button");
    await waitFor(
      () =>
        expect(like).toHaveTextContent("Your account did not load. Try again"),
      SLOW,
    );
    expect(document.body).not.toHaveTextContent("Sign in to like");
    serve(["get", `${API}/me`, meUser]);
    fireEvent.click(like);
    await waitFor(() => expect(like).toHaveTextContent(/^Like/));
    await waitFor(() => expect(like).toBeEnabled());
    expect(sent("post")).toEqual([]);
  });
});

describe("Maintainer actions that fail say so", () => {
  const PICK = {
    id: "p1",
    entry: "maker/entry",
    week: "2026-12-21",
    why: "It reads a table and explains it.",
  };
  const BLOCK = {
    id: "b1",
    entry: "maker/entry",
    version: "1.0.0",
    category: "malicious",
    addedAt: "2026-12-20T10:00:00Z",
    liftedAt: null,
  };

  it("a pick somebody else removed goes from the list, with the reason", async () => {
    let rows = [PICK];
    respond([
      capabilities,
      ["get", `${API}/me`, meMaintainer],
      ["get", `${API}/review/picks`, () => rows],
      ["delete", `${API}/review/picks/p1`, FAILED, 404],
    ]);
    renderAt(<HubPicksPage />);
    const remove = await screen.findByRole("button", { name: "Remove" });
    rows = [];
    fireEvent.click(remove);
    expect(
      await screen.findByText(/That pick was already removed/),
    ).toBeInTheDocument();
    expect(await screen.findByText("No picks yet")).toBeInTheDocument();
  });

  it("a pick that could not be removed stays, with a message", async () => {
    respond([
      capabilities,
      ["get", `${API}/me`, meMaintainer],
      ["get", `${API}/review/picks`, [PICK]],
      ["delete", `${API}/review/picks/p1`, FAILED, 500],
    ]);
    renderAt(<HubPicksPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Remove" }));
    expect(
      await screen.findByText(/The pick was not removed/),
    ).toBeInTheDocument();
    expect(screen.getByText("maker/entry")).toBeInTheDocument();
  });

  it("Lift asks first, and a failure stays in the box", async () => {
    let fails = true;
    respond([
      capabilities,
      ["get", `${API}/me`, meMaintainer],
      ["get", `${API}/review/blocklist`, [BLOCK]],
      [
        "post",
        `${API}/review/blocklist/b1/lift`,
        () =>
          fails
            ? Promise.reject(Object.assign(new Error(), { statusCode: 500 }))
            : { ...BLOCK, liftedAt: "2026-12-23T10:00:00Z" },
      ],
    ]);
    renderAt(<HubBlocklistPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Lift" }));
    const box = await screen.findByRole("dialog");
    expect(box).toHaveTextContent(
      "maker/entry@1.0.0 may be installed and run again",
    );
    expect(sent("post")).toEqual([]);
    const lift = within(box).getByRole("button", {
      name: "Lift the block",
    });
    fireEvent.click(lift);
    expect(
      await within(box).findByText(/The block was not lifted/),
    ).toBeInTheDocument();
    fails = false;
    fireEvent.click(lift);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("likers that did not load are not 'nobody'", async () => {
    const LIKERS = `${API}/review/entries/future-agi/first-agent/likers`;
    respond([["get", LIKERS, FAILED, 500]]);
    renderAt(
      <ModerateMenu entry={structuredClone(official)} version="1.0.0" />,
    );
    fireEvent.click(screen.getByTestId("hub-moderate-button"));
    fireEvent.click(await screen.findByText("Show likers"));
    const box = await screen.findByRole("dialog");
    expect(
      await within(box).findByText("The likers did not load", {}, SLOW),
    ).toBeInTheDocument();
    expect(box).not.toHaveTextContent("Nobody has liked this entry");
    respond([
      [
        "get",
        LIKERS,
        [{ user: "pat@example.test", at: "2026-12-20T10:00:00Z" }],
      ],
    ]);
    fireEvent.click(within(box).getByRole("button", { name: "Try again" }));
    expect(
      await within(box).findByText(/pat@example.test/),
    ).toBeInTheDocument();
  });
});

describe("Withdraw this submission", () => {
  const PATH = `${API}/submissions/s1`;
  const row = {
    ...structuredClone(review),
    id: "s1",
    status: "in_review",
    timeline: [],
  };

  it("asks first and says what is lost", async () => {
    let status = "in_review";
    respond([
      capabilities,
      ["get", `${API}/me`, meUser],
      ["get", `${API}/submissions`, []],
      ["get", PATH, () => ({ ...row, status })],
      [
        "post",
        `${PATH}/withdraw`,
        () => {
          status = "withdrawn";
          return { ...row, status };
        },
      ],
    ]);
    renderAt(<HubSubmissionPage />, {
      path: "/dashboard/hub/submissions/:id",
      at: "/dashboard/hub/submissions/s1",
    });
    fireEvent.click(await screen.findByTestId("hub-withdraw"));
    let box = await screen.findByRole("dialog");
    expect(box).toHaveTextContent(
      "It loses its place in the review queue. This cannot be undone.",
    );
    fireEvent.click(within(box).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent("post")).toEqual([]);

    fireEvent.click(screen.getByTestId("hub-withdraw"));
    box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByTestId("hub-withdraw-confirm"));
    await waitFor(() => expect(sent("post")).toHaveLength(1));
    await waitFor(() =>
      expect(screen.queryByTestId("hub-withdraw")).toBeNull(),
    );
  });

  it("is refused when an answer came since then, and the page shows that answer", async () => {
    let status = "in_review";
    const unread = "This upload has an answer that you have not seen yet.";
    respond([
      capabilities,
      ["get", `${API}/me`, meUser],
      ["get", `${API}/submissions`, []],
      ["get", PATH, () => ({ ...row, status })],
      [
        "post",
        `${PATH}/withdraw`,
        () => {
          status = "changes_requested";
          throw { error: { message: unread }, statusCode: 409 };
        },
      ],
    ]);
    renderAt(<HubSubmissionPage />, {
      path: "/dashboard/hub/submissions/:id",
      at: "/dashboard/hub/submissions/s1",
    });
    fireEvent.click(await screen.findByTestId("hub-withdraw"));
    const box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByTestId("hub-withdraw-confirm"));
    expect(await within(box).findByText(unread)).toBeInTheDocument();
    expect(sent("post")[0].data).toEqual({ seenStatus: "in_review" });
    await waitFor(() =>
      expect(box).toHaveTextContent("It leaves “Needs you”"),
    );
  });
});

describe("A publisher's picture", () => {
  it("says that it was saved", async () => {
    const publisher = {
      handle: "maker",
      displayName: "Maker",
      tier: "community",
      avatarUrl: "https://registry.example.test/avatar?v=1",
    };
    respond([
      ["get", `${API}/me`, { ...meUser, publishers: [publisher] }],
      ["post", `${API}/publishers/maker/avatar`, publisher],
    ]);
    const { container } = renderAt(<PublisherProfile publisher={publisher} />);
    fireEvent.click(screen.getByRole("button", { name: "Edit profile" }));
    fireEvent.change(container.querySelector('input[type="file"]'), {
      target: {
        files: [new File(["x"], "new.png", { type: "image/png" })],
      },
    });
    expect(await screen.findByText("Picture saved.")).toBeInTheDocument();
  });
});
