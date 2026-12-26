import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { renderWithRouter } from "src/utils/test-utils";
import CompareScores from "../CompareScores";
import OneScore from "../OneScore";
import ScoresOverview, { OverviewLead } from "../ScoresOverview";
import {
  LABELS,
  items,
  label,
  overview,
  overviewRow,
  starReport,
  thumbsReport,
} from "./fixtures";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const NOW = Date.parse("2026-11-20T12:00:00Z");
const one = (report, props) =>
  renderWithRouter(
    <OneScore
      projectId="p1"
      report={report}
      labels={LABELS}
      onCompare={vi.fn()}
      now={NOW}
      {...props}
    />,
  );
const filterOf = (link) =>
  JSON.parse(
    new URL(link.getAttribute("href"), "http://app").searchParams.get(
      "observeLinkFilter",
    ),
  )[0].filter_config.filter_value;

describe("all scores", () => {
  const show = (data) =>
    renderWithRouter(
      <>
        <OverviewLead overview={data} />
        <ScoresOverview
          overview={data}
          scoreHref={(id) => `/scores?score=${id}`}
          now={NOW}
        />
      </>,
    );

  it("shows a row for each, and opens the score of the row", () => {
    show(
      overview([
        overviewRow("t", {
          n: 1208,
          headline: { value: 0.76, category: "up" },
          before: { n: 380, value: 0.68 },
          change: { delta: 0.08, clear: true, better: true },
          people: 5,
          sources: [
            { score_source: "human", n: 900 },
            { score_source: "end_user", n: 308 },
          ],
          spread: [
            { value: "up", lower: null, upper: null, count: 918 },
            { value: "down", lower: null, upper: null, count: 290 },
          ],
        }),
        overviewRow("w", { kind: "text", latest: "Too long", n: 2 }),
      ]),
    );
    expect(screen.getByText("1,210 scores")).toBeInTheDocument();
    expect(
      screen.getByText(/9 traces, 2 spans and 1 session, given by 2 people/),
    ).toBeInTheDocument();
    const [thumbs, text] = within(
      screen.getByRole("list", { name: "Scores of this project" }),
    ).getAllByRole("link");
    // Each link says its whole row.
    expect(thumbs).toHaveAccessibleName(
      "Helpful: 76% thumbs up. 1,208 scores. 8 points up. given by 5 people, end users. last 15 d ago",
    );
    expect(thumbs).toHaveAttribute("href", "/scores?score=t");
    expect(thumbs).toHaveTextContent("76% thumbs up");
    expect(thumbs).toHaveTextContent("8 points up");
    expect(thumbs).toHaveTextContent("5 people, end users");
    expect(text).toHaveTextContent("“Too long”");
  });

  it("names the scores nobody gave in the range", () => {
    show(overview([overviewRow("t")], { unscored: [label("s"), label("c")] }));
    expect(
      screen.getByText(/Nobody gave these in this range/),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Quality" })).toHaveAttribute(
      "href",
      "/scores?score=s",
    );
  });

  it("says when it counts only a part, and when names are left out", () => {
    show(
      overview([overviewRow("t")], {
        counted_from: "2026-11-14T09:12:00Z",
        before_counted: false,
        labels_truncated: true,
        unscored: [label("s")],
      }),
    );
    expect(screen.getByText(/Nobody gave these since then/)).toBeVisible();
    expect(screen.getByRole("note")).toHaveTextContent(
      /more scores than one page counts/,
    );
    expect(screen.getByText("not compared")).toBeInTheDocument();
    expect(screen.getByText(/more scores than are listed/)).toHaveTextContent(
      /the first 2 by name/,
    );
  });
});

