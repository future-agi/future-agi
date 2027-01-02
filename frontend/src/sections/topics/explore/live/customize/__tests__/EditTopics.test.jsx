import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  run: vi.fn(),
  history: null,
  suggest: vi.fn(),
  preview: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../../topic/topicEdits", () => ({
  runTopicEdit: (...args) => h.run(...args),
}));
vi.mock("../customizeApi", () => ({
  useEditHistory: () => h.history,
  suggestSplit: (...args) => h.suggest(...args),
  previewOwnTopic: (...args) => h.preview(...args),
}));

import EditTopics from "../EditTopics";

const theme = createTheme({ palette: palette("light"), typography });
const outcomes = (n) => ({
  resolved: n - 2,
  partial: 0,
  escalated: 1,
  unresolved: 1,
});
const TOPICS = [
  { id: "a", name: "Refunds", sessions: 10, outcomes: outcomes(10) },
  { id: "b", name: "Billing", sessions: 30, outcomes: outcomes(30) },
  {
    id: "c",
    name: "Price match",
    sessions: 4,
    outcomes: outcomes(4),
    sorting: { done: 1, total: 4 },
  },
  { id: "o", name: "Other", sessions: 6, outcomes: outcomes(6) },
];
const LENS = { id: "want", name: "What users want", mode: "auto" };

