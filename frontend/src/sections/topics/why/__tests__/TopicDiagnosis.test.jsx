import React from "react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import TopicWhyButton, { topicWhyBody } from "../TopicWhyButton";
import TopicEvidence from "../TopicEvidence";
import { topicEvidenceCsv } from "../topicEvidenceCsv";
import { caseIds } from "../../explore/topic/TopicFixPlan";

const h = vi.hoisted(() => ({ start: vi.fn(), canRun: true, on: true }));
vi.mock("../whyList", () => ({
  startExplanation: h.start,
  useWhyInTopics: () => ({ on: h.on }),
  whyListKeys: { list: (id) => ["why", id] },
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => h.canRun,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const range = { start: "2026-01-01T00:00:00Z", end: "2026-01-15T00:00:00Z" };
const props = {
  projectId: "p1",
  topicId: "refund",
  lens: "want",
  measure: "resolution_rate",
  ...range,
  name: "Refunds",
};
const theme = createTheme({ palette: palette("light") });
function Location() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}
function mount(element) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter
          initialEntries={[
            `${paths.dashboard.insightsHub.topic("p1", "want", "refund")}?action=why`,
          ]}
        >
          {element}
          <Location />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}
beforeEach(() => {
  h.canRun = true;
  h.on = true;
  h.start.mockReset();
});
describe("Topic diagnosis", () => {
  it("does not start an analysis from a URL alone", async () => {
    h.start.mockResolvedValue({ id: "saved" });
    mount(<TopicWhyButton {...props} runId="r1" />);
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "Resolution rate · this topic's sessions in the report",
    );
    expect(h.start).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Start analysis" }));
    expect(h.start).toHaveBeenCalledWith(
      expect.objectContaining({
        project_id: "p1",
        bucket: "day",
        metric: {
          type: "topic_measure",
          id: "resolution_rate",
          topic_id: "refund",
          lens: "want",
          run_id: "r1",
        },
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        paths.dashboard.insightsHub.why("p1", "saved"),
      ),
    );
  });
  it("holds the scoped URL for viewers", () => {
    h.canRun = false;
    mount(<TopicWhyButton {...props} />);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(h.start).not.toHaveBeenCalled();
  });
  it("does not use project measurements when scope is invalid", () => {
    expect(topicWhyBody({ ...props, start: "junk" })).toBeNull();
    expect(topicWhyBody({ ...props, start: range.end })).toBeNull();
    expect(topicWhyBody({ ...props, end: "2026-08-20T00:00:00Z" })).toBeNull();
    expect(
      topicWhyBody({ ...props, end: "2026-01-02T00:00:00Z" }),
    ).toMatchObject({ bucket: "hour", metric: { topic_id: "refund" } });
  });
  it("asks about the change the page shows, across the days it compares", () => {
    const week = {
      start: "2026-01-08T10:00:00.000Z",
      end: "2026-01-15T10:00:00.000Z",
    };
    const compare = {
      mode: "prev7",
      start: "2026-01-01T10:00:00Z",
      end: "2026-01-08T10:00:00Z",
    };
    const ask = (patch) => topicWhyBody({ ...props, ...week, ...patch });
    expect(ask({ compare })).toMatchObject({
      start: "2026-01-01T10:00:00.000Z",
      split_at: week.start,
      end: week.end,
      bucket: "day",
    });
    // Today against the same day last week: that day's level alone, though the
    // days between are looked in too.
    expect(
      topicWhyBody({
        ...props,
        start: "2026-01-14T00:00:00Z",
        end: "2026-01-15T00:00:00Z",
        compare: {
          mode: "prev7",
          start: "2026-01-07T00:00:00Z",
          end: "2026-01-08T00:00:00Z",
        },
      }),
    ).toMatchObject({
      start: "2026-01-07T00:00:00.000Z",
      before_end: "2026-01-08T00:00:00.000Z",
      split_at: "2026-01-14T00:00:00.000Z",
      bucket: "hour",
    });
    expect(ask({ compare })).not.toHaveProperty("before_end");
    // No compare, or a saved report's sample: what moved most in the range.
    for (const patch of [
      {},
      { compare: { mode: "none", start: null, end: null } },
      { compare, runId: "r1" },
    ]) {
      expect(ask(patch)).toMatchObject(week);
      expect(ask(patch)).not.toHaveProperty("split_at");
    }
    // A month reaches the month before it, and no further.
    const month = {
      start: "2026-03-02T00:00:00Z",
      end: "2026-04-01T00:00:00Z",
    };
    const before = (start) => ({ mode: "prev7", start, end: month.start });
    expect(
      ask({ ...month, compare: before("2026-01-31T00:00:00Z") }),
    ).toHaveProperty("split_at", "2026-03-02T00:00:00.000Z");
    expect(
      ask({ ...month, compare: before("2026-01-01T00:00:00Z") }),
    ).not.toHaveProperty("split_at");
  });

  it("asks about the release the page compares with", () => {
    const compare = {
      mode: "release",
      start: "2026-01-01T00:00:00Z",
      end: "2026-01-09T00:00:00Z",
      marker: { id: "m1", name: "Prompt v2.4" },
    };
    expect(topicWhyBody({ ...props, compare })).toMatchObject({
      compare: "before_marker",
      marker_id: "m1",
    });
    // The server takes no filters around a release: the range is asked about.
    const filters = [{ column_id: "session_id" }];
    const filtered = topicWhyBody({ ...props, compare, filters });
    expect(filtered).not.toHaveProperty("marker_id");
    expect(filtered).toMatchObject({ topic_filters: filters });
  });

  it("says which days it sets against which", () => {
    mount(
      <TopicWhyButton
        {...props}
        start="2026-01-08T00:00:00Z"
        end="2026-01-15T00:00:00Z"
        compare={{
          mode: "prev7",
          start: "2026-01-01T00:00:00Z",
          end: "2026-01-08T00:00:00Z",
        }}
      />,
    );
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "2026-01-08 – 2026-01-14 UTC, against 2026-01-01 – 2026-01-07",
    );
  });

  it("names the day a day is set against, not the week between", () => {
    mount(
      <TopicWhyButton
        {...props}
        start="2026-01-14T00:00:00Z"
        end="2026-01-14T15:00:00Z"
        compare={{
          mode: "prev7",
          start: "2026-01-07T00:00:00Z",
          end: "2026-01-07T15:00:00Z",
        }}
      />,
    );
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "2026-01-14 UTC, against 2026-01-07",
    );
  });

  it("names the days a release is read over, not the page's own", () => {
    mount(
      <TopicWhyButton
        {...props}
        start="2026-01-08T00:00:00Z"
        end="2026-01-15T00:00:00Z"
        compare={{
          mode: "release",
          start: "2025-12-19T00:00:00Z",
          end: "2025-12-26T00:00:00Z",
          marker: { id: "m1", name: "v2.4", at: "2025-12-26T09:00:00Z" },
        }}
      />,
    );
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Up to 7 days after v2.4 (2025-12-26 UTC), against as long before it",
    );
    expect(dialog).not.toHaveTextContent("2026-01-08");
  });

  it("links evidence back to the saved run, not a later sample", () => {
    mount(
      <TopicEvidence
        explanation={{
          project_id: "p1",
          request: {
            metric: {
              type: "topic_measure",
              id: "resolution_rate",
              topic_id: "refund",
              run_id: "r1",
              lens: "want",
            },
            window: range,
          },
          result: {
            series: { unit: "%" },
            topic_evidence: [
              {
                key: "prompt_version",
                groups: [{ label: "v2", value: 32, n: 120 }],
              },
            ],
          },
        }}
      />,
    );
    expect(
      screen.getByRole("region", { name: "Topic evidence" }),
    ).toHaveTextContent("Prompt version");
    // Its title matches the page's other section titles (13px, 600).
    expect(
      screen.getByRole("heading", { name: "Inside this topic" }),
    ).toHaveStyle({ fontSize: "13px", fontWeight: "600" });
    expect(screen.getByRole("link", { name: "Open fix plan" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/topics/want/refund?run=r1&action=fix",
    );
  });
  it("opens a live fix plan on the change itself, not the whole window", () => {
    mount(
      <TopicEvidence
        explanation={{
          project_id: "p1",
          request: {
            metric: {
              type: "topic_measure",
              id: "resolution_rate",
              topic_id: "refund",
              lens: "want",
            },
            window: {
              start: "2026-12-04T00:00:00.000Z",
              end: "2026-12-17T00:00:00.000Z",
            },
          },
          result: {
            series: { unit: "%" },
            change: {
              onset: { t: "2026-12-10T00:00:00.000Z", delta: -31 },
              segments: [{ mean: 92 }],
            },
            topic_evidence: [],
          },
        }}
      />,
    );
    const fix = screen.getByRole("link", { name: "Open fix plan" });
    const query = new URLSearchParams(fix.getAttribute("href").split("?")[1]);
    expect(query.get("start")).toBe("2026-12-10T00:00:00.000Z");
    expect(query.get("end")).toBe("2026-12-17T00:00:00.000Z");
    expect(query.get("compare")).toBe("prev7");
    expect(query.get("action")).toBe("fix");
    // Open topic keeps the explained window.
    const open = screen.getByRole("link", { name: "Open topic" });
    expect(open.getAttribute("href")).toContain(
      "start=2026-12-04T00%3A00%3A00.000Z",
    );
  });
  it("exports only this topic's failing units and caps the cohort", () => {
    const unit = (id, outcome = "unresolved", category_id = "refund") => ({
      unit_id: `a0000000-0000-4000-8000-${String(id).padStart(12, "0")}`,
      category_id,
      facets: { outcome },
    });
    const picked = caseIds(
      [
        unit(0, "resolved"),
        unit(1, "escalated", "orders"),
        unit(2),
        unit(2),
        ...Array.from({ length: 1000 }, (_, i) => unit(i + 3)),
      ],
      "refund",
      false,
    );
    expect(picked).toHaveLength(50);
    expect(picked[0]).toBe(unit(2).unit_id);
    expect(picked[49]).toBe(unit(51).unit_id);
    expect(
      caseIds([{ unit_id: "bad id", outcome: "escalated" }], "refund", true),
    ).toEqual([]);
  });
});

