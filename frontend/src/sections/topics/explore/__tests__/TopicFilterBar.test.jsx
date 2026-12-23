import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { afterEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import TopicFilterBar from "../TopicFilterBar";
import {
  setTopicFilterMeta,
  topicFilterMeta,
  topicFilterPending,
} from "../topicFilterStore";
import { topicSessionsLink } from "../topicSessionsLink";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const theme = createTheme({ palette: palette("light"), typography });
const TID = "8f3a51c2-0000-4000-8000-000000000001";
const link = topicSessionsLink({
  projectId: "p1",
  unit: "sessions",
  lens: "want",
  topicId: TID,
  name: "Refund status",
  back: `/dashboard/insights/p1/topics/want/${TID}?start=a`,
});

// QA: under "Sorting into <topic>…" the Sessions list still drew an empty
// chart placeholder and grid header; the design's pending block stands in
// place of the list (tabs.js pendingState) until a row comes.
describe("topicFilterPending", () => {
  const search = new URL(link, "http://x").search;
  const meta = (extra) =>
    topicFilterMeta({
      topic_filter: { topic_id: TID, lens: "want", sorting: true },
      total_rows: 0,
      ...extra,
    });

  it("holds the list back while the topic sorts and no row has come", () => {
    expect(topicFilterPending(meta(), search)).toBe(true);
    expect(topicFilterPending(meta({ total_rows: 3 }), search)).toBe(false);
    expect(
      topicFilterPending(
        meta({ total_rows: 5, total_rows_is_lower_bound: true }),
        search,
      ),
    ).toBe(false);
    // Sorted, or no topic in the address: the list as it is.
    const sorted = topicFilterMeta({ topic_filter: { topic_id: TID } });
    expect(topicFilterPending(sorted, search)).toBe(false);
    expect(topicFilterPending(meta(), "")).toBe(false);
  });
});

function Where() {
  const { search } = useLocation();
  return <output data-testid="where">{search}</output>;
}

function mount(url = link) {
  // The bar reads the browser's address first, as the app's router keeps it.
  window.history.pushState({}, "", url);
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route
            path="*"
            element={
              <>
                <TopicFilterBar list="sessions" />
                <Where />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

afterEach(() => {
  act(() => setTopicFilterMeta("sessions", null));
  act(() => setTopicFilterMeta("traces", null));
  window.history.pushState({}, "", "/");
  vi.clearAllMocks();
});

describe("the topic filter over Sessions", () => {
  it("says which topic, how many and their share, with the way back", () => {
    act(() =>
      setTopicFilterMeta("sessions", {
        topic_filter: {
          topic_id: TID,
          lens: "want",
          name: "Refund status",
          matched: 3920,
          share: 0.07,
          total_sorted: 56000,
          truncated: false,
          sorting: false,
          unit_label: { one: "session", many: "sessions" },
        },
      }),
    );
    mount();
    expect(screen.getByText("Topic is Refund status")).toBeVisible();
    expect(screen.getByTestId("topic-filter-count")).toHaveTextContent(
      "3,920 sessions · 7%",
    );
    const back = screen.getByRole("link", { name: "Back to topic" });
    expect(back).toHaveAttribute(
      "href",
      `/dashboard/insights/p1/topics/want/${TID}?start=a`,
    );
    expect(screen.getByRole("link", { name: "Open topic" })).toBeVisible();
  });

  it("names the part of the topic Explore opened, each part removable", () => {
    const sliced = topicSessionsLink({
      projectId: "p1",
      lens: "want",
      topicId: TID,
      name: "Refund status",
      slice: { outcome: "unresolved", attrs: { prompt_version: "v2.4" } },
    });
    mount(sliced);
    expect(screen.getByText("Topic is Refund status")).toBeVisible();
    expect(screen.getByText("Ended as = Unresolved")).toBeVisible();
    expect(screen.getByText("Prompt version is v2.4")).toBeVisible();
    // The outcome chip's ×: the topic and the group stay.
    const [, outcomeClose] = screen.getAllByTestId("CancelIcon");
    fireEvent.click(outcomeClose);
    const topic = new URLSearchParams(
      screen.getByTestId("where").textContent,
    ).get("topic");
    expect(topic).toBe(`want:${TID};attr.prompt_version=v2.4`);
  });

  it("removes the filter from its chip, and says so", () => {
    mount();
    fireEvent.click(screen.getByTestId("CancelIcon"));
    expect(screen.getByTestId("where").textContent).toBe("?tab=sessions");
    expect(enqueueSnackbar).toHaveBeenCalledWith("Topic filter removed", {
      variant: "info",
    });
  });

  it("waits while the topic still sorts, with Show all sessions", () => {
    act(() =>
      setTopicFilterMeta("sessions", {
        topic_filter: { name: "Refund status", sorting: true, matched: 0 },
      }),
    );
    mount();
    expect(screen.getByTestId("topic-filter-sorting")).toHaveTextContent(
      "Sorting into Refund status…",
    );
    expect(screen.queryByTestId("topic-filter-count")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show all sessions" }));
    expect(screen.getByTestId("where").textContent).toBe("?tab=sessions");
  });

  it("says so where the list can't be narrowed to the topic", () => {
    window.history.pushState({}, "", link);
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[link]}>
          <TopicFilterBar list="traces" filtered={false} />
        </MemoryRouter>
      </ThemeProvider>,
    );
    expect(
      screen.getByText(
        "This list shows every trace: it can't be narrowed to Refund status yet.",
      ),
    ).toBeVisible();
    expect(screen.queryByText("Topic is Refund status")).toBeNull();
    expect(screen.getByRole("link", { name: "Back to topic" })).toBeVisible();
  });

  it("draws nothing on a list not opened from a topic", () => {
    mount("/dashboard/observe/p1/sessions?tab=sessions");
    expect(screen.queryByTestId("topic-filter-bar")).toBeNull();
  });

  it("keeps only the meta the bar reads", () => {
    expect(topicFilterMeta({})).toBeNull();
    const meta = topicFilterMeta({
      topic_filter: { matched: "x", share: 0.5 },
    });
    expect(meta).toMatchObject({ matched: null, share: 0.5, sorting: false });
    // How many rows the list holds, only when that is exact.
    expect(
      topicFilterMeta({ total_rows: 3, topic_filter: { matched: 72 } }).listed,
    ).toBe(3);
    expect(
      topicFilterMeta({
        total_rows: 30,
        total_rows_is_lower_bound: true,
        topic_filter: { matched: 72 },
      }).listed,
    ).toBeNull();
  });

  it("says how many rows the list shows when it holds fewer", () => {
    act(() =>
      setTopicFilterMeta("sessions", {
        total_rows: 3,
        topic_filter: {
          topic_id: TID,
          lens: "want",
          name: "Price match request",
          matched: 72,
          share: 0.001,
          total_sorted: 55269,
          truncated: false,
          sorting: false,
          unit_label: { one: "session", many: "sessions" },
        },
      }),
    );
    mount();
    expect(screen.getByTestId("topic-filter-count")).toHaveTextContent(
      "72 sessions · <1% · showing 3",
    );
  });

  it("says the list stops at its newest 10,000", () => {
    act(() =>
      setTopicFilterMeta("sessions", {
        total_rows: 10000,
        topic_filter: {
          topic_id: TID,
          lens: "want",
          name: "Refund status",
          matched: 12480,
          share: 0.07,
          total_sorted: 184230,
          truncated: true,
          sorting: false,
          unit_label: { one: "session", many: "sessions" },
        },
      }),
    );
    mount();
    expect(screen.getByTestId("topic-filter-count")).toHaveTextContent(
      "12,480 sessions · 7% · showing newest 10,000",
    );
  });

  it("says how many traces Trace shows, and words its cap as sessions", async () => {
    act(() =>
      setTopicFilterMeta("traces", {
        total_rows: 26,
        total_rows_is_lower_bound: true,
        topic_filter: {
          topic_id: TID,
          lens: "want",
          name: "Refund status",
          matched: 12480,
          share: 0.0677,
          total_sorted: 184230,
          truncated: true,
          sorting: false,
          unit_label: { one: "session", many: "sessions" },
        },
      }),
    );
    window.history.pushState({}, "", link);
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[link]}>
          <TopicFilterBar list="traces" />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const count = screen.getByTestId("topic-filter-count");
    expect(count).toHaveTextContent(
      "12,480 sessions · 7% · showing 26+ traces",
    );
    fireEvent.mouseOver(count);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "The list holds the traces of its newest 10,000 sessions. 26+ traces are shown.",
    );
    expect(tip).not.toHaveTextContent("The newest 10,000 are listed");
  });

  it("words the cap the server names for Trace", async () => {
    act(() =>
      setTopicFilterMeta("traces", {
        total_rows: 26,
        total_rows_is_lower_bound: true,
        topic_filter: {
          topic_id: TID,
          lens: "want",
          name: "Refund status",
          matched: 12480,
          share: 0.0677,
          total_sorted: 184230,
          truncated: true,
          cap: 1500,
          sorting: false,
          unit_label: { one: "session", many: "sessions" },
        },
      }),
    );
    window.history.pushState({}, "", link);
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[link]}>
          <TopicFilterBar list="traces" />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const count = screen.getByTestId("topic-filter-count");
    expect(count).toHaveTextContent(
      "12,480 sessions · 7% · showing 26+ traces",
    );
    fireEvent.mouseOver(count);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "The list holds the traces of its newest 1,500 sessions. 26+ traces are shown.",
    );
    expect(topicFilterMeta({ topic_filter: { cap: 1500 } }).cap).toBe(1500);
    expect(topicFilterMeta({ topic_filter: { cap: "x" } }).cap).toBeNull();
  });

  it("says how many sessions a cursor-paged list shows so far", async () => {
    act(() =>
      setTopicFilterMeta("sessions", {
        total_rows: 26,
        total_rows_is_lower_bound: true,
        topic_filter: {
          topic_id: TID,
          lens: "want",
          name: "Refund status",
          matched: 12480,
          share: 0.0677,
          total_sorted: 184230,
          truncated: true,
          sorting: false,
          unit_label: { one: "session", many: "sessions" },
        },
      }),
    );
    mount();
    // The line is the design's name and numbers; the tooltip says the rest.
    const count = screen.getByTestId("topic-filter-count");
    expect(count).toHaveTextContent(/^12,480 sessions · 7%$/);
    fireEvent.mouseOver(count);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(
      "7% of all 184,230 sorted sessions in this time range. The newest 10,000 sessions are listed. Showing the latest 26 so far; more load as you scroll.",
    );
  });

  it("says nothing about the rows before a Trace page has any", async () => {
    act(() =>
      setTopicFilterMeta("traces", {
        total_rows: 0,
        total_rows_is_lower_bound: true,
        topic_filter: {
          topic_id: TID,
          lens: "want",
          name: "Refund status",
          matched: 12410,
          share: 0.0674,
          total_sorted: 184230,
          truncated: true,
          sorting: false,
          unit_label: { one: "session", many: "sessions" },
        },
      }),
    );
    window.history.pushState({}, "", link);
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[link]}>
          <TopicFilterBar list="traces" />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const count = screen.getByTestId("topic-filter-count");
    expect(count).toHaveTextContent(/^12,410 sessions · 7%$/);
    fireEvent.mouseOver(count);
    const tip = await screen.findByRole("tooltip");
    expect(tip).not.toHaveTextContent("0+");
    expect(tip).not.toHaveTextContent("are shown");
  });
});
