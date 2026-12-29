import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import ChangeJourney from "../ChangeJourney";
import { topicWhyBody } from "../TopicWhyButton";

const phase = (start, value) => ({ start, value, buckets: 6, n: 300 });
const baseline = phase("2026-11-10T00:00:00Z", 98),
  incident = phase("2026-11-16T00:00:00Z", 58),
  recovered = phase("2026-11-22T00:00:00Z", 96);
const rev = (label, misses) => ({
  label,
  n: 300,
  total: 300,
  misses,
  measured: 300,
});
const step = (kind, left, right, old, next) => ({
  kind,
  before: left,
  after: right,
  at: right.start,
  quality: "observed",
  changes: [
    {
      key: "code_sha",
      before: old,
      after: next,
      from_share: 0,
      to_share: 1,
      coverage: [300, 300],
    },
    {
      key: "tool_name",
      before: rev("booking.preview", 12),
      after: rev("booking.update", 1),
      from_share: 0.1,
      to_share: 0.9,
      coverage: [300, 300],
    },
  ],
  stable: [{ key: "model", label: "unchanged-model" }],
  symptoms: [{ key: "unresolved", before: old.misses, after: next.misses }],
});
const a = rev("abcdef01".repeat(5), 6),
  b = rev("abcdef02".repeat(5), 126),
  c = rev("abcdef03".repeat(5), 12);
const loss = step("regression", baseline, incident, a, b),
  gain = step("recovery", incident, recovered, b, c);
const view = (steps, extra = {}) =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <ChangeJourney
        explanation={{
          request: {
            window: { bucket: "day" },
            metric: { type: "topic_measure" },
          },
          result: {
            series: { unit: "%" },
            change_journey: { transitions: steps },
          },
          ...extra,
        }}
      />
    </ThemeProvider>,
  );
