import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const charts = vi.hoisted(() => []);
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.push(props);
    return <div data-testid="apex" />;
  },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
// The re-score's path joins the generated contract when the contracts are
// regenerated with the server's new view; until then it is let through here.
vi.mock("src/api/contracts/api-surface", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    apiPath: (template, params) =>
      template === "/tracer/why/rescore/"
        ? template
        : real.apiPath(template, params),
  };
});
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { RULER_ROLES, withRulers } from "../ForkChart";
import { RescoreDialog, RescoreFindings, RulersLegend } from "../Rescore";
import { RESCORE_POLL_MS, pollInterval } from "../whyApi";
import { shareLines } from "../whyList";
import {
  RULERS_CAPTION,
  exampleTurns,
  gridNote,
  quoteText,
  requestRescore,
  rescoreModel,
  rescoreOffer,
  rescoreToggle,
  rescoredResult,
  withOriginalScores,
} from "../whyRescore";

const theme = createTheme({ palette: palette("light") });
const withTheme = (node) => <ThemeProvider theme={theme}>{node}</ThemeProvider>;

const TONE_EVENT = "eval:cfg-1:v4";
// Tone v4 changed how the number is measured, named by timing.
const measured = (extra = {}) => ({
  id: "e1",
  status: "completed",
  result: {
    family: "measurement",
    cause_event_id: TONE_EVENT,
    events: [
      {
        id: TONE_EVENT,
        kind: "eval",
        label: "Tone v4",
        diff: {
          config_id: "cfg-1",
          old_version_id: "v3-id",
          new_version_id: "v4-id",
          version: 4,
          old_version: 3,
        },
      },
    ],
    series: {
      unit: "%",
      points: [
        { t: "2026-11-24T00:00:00+00:00", value: 91 },
        { t: "2026-11-25T00:00:00+00:00", value: 79 },
      ],
    },
  },
  ...extra,
});

// What the server reads back once both versions scored the sample: Tone
// v3 holds at 91% both sides, Tone v4 scores 12 points lower.
const RESCORE = {
  id: "r1",
  status: "completed",
  error: "",
  unit: "traces",
  old: { label: "Tone v3", version: 3 },
  new: { label: "Tone v4", version: 4 },
  rows: { before: 200, after: 200 },
  answered: 400,
  windows: {
    before: {
      start: "2026-11-22T00:00:00+00:00",
      end: "2026-11-25T00:00:00+00:00",
    },
    after: {
      start: "2026-11-25T00:00:00+00:00",
      end: "2026-11-28T00:00:00+00:00",
    },
  },
  scores: {
    before: { old: 91, new: 79, n: 200 },
    after: { old: 91, new: 79, n: 200 },
  },
  days: [
    { t: "2026-11-24T00:00:00+00:00", old: 91, new: 79, n: 120 },
    { t: "2026-11-25T00:00:00+00:00", old: 91, new: 79, n: 130 },
  ],
  split: { eval: -12, rows: 0, reported: -12 },
};

const QUOTE = {
  unit: "traces",
  rows: { before: 200, after: 200 },
  answers: 800,
  credits_per_answer: 0.06,
  credits: 48,
  minutes: 3,
  allowed: true,
  needs_confirm: false,
};

const confirmRequired = () =>
  Object.assign(new Error("Confirm the estimate"), {
    response: {
      status: 409,
      data: {
        code: "confirm_required",
        result: { quote: QUOTE, old: "Tone v3", new: "Tone v4" },
      },
    },
  });

beforeEach(() => {
  charts.length = 0;
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockReset();
});

