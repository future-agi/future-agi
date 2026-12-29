import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveCrossView from "../LiveCrossView";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light"), typography });
const W1 = "8f3a51c2-0000-4000-8000-0000000000a1";
const W2 = "8f3a51c2-0000-4000-8000-0000000000a2";
const S1 = "8f3a51c2-0000-4000-8000-0000000000b1";
const S2 = "8f3a51c2-0000-4000-8000-0000000000b2";
const CROSS = {
  rows: [
    { topic_id: W1, name: "Refund status", sessions: 1000 },
    { topic_id: W2, name: "Track an order", sessions: 2000 },
  ],
  cols: [
    { topic_id: S1, name: "Said done but tool failed", sessions: 300 },
    { topic_id: S2, name: "Repeated itself", sessions: 100 },
  ],
  cells: [
    { row: W1, col: S1, sessions: 230, share_of_row: 0.23 },
    { row: W1, col: S2, sessions: 20, share_of_row: 0.02 },
    { row: W2, col: S2, sessions: 30, share_of_row: 0.015 },
  ],
  top_pairs: [{ row: W1, col: S1, sessions: 230, share_of_row: 0.23 }],
  no_standout_rows: 1,
  min_share: 0.04,
};
const CELL = {
  row: { topic_id: W1, name: "Refund status" },
  col: { topic_id: S1, name: "Said done but tool failed" },
  sessions: 230,
  outcomes: { resolved: 30, partial: 0, escalated: 50, unresolved: 150 },
  examples: [
    {
      unit_id: "u1",
      outcome: "unresolved",
      ask: "Where is my refund?",
      broke_reply: "It is done.",
      broke_turn: 2,
    },
  ],
};

function tree(client, filters) {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <LiveCrossView
            scope={{ project_id: "p1", start: "s", end: "e", filters }}
            unit="sessions"
            units="sessions"
            topicPath={(t, example) =>
              `/topics/${t.lens}/${t.id}${example ? `?example=${example}` : ""}`
            }
          />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
}

function mount(filters = []) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: 0 } } });
  const { rerender } = render(tree(client, filters));
  return { rerender: (next) => rerender(tree(client, next)) };
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.spyOn(axios, "post").mockImplementation((url) =>
    Promise.resolve({
      data: { result: String(url).includes("/cell/") ? CELL : CROSS },
    }),
  );
});