describe("one score", () => {
  it("answers first, in a sentence that opens the thumbs down", () => {
    one(thumbsReport());
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "75% thumbs up, from 4 answers",
    );
    const sentence = screen.getByText(/the difference could be chance/);
    expect(sentence).toHaveTextContent("1 answer was thumbs down, on 1 trace.");
    const link = within(sentence).getByRole("link", { name: "1 trace" });
    expect(filterOf(link)).toMatchObject({
      source_type: "trace",
      answer: [{ filter_type: "thumbs", filter_value: "down" }],
    });
  });

  it("opens behind each bar what the bar counts", () => {
    one(thumbsReport(), { source: "end_user" });
    const [up, down] = screen.getAllByTestId("score-bar");
    expect(up).toHaveAccessibleName("Thumbs up: 3 answers. Opens 3 traces");
    expect(filterOf(down)).toEqual({
      source_type: "trace",
      answer: [
        { filter_type: "thumbs", filter_op: "equals", filter_value: "down" },
      ],
      scored_from: "2026-11-01T00:00:00.000Z",
      scored_to: "2026-12-01T00:00:00.000Z",
      score_source: "end_user",
    });
  });

  it("says more on hover: a bar what it opens, a day its numbers", async () => {
    one(thumbsReport());
    const tip = async (element, words) => {
      fireEvent.mouseOver(element);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(words);
      fireEvent.mouseLeave(element);
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    };
    await tip(screen.getAllByTestId("score-bar")[1], "Opens 1 trace");
    await tip(
      screen.getAllByTestId("score-day").find((day) => day.tagName === "A"),
      /100% thumbs up, 3 answers\s*Opens 3 traces/,
    );
  });

  it("offers the lists where one bar counts traces, spans and sessions", () => {
    const report = starReport([3, 0, 0, 0, 1]);
    report.distribution.bucket_items[0] = items(2, 1);
    one(report);
    const lowest = screen.getAllByTestId("score-bar").at(-1);
    expect(lowest.tagName).toBe("BUTTON");
    fireEvent.click(lowest);
    const menu = within(screen.getByRole("menu"));
    expect(menu.getByRole("menuitem", { name: "2 traces" })).toHaveAttribute(
      "href",
      expect.stringContaining("selectedTab=trace"),
    );
    expect(menu.getByRole("menuitem", { name: "1 span" })).toHaveAttribute(
      "href",
      expect.stringContaining("selectedTab=spans"),
    );
  });

  it("is no control where a bar counts nothing", () => {
    one(starReport([1, 0, 0, 0, 0]));
    const [five] = screen.getAllByTestId("score-bar");
    expect(five.tagName).toBe("DIV");
    expect(five).not.toHaveAttribute("href");
  });

  it("opens a day with the hours it covers, and none that has no answer", () => {
    one(thumbsReport());
    expect(screen.getAllByTestId("score-day").length).toBeGreaterThan(15);
    expect(
      screen.getByText(
        "Dashed: 70% in the 30 days before. Hollow: fewer than 5 answers. Grey bars: how many answers.",
      ),
    ).toBeInTheDocument();
    const days = screen
      .getAllByTestId("score-day")
      .filter((day) => day.tagName === "A");
    expect(days).toHaveLength(2);
    expect(filterOf(days[0])).toMatchObject({
      scored_from: "2026-11-03T00:00:00.000Z",
      scored_to: "2026-11-04T00:00:00.000Z",
    });
    expect(days[0].getAttribute("aria-label")).toMatch(
      /100% thumbs up, 3 answers\. Opens 3 traces$/,
    );
  });

  it("opens what a person scored, and what end users did", () => {
    one(thumbsReport());
    const [asha, users] = screen.getAllByTestId("score-giver");
    expect(asha).toHaveTextContent("Asha Rao");
    expect(asha).toHaveTextContent("100%");
    expect(filterOf(asha)).toMatchObject({
      score_source: "human",
      annotator_id: "asha",
    });
    expect(users).toHaveTextContent("End users");
    expect(filterOf(users)).toMatchObject({ score_source: "end_user" });
    expect(filterOf(users)).not.toHaveProperty("annotator_id");
  });

  it("lists where two people differ, side by side, five and then all", async () => {
    const difference = (index) => ({
      item: {
        source_type: "trace",
        trace_id: `trace-${index}`,
        span_id: null,
        session_id: null,
        title: index ? `Question ${index}` : null,
      },
      at: "2026-11-05T10:00:00Z",
      gap: null,
      answers: [
        { annotator_id: "1", name: "Asha Rao", value: null, values: ["up"] },
        { annotator_id: "2", name: "Ben Ortiz", value: null, values: ["down"] },
      ],
    });
    one(
      thumbsReport({
        details: {
          reviewers: {
            n: 40,
            items: items(40),
            min_overlap: 5,
            agreed: 33,
            expected: 20.4,
            alpha: 0.65,
            typical_gap: null,
            random_gap: null,
            differ: 7,
            differences: [...Array(7).keys()].map(difference),
          },
        },
      }),
    );
    expect(screen.getByText(/gave the same answer on 33/)).toHaveTextContent(
      "They mostly agree. Two or more people scored the same 40 traces and gave the same answer on 33. By chance it would be about 20.",
    );
    // The measure's name is in the hint alone.
    expect(screen.queryByText(/Krippendorff|kappa/i)).toBeNull();
    fireEvent.mouseOver(screen.getByText("They mostly agree."));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^Krippendorff's alpha 0\.65/,
    );
    const rows = screen.getAllByTestId("score-difference");
    expect(rows).toHaveLength(5);
    expect(rows[1]).toHaveAttribute(
      "href",
      "/dashboard/observe/p1/trace/trace-1",
    );
    expect(rows[1]).toHaveTextContent("Question 1");
    expect(rows[1]).toHaveTextContent("Asha Thumbs up");
    expect(rows[1]).toHaveTextContent("Ben Thumbs down");
    expect(rows[0]).toHaveTextContent("Trace trace-0");
    fireEvent.click(
      screen.getByRole("button", { name: "Show all 7 they differ on" }),
    );
    expect(screen.getAllByTestId("score-difference")).toHaveLength(7);
  });

  it("leads to a queue where nothing was scored twice", () => {
    one(thumbsReport());
    expect(
      screen.getByRole("link", { name: "annotation queue" }),
    ).toHaveAttribute("href", "/dashboard/annotations/queues");
  });

  it("shows what was written, with its trace", () => {
    const written = {
      text: "It kept asking for the order number.",
      value: null,
      values: ["down"],
      score_source: "end_user",
      name: null,
      at: "2026-11-05T10:00:00Z",
      item: {
        source_type: "trace",
        trace_id: "trace-9",
        span_id: null,
        session_id: null,
        title: "Where is my refund?",
      },
    };
    const { unmount } = one(thumbsReport({ details: { written: [written] } }));
    expect(screen.getByText("Latest comments")).toBeInTheDocument();
    const row = screen.getByTestId("score-written");
    expect(row).toHaveAttribute("href", "/dashboard/observe/p1/trace/trace-9");
    expect(row).toHaveTextContent("Where is my refund?");
    expect(row).toHaveTextContent("End user, thumbs down");
    unmount();

    one(
      thumbsReport({
        distribution: { label: label("w"), kind: "text", n: 1 },
        details: {
          headline: { value: null, category: null },
          reviewers: null,
          written: [{ ...written, values: [] }],
        },
      }),
    );
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "1 written answer",
    );
    expect(screen.getByText("Latest answers")).toBeInTheDocument();
    expect(screen.queryByTestId("score-bar")).toBeNull();
    expect(screen.queryByText("Do they agree?")).toBeNull();
  });

  it("offers only the scores this one can be set against", () => {
    const offered = (report, props) => {
      const { unmount } = one(report, props);
      const field = screen.queryByRole("combobox", { name: "Compare with" });
      let names = null;
      if (field) {
        fireEvent.mouseDown(field);
        names = screen.getAllByRole("option").map((item) => item.textContent);
      }
      unmount();
      return names;
    };
    // Stars are numbers; thumbs compare with thumbs only.
    expect(offered(starReport([1, 0, 0, 0, 2]))).toEqual([
      "No comparison",
      "helpfulness",
      "accuracy",
    ]);
    expect(offered(thumbsReport())).toBeNull();
    expect(offered(thumbsReport(), { compareId: "c" })).toEqual([
      "No comparison",
      "Verdict",
    ]);
    // Scores of sessions are not paired.
    expect(
      offered(
        starReport([1, 0, 0, 0, 2], { details: { items: items(0, 0, 3) } }),
      ),
    ).toBeNull();
  });

  it("says when rarer values are left out", () => {
    one(thumbsReport({ distribution: { categories_truncated: true } }));
    expect(
      screen.getByText(/Only the 2 most frequent values are shown/i),
    ).toBeInTheDocument();
  });
});

