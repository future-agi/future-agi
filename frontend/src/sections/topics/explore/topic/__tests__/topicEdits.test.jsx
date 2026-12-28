import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  undo: vi.fn(),
  invalidate: vi.fn(),
  snack: vi.fn(),
  close: vi.fn(),
  reread: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => h.snack(...args),
  closeSnackbar: (...args) => h.close(...args),
}));
vi.mock("../../api/editsApi", () => ({
  postTopicEdit: (...args) => h.post(...args),
  undoTopicEdit: (...args) => h.undo(...args),
  editErrorText: (error) => error?.message || "Could not save the change.",
}));
vi.mock("../../observe/observeTopicColumn", () => ({
  rereadTopics: (...args) => h.reread(...args),
}));
vi.mock("../../api/topicsKeys", async (importOriginal) => ({
  ...(await importOriginal()),
  invalidateTopics: (...args) => h.invalidate(...args),
}));

import { LASTING_MS, runTopicEdit, undoTopicChange } from "../topicEdits";

const RESULT = {
  edit_id: "e1",
  taxonomy_version: 2,
  resort: "none",
  topic_ids: ["t1"],
  undo: { op: "undo", edit_id: "e1" },
};

// The Undo button the last message carried, rendered as notistack would.
// Called outside act(): a render inside an open act() isn't committed until
// that act() returns, so the button wouldn't be there to click yet.
function clickUndo() {
  const [, options] = h.snack.mock.calls.at(-1);
  render(<>{options.action("snack-1")}</>);
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
}

beforeEach(() => {
  vi.clearAllMocks();
  h.post.mockResolvedValue(RESULT);
  h.undo.mockResolvedValue({ edit_id: "e2", undo: null });
});