describe("Failure and recovery", () => {
  it("distinguishes the failing edit from a later recovery and retains full IDs in the evidence", () => {
    view([loss, gain], {
      change_context: [
        {
          transition: 0,
          name: "First deploy",
          summary: "Used the read path",
          at: incident.start,
          url: "http://example.org/untrusted",
        },
        {
          transition: 1,
          name: "Follow-up",
          summary: "Restored the write",
          at: recovered.start,
          url: "https://example.org/pr/18",
        },
      ],
    });
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).toHaveTextContent("Used the read path");
    expect(panel).toHaveTextContent("Unresolved");
    expect(panel).toHaveTextContent("individual effects are unresolved");
    expect(panel).toHaveTextContent("unchanged-model");
    expect(screen.queryByRole("link")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "What changed at recovery" }),
    );
    expect(panel).toHaveTextContent("Restored the write");
    expect(panel).not.toHaveTextContent("Used the read path");
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "https://example.org/pr/18",
    );
    expect(screen.getByTitle(c.label)).toHaveTextContent("abcdef03");
    fireEvent.click(screen.getByRole("button", { name: "Evidence details" }));
    expect(panel).toHaveTextContent(c.label);
  });
  it("can surface a separate recheck with a return to baseline", () => {
    view([loss], { recovery_evidence: { transitions: [gain] } });
    fireEvent.click(
      screen.getByRole("button", { name: "What changed at recovery" }),
    );
    expect(screen.getByText("abcdef03")).toBeVisible();
    expect(screen.getByText(/Rechecked on later/)).toBeVisible();
  });
  it("shows no return read from buckets that held no rows", () => {
    const empty = { ...recovered, value: 0, n: 0 };
    view([loss, step("recovery", incident, empty, b, c)], {
      truth_status: "still_true",
    });
    expect(screen.queryByText("Recovery")).toBeNull();
    expect(screen.queryByText(/returned after this snapshot/)).toBeNull();
    expect(screen.queryByText("What changed at recovery")).toBeNull();
    expect(screen.getByText("Regression")).toBeVisible();
  });
  it("reports incomplete data rather than guessing a cause", () => {
    view([{ ...loss, changes: [], stable: [], quality: "too_large" }]);
    expect(screen.getByText(/Too many records/)).toBeVisible();
    // The page has no control that narrows a saved explanation's days.
    expect(screen.queryByText(/narrower/)).toBeNull();
    expect(screen.queryByText("What changed at recovery")).toBeNull();
  });
  it("says when the versions were read from the records nearest the change", () => {
    view([{ ...loss, read: { before: 180, after: 120 } }]);
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(screen.getByTestId("why-journey-nearest")).toHaveTextContent(
      "Versions read from the 300 records nearest the change.",
    );
    // The symptoms are counted in those records, not in every one.
    expect(panel).toHaveTextContent("6 / 180 → 126 / 120");
  });
  it("says nothing of it when every record was read", () => {
    view([loss]);
    expect(screen.queryByTestId("why-journey-nearest")).toBeNull();
    expect(
      screen.getByRole("region", { name: "Failure and recovery" }),
    ).toHaveTextContent("6 / 300 → 126 / 300");
  });
  it("gives an older snapshot's change the level its title names", () => {
    // Saved when the period after the change ran on to the recovery: 58 is
    // the mean of all of it, 41 the level the number moved to first.
    const at = (day) => `2026-11-${day}T00:00:00Z`;
    view([loss, gain], {
      result: {
        series: {
          unit: "%",
          points: [
            { t: at(15), value: 98, n: 40 },
            { t: at(16), value: 40, n: 30 },
            { t: at(17), value: 42, n: 20 },
            { t: at(18), value: 66, n: 70 },
          ],
        },
        change: {
          segments: [
            { start: at(10), end: at(15), mean: 98 },
            { start: at(16), end: at(17), mean: 41 },
            { start: at(18), end: at(21), mean: 66 },
          ],
        },
        change_journey: {
          transitions: [
            { ...loss, after: { ...incident, end: at(22) } },
            { ...gain, before: { ...incident, end: at(22) } },
          ],
        },
      },
    });
    expect(screen.getByText("41%")).toBeVisible();
    expect(screen.queryByText("58%")).toBeNull();
    expect(screen.getByText("96%")).toBeVisible();
  });
  it("starts from the levels and the days of the title, over whole stretches", () => {
    // A topic's two weeks, split inside Dec 16: the snapshot's periods are
    // the means of the whole days either side of it.
    const periods = [
      { start: "2026-12-09T00:00:00Z", end: "2026-12-16T00:00:00Z" },
      { start: "2026-12-17T00:00:00Z", end: "2026-12-20T00:00:00Z" },
    ];
    const [before, after] = [
      { ...periods[0], value: 81.9, n: 10821 },
      { ...periods[1], value: 55.6, n: 5434 },
    ];
    const explanation = {
      request: {
        window: {
          bucket: "day",
          start: "2026-12-09T16:30:00Z",
          end: "2026-12-23T16:30:00Z",
        },
        metric: { type: "topic_measure" },
      },
      result: {
        series: { unit: "%" },
        change: {
          onset: { t: "2026-12-16T16:30:00Z", delta: -22.2 },
          segments: [
            {
              start: "2026-12-09T16:30:00Z",
              end: "2026-12-16T16:29:59Z",
              mean: 78.3,
              n: 12100,
            },
            {
              start: "2026-12-16T16:30:00Z",
              end: "2026-12-23T16:29:59Z",
              mean: 56.1,
              n: 6900,
            },
          ],
        },
        change_journey: {
          transitions: [
            {
              ...loss,
              at: "2026-12-16T16:30:00Z",
              before,
              after,
              read: { before: 10821, after: 5434 },
            },
          ],
        },
      },
    };
    view([], explanation);
    expect(screen.getByTestId("why-journey-nearest")).toHaveTextContent(
      "Versions read from the 16,255 records of the whole days nearest the change.",
    );
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).toHaveTextContent("Baseline78.3%Dec 9–16 · n=12,100");
    expect(panel).toHaveTextContent("Regression56.1%Dec 17–23 · n=6,900");
    expect(panel).not.toHaveTextContent("81.9");
    // The page chose the day between the two stretches: nothing was detected.
    // They meet inside Dec 16, and the later one is named from Dec 17 on.
    expect(panel).toHaveTextContent("Dec 17 · Later period starts");
    expect(panel).not.toHaveTextContent("Change detected");
  });
  it("writes both levels of a rate with the same decimals", () => {
    const at = (day) => `2026-12-${day}T00:00:00Z`;
    view([], {
      result: {
        series: { unit: "%" },
        change: {
          segments: [
            { start: at(10), end: at(13), mean: 75.16 },
            { start: at(14), end: at(19), mean: 70.03 },
          ],
        },
        change_journey: { transitions: [loss] },
      },
    });
    expect(screen.getByText("75.2%")).toBeVisible();
    expect(screen.getByText("70.0%")).toBeVisible();
  });
  it("writes a small cost's levels apart, as the title does", () => {
    const levels = [
      { ...baseline, value: 0.0252 },
      { ...incident, value: 0.0002 },
    ];
    const [before, after] = levels;
    view([], {
      result: {
        series: { unit: "USD" },
        change_journey: {
          transitions: [{ ...loss, kind: "improvement", before, after }],
        },
      },
    });
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).toHaveTextContent("Baseline$0.0252");
    expect(panel).toHaveTextContent("Improved$0.0002");
  });
  it("says what the symptoms are counted in beside a same-days cause", () => {
    const some = { ...loss, changes: [], read: { before: 180, after: 120 } };
    const result = {
      series: { unit: "%" },
      verdict: { kind: "cause" },
      checks: [{ id: "same_days", state: "pass" }],
    };
    const { unmount } = view([], {
      result: { ...result, change_journey: { transitions: [some] } },
    });
    expect(
      screen.getByRole("region", { name: "Failure and recovery" }),
    ).toHaveTextContent("6 / 180 → 126 / 120");
    expect(screen.getByTestId("why-journey-nearest")).toHaveTextContent(
      "Counted in the 300 records nearest the change.",
    );
    unmount();
    // With no symptom there is no count to explain.
    view([], {
      result: {
        ...result,
        change_journey: { transitions: [{ ...some, symptoms: [] }] },
      },
    });
    expect(screen.queryByTestId("why-journey-nearest")).toBeNull();
  });
  it("starts an older snapshot's change from the level it moved from", () => {
    // Saved when the baseline averaged every level before the change.
    const at = (day) => `2026-11-${day}T00:00:00Z`;
    const points = [40, 40, 10, 10, 58].map((value, i) => ({
      t: at(12 + i),
      value,
      n: 20 + i,
    }));
    view([], {
      result: {
        series: { unit: "%", points },
        change: {
          segments: [
            { start: at(14), end: at(15), mean: 10 },
            { start: at(16), end: at(16), mean: 58 },
          ],
        },
        change_journey: {
          transitions: [
            {
              ...loss,
              before: { start: at(12), end: at(16), value: 25, n: 86 },
              after: { start: at(16), end: at(17), value: 58, n: 24 },
            },
          ],
        },
      },
    });
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).toHaveTextContent("Baseline10%Nov 14 – Nov 15 · n=45");
    expect(panel).toHaveTextContent("Regression58%Nov 16 · n=24");
  });
  it("does not doubt a cause the same-days check compared", () => {
    // The verdict's cause passed the same-days check; the journey's own
    // record counts were too many to read.
    view([{ ...loss, changes: [], stable: [], quality: "too_large" }], {
      result: {
        series: { unit: "%" },
        verdict: { kind: "cause" },
        checks: [{ id: "same_days", state: "pass" }],
        change_journey: {
          transitions: [{ ...loss, changes: [], quality: "too_large" }],
        },
      },
    });
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).not.toHaveTextContent("cannot establish cause");
    expect(panel).not.toHaveTextContent("Too many records");
    expect(panel).not.toHaveTextContent("No verified version difference");
    expect(panel).toHaveTextContent("Compared on the same days");
    expect(panel).toHaveTextContent(
      "compared with the sessions on the same days that did not have it",
    );
  });

  it("does not doubt a new kind of request split by topic", () => {
    const none = { ...loss, changes: [], stable: [], quality: "too_large" };
    view([none], {
      result: {
        series: { unit: "%" },
        verdict: { kind: "mix" },
        checks: [{ id: "same_days", state: "pass" }],
        change_journey: { transitions: [none] },
      },
    });
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).not.toHaveTextContent("cannot establish cause");
    expect(panel).not.toHaveTextContent("No verified version difference");
    expect(panel).toHaveTextContent("Split by kind of request");
    expect(panel).toHaveTextContent(
      "The cause above is a new kind of request, split from the same requests by topic.",
    );
  });

  it("does not doubt an eval change its re-score backs, and does before", () => {
    const none = { ...loss, changes: [], stable: [], quality: "too_large" };
    const result = {
      series: { unit: "%" },
      verdict: { kind: "eval_changed" },
      confidence: "timing_only",
      checks: [
        { id: "timing", state: "pass" },
        {
          id: "same_days",
          label: "Re-scored old sessions",
          state: "not_run",
        },
      ],
      change_journey: { transitions: [none] },
    };
    const rescore = {
      id: "r1",
      status: "completed",
      old: { label: "Tone v3" },
      new: { label: "Tone v4" },
      scores: {
        before: { old: 92, new: 84, n: 400 },
        after: { old: 91, new: 77, n: 400 },
      },
      split: { eval: -14, rows: -1.5, reported: -16 },
    };
    const { unmount } = view([none], { result });
    const before = screen.getByRole("region", { name: "Failure and recovery" });
    expect(before).toHaveTextContent("No verified version difference");
    unmount();
    const second = view([none], { result, rescore });
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).not.toHaveTextContent("cannot establish cause");
    expect(panel).not.toHaveTextContent("Too many records");
    expect(panel).toHaveTextContent("Re-scored on the same sessions");
    expect(panel).toHaveTextContent(
      "checked by scoring the same sessions with both versions of the eval",
    );
    second.unmount();
    // A re-score of the project's traces says traces, as its grid does.
    view([none], { result, rescore: { ...rescore, unit: "traces" } });
    expect(
      screen.getByRole("region", { name: "Failure and recovery" }),
    ).toHaveTextContent("Re-scored on the same traces");
  });

  it("says the cause was compared beside one observed version change", () => {
    const one = { ...loss, changes: [loss.changes[0]] };
    view([one], {
      result: {
        series: { unit: "%" },
        verdict: { kind: "cause" },
        checks: [{ id: "same_days", state: "pass" }],
        change_journey: { transitions: [one] },
      },
    });
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).not.toHaveTextContent("cannot establish cause");
    expect(panel).toHaveTextContent(
      "compared with the sessions on the same days that did not have it",
    );
    // Its own row still shows.
    expect(panel).toHaveTextContent("Code revision changed");
  });

  it("keeps the caveat at recovery, which the comparison does not cover", () => {
    const one = { ...loss, changes: [loss.changes[0]] };
    const back = { ...gain, changes: [gain.changes[0]] };
    view([one, back], {
      result: {
        series: { unit: "%" },
        verdict: { kind: "cause" },
        checks: [{ id: "same_days", state: "pass" }],
        change_journey: { transitions: [one, back] },
      },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "What changed at recovery" }),
    );
    const panel = screen.getByRole("region", { name: "Failure and recovery" });
    expect(panel).toHaveTextContent(
      "Timing and release notes alone cannot establish cause.",
    );
  });

  it("keeps numeric changes neutral when higher does not mean better", () => {
    view([{ ...loss, kind: "movement" }]);
    expect(screen.getByText("Change history")).toBeVisible();
    expect(screen.queryByText("What failed")).toBeNull();
  });
  it("draws the toggles on the theme's tokens, the picked one on the selected tint", () => {
    const theme = createTheme({ palette: palette("light") });
    view([loss, gain]);
    const picked = screen.getByRole("button", { name: "What failed" });
    const other = screen.getByRole("button", {
      name: "What changed at recovery",
    });
    expect(picked).toHaveAttribute("aria-pressed", "true");
    expect(other).toHaveAttribute("aria-pressed", "false");
    expect(picked).toHaveStyle({
      backgroundColor: theme.palette.action.selected,
      color: theme.palette.text.primary,
    });
    // Never the filled dark toggle.
    expect(picked).not.toHaveStyle({
      backgroundColor: theme.palette.text.primary,
    });
    fireEvent.click(other);
    expect(other).toHaveAttribute("aria-pressed", "true");
    expect(picked).toHaveAttribute("aria-pressed", "false");
  });

  it("writes the phase levels in the theme's title type, coloured by status", () => {
    const theme = createTheme({ palette: palette("light") });
    view([loss, gain]);
    const title = screen.getByRole("heading", {
      level: 3,
      name: "Failure and recovery",
    });
    expect(title).toHaveClass("MuiTypography-m3");
    const regression = screen.getByText("58%");
    expect(regression).toHaveClass("MuiTypography-m1");
    expect(regression).toHaveStyle({ color: theme.palette.status.danger.fg });
    expect(screen.getByText("96%")).toHaveStyle({
      color: theme.palette.status.success.fg,
    });
    expect(screen.getByText("98%")).toHaveClass("MuiTypography-m1");
  });

  it("does not invent a change in older snapshots", () => {
    view([]);
    expect(screen.queryByRole("region")).toBeNull();
  });
  it("keeps a filtered live eval in the same project without embedding the scope token", () => {
    const opts = {
      projectId: "p",
      topicId: "t",
      lens: "want",
      measure: "eval:abc",
      filters: [{ column_id: "channel" }],
      cohort: "opaque",
      start: baseline.start,
      end: recovered.start,
    };
    const body = topicWhyBody(opts);
    expect(body.topic_filters).toBe(opts.filters);
    expect(body).not.toHaveProperty("cohort");
    expect(body.metric.id).toBe("eval:abc");
  });
});
