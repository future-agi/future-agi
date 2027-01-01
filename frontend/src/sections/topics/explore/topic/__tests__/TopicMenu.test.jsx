import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({ canRun: true, get: vi.fn() }));

vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => h.canRun,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The merge picker reads the lens's topics through the live overview read.
vi.mock("src/utils/axios", () => ({ default: { get: h.get } }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template) => template,
}));

import TopicMenu, { ALERT_REASONS, SPLIT_REASONS } from "../TopicMenu";

const range = {
  start: "2026-11-18T00:00:00.000Z",
  end: "2026-12-02T00:00:00.000Z",
};
const topic = { id: "t1", name: "Refund status", sessions: 12480 };
const outcomes = (n) => ({
  resolved: n,
  partial: 0,
  escalated: 0,
  unresolved: 0,
  unclear: 0,
});
const sub = (i) => ({
  id: `s${i}`,
  name: `Sub-topic ${i}`,
  sessions: 100 - i,
  outcomes: outcomes(100 - i),
});
const LENS_TOPICS = [
  { id: "t1", name: "Refund status", parent_id: null, sessions: 12480 },
  { id: "t2", name: "Orders", parent_id: null, sessions: 4100 },
  { id: "t3", name: "Billing", parent_id: null, sessions: 920 },
  { id: "s1", name: "Late refund", parent_id: "t1", sessions: 40 },
];
const theme = createTheme({ palette: palette("light") });

function mount(props = {}) {
  const handlers = {
    onAsk: vi.fn(),
    onReport: vi.fn(),
    onAlert: vi.fn(),
    onEdit: vi.fn().mockResolvedValue({ edit_id: "e1" }),
  };
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <TopicMenu
          projectId="p1"
          lens="want"
          range={range}
          topic={topic}
          subtopics={[sub(1), sub(2), sub(3)]}
          units="sessions"
          {...handlers}
          {...props}
        />
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return handlers;
}

const open = () =>
  fireEvent.click(screen.getByRole("button", { name: "More topic actions" }));
const item = (name) => screen.getByRole("menuitem", { name });
// A disabled item says why in its tooltip, kept on the span around it.
const reason = (name) => item(name).parentElement.getAttribute("title");

beforeEach(() => {
  vi.clearAllMocks();
  h.canRun = true;
  h.get.mockResolvedValue({ data: { result: { topics: LENS_TOPICS } } });
});