describe("The re-score's offer and request", () => {
  it("offers a re-score only for the eval's own change", () => {
    expect(rescoreOffer(measured())).toEqual({
      label: "Re-score with v4",
      newLabel: "Tone v4",
    });
    const agent = measured();
    agent.result = { ...agent.result, family: "agent" };
    expect(rescoreOffer(agent)).toBeNull();
    expect(rescoreOffer({ ...measured(), status: "running" })).toBeNull();
  });

  it("offers no new re-score while the server refuses one", () => {
    // A re-score is running or finished: the server says no new one may
    // start, so the menu does not offer it.
    expect(rescoreOffer(measured({ rescore_allowed: false }))).toBeNull();
    expect(rescoreOffer(measured({ rescore_allowed: true }))).toEqual({
      label: "Re-score with v4",
      newLabel: "Tone v4",
    });
    // A finished re-score still gets its toggle.
    const done = measured({ rescore: RESCORE, rescore_allowed: false });
    expect(rescoreToggle(done)).toMatchObject({ label: "Re-score with v4" });
  });

  it("turns the item into a toggle back to the original scores once a re-score finished", () => {
    // None while no re-score is saved, or while it runs: the item offers
    // the re-score itself.
    expect(rescoreToggle(measured())).toBeNull();
    expect(
      rescoreToggle(measured({ rescore: { ...RESCORE, status: "running" } })),
    ).toBeNull();
    // Finished: the item keeps the design's label and toggles the re-scored
    // ruler, checked while it is drawn, with the design's toast going back.
    const done = measured({ rescore: RESCORE });
    expect(rescoreToggle(done)).toEqual({
      label: "Re-score with v4",
      checked: true,
      toast: "Showing the original scores again.",
    });
    expect(rescoreToggle(done, true)).toEqual({
      label: "Re-score with v4",
      checked: false,
      toast: "Re-scored with Tone v4: its ruler is drawn as the solid line.",
    });
    // The original scores keep the re-score's findings (its check and
    // confidence still hold); only its ruler is no longer the re-scored line.
    const original = withOriginalScores(done);
    expect(original.rescore).toBe(RESCORE);
    expect(rescoreModel(original).original).toBe(true);
    expect(rescoreModel(done).original).toBe(false);
    expect(rescoredResult(original)).toEqual(rescoredResult(done));
    expect(withOriginalScores(null)).toBeNull();
  });

  it("reads the estimate from the 409 that starts nothing", async () => {
    vi.mocked(axios.post).mockRejectedValue(confirmRequired());
    const asked = await requestRescore("e1");
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/rescore/", {
      explanation_id: "e1",
    });
    expect(asked).toEqual({ quote: QUOTE, old: "Tone v3", new: "Tone v4" });
    expect(quoteText(asked)).toBe(
      "Scores the same 400 traces (200 before the change, 200 after) with Tone v3 and Tone v4. About 48 credits, about 3 min.",
    );
  });

  it("starts with the confirmed rows, and throws any other refusal", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { status: true, result: RESCORE },
    });
    const started = await requestRescore("e1", {
      confirmedRows: 400,
      confirm: false,
    });
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/rescore/", {
      explanation_id: "e1",
      confirmed_rows: 400,
      confirm: false,
    });
    expect(started.rescore.id).toBe("r1");
    vi.mocked(axios.post).mockRejectedValue({
      response: { status: 409, data: { code: "not_an_eval" } },
    });
    await expect(requestRescore("e1")).rejects.toBeTruthy();
  });

  it("keeps reading a finished explanation while its re-score runs", () => {
    const query = (data) => ({
      state: { status: "success", data, dataUpdateCount: 9 },
    });
    const running = { ...measured(), rescore: { status: "running" } };
    expect(pollInterval(query(running))).toBe(RESCORE_POLL_MS);
    const done = { ...measured(), rescore: { status: "completed" } };
    expect(pollInterval(query(done))).toBe(false);
    expect(pollInterval(query(measured()))).toBe(false);
  });
});