function setup(props = {}) {
  const onDone = vi.fn();
  const onOrder = vi.fn();
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <EditTopics
          projectId="p1"
          lens={LENS}
          topics={TOPICS}
          measure={{ id: "resolution_rate", label: "Resolved", unit: "pct" }}
          units={{ one: "session", many: "sessions" }}
          onDone={onDone}
          onOrder={onOrder}
          {...props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return { onDone, onOrder };
}
// What the last change sent: its body and its message.
const lastEdit = () => h.run.mock.calls.at(-1)[0];

beforeEach(() => {
  vi.clearAllMocks();
  h.history = {
    data: { version: 3, edits: [] },
    refetch: vi.fn().mockResolvedValue({ data: { version: 3 } }),
  };
  h.run.mockImplementation(async (args) => {
    const result = { edit_id: "e1", taxonomy_version: 4 };
    args.onDone?.(result);
    return result;
  });
});

describe("Edit topics", () => {
  it("names the grouping in a banner and selects rows instead of opening them", () => {
    setup();
    expect(screen.getByText("Editing What users want")).toBeVisible();
    expect(
      screen.getAllByText("Changes apply to all past and new sessions.")[0],
    ).toBeVisible();
    fireEvent.click(screen.getByText("Refunds"));
    expect(screen.getByText("1 selected")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Merge/ })).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select Billing" }));
    expect(screen.getByText("2 selected")).toBeVisible();
    expect(screen.getByRole("button", { name: "Merge 2" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.queryByText(/selected$/)).toBeNull();
    // Other is never edited.
    expect(screen.queryByRole("checkbox", { name: "Select Other" })).toBeNull();
  });

  // topic.js:875-881: a hidden topic is found again here, with Show it.
  it("lists the hidden topics and shows one again", () => {
    h.history.data = {
      version: 3,
      edits: [],
      hidden: [{ id: "h1", name: "Gift cards" }],
    };
    setup();
    const hidden = screen.getByRole("region", { name: "Hidden topics" });
    expect(hidden).toHaveTextContent("Gift cards");
    fireEvent.click(screen.getByRole("button", { name: "Show Gift cards" }));
    expect(lastEdit().body).toEqual({ op: "unhide", topic_ids: ["h1"] });
    expect(lastEdit().message).toBe("“Gift cards” is back in the Topics list.");
  });

  it("renames in place: Enter saves, Esc cancels", async () => {
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Rename Refunds" }));
    const field = screen.getByRole("textbox", { name: "New name" });
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.queryByRole("textbox", { name: "New name" })).toBeNull();
    expect(h.run).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Rename Refunds" }));
    const again = screen.getByRole("textbox", { name: "New name" });
    fireEvent.change(again, { target: { value: "Refund status" } });
    fireEvent.keyDown(again, { key: "Enter" });
    await waitFor(() => expect(h.run).toHaveBeenCalledTimes(1));
    expect(lastEdit()).toMatchObject({
      projectId: "p1",
      lens: "want",
      body: { op: "rename", topic_ids: ["a"], name: "Refund status" },
      message:
        "Renamed to “Refund status”. Past and new sessions show the new name.",
    });
  });

  it("moves a topic with the arrow keys, then sorts by your order", async () => {
    const { onOrder } = setup();
    const handle = screen.getByRole("button", {
      name: "Drag to reorder Billing",
    });
    fireEvent.keyDown(handle, { key: "ArrowUp" });
    await waitFor(() => expect(h.run).toHaveBeenCalledTimes(1));
    expect(lastEdit()).toMatchObject({
      body: { op: "reorder", order: ["b", "a", "c"], topic_ids: ["b"] },
      message:
        "Moved “Billing” to position 1. Your order stays until you pick a Sort option.",
    });
    expect(onOrder).toHaveBeenCalled();
  });

  it("leaves the order alone while a search narrows the list", () => {
    setup({ canReorder: false });
    const handle = screen.getByRole("button", {
      name: "Drag to reorder Billing",
    });
    fireEvent.keyDown(handle, { key: "ArrowUp" });
    expect(h.run).not.toHaveBeenCalled();
  });

  it("hides a topic from its ⋯, with its sessions under Other", async () => {
    setup();
    fireEvent.click(
      screen.getByRole("button", { name: "More actions for Billing" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: /^Hide topic/ }));
    await waitFor(() => expect(h.run).toHaveBeenCalled());
    expect(lastEdit()).toMatchObject({
      body: { op: "hide", topic_ids: ["b"] },
    });
    // The toast is worded from the answer: a topic a person added is
    // removed (sorted again) rather than hidden.
    const said = lastEdit().message;
    expect(said({ resort: "none" })).toBe(
      "Hid “Billing”. Its 30 sessions now show under Other.",
    );
    expect(said({ resort: "queued" })).toBe("Removed “Billing”.");
  });

  it("waits for a sorting topic before Split with AI or a move", () => {
    setup();
    fireEvent.click(
      screen.getByRole("button", { name: "More actions for Price match" }),
    );
    expect(
      screen.getByRole("menuitem", { name: /^Split with AI/ }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByRole("menuitem", { name: /^Move into another topic/ }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByRole("menuitem", { name: /^Rename/ }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("merges the selected topics under the name picked, the biggest first", async () => {
    setup();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select Refunds" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Select Billing" }));
    fireEvent.click(screen.getByRole("button", { name: "Merge 2" }));
    expect(
      await screen.findByRole("dialog", { name: "Merge 2 topics" }),
    ).toBeVisible();
    expect(screen.getByText("After the merge")).toBeVisible();
    expect(screen.getByRole("radio", { name: "Billing" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Merge" }));
    await waitFor(() => expect(h.run).toHaveBeenCalled());
    expect(lastEdit()).toMatchObject({
      body: { op: "merge", topic_ids: ["a"], into: "b" },
      message: "Merged “Refunds” into “Billing”. 10 sessions now count there.",
    });
  });

  it("moves a topic into another one picked from a searchable list", async () => {
    setup();
    fireEvent.click(
      screen.getByRole("button", { name: "More actions for Refunds" }),
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: /^Move into another topic/ }),
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Find a topic" }), {
      target: { value: "bill" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Billing/ }));
    await waitFor(() => expect(h.run).toHaveBeenCalled());
    expect(lastEdit().body).toEqual({
      op: "merge",
      topic_ids: ["a"],
      into: "b",
    });
  });

  it("says on Done whether the list changed, with its new version", async () => {
    const { onDone } = setup();
    h.history.refetch.mockResolvedValue({ data: { version: 4 } });
    fireEvent.click(screen.getByRole("button", { name: "Rename Refunds" }));
    const field = screen.getByRole("textbox", { name: "New name" });
    fireEvent.change(field, { target: { value: "Refund status" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(h.run).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({
        changed: true,
        version: 4,
        ordered: false,
      }),
    );
  });

  // The design pops an undone change: a rename and its Undo leave nothing
  // changed, though the undo kept the version the rename made (4).
  it("says on Done that nothing changed when every change was undone", async () => {
    const { onDone } = setup();
    h.history.refetch.mockResolvedValue({ data: { version: 4 } });
    fireEvent.click(screen.getByRole("button", { name: "Rename Refunds" }));
    const field = screen.getByRole("textbox", { name: "New name" });
    fireEvent.change(field, { target: { value: "Refund status" } });
    fireEvent.keyDown(field, { key: "Enter" });
    await waitFor(() => expect(h.run).toHaveBeenCalled());
    act(() => lastEdit().onUndone());
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({
        changed: false,
        version: 4,
        ordered: false,
      }),
    );
  });

  it("says on Done that the list changed when someone else changed it", async () => {
    const { onDone } = setup();
    h.history.refetch.mockResolvedValue({ data: { version: 5 } });
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({
        changed: true,
        version: 5,
        ordered: false,
      }),
    );
  });

  it("says on Done that nothing changed", async () => {
    const { onDone } = setup();
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await waitFor(() =>
      expect(onDone).toHaveBeenCalledWith({
        changed: false,
        version: 3,
        ordered: false,
      }),
    );
  });

  it("tells the Add topic drawer that the project is read without a model", async () => {
    h.preview.mockResolvedValue({ weekly_matches: 2, daily: [] });
    setup({ basic: true });
    fireEvent.click(screen.getByRole("button", { name: "Add topic" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Name" }), {
      target: { value: "Gift cards" },
    });
    expect(
      await screen.findByText(/read without a model/, {}, { timeout: 3000 }),
    ).toBeVisible();
  });

  it("adds no topic of your own to a grouping that comes from a list", () => {
    setup({ lens: { ...LENS, mode: "list" } });
    expect(screen.getByRole("button", { name: "Add topic" })).toBeDisabled();
  });
});
