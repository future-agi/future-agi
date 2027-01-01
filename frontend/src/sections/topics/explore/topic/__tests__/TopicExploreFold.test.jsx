import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import TopicExploreFold from "../TopicExploreFold";
import { pairAxes } from "../topicPageModel";
import { createLiveCohorts } from "../../live/liveCohort";

const h = vi.hoisted(() => ({ views: vi.fn(), post: null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The Explore views are covered with the Topics page; here, which view
// each card asks for, scoped to the topic.
vi.mock("../../live/LiveInsights", () => ({
  default: (props) => {
    h.views(props);
    return <section aria-label={`Explore ${props.view}`} />;
  },
}));
vi.mock("../../live/LiveSplit", () => ({
  default: ({ prefix, value }) => (
    <button type="button">{`${prefix}: ${value?.label}`}</button>
  ),
}));

const theme = createTheme({ palette: palette("light"), typography });
const TID = "8f3a51c2-0000-4000-8000-000000000001";
const scope = {
  project_id: "p1",
  lens: "want",
  measure: "resolution_rate",
  start: "2026-11-18T00:00:00Z",
  end: "2026-12-02T00:00:00Z",
  compare: "prev7",
  filters: [],
};
const axes = [
  { key: "language", type: "attribute", label: "Repo language" },
  { key: "agent_version", type: "attribute", label: "Agent version" },
];
const GRID = {
  mode: "measure",
  measure: { id: "resolution_rate", unit: "pct", higher_is_better: true },
  x: { key: "language", buckets: [{ label: "Go" }, { label: "Python" }] },
  y: { key: "agent_version", buckets: [{ label: "1.8" }, { label: "1.9" }] },
  cells: [
    { x: "Go", y: "1.8", sessions: 120, value: 0.8, worse: false },
    { x: "Go", y: "1.9", sessions: 90, value: 0.41, worse: true },
    { x: "Python", y: "1.8", sessions: 30, value: null, too_few: true },
    { x: "Python", y: "1.9", sessions: 140, value: 0.82, worse: false },
  ],
  margins: {
    x: [
      { v: "Go", sessions: 210, value: 0.63 },
      { v: "Python", sessions: 170, value: 0.8 },
    ],
    y: [
      { v: "1.8", sessions: 150, value: 0.8 },
      { v: "1.9", sessions: 230, value: 0.66 },
    ],
    all: { sessions: 380, value: 0.71 },
  },
  answer: { text: "Worst: Go × 1.9 · two causes together", kind: "two_causes" },
};

function mount(
  props = {},
  client = new QueryClient({ defaultOptions: { queries: { retry: 0 } } }),
) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <TopicExploreFold
            scope={scope}
            topicId={TID}
            measure={{ id: "resolution_rate", unit: "pct" }}
            axes={axes}
            onOpenTopic={vi.fn()}
            {...props}
          />
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
  // The grid's one read, answered here.
  h.post = vi.spyOn(axios, "post").mockResolvedValue({
    data: { result: GRID },
  });
});

describe("Explore this topic", () => {
  it("is folded to one line until opened", async () => {
    mount();
    const fold = screen.getByRole("button", { name: "Explore this topic" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(h.views).not.toHaveBeenCalled();
    fireEvent.click(fold);
    expect(fold).toHaveAttribute("aria-expanded", "true");
    expect(
      await screen.findByRole("region", { name: "Explore moved" }),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("region", { name: "Explore evals" }),
    ).toBeInTheDocument();
    // Every view reads this topic only.
    const scopes = h.views.mock.calls.map(([props]) => props.scope.topic_id);
    expect(scopes).toEqual(expect.arrayContaining([TID]));
  });

  it("crosses two attributes, red where worse and hatched where too few", async () => {
    mount({ focus: "explore" });
    const grid = await screen.findByRole("region", {
      name: "One group, or two together?",
    });
    expect(
      await within(grid).findByTestId("pair-grid-answer"),
    ).toHaveTextContent("Worst: Go × 1.9 · two causes together");
    const [, body] = h.post.mock.calls[0];
    expect(body).toMatchObject({
      project_id: "p1",
      topic_id: TID,
      x: { key: "language" },
      y: { key: "agent_version" },
    });
    expect(within(grid).getByText("41%").closest("td")).toHaveAttribute(
      "data-worse",
      "true",
    );
    // The All margins, and a cell with too few to compare.
    expect(within(grid).getAllByText("All")).toHaveLength(2);
    expect(within(grid).getByText("71%")).toBeInTheDocument();
    fireEvent.click(
      within(grid).getByRole("button", { name: "Swap rows and columns" }),
    );
    expect(h.post.mock.calls.at(-1)[1]).toMatchObject({
      x: { key: "agent_version" },
      y: { key: "language" },
    });
  });

  it("says how many of a hatched cell's sessions have a value", async () => {
    const cells = GRID.cells.map((cell) =>
      cell.too_few ? { ...cell, sessions: 300, measured: 12 } : cell,
    );
    h.post.mockResolvedValue({ data: { result: { ...GRID, cells } } });
    mount({ focus: "explore" });
    const grid = await screen.findByRole("region", {
      name: "One group, or two together?",
    });
    fireEvent.mouseOver(await within(grid).findByText("–"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "300 sessions, 12 with a value: too few to compare",
    );
  });

  it("re-reads the grid when the hub filters change", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: 0 } },
    });
    const grid = () =>
      screen.findByRole("region", { name: "One group, or two together?" });
    const gridCalls = () =>
      h.post.mock.calls.filter(([url]) => url.includes("/topics/grid/"));
    const first = mount({ focus: "explore" }, client);
    expect(await within(await grid()).findByText("380")).toBeInTheDocument();
    expect(gridCalls()).toHaveLength(1);

    const store = createLiveCohorts("p1", "w1", "u1");
    const { filters } = store.get(
      store.save([
        {
          field: "tenant",
          fieldType: "string",
          apiColType: "SPAN_ATTRIBUTE",
          operator: "equals",
          value: "acme",
        },
      ]),
    );
    h.post.mockResolvedValue({
      data: {
        result: {
          ...GRID,
          margins: { ...GRID.margins, all: { sessions: 412, value: 0.71 } },
        },
      },
    });
    first.unmount();
    const second = mount(
      { focus: "explore", scope: { ...scope, filters } },
      client,
    );
    const filtered = await grid();
    expect(await within(filtered).findByText("412")).toBeInTheDocument();
    expect(within(filtered).queryByText("380")).not.toBeInTheDocument();
    expect(gridCalls()).toHaveLength(2);
    expect(gridCalls()[1][1].filters).toEqual(filters);

    h.post.mockResolvedValue({ data: { result: GRID } });
    second.unmount();
    mount({ focus: "explore" }, client);
    const cleared = await grid();
    expect(await within(cleared).findByText("380")).toBeInTheDocument();
    expect(within(cleared).queryByText("412")).not.toBeInTheDocument();
  });

  // explore.js:393-394: each view can be added to a dashboard.
  it("offers Add to dashboard on each view", async () => {
    mount({ focus: "explore" });
    expect(
      await screen.findAllByRole("button", { name: "Add to dashboard" }),
    ).toHaveLength(2);
  });

  it("fills the grid's second attribute from Split by's suggestions", () => {
    const language = { key: "language", type: "attribute", label: "Language" };
    const suggested = [
      { key: "prompt_version", type: "system", label: "Prompt version" },
      { key: "language", type: "attribute", label: "Language" },
      { key: "country", type: "attribute", label: "Country" },
    ];
    expect(pairAxes([language], suggested).map((a) => a.key)).toEqual([
      "language",
      "prompt_version",
    ]);
    expect(pairAxes([], undefined)).toEqual([]);
    expect(pairAxes(axes, suggested)).toEqual(axes);
  });

  it("falls back to the topic's text attributes of a few values", () => {
    // A falls-short topic: one Which groups card, Split by suggests the
    // same attribute, and the topic's attributes fill the second axis.
    const version = { key: "prompt_version", type: "system" };
    const attributes = [
      { key: "shop.order_value", value_type: "number", distinct: 5542 },
      { key: "shop.account_created", value_type: "string", distinct: 1048 },
      { key: "shop.returning_customer", value_type: "bool", distinct: 2 },
      { key: "plan_tier", value_type: "string", distinct: 1 },
      { key: "channel", value_type: "string", distinct: 4 },
      { key: "country", value_type: "string", distinct: 5 },
    ];
    expect(pairAxes([version], [version], attributes)).toEqual([
      version,
      {
        key: "channel",
        type: "attribute",
        value_type: "string",
        label: "Channel",
      },
    ]);
    expect(pairAxes([version], [], attributes.slice(0, 4))).toEqual([version]);
  });

  it("opens at the evals view when sent from Evals vs users", async () => {
    const scrolled = vi.fn();
    window.HTMLElement.prototype.scrollIntoView = scrolled;
    mount({ focus: "evals" });
    const evals = await screen.findByTestId("topic-explore-evals");
    expect(evals).toHaveAttribute("data-outlined", "true");
    expect(scrolled).toHaveBeenCalled();
  });
});
