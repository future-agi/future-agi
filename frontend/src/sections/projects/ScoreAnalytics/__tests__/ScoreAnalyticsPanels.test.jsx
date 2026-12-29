import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { renderWithRouter } from "src/utils/test-utils";
import CompareScores from "../CompareScores";
import OneScore from "../OneScore";
import OwnAnswer from "../OwnAnswer";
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

const {
  trace,
  session,
  get,
  createScore,
  deleteScore,
  readAgain,
  scores,
  may,
  UNREAD,
} = vi.hoisted(() => ({
  may: { edit: true },
  trace: vi.fn(),
  session: vi.fn(),
  get: vi.fn(),
  createScore: vi.fn(),
  deleteScore: vi.fn(),
  readAgain: vi.fn(),
  // What the server knows of the opened thing, by its id; UNREAD where it
  // does not answer.
  scores: {},
  UNREAD: "unread",
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "me" } }),
}));
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: may.edit }),
}));
vi.mock("src/api/scores/scores", () => ({
  useCreateScore: () => ({ mutate: createScore, isPending: false }),
  useDeleteScore: () => ({ mutate: deleteScore, isPending: false }),
  useScoresForSource: (type, id) =>
    scores[id] === UNREAD
      ? { isLoading: false, isLoadingError: true, refetch: readAgain }
      : { data: scores[id] ?? [], isLoading: false, isLoadingError: false },
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));
// The two drawers are products of their own; what they are handed is ours.
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: (props) => {
    trace(props);
    return (
      <div role="dialog" aria-label={props.ariaLabel}>
        {props.notice}
      </div>
    );
  },
}));
vi.mock("src/sections/projects/TracesDrawer/TracesDrawer", () => ({
  default: (props) => {
    session(props);
    return (
      <div role="dialog" aria-label={props.ariaLabel}>
        {props.notice}
      </div>
    );
  },
}));

beforeEach(() => {
  [trace, session, createScore, deleteScore, readAgain].forEach((mock) =>
    mock.mockClear(),
  );
  Object.keys(scores).forEach((id) => delete scores[id]);
  may.edit = true;
  get.mockReset();
});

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
        overviewRow("w", {
          kind: "text",
          said_most: { text: "Too long", n: 2 },
          n: 2,
        }),
      ]),
    );
    expect(screen.getByText("2 scores, 1,210 answers")).toBeInTheDocument();
    expect(
      screen.getByText(/9 traces, 2 spans and 1 session, given by 2 people/),
    ).toBeInTheDocument();
    const [thumbs, text] = within(
      screen.getByRole("list", { name: "Scores of this project" }),
    ).getAllByRole("link");
    // Each link says its whole row.
    expect(thumbs).toHaveAccessibleName(
      "Helpful: 76% thumbs up. 1,208 answers. 8 points up, was 68%. given by 5 people, end users. last 15 d ago",
    );
    expect(thumbs).toHaveAttribute("href", "/scores?score=t");
    expect(thumbs).toHaveTextContent("76% thumbs up");
    expect(thumbs).toHaveTextContent("8 points up");
    expect(thumbs).toHaveTextContent("5 people, end users");
    expect(text).toHaveTextContent("100% “Too long”");
  });

  it("leads from each row to the ones its reviewers differ on", () => {
    show(
      overview([
        overviewRow("t", { differ: 23, tied: 16 }),
        overviewRow("c", { differ: 2 }),
        overviewRow("s"),
      ]),
    );
    expect(
      screen
        .getAllByTestId("score-differs")
        .map((link) => [
          link.getAttribute("aria-label"),
          link.getAttribute("href"),
        ]),
    ).toEqual([
      [
        "Helpful: reviewers differ on 23, 16 of them open. Show them",
        "/scores?score=t#agreement",
      ],
      [
        "Verdict: reviewers differ on 2, none of them open. Show them",
        "/scores?score=c#agreement",
      ],
    ]);
    // The row says it too, for where there is no room for the column.
    expect(screen.getAllByTestId("score-row")[0]).toHaveAccessibleName(
      /reviewers differ on 23/,
    );
  });

  it("puts the rows in the order of a column, and back", () => {
    show(
      overview([
        overviewRow("t", { n: 90, differ: 1 }),
        overviewRow("s", { n: 20, differ: 7 }),
        overviewRow("c", {
          n: 10,
          change: { delta: -0.2, clear: true, better: false },
        }),
      ]),
    );
    const names = () =>
      screen
        .getAllByTestId("score-row")
        .map((row) => row.getAttribute("aria-label").split(":")[0]);
    // What got clearly worse is what one looks for.
    expect(names()).toEqual(["Verdict", "Helpful", "Quality"]);
    // The header stands only over a wide table, and jsdom has no width.
    const differ = screen.getByRole("button", {
      name: "Reviewers differ",
      hidden: true,
    });
    fireEvent.click(differ);
    expect(differ).toHaveAttribute("aria-pressed", "true");
    expect(names()).toEqual(["Quality", "Helpful", "Verdict"]);
    fireEvent.click(differ);
    expect(names()).toEqual(["Verdict", "Helpful", "Quality"]);
  });

  it("names every bar of a row's drawing on hover", async () => {
    show(
      overview([
        overviewRow("c", {
          n: 40,
          headline: { value: 0.75, category: "Correct" },
          spread: [
            { value: "Correct", lower: null, upper: null, count: 30 },
            { value: "Wrong", lower: null, upper: null, count: 10 },
          ],
        }),
      ]),
    );
    fireEvent.mouseOver(screen.getByTestId("score-spread"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Correct75%Wrong25%",
    );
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
      /more answers than one page counts/,
    );
    expect(screen.getByText("not compared")).toBeInTheDocument();
    expect(screen.getByText(/more scores than are listed/)).toHaveTextContent(
      /the first 2 by name/,
    );
  });
});