describe("which requests hit which failures", () => {
  it("shades the cells over 4% of the request, with the biggest as tiles", async () => {
    mount();
    const view = await screen.findByRole("region", {
      name: "Which requests hit which failures",
    });
    expect(within(view).getAllByTestId("cross-tile")).toHaveLength(1);
    const shown = view.querySelectorAll("td[data-shown='true']");
    expect(shown).toHaveLength(1);
    expect(shown[0]).toHaveTextContent("230");
    expect(within(view).getByText("1 request: no standout")).toBeVisible();
    expect(
      within(view).getByRole("link", { name: "Refund status" }),
    ).toHaveAttribute("href", `/topics/want/${W1}`);
    expect(
      within(view).getByRole("link", { name: "Said done but tool failed" }),
    ).toHaveAttribute("href", `/topics/short/${S1}`);
  });

  it("names the quiet requests and each tile's share in tooltips", async () => {
    mount();
    const view = await screen.findByRole("region", {
      name: "Which requests hit which failures",
    });
    fireEvent.mouseOver(within(view).getByTestId("cross-quiet"));
    expect(
      await screen.findByRole("tooltip", {
        name: "No single failure stands out in Track an order: each one is under 4% of the request.",
      }),
    ).toBeInTheDocument();
    fireEvent.mouseLeave(within(view).getByTestId("cross-quiet"));
    fireEvent.mouseOver(within(view).getByTestId("cross-tile-share"));
    expect(
      await screen.findByRole("tooltip", { name: "23% of Refund status" }),
    ).toBeInTheDocument();
  });

  it("leaves quiet requests to the footer and puts Other last", async () => {
    const OTHER = "8f3a51c2-0000-4000-8000-0000000000c1";
    axios.post.mockImplementation(() =>
      Promise.resolve({
        data: {
          result: {
            ...CROSS,
            cols: [
              { topic_id: OTHER, name: "Other", sessions: 50 },
              ...CROSS.cols,
            ],
            cells: [
              ...CROSS.cells,
              { row: W1, col: OTHER, sessions: 60, share_of_row: 0.06 },
            ],
          },
        },
      }),
    );
    mount();
    const view = await screen.findByRole("region", {
      name: "Which requests hit which failures",
    });
    // Track an order has no cell over 4%: counted in the footer, not drawn.
    expect(
      within(view).queryByRole("link", { name: "Track an order" }),
    ).toBeNull();
    expect(view.querySelectorAll("tbody tr")).toHaveLength(1);
    const heads = Array.from(view.querySelectorAll("thead th")).map(
      (th) => th.textContent,
    );
    expect(heads.at(-1)).toBe("Other");
    expect(within(view).getByTestId("cross-legend")).toHaveTextContent(
      "SmallBig",
    );
  });

  it("stacks a tile's number, pair and share bar", async () => {
    mount();
    const [tile] = await screen.findAllByTestId("cross-tile");
    expect(tile).toHaveTextContent(
      "230sessionsRefund status × Said done but tool failed23%",
    );
    expect(within(tile).getByTestId("cross-tile-bar")).toHaveStyle({
      width: "23%",
    });
  });

  it("opens a pair in a drawer with how it ended and its examples", async () => {
    mount();
    fireEvent.click((await screen.findAllByTestId("cross-tile"))[0]);
    const drawer = await screen.findByRole("dialog", {
      name: "Refund status × Said done but tool failed",
    });
    expect(
      await within(drawer).findByText("Where is my refund?"),
    ).toBeVisible();
    expect(within(drawer).getByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      `/topics/want/${W1}?example=u1`,
    );
    expect(
      within(drawer).getByRole("link", { name: "Open in Sessions" }),
    ).toHaveAttribute("href", expect.stringContaining(`topic=want%3A${W1}`));
    const [, body] = axios.post.mock.calls.at(-1);
    expect(body).toMatchObject({ row_topic_id: W1, col_topic_id: S1 });
  });

  it("re-reads the pair when the hub filters change", async () => {
    const FILTERED = {
      ...CELL,
      sessions: 40,
      outcomes: { resolved: 10, partial: 0, escalated: 10, unresolved: 20 },
      examples: [
        {
          unit_id: "u2",
          outcome: "unresolved",
          ask: "Filtered ask",
          broke_reply: "Done.",
          broke_turn: 1,
        },
      ],
    };
    const FILTERS = [
      {
        column_id: "model",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: ["gpt-5.1-mini"],
        },
      },
    ];
    axios.post.mockImplementation((url, body) => {
      const cell = body?.filters?.length ? FILTERED : CELL;
      return Promise.resolve({
        data: { result: String(url).includes("/cell/") ? cell : CROSS },
      });
    });
    const cellCalls = () =>
      axios.post.mock.calls.filter(([url]) =>
        String(url).includes("/tracer/topics/cross/cell/"),
      );
    const { rerender } = mount([]);
    const name = "Refund status × Said done but tool failed";
    fireEvent.click((await screen.findAllByTestId("cross-tile"))[0]);
    let drawer = await screen.findByRole("dialog", { name });
    expect(
      await within(drawer).findByText("Where is my refund?"),
    ).toBeVisible();
    expect(within(drawer).getByText(/^230 sessions/)).toBeInTheDocument();
    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name })).toBeNull(),
    );
    expect(cellCalls()).toHaveLength(1);

    rerender(FILTERS);
    fireEvent.click((await screen.findAllByTestId("cross-tile"))[0]);
    drawer = await screen.findByRole("dialog", { name });
    expect(await within(drawer).findByText("Filtered ask")).toBeVisible();
    expect(within(drawer).getByText(/^40 sessions/)).toBeInTheDocument();
    expect(within(drawer).queryByText("Where is my refund?")).toBeNull();
    expect(cellCalls()).toHaveLength(2);
    expect(cellCalls().at(-1)[1]).toMatchObject({
      row_topic_id: W1,
      col_topic_id: S1,
      filters: FILTERS,
    });
  });

  it("makes each shaded cell a button the keyboard reaches", async () => {
    mount();
    const view = await screen.findByRole("region", {
      name: "Which requests hit which failures",
    });
    const [shown] = view.querySelectorAll("td[data-shown='true']");
    const cell = within(shown).getByRole("button", {
      name: /^Refund status × Said done but tool failed · 230 sessions/,
    });
    // Cells too faint to show are not buttons.
    expect(view.querySelectorAll("td button")).toHaveLength(1);
    fireEvent.click(cell);
    expect(
      await screen.findByRole("dialog", {
        name: "Refund status × Said done but tool failed",
      }),
    ).toBeVisible();
  });
});