describe("the topic's ⋯ menu", () => {
  it("lists the actions in the prototype's order", () => {
    mount();
    open();
    expect(
      screen.getAllByRole("menuitem").map((node) => node.textContent),
    ).toEqual([
      "Ask about it",
      "Alert me",
      "New report",
      "Rename",
      "Merge into…",
      "Split",
      "Hide topic",
    ]);
    expect(screen.getAllByRole("separator")).toHaveLength(2);
  });

  it("names the alert item by whether an alert watches the topic", () => {
    const { onAlert } = mount({ alert: { id: "a1" } });
    open();
    expect(screen.queryByRole("menuitem", { name: "Alert me" })).toBeNull();
    fireEvent.click(item("Edit alert"));
    expect(onAlert).toHaveBeenCalled();
  });

  it("hands the topic over to Ask", () => {
    const { onAsk, onReport } = mount();
    open();
    fireEvent.click(item("Ask about it"));
    expect(onAsk).toHaveBeenCalled();
    expect(onReport).not.toHaveBeenCalled();
  });

  it("hands the topic over to a new report", () => {
    const { onAsk, onReport } = mount();
    open();
    fireEvent.click(item("New report"));
    expect(onReport).toHaveBeenCalled();
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("keeps the alert off with filters on, and says why", () => {
    mount({ filtered: true });
    open();
    expect(item("Alert me")).toHaveAttribute("aria-disabled", "true");
    expect(reason("Alert me")).toBe(ALERT_REASONS.filtered);
    expect(ALERT_REASONS.filtered).toBe(
      "Alerts watch the whole topic. Clear filters to create one.",
    );
  });

  it("keeps the hand-offs and the alert off on a topic with no sessions", () => {
    mount({ topic: { ...topic, sessions: 0 } });
    open();
    expect(item("Ask about it")).toHaveAttribute("aria-disabled", "true");
    expect(item("New report")).toHaveAttribute("aria-disabled", "true");
    expect(item("Alert me")).toHaveAttribute("aria-disabled", "true");
    expect(item("Rename")).not.toHaveAttribute("aria-disabled");
  });

  it("keeps the alert there is within reach on a topic with no sessions", () => {
    const { onAlert } = mount({
      topic: { ...topic, sessions: 0 },
      alert: { id: "a1", kind: "measure_above" },
    });
    open();
    expect(item("Edit alert")).not.toHaveAttribute("aria-disabled");
    fireEvent.click(item("Edit alert"));
    expect(onAlert).toHaveBeenCalled();
  });

  it.each([
    ["fewer than two sub-topics", { subtopics: [sub(1)] }, SPLIT_REASONS.few],
    ["a grouping from a list", { listLens: true }, SPLIT_REASONS.list],
    [
      "a topic still sorting",
      { topic: { ...topic, sorting: { done: 1, total: 10 } } },
      SPLIT_REASONS.sorting,
    ],
  ])("keeps Split off for %s, and says why", (_, props, why) => {
    mount(props);
    open();
    expect(item("Split")).toHaveAttribute("aria-disabled", "true");
    expect(reason("Split")).toBe(why);
  });

  it("names the reasons as the design does", () => {
    expect(SPLIT_REASONS.few).toBe("Needs at least two sub-topics");
    expect(SPLIT_REASONS.list).toBe(
      "Topics in this grouping come from its list",
    );
  });

  it("shows nothing to someone who can't change topics", () => {
    h.canRun = false;
    mount();
    expect(
      screen.queryByRole("button", { name: "More topic actions" }),
    ).toBeNull();
  });
});

describe("rename", () => {
  it("posts the new name, and only a new one", async () => {
    const { onEdit } = mount();
    open();
    fireEvent.click(item("Rename"));
    const dialog = await screen.findByRole("dialog", { name: "Rename topic" });
    const field = within(dialog).getByLabelText("Name");
    const rename = within(dialog).getByRole("button", { name: "Rename" });
    expect(field).toHaveValue("Refund status");
    expect(rename).toBeDisabled();
    expect(
      within(dialog).getByText(
        "Renamed in Insights and in its alerts. An eval or a dataset made from it keeps its own name. 12,480 sessions stay put.",
      ),
    ).toBeInTheDocument();
    fireEvent.change(field, { target: { value: "  " } });
    expect(rename).toBeDisabled();
    fireEvent.change(field, { target: { value: " Refund state " } });
    fireEvent.click(rename);
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][0]).toEqual({
      op: "rename",
      topic_ids: ["t1"],
      name: "Refund state",
    });
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Rename topic" })).toBeNull(),
    );
  });

  it("stays open when the change fails", async () => {
    const onEdit = vi.fn().mockResolvedValue(null);
    mount({ onEdit });
    open();
    fireEvent.click(item("Rename"));
    const dialog = await screen.findByRole("dialog", { name: "Rename topic" });
    fireEvent.change(within(dialog).getByLabelText("Name"), {
      target: { value: "Refund state" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(onEdit).toHaveBeenCalled());
    expect(
      screen.getByRole("dialog", { name: "Rename topic" }),
    ).toBeInTheDocument();
  });
});

describe("merge", () => {
  it("lists the lens's other top-level topics, searches them, and merges into one", async () => {
    const { onEdit } = mount();
    open();
    fireEvent.click(item("Merge into…"));
    const dialog = await screen.findByRole("dialog", {
      name: 'Merge "Refund status" into…',
    });
    const list = await within(dialog).findByRole("list", {
      name: "Topics to merge into",
    });
    expect(h.get).toHaveBeenCalledWith(
      "/tracer/topics/overview/",
      expect.objectContaining({
        params: expect.objectContaining({
          project_id: "p1",
          lens: "want",
          ...range,
        }),
      }),
    );
    // Not itself, and not a sub-topic.
    expect(within(list).queryByText("Refund status")).toBeNull();
    expect(within(list).queryByText("Late refund")).toBeNull();
    expect(within(list).getByText("Orders")).toBeInTheDocument();
    expect(within(list).getByText("4.1k")).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("Search topics"), {
      target: { value: "bill" },
    });
    expect(within(list).queryByText("Orders")).toBeNull();
    fireEvent.click(within(list).getByRole("button", { name: /Billing/ }));
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    const [body, extra] = onEdit.mock.calls[0];
    expect(body).toEqual({ op: "merge", topic_ids: ["t1"], into: "t3" });
    expect(extra.target).toMatchObject({ id: "t3", name: "Billing" });
  });

  it("reads nothing until Merge into… is chosen", () => {
    mount();
    open();
    expect(h.get).not.toHaveBeenCalled();
  });
});