it("exports only the scoped numbers and quotes formula-like labels", () => {
  const data = topicEvidenceCsv({
    request: {
      metric: { id: "resolution_rate", name: "=label", run_id: "r1" },
      window: { ...range, bucket: "day" },
    },
    result: {
      series: { unit: "%", points: [{ t: range.start, value: 65, n: 40 }] },
      topic_evidence: [
        { key: "model", groups: [{ label: "v2", value: 62, n: 28 }] },
      ],
      behaviour: { summary: { transcript: "sensitive session content" } },
    },
  });
  expect(data).toContain("'=label");
  expect(data).toContain('"day","2026-01-01T00:00:00Z",40,65');
  expect(data).toContain('"model","v2",28,62');
  expect(data).not.toContain("sensitive session content");
});

it("preserves the topic, metric and time window in the simulation handoff", () => {
  const explanation = {
    project_id: "p1",
    request: {
      metric: {
        type: "topic_measure",
        id: "error_share",
        lens: "want",
        topic_id: "incident",
      },
      window: range,
    },
    result: {},
  };
  mount(<TopicEvidence explanation={explanation} />);
  const href = screen
    .getByRole("link", { name: "Test in Simulate" })
    .getAttribute("href");
  const target = new URL(href, "https://example.invalid");
  expect(target.pathname).toBe("/dashboard/insights/p1/topics/want/incident");
  expect(Object.fromEntries(target.searchParams)).toEqual({
    source: "live",
    measure: "error_share",
    action: "simulate",
    ...range,
  });
});