describe("two scores", () => {
  const base = {
    pearson: null,
    spearman: null,
    kappa: null,
    accuracy: null,
    labels: [],
    matrix: [],
    points: [],
    pairs: [],
    points_truncated: false,
    min_overlap: 5,
  };
  const compare = (name, agreement) =>
    renderWithRouter(
      <CompareScores
        projectId="p1"
        label={label(name)}
        agreement={agreement}
        at="2026-12-01T00:00:00Z"
      />,
    );

  it("shows a point for each trace that has both numbers, as its link", () => {
    compare("a", {
      ...base,
      label: label("b"),
      kind: "numeric",
      status: "ok",
      n: 600,
      pearson: 0.8,
      spearman: 0.75,
      points: [
        { x: 1, y: 2, trace_id: "t1", span_id: null },
        { x: 2, y: 1, trace_id: "t2", span_id: null },
      ],
      points_truncated: true,
    });
    expect(
      screen.getByText(/accuracy is nearly always high too/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Pearson|Spearman/)).toBeNull();
    expect(
      screen.getByRole("link", { name: /helpfulness 1, accuracy 2/ }),
    ).toHaveAttribute("href", "/dashboard/observe/p1/trace/t1");
    expect(screen.getByText(/The chart shows 2 of 600/)).toBeInTheDocument();
  });

  it("shows one table for two sets of answers, and lists a cell", () => {
    compare("c", {
      ...base,
      label: { id: "d", name: "Judge", type: "categorical" },
      kind: "categorical",
      status: "ok",
      n: 10,
      kappa: 0.6,
      accuracy: 0.8,
      labels: ["fail", "pass"],
      matrix: [
        [4, 1],
        [1, 4],
      ],
      pairs: [
        { a: "fail", b: "pass", trace_id: "abcdefgh-1", span_id: null },
        { a: "pass", b: "pass", trace_id: "ijklmnop-1", span_id: null },
      ],
    });
    expect(screen.getAllByRole("table")).toHaveLength(1);
    expect(screen.getByText(/the two say the same on 8/)).toBeInTheDocument();
    expect(screen.queryByText(/kappa/)).toBeNull();
    fireEvent.click(
      screen.getByRole("button", {
        name: "Verdict fail and Judge pass: 1. List them",
      }),
    );
    expect(screen.getByRole("link", { name: "abcdefgh" })).toHaveAttribute(
      "href",
      "/dashboard/observe/p1/trace/abcdefgh-1",
    );
    expect(screen.queryByRole("link", { name: "ijklmnop" })).toBeNull();
  });

  it("explains when too few traces have both scores", () => {
    compare("a", {
      ...base,
      label: label("b"),
      kind: "numeric",
      status: "insufficient_overlap",
      n: 3,
    });
    expect(
      screen.getByText(/Only 3 traces or spans have both scores.*at least 5/),
    ).toBeInTheDocument();
  });

  it("explains when the scores can't be compared", () => {
    compare("a", {
      ...base,
      label: label("c"),
      kind: "incompatible",
      status: "incompatible",
      n: 1,
    });
    expect(screen.getByText(/can't be compared/i)).toBeInTheDocument();
  });

  it("asks for a second score when none is picked", () => {
    compare("a", null);
    expect(screen.getByText(/Pick a second score/i)).toBeInTheDocument();
  });
});