describe("What the re-score found", () => {
  it("lays each side out under both versions, and says which way it moves", () => {
    const model = rescoreModel({ ...measured(), rescore: RESCORE });
    expect(model.grid.columns).toEqual(["Tone v3", "Tone v4"]);
    expect(model.grid.rows.map((row) => row.label)).toEqual([
      "Before Nov 22 – Nov 24",
      "After Nov 25 – Nov 27",
    ]);
    expect(model.grid.rows.map((row) => row.cells)).toEqual([
      [91, 79],
      [91, 79],
    ]);
    expect(gridNote(model.grid)).toBe(
      "The score moves along the columns, not down the rows.",
    );
    // In the re-score's own word for what it scored, and on its own days,
    // which can differ from the headline's (14 of 16 points on these days
    // beside a ↓13 headline).
    expect(model.sentence).toBe(
      "Tone v4 took 12 of the 12 points on the same traces, re-scored Nov 22 – Nov 24 and Nov 25 – Nov 27. Under Tone v3 the traces score 91% both before and after.",
    );
    expect(model.noun).toBe("traces");
    expect(model.rulers).toHaveLength(2);
    expect(rescoreModel(measured())).toBeNull();
  });

  it("keeps the one run the new version failed as the example", () => {
    const flipped = { trace_id: "t-9", side: "after" };
    const model = rescoreModel({
      ...measured(),
      rescore: { ...RESCORE, example: flipped },
    });
    expect(model.example).toEqual({ traceId: "t-9", side: "after" });
    for (const example of [null, {}, { trace_id: "" }]) {
      const rescore = { ...RESCORE, example };
      expect(rescoreModel({ ...measured(), rescore }).example).toBeNull();
    }
  });

  it("reads the example's request and reply from its trace", () => {
    const detail = (input, output) => ({
      observation_spans: [{ observation_span: { input, output } }],
    });
    const messages = [{ role: "user", content: "Hi there" }];
    const asked = JSON.stringify({ messages });
    const replied = JSON.stringify({ content: "Sorry, no." });
    expect(exampleTurns(detail(asked, replied))).toEqual([
      { role: "user", text: "Hi there" },
      { role: "assistant", text: "Sorry, no." },
    ]);
    // Plain text is the words; a long reply is cut.
    const long = "x".repeat(700);
    const [, reply] = exampleTurns(detail("Where is it?", long));
    expect(reply.text).toHaveLength(600);
    expect(reply.text.endsWith("…")).toBe(true);
    expect(exampleTurns(detail(null, ""))).toEqual([]);
    expect(exampleTurns({})).toEqual([]);
  });

  it("reads the note from the cells, never saying a column holds that falls", () => {
    const grid = (before, after) => ({
      columns: ["Tone v3", "Tone v4"],
      rows: [{ cells: before }, { cells: after }],
    });
    // The demo's re-score: Tone v4 also falls 84% → 77% down the rows.
    expect(gridNote(grid([92, 84], [91, 77]))).toBe(
      "The score moves mostly along the columns, and some down the rows.",
    );
    expect(gridNote(grid([92, 80], [91, 80]))).toBe(
      "The score moves along the columns, not down the rows.",
    );
    expect(gridNote(grid([92, 91], [70, 70]))).toBe(
      "The score moves down the rows, not along the columns.",
    );
    expect(gridNote(grid([92, 85], [70, 60]))).toBe(
      "The score moves mostly down the rows, and some along the columns.",
    );
  });

  it("shows the progress while it runs, then the sentence and the grid", () => {
    const running = rescoreModel({
      ...measured(),
      rescore: {
        ...RESCORE,
        status: "running",
        answered: 150,
        scores: {},
        split: null,
      },
    });
    const { unmount } = render(withTheme(<RescoreFindings model={running} />));
    // The re-score's own word for what it scores (this one, traces).
    expect(screen.getByRole("status")).toHaveTextContent(
      "Re-scoring: 150 of 400 traces scored by both versions",
    );
    expect(
      screen.getByText("The same traces, scored both ways"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("why-rescore-grid")).toBeNull();
    unmount();
    const done = rescoreModel({ ...measured(), rescore: RESCORE });
    render(withTheme(<RescoreFindings model={done} />));
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByTestId("why-rescore-sentence")).toHaveTextContent(
      "Tone v4 took 12 of the 12 points",
    );
    expect(
      screen.getAllByTestId("why-rescore-cell").map((cell) => cell.textContent),
    ).toEqual(["91%", "79%", "91%", "79%"]);
  });

  it("proves the saved check once the re-score is done, and not before", () => {
    const saved = measured();
    saved.result = {
      ...saved.result,
      confidence: "timing_only",
      checks: [
        { id: "timing", label: "Timing fits", state: "pass", text: "x" },
        {
          id: "same_days",
          label: "Re-scored old sessions",
          state: "not_run",
          text: "Old sessions are not re-scored with the new version yet.",
        },
      ],
    };
    // No re-score, or one still running: the snapshot as saved.
    expect(rescoredResult(saved)).toBe(saved.result);
    const running = { ...saved, rescore: { ...RESCORE, status: "running" } };
    expect(rescoredResult(running)).toBe(saved.result);
    const done = rescoredResult({ ...saved, rescore: RESCORE });
    expect(done.checks[1]).toMatchObject({
      state: "pass",
      // In the re-score's own word for what it scored (traces here).
      text: "Before the change, traces score 91% under Tone v3 and 79% under Tone v4.",
    });
    expect(done.confidence).toBe("likely");
    // Share copies the word the page shows, not the saved "Only timing so
    // far" the page has moved on from.
    const shared = shareLines({ ...saved, rescore: RESCORE }, "link");
    expect(shared[1]).toMatch(/Likely/);
    expect(shared[1]).not.toMatch(/Only timing so far/);
    expect(shareLines(saved, "link")[1]).toMatch(/Only timing so far/);
    // The new version took under half the change: the check fails.
    const small = rescoredResult({
      ...saved,
      rescore: { ...RESCORE, split: { eval: -2, rows: -10, reported: -12 } },
    });
    expect(small.checks[1].state).toBe("fail");
    expect(small.confidence).toBe("timing_only");
    // A side with too few sessions scored by both versions says nothing.
    const thin = rescoredResult({
      ...saved,
      rescore: {
        ...RESCORE,
        scores: { ...RESCORE.scores, after: { old: 91, new: 79, n: 12 } },
      },
    });
    expect(thin).toBe(saved.result);
  });

  it("says why a re-score failed", () => {
    const failed = rescoreModel({
      ...measured(),
      rescore: { ...RESCORE, status: "failed", error: "Run failed." },
    });
    render(withTheme(<RescoreFindings model={failed} />));
    expect(screen.getByRole("alert")).toHaveTextContent("Run failed.");
  });

  it("adds the two rulers to the chart's lines, day by day", () => {
    const model = rescoreModel({ ...measured(), rescore: RESCORE });
    const day = (d, h) => Date.UTC(2026, 10, d, h);
    // An hourly chart's path: two hours on each ruler day, one after.
    const path = [
      { x: day(24, 1), y: 91 },
      { x: day(24, 13), y: 90 },
      { x: day(25, 1), y: 79 },
      { x: day(25, 13), y: 80 },
      { x: day(26, 1), y: 79 },
    ];
    const base = [{ name: "Overall", role: "overall", data: path }];
    const drawn = withRulers(base, { path, offset: 0 }, model);
    expect(drawn.map((line) => [line.name, line.role])).toEqual([
      ["Overall", "overall"],
      ["Tone v3", RULER_ROLES.OLD],
      // The new version's ruler is the number re-scored, as the design
      // names it.
      ["Tone v4 (re-scored)", RULER_ROLES.NEW],
    ]);
    // Each drawn point takes its UTC day's score; a day not re-scored has
    // none.
    expect(drawn[1].data.map((point) => point.y)).toEqual([
      91,
      91,
      91,
      91,
      null,
    ]);
    expect(drawn[2].data.map((point) => point.y)).toEqual([
      79,
      79,
      79,
      79,
      null,
    ]);
    // A daily chart draws each day as its start and its end, both that day's.
    const daily = [
      { x: day(24, 0), y: 91 },
      { x: day(25, 0), y: 91 },
      { x: day(25, 0), y: 79 },
      { x: day(26, 0), y: 79 },
    ];
    const byDay = withRulers([], { path: daily, offset: 43200000 }, model);
    expect(byDay[1].data.map((point) => point.y)).toEqual([79, 79, 79, 79]);
    // Without two days of rulers the lines stay as they were.
    expect(withRulers(base, { path }, { ...model, rulers: [] })).toBe(base);
    // With the original scores shown, the new version's ruler is a faint
    // dashed ruler again, not named re-scored.
    const original = rescoreModel(
      withOriginalScores({ ...measured(), rescore: RESCORE }),
    );
    expect(
      withRulers(base, { path, offset: 0 }, original).map((line) => [
        line.name,
        line.role,
      ]),
    ).toEqual([
      ["Overall", "overall"],
      ["Tone v3", RULER_ROLES.OLD],
      ["Tone v4", RULER_ROLES.NEW_ORIGINAL],
    ]);
  });

  it("names the rulers under the chart, with the caption", () => {
    const explanation = { ...measured(), rescore: RESCORE };
    render(
      withTheme(
        <RulersLegend
          model={rescoreModel(explanation)}
          result={explanation.result}
        />,
      ),
    );
    expect(screen.getByTestId("why-rulers-legend")).toHaveTextContent(
      "Tone v3 91%Tone v4 (re-scored) 79%Reported 79%",
    );
    expect(screen.getByTestId("why-rulers-caption")).toHaveTextContent(
      RULERS_CAPTION,
    );
  });

  it("names the new version's ruler plainly while the original scores show", () => {
    const explanation = withOriginalScores({ ...measured(), rescore: RESCORE });
    render(
      withTheme(
        <RulersLegend
          model={rescoreModel(explanation)}
          result={explanation.result}
        />,
      ),
    );
    expect(screen.getByTestId("why-rulers-legend")).toHaveTextContent(
      "Tone v3 91%Tone v4 79%Reported 79%",
    );
  });
});