describe("one score", () => {
  it("does not say nobody gave it before of one person's answers", () => {
    const { container } = one(thumbsReport({ details: { before: null } }), {
      source: "human",
      person: { id: "asha", name: "Asha Rao" },
    });
    expect(container).toHaveTextContent(
      "Asha Rao did not give this score in the 30 days before.",
    );
    expect(container).not.toHaveTextContent(/Nobody gave/);
  });

  it("answers first, in a sentence that opens the thumbs down", () => {
    one(thumbsReport());
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Helpful: 75% thumbs up",
    );
    const sentence = screen.getByText(/no clear change/);
    expect(sentence).toHaveTextContent(
      "From 4 answers on 4 traces. In the 30 days before it was 70% of 10 answers: no clear change. Thumbs down was given once, on 1 trace.",
    );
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
      scored_from: "2026-11-01T00:00:00Z",
      scored_to: "2026-12-01T00:00:00Z",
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
    // Days of three answers and one say little: the line holds seven together,
    // and no day is said to stand out. The last seven have no answer, so there
    // is nothing to write at its end; the dashed line says what it is.
    expect(screen.getByTestId("score-before-end")).toHaveTextContent(
      "70% before",
    );
    expect(screen.queryByTestId("score-line-end")).toBeNull();
    expect(screen.queryByTestId("score-day-unusual")).toBeNull();
    // Every mark is one of those that are there every time.
    expect(screen.queryByText(/dot:|Hatched:/)).toBeNull();
    const days = screen
      .getAllByTestId("score-day")
      .filter((day) => day.tagName === "A");
    expect(days).toHaveLength(2);
    expect(filterOf(days[0])).toMatchObject({
      scored_from: "2026-11-03T00:00:00Z",
      scored_to: "2026-11-04T00:00:00.000Z",
    });
    expect(days[0].getAttribute("aria-label")).toMatch(
      /100% thumbs up, 3 answers\. Opens 3 traces$/,
    );
  });

  it("draws no trend through one day or two", () => {
    const { unmount } = one(
      thumbsReport({
        window: {
          start: "2026-11-19T00:00:00Z",
          end: "2026-11-20T12:00:00Z",
        },
        trend: [],
      }),
    );
    expect(screen.queryByTestId("score-day")).toBeNull();
    expect(screen.queryByText(/day by day/)).toBeNull();
    expect(screen.getAllByTestId("score-bar")).toHaveLength(2);
    unmount();
    one(
      thumbsReport({
        window: {
          start: "2026-11-18T00:00:00Z",
          end: "2026-11-20T12:00:00Z",
        },
        trend: [],
      }),
    );
    expect(screen.getByText("Thumbs up, day by day")).toBeInTheDocument();
  });

  it("writes at the end of the line what the last seven days say", () => {
    const report = thumbsReport();
    const last = (date, n, ratio) => ({
      ...report.trend[1],
      date,
      n,
      ratios: [{ value: "up", ratio }],
      start: `${date}T00:00:00Z`,
    });
    report.trend = [last("2026-11-15", 2, 0), last("2026-11-19", 6, 1)];
    one(report);
    expect(screen.getByTestId("score-line-end")).toHaveTextContent(
      "75%last 7 days",
    );
    // 75% and 70% are close: the two stand apart, the higher one above.
    const away = (id) =>
      Number(
        getComputedStyle(screen.getByTestId(id)).transform.match(
          /\+ (-?\d+)px/,
        )[1],
      );
    expect(away("score-line-end")).toBeLessThan(0);
    expect(away("score-before-end")).toBeGreaterThan(0);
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

  const said = (score_source, annotator_id, name, vote) => ({
    score_source,
    annotator_id,
    name,
    value: null,
    values: [vote],
  });
  const asha = said("human", "1", "Asha Rao", "up");
  const ben = said("human", "2", "Ben Ortiz", "down");
  const difference = (index, answers = [asha, ben], item = {}) => ({
    item: {
      source_type: "trace",
      trace_id: `trace-${index}`,
      span_id: null,
      session_id: null,
      title: index ? `Question ${index}` : null,
      ...item,
    },
    at: "2026-11-05T10:00:00Z",
    gap: null,
    majority: null,
    answers,
  });
  const reviewers = (rest) => ({
    n: 40,
    items: items(40),
    min_overlap: 5,
    agreed: 33,
    expected: 20.4,
    alpha: 0.65,
    beyond_chance: true,
    typical_gap: null,
    random_gap: null,
    differ: 7,
    tied: 7,
    differences: [...Array(7).keys()].map((index) => difference(index)),
    ...rest,
  });
  const mei = { ...said("human", "3", "Mei Lin", "down"), comment: "No date." };
  const settled = (index) => ({
    ...difference(index, [asha, ben, mei]),
    majority: { value: null, values: ["down"], n: 2 },
  });
  const myAnswer = () =>
    within(screen.getByRole("group", { name: "Your answer to Helpful" }));

  it("goes through a list beside the page, and keeps the list as it was", async () => {
    one(thumbsReport({ details: { reviewers: reviewers() } }));
    fireEvent.click(screen.getAllByTestId("score-difference")[1]);
    const strip = await screen.findByTestId("score-said");
    expect(strip).toHaveTextContent("HelpfulAsha Thumbs upBen Thumbs down");
    expect(strip).toHaveTextContent("2 of 7, 7 open");
    // The keys go on in the drawer, and it says where one is.
    expect(strip).toHaveFocus();
    expect(strip).toHaveAccessibleName("Helpful, 2 of 7");
    expect(
      screen.getByRole("dialog", { name: "Helpful, 2 of 7" }),
    ).toBeInTheDocument();
    expect(trace.mock.lastCall[0]).toMatchObject({
      open: true,
      traceId: "trace-1",
      projectId: "p1",
      hasPrev: true,
      hasNext: true,
    });
    act(() => trace.mock.lastCall[0].onNext());
    expect(trace.mock.lastCall[0].traceId).toBe("trace-2");
    expect(screen.getByTestId("score-said")).toHaveTextContent("3 of 7");
    expect(screen.getByTestId("score-said")).toHaveFocus();
    act(() => trace.mock.lastCall[0].onClose());
    expect(screen.queryByRole("dialog")).toBeNull();
    const rows = screen.getAllByTestId("score-difference");
    expect(rows).toHaveLength(5);
    // Back in the list, at the one that was open last.
    await waitFor(() => expect(rows[2]).toHaveFocus());
  });

  const saved = (id) => {
    const [asked, { onSuccess }] = createScore.mock.lastCall;
    act(() => onSuccess({ data: { result: { id } } }));
    return asked;
  };

  it("takes an answer in one press and goes on to the next open one", async () => {
    const onSaved = vi.fn();
    one(
      thumbsReport({
        details: {
          form: { choices: [], allow_notes: true },
          reviewers: reviewers({
            differ: 3,
            tied: 2,
            differences: [difference(1), difference(2), settled(3)],
          }),
        },
      }),
      { onSaved },
    );
    expect(screen.getByTestId("score-differ")).toHaveTextContent(
      "The reviewers differ on 3, 2 of them open: no answer has more than half.",
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Go through the 2 open" }),
    );
    await screen.findByTestId("score-said");
    fireEvent.change(myAnswer().getByRole("textbox", { name: "Why" }), {
      target: { value: " It never says when. " },
    });
    fireEvent.click(myAnswer().getByRole("button", { name: "Thumbs down" }));
    expect(saved("score-1")).toEqual({
      sourceType: "trace",
      sourceId: "trace-1",
      // Another project can hold a trace of the same id.
      projectId: "p1",
      labelId: "t",
      value: { value: "down" },
      notes: "It never says when.",
    });
    expect(onSaved).toHaveBeenCalledTimes(1);
    const strip = () => screen.getByTestId("score-said");
    expect(trace.mock.lastCall[0].traceId).toBe("trace-2");
    expect(strip()).toHaveTextContent("2 of 3, 1 open");
    expect(screen.getByRole("status")).toHaveTextContent(
      "Saved: thumbs down for “Question 1”.",
    );
    // The next one starts without the words of the last.
    expect(myAnswer().getByRole("textbox", { name: "Why" })).toHaveValue("");

    // A key is a press; the last one leaves nothing open.
    fireEvent.keyDown(document.body, { key: "1" });
    expect(saved("score-2").value).toEqual({ value: "up" });
    expect(trace.mock.lastCall[0].traceId).toBe("trace-2");
    expect(strip()).toHaveTextContent(
      "Saved: thumbs up. Nothing is left open.",
    );
    expect(
      myAnswer().getByRole("button", { name: "Thumbs up" }),
    ).toHaveAttribute("aria-pressed", "true");

    // Undo takes the last one back, and leads to it.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    const [taken, { onSuccess }] = deleteScore.mock.lastCall;
    expect(taken).toMatchObject({ scoreId: "score-2", sourceId: "trace-2" });
    act(() => onSuccess());
    expect(strip()).toHaveTextContent("2 of 3, 1 open");
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("shows after Undo what is saved, also of an earlier answer", async () => {
    one(
      thumbsReport({
        details: {
          form: { choices: [], allow_notes: true },
          reviewers: reviewers({
            differ: 2,
            tied: 2,
            differences: [difference(1), difference(2)],
          }),
        },
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Go through the 2" }));
    await screen.findByTestId("score-said");
    const strip = () => screen.getByTestId("score-said");
    const press = (name, id) => {
      fireEvent.click(myAnswer().getByRole("button", { name }));
      return saved(id);
    };
    press("Thumbs up", "score-1");
    press("Thumbs up", "score-2");
    // The last one is taken back: its answer is gone, and it is open again.
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    act(() => deleteScore.mock.lastCall[1].onSuccess());
    expect(strip()).toHaveTextContent("2 of 2, 1 open");
    expect(strip()).not.toHaveTextContent("You Thumbs up");
    // The first one is answered again, and that is taken back: what was said
    // before stands, so it is saved, shown and counted.
    act(() => trace.mock.lastCall[0].onPrev());
    press("Thumbs down", "score-1");
    act(() => trace.mock.lastCall[0].onPrev());
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(deleteScore).toHaveBeenCalledTimes(1);
    expect(saved("score-1").value).toEqual({ value: "up" });
    expect(strip()).toHaveTextContent("1 of 2, 1 open");
    expect(strip()).toHaveTextContent("You Thumbs up");
    expect(
      myAnswer().getByRole("button", { name: "Thumbs up" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("names on the button those that wait for the reader", () => {
    const mine = said("human", "me", "Priya Nair", "up");
    const button = (found) => {
      const { unmount } = one(
        thumbsReport({ details: { reviewers: reviewers(found) } }),
      );
      const { textContent } = screen.getByRole("button", {
        name: /through|Look/,
      });
      unmount();
      return textContent;
    };
    const waiting = [difference(1), difference(2)];
    const answered = difference(3, [mine, ben]);
    expect(
      button({ differ: 3, tied: 2, differences: [...waiting, settled(3)] }),
    ).toBe("Go through the 2 open");
    expect(
      button({ differ: 3, tied: 3, differences: [...waiting, answered] }),
    ).toBe("Go through the other 2");
    expect(button({ differ: 2, tied: 2, differences: waiting })).toBe(
      "Go through the 2",
    );
    expect(
      button({ differ: 2, tied: 1, differences: [difference(1), settled(2)] }),
    ).toBe("Look at the open one");
    // Only the first of very many are listed.
    expect(button({ differ: 450, tied: 400, differences: waiting })).toBe(
      "Go through the first 2",
    );
  });

  it("keeps what the reader said before, and brings it back", async () => {
    scores["trace-1"] = [
      {
        id: "old",
        label_id: "t",
        annotator: "me",
        value: { value: "up" },
        notes: "Friendly.",
        queue_item: "queue-7",
        created_at: "2026-11-05T10:00:00Z",
      },
      { id: "x", label_id: "s", annotator: "me", value: { rating: 1 } },
    ];
    const mine = said("human", "me", "Priya Nair", "up");
    one(
      thumbsReport({
        details: {
          form: { choices: [], allow_notes: true },
          reviewers: reviewers({
            differ: 1,
            tied: 1,
            differences: [difference(1, [mine, ben])],
          }),
        },
      }),
    );
    // Open, and the reader is one of the two: nothing here waits for them.
    expect(screen.getByTestId("score-differ")).toHaveTextContent(
      "The reviewers differ on 1, and it is open: no answer has more than half. You have answered it.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Look at it" }));
    await screen.findByTestId("score-said");
    expect(
      myAnswer().getByRole("button", { name: "Thumbs up" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(myAnswer().getByRole("textbox", { name: "Why" })).toHaveValue(
      "Friendly.",
    );
    fireEvent.click(myAnswer().getByRole("button", { name: "Thumbs down" }));
    // The comment goes along, in the queue it was given in.
    expect(saved("old")).toMatchObject({
      value: { value: "down" },
      notes: "Friendly.",
      queueItemId: "queue-7",
    });
    expect(screen.getByTestId("score-said")).toHaveTextContent(
      "Priya Thumbs down",
    );
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(deleteScore).not.toHaveBeenCalled();
    expect(saved("old")).toMatchObject({
      projectId: "p1",
      value: { value: "up" },
      notes: "Friendly.",
      queueItemId: "queue-7",
    });
  });

  it("does not take a key pressed in a field for an answer", async () => {
    one(
      thumbsReport({
        details: {
          form: { choices: [], allow_notes: true },
          reviewers: reviewers(),
        },
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Go through the 7" }));
    await screen.findByTestId("score-said");
    const why = myAnswer().getByRole("textbox", { name: "Why" });
    fireEvent.keyDown(why, { key: "1" });
    fireEvent.keyDown(document.body, { key: "1", metaKey: true });
    fireEvent.keyDown(document.body, { key: "3" });
    // One that was held down on the thing before is no answer to this one.
    fireEvent.keyDown(document.body, { key: "1", repeat: true });
    expect(createScore).not.toHaveBeenCalled();
  });

  it("lets a press wait until it is known what was said before", () => {
    const onAnswer = vi.fn();
    const row = (props) => (
      <OwnAnswer
        label={label("t")}
        form={{ choices: [], allow_notes: true }}
        onAnswer={onAnswer}
        isBusy
        {...props}
      />
    );
    const { rerender } = renderWithRouter(row());
    fireEvent.keyDown(document.body, { key: "1" });
    // The last press counts.
    fireEvent.click(screen.getByRole("button", { name: "Thumbs down" }));
    expect(onAnswer).not.toHaveBeenCalled();
    rerender(
      row({
        isBusy: false,
        own: { value: null, values: ["up"], text: "", comment: "Friendly." },
      }),
    );
    expect(onAnswer).toHaveBeenCalledTimes(1);
    const [choice, comment] = onAnswer.mock.lastCall;
    expect(choice.values).toEqual(["down"]);
    // And what was written before goes along.
    expect(comment).toBe("Friendly.");
  });

  it("takes no answer where it could not be read what was said before", async () => {
    const leave = vi.fn();
    document.addEventListener("keydown", leave);
    scores["trace-0"] = UNREAD;
    one(
      thumbsReport({
        details: {
          form: { choices: [], allow_notes: true },
          reviewers: reviewers(),
        },
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Go through the 7" }));
    await screen.findByTestId("score-said");
    expect(
      screen.queryByRole("group", { name: "Your answer to Helpful" }),
    ).toBeNull();
    fireEvent.keyDown(document.body, { key: "1" });
    expect(createScore).not.toHaveBeenCalled();
    // Nor does the key lead away from here.
    expect(leave).not.toHaveBeenCalled();
    document.removeEventListener("keydown", leave);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("could not be read");
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(readAgain).toHaveBeenCalledTimes(1);
    // The next one can be answered.
    act(() => trace.mock.lastCall[0].onNext());
    expect(myAnswer().getByRole("button", { name: "Thumbs up" })).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps the digits from the tabs of the project while one answers", async () => {
    // As the tabs listen: on the document, and from before.
    const leave = vi.fn();
    document.addEventListener("keydown", leave);
    one(
      thumbsReport({
        details: {
          form: { choices: [], allow_notes: true },
          reviewers: reviewers(),
        },
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Go through the 7" }));
    await screen.findByTestId("score-said");
    fireEvent.keyDown(document.body, { key: "3" });
    fireEvent.keyDown(document.body, { key: "2" });
    expect(createScore).toHaveBeenCalledTimes(1);
    expect(leave).not.toHaveBeenCalled();
    fireEvent.keyDown(document.body, { key: "j" });
    expect(leave).toHaveBeenCalledTimes(1);
    document.removeEventListener("keydown", leave);
  });

  it("lets one who may only look go through them, and stay", async () => {
    may.edit = false;
    const leave = vi.fn();
    document.addEventListener("keydown", leave);
    one(thumbsReport({ details: { reviewers: reviewers() } }));
    fireEvent.click(screen.getAllByTestId("score-difference")[0]);
    const strip = await screen.findByTestId("score-said");
    expect(
      screen.queryByRole("group", { name: "Your answer to Helpful" }),
    ).toBeNull();
    // None of them waits for somebody who can give no answer.
    expect(strip).toHaveTextContent("1 of 7");
    expect(strip).not.toHaveTextContent("open");
    fireEvent.keyDown(document.body, { key: "1" });
    expect(leave).not.toHaveBeenCalled();
    document.removeEventListener("keydown", leave);
  });

  it("says beside the answers why they were given", async () => {
    one(
      thumbsReport({
        details: { reviewers: reviewers({ differences: [settled(1)] }) },
      }),
    );
    const row = screen.getByTestId("score-difference");
    expect(
      within(row).getAllByRole("img", { name: "with a comment" }),
    ).toHaveLength(1);
    fireEvent.click(row);
    expect(await screen.findByTestId("score-reason")).toHaveTextContent(
      "Mei, thumbs down: “No date.”",
    );
  });

  it("leaves a link that is to open elsewhere to the browser", () => {
    one(thumbsReport({ details: { reviewers: reviewers() } }));
    fireEvent.click(screen.getAllByTestId("score-difference")[1], {
      metaKey: true,
    });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("opens a session in the session screen, and a trace of the same list in the trace's", async () => {
    const session_id = (index) => ({
      source_type: "trace_session",
      trace_id: null,
      session_id: `session-${index}`,
    });
    one(
      thumbsReport({
        details: {
          reviewers: reviewers({
            items: items(1, 0, 40),
            differ: 3,
            differences: [
              difference(0, [asha, ben], session_id(0)),
              difference(1, [asha, ben], session_id(1)),
              difference(2),
            ],
          }),
        },
      }),
    );
    fireEvent.click(screen.getAllByTestId("score-difference")[0]);
    await screen.findByTestId("score-said");
    const shown = () => session.mock.lastCall[0];
    expect(shown()).toMatchObject({
      open: true,
      rowData: { session_id: "session-0" },
      ariaLabel: "Helpful, 1 of 3",
      // The first of three: the screen steps in this list, not in the server's.
      walk: { index: 0, total: 3, prevId: null, nextId: "session-1" },
    });
    // The screen's own bar says the place.
    expect(screen.getByTestId("score-said")).toHaveTextContent("3 open");
    expect(screen.getByTestId("score-said")).not.toHaveTextContent("1 of 3");
    act(() => shown().walk.onOpen("session-1"));
    expect(shown()).toMatchObject({
      rowData: { session_id: "session-1" },
      walk: { index: 1, prevId: "session-0", nextIsOther: true },
    });
    act(() => shown().walk.onOpen("session-0"));
    expect(shown().rowData.session_id).toBe("session-0");
    act(() => shown().walk.onOpen("session-1"));
    act(() => shown().walk.onOpen(shown().walk.nextId));
    expect(trace.mock.lastCall[0].traceId).toBe("trace-2");
  });

  // One difference on a session, opened, of a score of another kind.
  const onSession = async (id, form, scale) => {
    const item = {
      source_type: "trace_session",
      trace_id: null,
      session_id: "session-1",
    };
    const yes = { ...asha, values: ["Yes"] };
    one(
      thumbsReport({
        distribution: { label: label(id) },
        details: {
          form,
          scale,
          reviewers: reviewers({
            items: items(0, 0, 40),
            differ: 1,
            tied: 1,
            differences: [
              difference(1, [yes, { ...ben, values: ["No"] }], item),
            ],
          }),
        },
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Open it" }));
    await screen.findByTestId("score-said");
    return within(
      screen.getByRole("group", { name: `Your answer to ${label(id).name}` }),
    );
  };

  it("answers a category of few choices on a session in one press", async () => {
    const answers = await onSession("c", {
      choices: ["Yes", "No", "Not sure"],
    });
    fireEvent.click(answers.getByRole("button", { name: "Not sure" }));
    expect(saved("score-1")).toMatchObject({
      sourceType: "trace_session",
      sourceId: "session-1",
      value: { selected: ["Not sure"] },
    });
    // This score takes no comments: none is asked for.
    expect(answers.queryByRole("textbox")).toBeNull();
  });

  it("saves several choices together", async () => {
    const answers = await onSession("c", {
      choices: ["Too long", "Rude", "Made up"],
      multi_choice: true,
    });
    const save = answers.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    fireEvent.click(answers.getByRole("button", { name: "Made up" }));
    fireEvent.click(answers.getByRole("button", { name: "Too long" }));
    expect(createScore).not.toHaveBeenCalled();
    fireEvent.click(save);
    expect(saved("score-1").value).toEqual({
      selected: ["Too long", "Made up"],
    });
  });

  it("takes a number on its scale, and words", async () => {
    const field = await onSession("a", { step: 1 }, { min: 0, max: 10 });
    const box = field.getByRole("spinbutton");
    fireEvent.change(box, { target: { value: "11" } });
    expect(field.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(box, { target: { value: "7" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(saved("score-1").value).toEqual({ value: 7 });
  });

  it("lists a thing once, whoever differs on it", () => {
    const user = said("end_user", null, null, "up");
    const report = thumbsReport({
      details: {
        reviewers: reviewers({
          differ: 3,
          tied: 2,
          differences: [difference(1), difference(2), settled(3)],
        }),
        end_users: {
          n: 70,
          items: items(70),
          same: 68,
          differ: 2,
          tied: 1,
          reviewers_mean: null,
          end_users_mean: null,
          opposed: [{ reviewers: ["down"], end_user: ["up"], n: 1 }],
          differences: [
            difference(9, [ben, user]),
            // The reviewers differ on it: with the end user two of three say
            // up, and it is open all the same.
            {
              ...difference(2, [asha, ben, user]),
              majority: { value: null, values: ["up"], n: 2 },
            },
          ],
        },
      },
    });
    const { unmount } = one(report);
    expect(
      within(
        screen.getByRole("group", { name: "Reviewers and end users" }),
      ).getByText(/the same answer on 68 of 70 traces/),
    ).toBeVisible();
    // One list, and one meaning of open.
    expect(screen.getByTestId("score-differ")).toHaveTextContent(
      "The reviewers differ on 3, 2 of them open: no answer has more than half.",
    );
    expect(
      screen.getAllByRole("button", { name: /Go through|Look/ }),
    ).toHaveLength(1);
    const rows = () =>
      screen.getAllByTestId("score-difference").map((row) => row.textContent);
    expect(rows()).toEqual([
      "Question 15 NovAsha Thumbs upBen Thumbs down",
      "Question 25 NovAsha Thumbs upBen Thumbs downEnd user Thumbs up",
      "Question 95 NovBen Thumbs downEnd user Thumbs up",
      "Question 35 NovAsha Thumbs upBen Thumbs downMei Thumbs down",
    ]);
    expect(
      screen.getByRole("heading", {
        name: "1 where the end user says otherwise",
      }),
    ).toBeVisible();
    expect(
      screen.getByRole("heading", {
        name: "1 settled: more than half gave the same answer",
      }),
    ).toBeVisible();
    unmount();
    // One giver alone has nobody to differ with.
    for (const props of [
      { source: "end_user" },
      { source: "api" },
      { source: "human", person: { id: "1", name: "Asha Rao" } },
    ]) {
      const { unmount: close } = one(report, props);
      expect(screen.queryByText("Do they agree?")).toBeNull();
      close();
    }
    report.details.people = report.details.people.slice(1);
    one(report);
    expect(screen.queryByText("Do they agree?")).toBeNull();
  });

  it("marks a day that chance does not explain", () => {
    const report = thumbsReport();
    report.trend[1] = { ...report.trend[1], unusual: true };
    one(report);
    expect(screen.getAllByTestId("score-day-unusual")).toHaveLength(1);
    expect(
      screen.getByText("Large dot: a day further off than chance explains."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Further off than chance explains/ }),
    ).toBeInTheDocument();
  });

  it("is one stop of the Tab key, with the arrows between the days", () => {
    one(thumbsReport());
    const days = screen
      .getAllByTestId("score-day")
      .filter((day) => day.tagName === "A");
    const stops = () => days.map((day) => day.getAttribute("tabindex"));
    expect(stops()).toEqual(["0", "-1"]);
    act(() => days[0].focus());
    fireEvent.keyDown(days[0], { key: "ArrowRight" });
    expect(days[1]).toHaveFocus();
    expect(stops()).toEqual(["-1", "0"]);
    fireEvent.keyDown(days[1], { key: "Home" });
    expect(days[0]).toHaveFocus();
  });

  it("says why the shares of a score with several answers add up to more", () => {
    one(
      thumbsReport({
        distribution: {
          label: label("c"),
          categories: [
            { value: "Slow", count: 3 },
            { value: "Rude", count: 3 },
          ],
        },
        details: { headline: { value: 0.75, category: "Slow" } },
      }),
    );
    expect(screen.getByText(/add up to more than 100%/)).toBeInTheDocument();
  });

  it("lets one choose the category it is about, and shows the period before", () => {
    const onFollow = vi.fn();
    const report = thumbsReport({
      distribution: {
        label: label("c"),
        n: 4,
        categories: [
          { value: "Correct", count: 3 },
          { value: "Wrong", count: 1 },
        ],
      },
      details: {
        headline: { value: 0.75, category: "Correct" },
        before_shares: [0.4, 0.6],
      },
    });
    const { unmount } = one(report, { onFollow });
    const marks = screen.getAllByTestId("score-follow");
    expect(marks.map((mark) => mark.getAttribute("aria-pressed"))).toEqual([
      "true",
      "false",
    ]);
    fireEvent.click(
      screen.getByRole("button", {
        name: "Show “Wrong” in the title, the trend and who scored",
      }),
    );
    expect(onFollow).toHaveBeenCalledWith("Wrong");
    expect(screen.getAllByTestId("score-bar-before")).toHaveLength(2);
    expect(
      within(screen.getByRole("region", { name: "Answers" })).getByText(
        "30 days before",
      ),
    ).toBeInTheDocument();
    unmount();
    // Thumbs are always about the thumbs up.
    one(thumbsReport(), { onFollow });
    expect(screen.queryByTestId("score-follow")).toBeNull();
    expect(screen.queryByTestId("score-bar-before")).toBeNull();
  });

  it("sets each giver on one line with all, and names who is apart", () => {
    const report = starReport([1, 0, 2, 3, 4], {
      details: {
        people: [
          {
            score_source: "human",
            annotator_id: "ben",
            name: "Ben Ortiz",
            n: 6,
            value: 2.7,
            apart: { n: 34, delta: -0.82 },
            items: items(6),
            last_at: "2026-11-05T10:00:00Z",
          },
          {
            score_source: "human",
            annotator_id: "mei",
            name: "Mei Lin",
            n: 4,
            value: 4.6,
            apart: null,
            items: items(4),
            last_at: "2026-11-05T10:00:00Z",
          },
        ],
      },
    });
    one(report);
    expect(screen.getAllByTestId("score-line")).toHaveLength(2);
    expect(screen.getByText("All 3.9")).toBeInTheDocument();
    expect(screen.getAllByTestId("score-apart")).toHaveLength(1);
    const [ben] = screen.getAllByTestId("score-giver");
    expect(ben).toHaveAccessibleName(
      "Ben Ortiz: 6 answers, average stars 2.7. 0.8 stars below the others on the 34 they share. Opens 6 traces",
    );
  });

  // Enough answers to be sorted by what their traces carry.
  const many = (rest) =>
    thumbsReport({
      distribution: {
        n: 519,
        categories: [
          { value: "up", count: 338 },
          { value: "down", count: 181 },
        ],
      },
      details: { headline: { value: 0.65, category: "up" } },
      ...rest,
    });
  const period = (n, value) => ({ n, value });
  const group = (value, now, rest) => ({
    value,
    now,
    before: period(111, 0.66),
    rest: period(342, 0.74),
    rest_before: period(332, 0.68),
    differs: false,
    moved: false,
    items: { traces: now.n, of_spans: 0 },
    ...rest,
  });
  const sorted = (rest) => ({
    status: "ok",
    tried: 14,
    top: { key: "topic", value: "Delivery" },
    keys: [
      {
        key: "topic",
        values: [
          group("Delivery", period(177, 0.47), { differs: true }),
          group("Refunds", period(80, 0.7)),
        ],
      },
      {
        key: "plan",
        values: [group("free", period(90, 0.6)), group("pro", period(60, 0.7))],
      },
      { key: "region", values: [group("eu", period(300, 0.65))] },
    ],
    ...rest,
  });

  it("says where the score is low, and opens those traces", async () => {
    get.mockResolvedValue({ data: { result: sorted() } });
    one(many(), { source: "human" });
    const lead = await screen.findByTestId("score-stands-out");
    expect(lead).toHaveTextContent(
      "Traces with topic “Delivery” stand out: 47% thumbs up (66% before), all others 74% (68% before).",
    );
    const [url, { params }] = get.mock.lastCall;
    expect(url).toMatch(/score-analytics\/where\/$/);
    expect(params).toEqual({
      project_id: "p1",
      label_id: "t",
      start_date: "2026-11-01T00:00:00Z",
      end_date: "2026-12-01T00:00:00Z",
      score_source: "human",
    });
    const [delivery] = screen.getAllByTestId("score-group");
    expect(delivery).toHaveAccessibleName(
      "Delivery: thumbs up 47%, 177 answers. 66% in the 30 days before. 27 points below the rest. Opens 177 traces",
    );
    const filters = JSON.parse(
      new URL(delivery.getAttribute("href"), "http://app").searchParams.get(
        "observeLinkFilter",
      ),
    );
    expect(filters.map((filter) => filter.column_id)).toEqual(["t", "topic"]);
    expect(filters[1].filter_config).toEqual({
      col_type: "SPAN_ATTRIBUTE",
      filter_type: "text",
      filter_op: "equals",
      filter_value: "Delivery",
    });
    // Another attribute to sort by.
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Sorted by/ }));
    expect(screen.queryByRole("option", { name: "region" })).toBeNull();
    fireEvent.click(screen.getByRole("option", { name: "plan" }));
    expect(screen.getAllByTestId("score-group")[0]).toHaveTextContent("free");
  });

  it("says of which traces the groups are where there are too many", async () => {
    const counted_from = "2026-11-12T08:00:00.000001Z";
    const newest = sorted({
      traces: 5000,
      scored_traces: 7489,
      counted_from,
      before_left_out: true,
    });
    get.mockResolvedValue({ data: { result: newest } });
    one(many());
    expect(
      await screen.findByText(
        "From the latest 5,000 of 7,489 scored traces. The period before is left out: together they are too many to sort.",
      ),
    ).toBeInTheDocument();
    // A group opens the scores it counted.
    const [delivery] = screen.getAllByTestId("score-group");
    const link = new URL(delivery.getAttribute("href"), "http://app");
    const [given] = JSON.parse(link.searchParams.get("observeLinkFilter"));
    expect(given.filter_config.filter_value.scored_from).toBe(counted_from);
  });

  it("says nothing in front where nothing stands out, or why it cannot", async () => {
    get.mockResolvedValue({ data: { result: sorted({ top: null }) } });
    const { unmount } = one(many());
    expect(await screen.findAllByTestId("score-group")).toHaveLength(2);
    expect(screen.queryByTestId("score-stands-out")).toBeNull();
    const where = () =>
      within(screen.getByRole("region", { name: "Where it is high and low" }));
    // The line down through the rows and the period before are named above
    // them; what is left out, on the title.
    expect(where().getByText("All 65%")).toBeInTheDocument();
    expect(where().getByText("30 days before")).toBeInTheDocument();
    expect(screen.getAllByTestId("score-group")[0]).toHaveTextContent(
      "Delivery47%66%17727 points below the rest",
    );
    fireEvent.mouseOver(where().getByText("Where it is high and low"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "What is said beside a group is more than chance explains. Groups of fewer than 20 answers are left out.",
    );
    unmount();
    // No group named, and none with a past: neither is explained.
    const quiet = sorted({
      top: null,
      keys: [
        {
          key: "topic",
          values: [
            group("Delivery", period(177, 0.64), { before: null }),
            group("Refunds", period(80, 0.7), { before: null }),
          ],
        },
      ],
    });
    get.mockResolvedValue({ data: { result: quiet } });
    const { unmount: leave } = one(many());
    expect(
      await screen.findByText(
        "No group is further from the rest than chance explains.",
      ),
    ).toBeInTheDocument();
    expect(where().queryByText("30 days before")).toBeNull();
    leave();
    get.mockResolvedValue({
      data: { result: { status: "too_many", tried: 0, top: null, keys: [] } },
    });
    one(many());
    expect(
      await screen.findByText(/too many scored traces to sort/),
    ).toBeInTheDocument();
  });

  it("does not ask of few answers, of words, or of sessions alone", () => {
    for (const report of [
      thumbsReport(),
      many({ details: { items: items(0, 0, 90) } }),
      thumbsReport({
        distribution: { label: label("w"), kind: "text", n: 90 },
      }),
    ]) {
      const { unmount } = one(report);
      expect(
        screen.queryByRole("region", { name: "Where it is high and low" }),
      ).toBeNull();
      unmount();
    }
    expect(get).not.toHaveBeenCalled();
  });

  it("lists where two people differ, side by side, five and then all", async () => {
    one(thumbsReport({ details: { reviewers: reviewers() } }));
    expect(screen.getByText(/They agree on 33/)).toHaveTextContent(
      "They agree on 33 of 40 traces; by chance it would be about 20.",
    );
    // The measure's name is in the hint alone.
    expect(screen.queryByText(/Krippendorff|kappa/i)).toBeNull();
    fireEvent.mouseOver(
      screen.getByText(
        "Far better than chance, with some differences to settle.",
      ),
    );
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
    fireEvent.click(screen.getByRole("button", { name: "Show all 7" }));
    expect(screen.getAllByTestId("score-difference")).toHaveLength(7);
  });

  it("writes out at a tap what a hover would explain", () => {
    one(thumbsReport({ details: { reviewers: reviewers() } }));
    const words = screen.getByText(
      "Far better than chance, with some differences to settle.",
    );
    const tap = (pointerType) =>
      fireEvent(
        words,
        Object.assign(new Event("pointerup", { bubbles: true }), {
          pointerType,
        }),
      );
    tap("mouse");
    expect(screen.queryByRole("note")).toBeNull();
    tap("touch");
    expect(screen.getByRole("note")).toHaveTextContent(
      /^Krippendorff's alpha 0\.65/,
    );
    tap("touch");
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("says in one line what a score has nothing to show of", () => {
    const { unmount } = one(
      thumbsReport({
        details: { compare_with: [{ ...label("c"), n: 58 }] },
      }),
    );
    const more = within(screen.getByRole("region", { name: "More to ask" }));
    expect(
      more.getByRole("link", { name: "annotation queue" }),
    ).toHaveAttribute("href", "/dashboard/annotations/queues");
    expect(
      more.getByText(/^No two people scored the same traces\./),
    ).toBeInTheDocument();
    expect(
      more.getByRole("combobox", { name: "Compare with another score" }),
    ).toBeInTheDocument();
    // No part of the page is a heading with nothing under it.
    expect(screen.queryByText("Do they agree?")).toBeNull();
    expect(screen.queryByText("Against another score")).toBeNull();
    unmount();
    // Where two people did, and there is nothing to compare: no line at all.
    one(thumbsReport({ details: { reviewers: reviewers() } }));
    expect(screen.queryByRole("region", { name: "More to ask" })).toBeNull();
  });

  it("leaves out where it is high and low when nothing sorts the traces", async () => {
    const alone = sorted({
      top: null,
      keys: [{ key: "region", values: [group("eu", period(300, 0.65))] }],
    });
    get.mockResolvedValue({ data: { result: alone } });
    one(many());
    await waitFor(() =>
      expect(
        screen.queryByRole("region", { name: "Where it is high and low" }),
      ).toBeNull(),
    );
    expect(get).toHaveBeenCalledTimes(1);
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
    expect(screen.getByRole("heading", { name: "Comments" })).toBeVisible();
    // All of them are here: nothing more to show, nothing to search.
    expect(screen.queryByRole("textbox", { name: /Search/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Show more/ })).toBeNull();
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
      "Why: 1 written answer",
    );
    expect(screen.getByRole("heading", { name: "Answers" })).toBeVisible();
    expect(screen.queryByTestId("score-bar")).toBeNull();
    expect(screen.queryByText("Do they agree?")).toBeNull();
  });

  const comment = (index) => ({
    text: `Comment ${index}`,
    value: null,
    values: ["down"],
    score_source: "human",
    name: "Asha Rao",
    at: new Date(Date.UTC(2026, 10, 5, 10, 60 - index)).toISOString(),
    item: {
      source_type: "trace",
      trace_id: `trace-${index}`,
      span_id: null,
      session_id: null,
      title: `Question ${index}`,
    },
  });
  const comments = (from, to) =>
    Array.from({ length: to - from }, (_, index) => comment(from + index));
  const answersWith = (total, written) =>
    get.mockResolvedValueOnce({ data: { result: { total, written } } });

  it("pages through all comments, and says how many there are", async () => {
    one(
      thumbsReport({
        details: { written: comments(0, 20), written_total: 43 },
      }),
      { source: "human", person: { id: "asha", name: "Asha Rao" } },
    );
    expect(screen.getByText("The latest 5 of 43")).toBeInTheDocument();
    expect(screen.getAllByTestId("score-written")).toHaveLength(5);
    expect(get).not.toHaveBeenCalled();
    answersWith(43, comments(0, 20));
    fireEvent.click(
      screen.getByRole("button", { name: "Show more of the 43" }),
    );
    // One given while reading moved the rest down: it is not shown twice.
    answersWith(43, comments(19, 39));
    fireEvent.click(
      await screen.findByRole("button", { name: "Show 20 more" }),
    );
    await waitFor(() =>
      expect(screen.getAllByTestId("score-written")).toHaveLength(39),
    );
    expect(get.mock.calls.map(([, { params }]) => params)).toMatchObject([
      { project_id: "p1", label_id: "t", offset: 0, annotator_id: "asha" },
      { offset: 20 },
    ]);
  });

  it("steps on from a comment through all there are", async () => {
    one(
      thumbsReport({
        details: { written: comments(0, 20), written_total: 43 },
      }),
    );
    fireEvent.click(screen.getAllByTestId("score-written")[4]);
    expect(await screen.findByTestId("score-said")).toHaveTextContent(
      "“Comment 4”",
    );
    expect(screen.getByTestId("score-said")).toHaveTextContent("5 of 43");
    // The list shows five; the next ones are read on the way.
    answersWith(43, comments(4, 24));
    await act(async () => trace.mock.lastCall[0].onNext());
    expect(screen.getByTestId("score-said")).toHaveTextContent("6 of 43");
    expect(get.mock.lastCall[1].params).toMatchObject({ offset: 5, limit: 20 });
    // One came in meanwhile: the last one listed is not shown again.
    expect(screen.getByTestId("score-said")).toHaveTextContent("“Comment 5”");
  });

  it("finds the comments that contain a word", async () => {
    one(
      thumbsReport({
        details: { written: comments(0, 20), written_total: 43 },
      }),
    );
    answersWith(1, [comment(31)]);
    fireEvent.change(screen.getByRole("textbox", { name: "Search comments" }), {
      target: { value: " comment 31 " },
    });
    expect(await screen.findByText("1 comment of 43")).toBeInTheDocument();
    expect(get.mock.lastCall[1].params.search).toBe("comment 31");
    expect(screen.getByTestId("score-written")).toHaveTextContent("Comment 31");
    // It opens with what was written above it.
    fireEvent.click(screen.getByTestId("score-written"));
    expect(await screen.findByTestId("score-said")).toHaveTextContent(
      "“Comment 31” Asha Rao, thumbs down",
    );
  });

  it("says when no comment contains it", async () => {
    one(
      thumbsReport({
        details: { written: comments(0, 20), written_total: 43 },
      }),
    );
    answersWith(0, []);
    fireEvent.change(screen.getByRole("textbox", { name: "Search comments" }), {
      target: { value: "refund" },
    });
    expect(
      await screen.findByText("No comment contains “refund”."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("score-written")).toBeNull();
  });

  it("leads a text score with what was written most", () => {
    one(
      thumbsReport({
        distribution: { label: label("w"), kind: "text", n: 9 },
        details: {
          headline: { value: null, category: null },
          reviewers: null,
          said_most: [
            { text: "Too long", n: 4, items: items(4) },
            { text: "Wrong order", n: 2, items: items(1, 0, 1) },
          ],
          written: comments(0, 9).map((entry) => ({ ...entry, values: [] })),
        },
      }),
    );
    expect(
      screen.getByText(/Written most often, 4 times: “Too long”/),
    ).toBeInTheDocument();
    const [most] = screen.getAllByTestId("score-bar");
    expect(most).toHaveAccessibleName("Too long: 4 answers. Opens 4 traces");
    expect(filterOf(most).answer).toEqual([
      { filter_type: "text", filter_op: "equals", filter_value: "Too long" },
    ]);
  });

  it("offers only the scores this one can be set against", () => {
    const offered = (report, props) => {
      const { unmount } = one(report, props);
      const field = screen.queryByRole("combobox", { name: /^Compare/ });
      let names = null;
      if (field) {
        fireEvent.mouseDown(field);
        names = screen.getAllByRole("option").map((item) => item.textContent);
      }
      unmount();
      return names;
    };
    const stars = (compare_with) =>
      starReport([1, 0, 0, 0, 2], { details: { compare_with } });
    // How many traces have both; without a number where they are not counted.
    expect(
      offered(
        stars([
          { ...label("a"), n: 58 },
          { ...label("b"), n: null },
        ]),
      ),
    ).toEqual(["helpfulness58 in common", "accuracy"]);
    // Nothing shares enough: none is offered, unless the address asks.
    expect(offered(stars([]))).toBeNull();
    expect(offered(stars([]), { compareId: "c" })).toEqual([
      "No comparison",
      "Verdict",
    ]);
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
        scale={{ min: 0, max: 10 }}
        agreement={agreement && { scale: { min: 0, max: 1 }, ...agreement }}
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
        { x: 1, y: 0.2, trace_id: "t1", span_id: null },
        { x: 2, y: 0.1, trace_id: "t2", span_id: null },
        { x: 2, y: 0.1, trace_id: "t3", span_id: null },
      ],
      points_truncated: true,
    });
    // On the scales of the two scores, not only as far as the answers go.
    expect(screen.getByText("accuracy")).toBeInTheDocument();
    expect(screen.getByText("helpfulness")).toBeInTheDocument();
    expect(
      screen.getAllByTestId("score-tick").map((tick) => tick.textContent),
    ).toEqual(["0", "0.5", "1", "0", "5", "10"]);
    // Two traces in the same place are one dot that says so.
    expect(screen.getAllByTestId("score-dot")).toHaveLength(2);
    expect(
      screen.getByRole("link", {
        name: "helpfulness 2, accuracy 0.1: 2 of them. Open",
      }),
    ).toHaveAttribute("href", "/dashboard/observe/p1/trace/t2");
    expect(
      screen.getByText(/accuracy is nearly always high too/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Pearson|Spearman/)).toBeNull();
    expect(
      screen.getByRole("link", { name: "helpfulness 1, accuracy 0.2. Open" }),
    ).toHaveAttribute("href", "/dashboard/observe/p1/trace/t1");
    expect(screen.getByText(/The chart shows 3 of 600/)).toBeInTheDocument();
  });

  it("names every star along its axis", () => {
    compare("a", {
      ...base,
      label: label("s"),
      scale: { min: 1, max: 5 },
      kind: "numeric",
      status: "ok",
      n: 6,
      spearman: 0.9,
      points: [
        { x: 1, y: 2, trace_id: "t1", span_id: null },
        { x: 8, y: 4, trace_id: "t2", span_id: null },
      ],
    });
    expect(
      screen.getAllByTestId("score-tick").map((tick) => tick.textContent),
    ).toEqual(["1", "2", "3", "4", "5", "0", "5", "10"]);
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

  it("opens a compared span in its trace, and names it by its own id", () => {
    const span = (id) => ({ trace_id: "trace-1", span_id: id });
    compare("c", {
      ...base,
      label: { id: "d", name: "Judge", type: "categorical" },
      kind: "categorical",
      status: "ok",
      n: 6,
      labels: ["fail", "pass"],
      matrix: [
        [2, 0],
        [0, 4],
      ],
      pairs: [
        { a: "fail", b: "fail", ...span("span-one-1") },
        { a: "fail", b: "fail", ...span("span-two-2") },
      ],
    });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Verdict fail and Judge fail: 2. List them",
      }),
    );
    expect(
      screen
        .getAllByRole("link")
        .map((link) => [link.textContent, link.getAttribute("href")]),
    ).toEqual([
      ["span-one", "/dashboard/observe/p1/trace/trace-1?span_id=span-one-1"],
      ["span-two", "/dashboard/observe/p1/trace/trace-1?span_id=span-two-2"],
    ]);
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

  it("says nothing before the picked score is read", () => {
    const { container } = compare("a", null);
    expect(container).toBeEmptyDOMElement();
  });
});
