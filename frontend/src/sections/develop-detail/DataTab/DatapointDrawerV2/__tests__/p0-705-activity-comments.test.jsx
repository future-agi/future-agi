// P0: the Row view's Activity tab hosts two claims that lanes
// make real separately. Comments (dataset.collab.comments) own the threads,
// the Comments chip and the composer; the history (dataset.rowExtras.activity)
// owns the feed, its filter chips and the rows/{row}/activity read. Each
// claim alone gives a working tab; both together keep today's tab.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import {
  rowTabShownIn,
  setLaunchOverrideForTest,
} from "src/launch/launchSwitch";

const calls = vi.hoisted(() => ({ history: [], comments: [] }));
let events = [];
let threads = [];

vi.mock("src/api/develop/row-view", async (importOriginal) => ({
  ...(await importOriginal()),
  useRowActivity: (datasetId, rowId, options) => {
    calls.history.push(options);
    const on = options?.enabled !== false;
    return {
      data: on ? events : undefined,
      isLoading: false,
      isError: false,
    };
  },
}));
vi.mock("src/api/develop/row-collab", async (importOriginal) => ({
  ...(await importOriginal()),
  useRowComments: (datasetId, rowId, options) => {
    calls.comments.push(options);
    const on = threads && options?.enabled !== false;
    return { data: on ? { threads } : undefined };
  },
  usePostComment: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("src/sections/common/Collab/CommentThread", async () => {
  const { createElement } = await import("react");
  return {
    default: ({ status }) =>
      createElement("div", { "data-testid": "threads", "data-status": status }),
  };
});
vi.mock("src/sections/common/Collab/CommentComposer", async () => {
  const { createElement } = await import("react");
  return {
    default: () => createElement("div", { "data-testid": "pinned-composer" }),
  };
});
vi.mock("src/sections/common/RowPanel/ActivityList", async () => {
  const { createElement } = await import("react");
  return {
    default: ({ events: list, onOpenComment }) =>
      createElement(
        "ul",
        {
          "data-testid": "history",
          "data-comment-door": onOpenComment ? "yes" : "no",
        },
        list.map((e) => createElement("li", { key: e.id }, e.type)),
      ),
  };
});

const { default: RowActivityTab } = await import("../RowActivityTab");

const AT = new Date().toISOString();
// A launch build that decides by the claims: unreleased parts hidden, so
// the registry's gates decide (as shipped the switch shows every part).
const claims = (...ids) => ({
  launch: true,
  experimentsBasic: false,
  madeReal: ids,
  showUnreleased: false,
});
// The tab's own comments read asks for every run's threads.
const tabCommentsRead = () => calls.comments.filter((o) => o?.runId === "all");

const mount = (search = "") => {
  window.history.pushState({}, "", `/dashboard/develop/d1${search}`);
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <RowActivityTab datasetId="d1" rowId="r1" />
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  calls.history.length = 0;
  calls.comments.length = 0;
  events = [{ id: "e1", type: "run", at: AT }];
  threads = [
    { id: "t1", resolved: false, deleted: false },
    { id: "t2", resolved: true, deleted: false },
    { id: "t3", resolved: false, deleted: true },
  ].map((root) => ({ root: { ...root, created_at: AT }, replies: [] }));
  vi.spyOn(axios, "get").mockResolvedValue({
    data: { result: { column_config: [] } },
  });
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  vi.restoreAllMocks();
});

describe("P0 705: the Activity tab is shown by either claim", () => {
  it("shows the tab for comments, the history, or both, and as shipped with no claim", () => {
    setLaunchOverrideForTest(claims());
    const tab = (...ids) =>
      rowTabShownIn("activity", { ...claims(), madeReal: new Set(ids) });
    // Comments and the history ship shown, so the tab shows with no claim.
    expect(tab()).toBe(true);
    expect(tab("dataset.collab.comments")).toBe(true);
    expect(tab("dataset.rowExtras.activity")).toBe(true);
    expect(tab("dataset.collab.comments", "dataset.rowExtras.activity")).toBe(
      true,
    );
    // The shared host follows its parts.
    expect(tab("dataset.rowTab.activity")).toBe(true);
  });
});

describe("P0 705: RowActivityTab per claim", () => {
  it("a comments claim alone: the history and the comments both show, as shipped", () => {
    setLaunchOverrideForTest(claims("dataset.collab.comments"));
    mount("?row=r1&rowTab=activity&rcs=open");
    expect(calls.history.at(-1)?.enabled).not.toBe(false);
    expect(screen.getByTestId("activity-chip-comments")).toBeTruthy();
    expect(screen.getByTestId("activity-chip-runs")).toBeTruthy();
    expect(screen.getByTestId("history").textContent).toBe(
      "runcommentcommentcomment",
    );
    expect(screen.getByTestId("pinned-composer")).toBeTruthy();
  });

  it("the comments view of a comments claim alone: the threads with their counts", () => {
    setLaunchOverrideForTest(claims("dataset.collab.comments"));
    mount("?row=r1&rowTab=activity&ract=comments&rcs=open");
    expect(screen.getByTestId("threads").dataset.status).toBe("open");
    expect(screen.getByTestId("comment-status-open").textContent).toBe(
      "Open 1",
    );
    expect(screen.getByTestId("comment-status-all").textContent).toBeTruthy();
  });

  it("a history claim alone: the feed and chips, and the comment part as shipped", () => {
    setLaunchOverrideForTest(claims("dataset.rowExtras.activity"));
    mount("?row=r1&rowTab=activity&ract=comments");
    expect(calls.history.at(-1)?.enabled).not.toBe(false);
    expect(screen.getByTestId("activity-chip-runs")).toBeTruthy();
    expect(screen.getByTestId("activity-chip-comments")).toBeTruthy();
    expect(screen.getByTestId("threads")).toBeTruthy();
  });

  it("both claims: today's tab (Comments chip, feed with comments, composer)", () => {
    setLaunchOverrideForTest(
      claims("dataset.collab.comments", "dataset.rowExtras.activity"),
    );
    mount("?row=r1&rowTab=activity");
    expect(calls.history.at(-1)?.enabled).not.toBe(false);
    // The comment counts come from the threads (the Row view's own read, every
    // run's threads).
    expect(tabCommentsRead().every((o) => o.enabled !== false)).toBe(true);
    expect(screen.getByTestId("activity-chip-comments")).toBeTruthy();
    expect(screen.getByTestId("activity-chip-runs")).toBeTruthy();
    const history = screen.getByTestId("history");
    expect(history.textContent).toBe("runcommentcommentcomment");
    expect(history.dataset.commentDoor).toBe("yes");
    expect(screen.getByTestId("pinned-composer")).toBeTruthy();
  });

  it("a prototype or unit-test build keeps the full tab", () => {
    mount("?row=r1&rowTab=activity&ract=comments&rcs=resolved");
    expect(calls.history.at(-1)?.enabled).not.toBe(false);
    expect(screen.getByTestId("activity-chip-comments")).toBeTruthy();
    expect(screen.getByTestId("threads").dataset.status).toBe("resolved");
    // Status counts read the threads (one open).
    expect(screen.getByTestId("comment-status-open").textContent).toBe(
      "Open 1",
    );
  });

  // The history lists row and cell changes only (row_activity.py).
  it("counts the comments from the threads, which the history never lists", () => {
    events = [{ id: "e1", type: "edit", at: AT }];
    threads = ["t1", "t2"].map((id) => ({
      root: { id, resolved: false, deleted: false },
      replies: [],
    }));
    mount("?row=r1&rowTab=activity&ract=comments");
    const text = (id) => screen.getByTestId(id).textContent;
    expect(text("activity-chip-comments")).toBe("Comments 2");
    expect(text("activity-chip-edits")).toBe("Edits 1");
    expect(text("comment-status-open")).toBe("Open 2");
    expect(text("comment-status-resolved")).toBe("Resolved 0");
    expect(text("comment-status-all")).toBe("All 2");
  });

  it("counts the threads shown, not the history, which lists no comments", () => {
    events = [{ id: "e1", type: "edit", at: AT }];
    mount("?row=r1&rowTab=activity&ract=comments");
    const text = (id) => screen.getByTestId(id).textContent;
    expect(text("activity-chip-comments")).toBe("Comments 3");
    expect(text("activity-chip-edits")).toBe("Edits 1");
    expect(text("comment-status-open")).toBe("Open 1");
    expect(text("comment-status-resolved")).toBe("Resolved 1");
    expect(text("comment-status-all")).toBe("All 3");
  });

  it("shows no count until the threads are read", () => {
    threads = undefined;
    mount("?row=r1&rowTab=activity&ract=comments");
    const text = (id) => screen.getByTestId(id).textContent;
    expect(text("activity-chip-comments")).toBe("Comments");
    expect(text("comment-status-open")).toBe("Open");
    expect(text("comment-status-all")).toBe("All");
  });
});
