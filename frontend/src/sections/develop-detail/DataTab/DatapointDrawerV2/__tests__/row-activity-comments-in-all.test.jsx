// The row panel's Activity, view "All": the row's changes and its comments in
// one list by time. The history read holds row and cell changes only
// (RowActivityEventSerializer), the comments come from their own read
// (CommentThreadSerializer); both answers below have the server's fields.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { withCommentThreads } from "../activityModel";

vi.mock("src/sections/common/Collab/CommentComposer", async () => {
  const { createElement } = await import("react");
  return {
    default: ({ onSubmit }) =>
      createElement(
        "button",
        { onClick: () => onSubmit("Looks **right** to me", { kind: "row" }) },
        "Send comment",
      ),
  };
});

const { default: RowActivityTab } = await import("../RowActivityTab");

const minutesAgo = (n) => new Date(Date.now() - n * 60000).toISOString();

const change = (id, at, over = {}) => ({
  id: String(id),
  type: "edit",
  subject: "cell",
  action: "edit",
  at,
  actor_id: "u1",
  actor: "Asha Rao",
  origin: "write",
  cell_id: "cell-1",
  column_id: "col-1",
  column: "answer",
  before: "4",
  after: "four",
  before_truncated: false,
  after_truncated: false,
  text: "Asha Rao changed answer",
  source: null,
  ...over,
});

const thread = (id, at, over = {}) => ({
  root: {
    id,
    dataset_id: "d1",
    row_id: "r1",
    run_id: null,
    parent_id: null,
    author: { id: "u2", name: "Maya Chen" },
    anchor: { kind: "row" },
    body: `Note ${id}`,
    mentions: [],
    reactions: {},
    resolved: false,
    resolved_by: null,
    resolved_at: null,
    created_at: at,
    edited_at: null,
    deleted: false,
    ...over,
  },
  replies: [],
  can_resolve: true,
  mention_ids: [],
  run_label: null,
});

let events;
let threads;
let hasMore;

const answer = (result) => Promise.resolve({ data: { status: true, result } });

beforeEach(() => {
  hasMore = false;
  events = [
    change(12, minutesAgo(5)),
    change(11, minutesAgo(30), {
      type: "created",
      subject: "row",
      action: "create",
      column: null,
    }),
  ];
  threads = [
    thread("c1", minutesAgo(20), {
      body: "Is @[Asha Rao](user:u1) sure about `four`?",
      anchor: { kind: "field", column_id: "col-1", column_name: "answer" },
    }),
  ];
  vi.spyOn(axios, "get").mockImplementation((url) => {
    if (url.endsWith("/rows/r1/activity/"))
      return answer({
        events,
        next_cursor: hasMore ? "older" : null,
        has_more: hasMore,
      });
    if (url.endsWith("/rows/r1/comments/"))
      return threads
        ? answer({
            threads,
            open: threads.length,
            limits: { body_max: 2000, warn_from: 1800, reactions: [] },
            access: {},
            me: {
              id: "u1",
              name: "Asha Rao",
              is_admin: false,
              perms: { view: true, edit: true },
            },
            run_id: null,
            run_label: null,
          })
        : Promise.reject(new Error("no comments"));
    return answer({ column_config: [] });
  });
  vi.spyOn(axios, "post").mockImplementation((_url, body) => {
    const made = thread("c2", new Date().toISOString(), body);
    threads = [...threads, made];
    return answer(made.root);
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const mount = () => {
  window.history.pushState({}, "", "/dashboard/develop/d1?rowTab=activity");
  render(<RowActivityTab datasetId="d1" rowId="r1" />);
};
const chip = (key) => screen.getByTestId(`activity-chip-${key}`).textContent;
const feed = () => screen.getByTestId("activity-feed").textContent;

describe("Activity, view All", () => {
  it("lists changes and comments by time and counts both", async () => {
    mount();
    await waitFor(() => expect(chip("all")).toBe("All 3"));
    expect(chip("comments")).toBe("Comments 1");
    expect(chip("edits")).toBe("Edits 2");
    const text = feed();
    const at = [
      "Asha Rao changed answer",
      "Maya Chen commented on answer “Is @Asha Rao sure about four?”",
      "Created by Asha Rao",
    ].map((line) => text.indexOf(line));
    expect(at.every((i) => i >= 0)).toBe(true);
    expect([...at].sort((a, b) => a - b)).toEqual(at);
  });

  it("shows a comment written in All at once, on top", async () => {
    mount();
    await waitFor(() => expect(chip("all")).toBe("All 3"));
    fireEvent.click(screen.getByRole("button", { name: "Send comment" }));
    await waitFor(() => expect(feed()).toContain("“Looks right to me”"));
    expect(chip("all")).toBe("All 4");
    expect(chip("comments")).toBe("Comments 2");
    expect(feed().indexOf("Looks right to me")).toBeLessThan(
      feed().indexOf("changed answer"),
    );
  });

  it("gives All no number while the comments are not read", async () => {
    threads = null;
    mount();
    await waitFor(() => expect(chip("edits")).toBe("Edits 2"));
    expect(chip("all")).toBe("All");
    expect(chip("comments")).toBe("Comments");
    expect(feed()).toContain("Asha Rao changed answer");
  });

  it("keeps a comment older than the loaded changes for the older page, and counts it", async () => {
    hasMore = true;
    threads = [thread("c0", minutesAgo(90)), ...threads];
    mount();
    await waitFor(() => expect(chip("all")).toBe("All 4+"));
    expect(chip("comments")).toBe("Comments 2");
    expect(feed()).toContain("sure about four?");
    expect(feed()).not.toContain("Note c0");
  });
});

describe("withCommentThreads", () => {
  it("leaves the history as it is without a comments read", () => {
    expect(withCommentThreads(events, undefined)).toBe(events);
  });

  it("says a deleted or resolved thread and its replies as the list does", () => {
    const [gone] = withCommentThreads(
      [],
      [
        {
          ...thread("c9", minutesAgo(1), {
            deleted: true,
            resolved: true,
            body: "",
          }),
          replies: [thread("c10", minutesAgo(0)).root],
          run_label: "#4A",
        },
      ],
    );
    expect(gone).toMatchObject({
      type: "comment",
      deleted: true,
      resolved: true,
      replies: 1,
      run_label: "#4A",
      excerpt: "",
    });
  });
});