describe("runTopicEdit", () => {
  it("posts the change with its project and lens, then refreshes the project's Topics", async () => {
    const client = { invalidateQueries: vi.fn() };
    const onDone = vi.fn();
    const result = await runTopicEdit({
      client,
      projectId: "p1",
      lens: "want",
      body: { op: "rename", topic_ids: ["t1"], name: "Refund status" },
      message: "Renamed",
      onDone,
    });
    expect(h.post).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      op: "rename",
      topic_ids: ["t1"],
      name: "Refund status",
    });
    expect(h.invalidate).toHaveBeenCalledWith(client, "p1");
    expect(onDone).toHaveBeenCalledWith(RESULT);
    expect(result).toEqual(RESULT);
    expect(h.snack).toHaveBeenCalledWith(
      "Renamed",
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("opens the topic a change made from its toast, beside Undo", async () => {
    const openTopic = vi.fn();
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "add", name: "Flaky test retry" },
      message: "Added",
      openTopic,
    });
    const [, options] = h.snack.mock.calls.at(-1);
    render(<>{options.action("snack-1")}</>);
    expect(screen.getByRole("button", { name: "Undo" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open topic" }));
    expect(openTopic).toHaveBeenCalledWith("t1");
    expect(h.close).toHaveBeenCalledWith("snack-1");
  });

  it("refreshes nothing without a query client", async () => {
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "hide", topic_ids: ["t1"] },
      message: "Hid it",
    });
    expect(h.post).toHaveBeenCalled();
    expect(h.invalidate).not.toHaveBeenCalled();
  });

  it("leaves the kinds in skip unrefreshed", async () => {
    const client = { invalidateQueries: vi.fn() };
    await runTopicEdit({
      client,
      projectId: "p1",
      lens: "want",
      body: { op: "move_session", unit_ids: ["u1"] },
      message: "Moved out",
      skip: ["sessions"],
    });
    expect(h.invalidate).not.toHaveBeenCalled();
    const [{ predicate }] = client.invalidateQueries.mock.calls[0];
    const key = (queryKey) => predicate({ queryKey });
    expect(key(["topics", "p1", "sessions", "t1", {}])).toBe(false);
    expect(key(["topics", "p1", "topic", "t1"])).toBe(true);
    expect(key(["topics", "p1", "overview", "want", {}])).toBe(true);
    expect(key(["topics", "p2", "topic", "t1"])).toBe(false);
  });

  it("writes the message from the result when given a function", async () => {
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "hide", topic_ids: ["t1"] },
      message: (result) => `Done ${result.edit_id}`,
    });
    expect(h.snack.mock.calls[0][0]).toBe("Done e1");
  });

  it("undoes with the change's undo ref and calls onUndone", async () => {
    const client = { invalidateQueries: vi.fn() };
    const onUndone = vi.fn();
    await runTopicEdit({
      client,
      projectId: "p1",
      lens: "want",
      body: { op: "hide", topic_ids: ["t1"] },
      message: "Hid it",
      onUndone,
    });
    h.invalidate.mockClear();
    clickUndo();
    await waitFor(() => expect(onUndone).toHaveBeenCalled());
    expect(h.close).toHaveBeenCalledWith("snack-1");
    expect(h.undo).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      edit_id: "e1",
    });
    expect(h.invalidate).toHaveBeenCalledWith(client, "p1");
    expect(onUndone).toHaveBeenCalled();
  });

  it("says that the undo is on its way until the server answers, and is pressed once", async () => {
    let answer;
    h.undo.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "move_session", unit_ids: ["u1"] },
      message: "Removed",
    });
    clickUndo();
    const undoing = screen.getByRole("button", { name: "Undoing…" });
    expect(undoing).toBeDisabled();
    fireEvent.click(undoing);
    expect(h.undo).toHaveBeenCalledTimes(1);
    expect(h.close).not.toHaveBeenCalled();
    answer({ edit_id: "e2", undo: null });
    await waitFor(() => expect(h.close).toHaveBeenCalledWith("snack-1"));
  });

  it("reads the topics of the sessions it moved again, and once more after Undo", async () => {
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "move_session", unit_ids: ["u1", "u2"] },
      message: "Moved out",
    });
    expect(h.reread.mock.calls).toEqual([["p1", ["u1", "u2"]]]);
    clickUndo();
    await waitFor(() => expect(h.reread).toHaveBeenCalledTimes(2));
    expect(h.reread).toHaveBeenLastCalledWith("p1", ["u1", "u2"]);
  });

  it("draws the change at once, and takes it back on Undo or a failure", async () => {
    const steps = [];
    const optimistic = {
      apply: vi.fn(() => steps.push("apply")),
      revert: vi.fn(() => steps.push("revert")),
    };
    let answer;
    h.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const running = runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "hide", topic_ids: ["t1"] },
      message: "Hid it",
      optimistic,
    });
    // Before the server answers, the row is already gone.
    expect(steps).toEqual(["apply"]);
    answer(RESULT);
    await running;
    clickUndo();
    // Undo puts it back before the undo is sent.
    expect(steps).toEqual(["apply", "revert"]);
    await waitFor(() => expect(h.undo).toHaveBeenCalled());

    // A change the server refuses is taken back.
    steps.length = 0;
    h.post.mockRejectedValue({ statusCode: 409, message: "Still sorting." });
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "hide", topic_ids: ["t1"] },
      message: "Hid it",
      optimistic,
    });
    expect(steps).toEqual(["apply", "revert"]);
  });

  it("keeps a split's or a merge's Undo up while the topics re-sort", async () => {
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "split", topic_ids: ["t1"], parts: [] },
      message: "Split into 3 topics.",
      lasting: true,
    });
    expect(h.snack.mock.calls[0][1].autoHideDuration).toBe(LASTING_MS);
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "rename", topic_ids: ["t1"], name: "Refund state" },
      message: "Renamed",
    });
    expect(h.snack.mock.calls[1][1]).not.toHaveProperty("autoHideDuration");
  });

  it("offers no Undo when the change can't be undone", async () => {
    h.post.mockResolvedValue({ ...RESULT, undo: null });
    await runTopicEdit({
      projectId: "p1",
      lens: "want",
      body: { op: "undo", edit_id: "e0" },
      message: "Undone",
    });
    expect(h.snack.mock.calls[0][1]).not.toHaveProperty("action");
  });

  it("shows the server's reason when the change fails, and nothing else", async () => {
    h.post.mockRejectedValue({ statusCode: 409, message: "Still sorting." });
    const onDone = vi.fn();
    const client = { invalidateQueries: vi.fn() };
    const result = await runTopicEdit({
      client,
      projectId: "p1",
      lens: "want",
      body: { op: "split", topic_ids: ["t1"], parts: [] },
      message: "Split",
      onDone,
    });
    expect(result).toBeNull();
    expect(h.snack).toHaveBeenCalledTimes(1);
    expect(h.snack).toHaveBeenCalledWith("Still sorting.", {
      variant: "error",
    });
    expect(onDone).not.toHaveBeenCalled();
    expect(h.invalidate).not.toHaveBeenCalled();
  });
});

describe("undoTopicChange", () => {
  it("says why an undo was refused, and keeps the change", async () => {
    h.undo.mockRejectedValue({ statusCode: 409, message: "Too late." });
    const onUndone = vi.fn();
    const client = { invalidateQueries: vi.fn() };
    const undone = await undoTopicChange({
      client,
      projectId: "p1",
      lens: "want",
      editId: "e1",
      onUndone,
    });
    expect(undone).toBe(false);
    expect(h.snack).toHaveBeenCalledWith("Too late.", { variant: "error" });
    expect(onUndone).not.toHaveBeenCalled();
    expect(h.invalidate).not.toHaveBeenCalled();
  });
});