describe("The re-score's confirmation", () => {
  it("shows the estimate, then starts the run on confirm", async () => {
    vi.mocked(axios.post)
      .mockRejectedValueOnce(confirmRequired())
      .mockResolvedValueOnce({ data: { status: true, result: RESCORE } });
    const onClose = vi.fn();
    const onStarted = vi.fn();
    render(
      withTheme(
        <RescoreDialog
          open
          explanationId="e1"
          label="Re-score with v4"
          onClose={onClose}
          onStarted={onStarted}
        />,
      ),
    );
    expect(
      await screen.findByText(/^Scores the same 400 traces/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("why-rescore-confirm"));
    await waitFor(() => expect(onStarted).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenLastCalledWith("/tracer/why/rescore/", {
      explanation_id: "e1",
      confirmed_rows: 400,
      confirm: false,
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Re-scoring 400 sessions with Tone v3 and Tone v4. About 3 min.",
      { variant: "success" },
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("says when the change can't be re-scored, and starts nothing", async () => {
    vi.mocked(axios.post).mockRejectedValue({
      response: {
        status: 409,
        data: { code: "pin_unavailable", message: "Not pinnable." },
      },
    });
    render(
      withTheme(
        <RescoreDialog
          open
          explanationId="e1"
          label="Re-score with v4"
          onClose={vi.fn()}
        />,
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("why-rescore-confirm")).toBeDisabled(),
    );
    expect(axios.post).toHaveBeenCalledTimes(1);
  });
});