// A whole project's number that moved: 92 down to 61.
const MOVED = {
  change: {
    onset: { t: "2026-12-11T00:00:00Z", delta: -31 },
    segments: [{ mean: 92 }, { mean: 61 }],
  },
};

it("asks for a topic before a number over every topic opens a fix plan", async () => {
  const { enqueueSnackbar } = await import("notistack");
  const explanation = {
    id: "e2",
    project_id: "p1",
    request: { metric: { type: "measure", id: "resolution_rate" } },
    result: MOVED,
  };
  mount(<TopicEvidence explanation={explanation} />);
  expect(screen.queryByRole("region", { name: "Topic evidence" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open fix plan" }));
  const [text, options] = vi.mocked(enqueueSnackbar).mock.calls.at(-1);
  expect(text).toBe(
    "This number covers every topic. Pick a topic in Topics to open its fix plan.",
  );
  expect(options.variant).toBe("info");
  // Its action opens Topics, where a topic is picked.
  render(options.action());
  fireEvent.click(screen.getByRole("button", { name: "Open Topics" }));
  expect(screen.getByTestId("location")).toHaveTextContent(
    paths.dashboard.insightsHub.overview("p1"),
  );
});

it("links to no topic from a topic measure over all topics", () => {
  mount(
    <TopicEvidence
      explanation={{
        id: "e6",
        project_id: "p1",
        request: {
          metric: {
            type: "topic_measure",
            id: "resolution_rate",
            lens: "want",
          },
          window: range,
        },
        result: MOVED,
      }}
    />,
  );
  // There is no topic to open, so no panel and no link to an unnamed one;
  // the fix plan asks for a topic first, as for any number over every topic.
  expect(screen.queryByRole("region", { name: "Topic evidence" })).toBeNull();
  for (const link of screen.queryAllByRole("link")) {
    expect(link.getAttribute("href")).not.toContain("undefined");
  }
  expect(screen.getByRole("button", { name: "Open fix plan" })).toBeVisible();
});

it("links no topic page from a grouping's number over all its topics", async () => {
  const { enqueueSnackbar } = await import("notistack");
  const explanation = {
    id: "e6",
    project_id: "p1",
    request: {
      metric: { type: "topic_measure", id: "resolution_rate", lens: "want" },
      window: range,
    },
    result: MOVED,
  };
  mount(<TopicEvidence explanation={explanation} />);
  // No "Inside this topic", and no link to /topics/want/undefined.
  expect(screen.queryByRole("region", { name: "Topic evidence" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Open fix plan" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open fix plan" }));
  expect(vi.mocked(enqueueSnackbar).mock.calls.at(-1)[0]).toBe(
    "This number covers every topic. Pick a topic in Topics to open its fix plan.",
  );
});

it("offers a topic's normal ups and downs nothing to fix or export", () => {
  mount(
    <TopicEvidence
      explanation={{
        id: "e5",
        project_id: "p1",
        request: {
          metric: {
            type: "topic_measure",
            id: "resolution_rate",
            topic_id: "refund",
            lens: "want",
          },
          window: range,
        },
        result: {
          family: "noise",
          verdict: { kind: "noise" },
          change: { is_noise: true, onset: null, segments: [{ mean: 90 }] },
          series: {
            unit: "%",
            points: [{ t: range.start, value: 90, n: 40 }],
          },
          topic_evidence: [],
        },
      }}
    />,
  );
  const panel = screen.getByRole("region", { name: "Topic evidence" });
  // The topic still opens; nothing offers to fix or export a non-change.
  expect(within(panel).getByRole("link", { name: "Open topic" })).toBeVisible();
  for (const name of ["Open fix plan", "Test in Simulate"]) {
    expect(within(panel).queryByRole("link", { name })).toBeNull();
  }
  expect(
    within(panel).queryByRole("button", { name: "Export evidence" }),
  ).toBeNull();
});

it("offers no fix plan on a number over every topic to a viewer", () => {
  h.canRun = false;
  mount(
    <TopicEvidence
      explanation={{
        id: "e3",
        project_id: "p1",
        request: { metric: { type: "measure", id: "resolution_rate" } },
        result: MOVED,
      }}
    />,
  );
  expect(screen.queryByRole("button", { name: "Open fix plan" })).toBeNull();
});

it.each([
  [
    "normal ups and downs",
    {
      family: "noise",
      change: {
        is_noise: true,
        onset: null,
        segments: [{ mean: 2 }],
      },
    },
  ],
  ["no number read", { family: null, change: null }],
])("offers no fix plan for %s over every topic", (_label, result) => {
  mount(
    <TopicEvidence
      explanation={{
        id: "e4",
        project_id: "p1",
        request: { metric: { type: "system_metric", id: "span_count" } },
        result,
      }}
    />,
  );
  expect(screen.queryByRole("button", { name: "Open fix plan" })).toBeNull();
});