describe("split", () => {
  it("splits along the picked sub-topics, seeding each part from its sub-topic", async () => {
    const { onEdit } = mount();
    open();
    fireEvent.click(item("Split"));
    const dialog = await screen.findByRole("dialog", {
      name: 'Split "Refund status"',
    });
    // The design's drawer subtitle.
    expect(within(dialog).getByText("From its sub-topics")).toBeVisible();
    fireEvent.click(within(dialog).getByLabelText("Sub-topic 3"));
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Split into 2" }),
    );
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit.mock.calls[0][0]).toEqual({
      op: "split",
      topic_ids: ["t1"],
      parts: [
        { name: "Sub-topic 1", sub_topic_id: "s1" },
        { name: "Sub-topic 2", sub_topic_id: "s2" },
      ],
    });
  });

  it("takes two to six parts, picking the first six", async () => {
    mount({ subtopics: [1, 2, 3, 4, 5, 6, 7].map(sub) });
    open();
    fireEvent.click(item("Split"));
    const dialog = await screen.findByRole("dialog", {
      name: 'Split "Refund status"',
    });
    expect(within(dialog).getByLabelText("Sub-topic 7")).not.toBeChecked();
    expect(
      within(dialog).getByRole("button", { name: "Split into 6" }),
    ).toBeEnabled();
    fireEvent.click(within(dialog).getByLabelText("Sub-topic 7"));
    expect(
      within(dialog).getByRole("button", { name: "Split into 7" }),
    ).toBeDisabled();
    [1, 2, 3, 4, 5, 6].forEach((i) =>
      fireEvent.click(within(dialog).getByLabelText(`Sub-topic ${i}`)),
    );
    expect(
      within(dialog).getByRole("button", { name: "Split into 1" }),
    ).toBeDisabled();
    expect(
      within(dialog).getByText("Pick 2 to 6 sub-topics."),
    ).toBeInTheDocument();
  });
});

describe("hide and show", () => {
  it("hides the topic", () => {
    const { onEdit } = mount();
    open();
    fireEvent.click(item("Hide topic"));
    expect(onEdit).toHaveBeenCalledWith({ op: "hide", topic_ids: ["t1"] });
  });

  it("shows a hidden topic again", () => {
    const { onEdit } = mount({ topic: { ...topic, hidden: true } });
    open();
    expect(screen.queryByRole("menuitem", { name: "Hide topic" })).toBeNull();
    fireEvent.click(item("Show topic"));
    expect(onEdit).toHaveBeenCalledWith({ op: "unhide", topic_ids: ["t1"] });
  });
});
