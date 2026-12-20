import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn() }));
const paths = vi.hoisted(() => ({ apiPath: vi.fn() }));

vi.mock("src/utils/axios", () => ({ default: http }));
vi.mock("src/api/contracts/api-surface", () => ({ apiPath: paths.apiPath }));

import {
  EDIT_FALLBACK,
  editErrorText,
  postTopicEdit,
  undoTopicEdit,
} from "../editsApi";

const RESULT = {
  edit_id: "e1",
  taxonomy_version: 3,
  resort: "none",
  topic_ids: ["t1"],
  undo: { op: "undo", edit_id: "e1" },
};

beforeEach(() => {
  vi.clearAllMocks();
  paths.apiPath.mockImplementation((template) => template);
  http.post.mockResolvedValue({ data: { status: true, result: RESULT } });
});

describe("postTopicEdit", () => {
  it("posts the body to the edits endpoint by its contract template", async () => {
    const body = {
      project_id: "p1",
      lens: "want",
      op: "rename",
      topic_ids: ["t1"],
      name: "Refund status",
    };
    await expect(postTopicEdit(body)).resolves.toEqual(RESULT);
    expect(paths.apiPath).toHaveBeenCalledWith("/tracer/topics/edits/");
    expect(http.post).toHaveBeenCalledWith("/tracer/topics/edits/", body);
  });

  it("returns null when the server sends no result", async () => {
    http.post.mockResolvedValue({ data: { status: true } });
    await expect(postTopicEdit({ op: "hide" })).resolves.toBeNull();
  });
});

describe("undoTopicEdit", () => {
  it("posts the undo op with the project, lens and edit id", async () => {
    await undoTopicEdit({ project_id: "p1", lens: "want", edit_id: "e1" });
    expect(http.post).toHaveBeenCalledWith("/tracer/topics/edits/", {
      project_id: "p1",
      lens: "want",
      op: "undo",
      edit_id: "e1",
    });
  });
});

describe("editErrorText", () => {
  it.each([
    ["still_sorting", "This topic is still sorting."],
    ["list_lens", "Topics in this grouping come from its list."],
    ["needs_sorting", "Sorting isn't available in this build."],
    ["undo_expired", "Changes can be undone for 24 hours."],
    [
      "undo_stale",
      "This topic changed after that. Undo the newer change first.",
    ],
    ["already_undone", "That change was already undone."],
  ])("gives the server's message for %s", (code, message) => {
    expect(editErrorText({ statusCode: 409, code, message })).toBe(message);
  });

  it("gives the server's message for a missing permission", () => {
    expect(
      editErrorText({
        statusCode: 403,
        message: "You do not have permission to perform this action.",
      }),
    ).toBe("You do not have permission to perform this action.");
  });

  it("reads the message from an axios response too", () => {
    expect(
      editErrorText({
        response: {
          status: 409,
          data: { code: "undo_expired", message: "Too late." },
        },
      }),
    ).toBe("Too late.");
  });

  it("falls back to a retry line", () => {
    expect(EDIT_FALLBACK).toBe("Could not save the change. Try again.");
    expect(editErrorText({ statusCode: 500, message: "Traceback" })).toBe(
      EDIT_FALLBACK,
    );
    expect(editErrorText(new Error("Network Error"))).toBe(EDIT_FALLBACK);
    expect(editErrorText({ statusCode: 409 })).toBe(EDIT_FALLBACK);
    expect(editErrorText(null)).toBe(EDIT_FALLBACK);
  });
});
