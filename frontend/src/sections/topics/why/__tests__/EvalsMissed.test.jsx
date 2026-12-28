import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Every Evals vs users read answers from `reads.answer`; what was asked is
// kept.
const reads = vi.hoisted(() => ({ answer: null, asked: [] }));
vi.mock("src/sections/topics/explore/live/liveApi", () => ({
  useLiveRead: (kind, params, enabled) => {
    reads.asked.push({ kind, params, enabled });
    return reads.answer ?? { isPending: true };
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import EvalsMissed from "../EvalsMissed";
import {
  createEvalPath,
  evalsMissedModel,
  evalsMissedParams,
  seededPasses,
} from "../evalsMissed";

// "Evals missed it": Refund status fell from 92% to 61% after Prompt v2.4
// (Dec 12), but Task completion, the eval scoring its sessions, held.

const theme = createTheme({ palette: palette("light") });
const DAYS = Array.from(
  { length: 14 },
  (_, i) => `2026-12-${String(i + 5).padStart(2, "0")}`,
);
const explanation = (patch = {}, metric = {}) => ({
  id: "e1",
  project_id: "p1",
  request: {
    metric: {
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: "refund",
      lens: "want",
      name: "Refund status",
      ...metric,
    },
    window: {
      start: "2026-12-05T00:00:00+00:00",
      end: "2026-12-19T00:00:00+00:00",
    },
  },
  result: {
    verdict: { kind: "cause" },
    change: {
      segments: [{ mean: 92 }, { mean: 61 }],
      onset: { t: "2026-12-12T00:00:00+00:00", delta: -31 },
    },
    ...patch,
  },
});
const view = (evalAfter = 0.87) => ({
  items: [
    {
      topic_id: "refund",
      name: "Refund status",
      series: DAYS.map((date, i) => ({
        date,
        outcome: i < 7 ? 0.92 : 0.61,
        eval: i < 7 ? 0.88 : evalAfter,
      })),
    },
  ],
  extra: {
    eval_id: "tc",
    evals: [{ id: "tc", label: "Eval · Task completion" }],
  },
});

function Where() {
  const location = useLocation();
  return (
    <output data-testid="where">{location.pathname + location.search}</output>
  );
}

const renderStrip = (saved = explanation()) =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>
        <EvalsMissed explanation={saved} />
        <Where />
      </MemoryRouter>
    </ThemeProvider>,
  );

beforeEach(() => {
  reads.answer = null;
  reads.asked = [];
});

describe("evalsMissedParams", () => {
  it("reads Evals vs users for a topic's resolution over its days", () => {
    expect(evalsMissedParams(explanation())).toEqual({
      project_id: "p1",
      view: "evals",
      lens: "want",
      topic_id: "refund",
      start: "2026-12-05T00:00:00+00:00",
      end: "2026-12-19T00:00:00+00:00",
    });
  });

  it.each([
    ["another verdict", explanation({ verdict: { kind: "timing" } })],
    ["another measure", explanation({}, { id: "escalation_rate" })],
    ["every topic", explanation({}, { topic_id: undefined })],
    ["a report sample", explanation({}, { run_id: "r1" })],
    ["no change", explanation({ change: { onset: null } })],
    ["a topic no longer there", { ...explanation(), topic_gone: true }],
  ])("reads nothing for %s", (_, saved) => {
    expect(evalsMissedParams(saved)).toBeNull();
  });
});

describe("evalsMissedModel", () => {
  it("names the eval that held while users fell", () => {
    expect(evalsMissedModel(explanation(), view())).toEqual({
      label: "Task completion",
      before: 88,
      after: 87,
      tip: "Task completion stayed at 87–88%. Only resolution caught this.",
    });
  });

  it("says nothing when the eval fell with users", () => {
    expect(evalsMissedModel(explanation(), view(0.6))).toBeNull();
  });

  it("says nothing without readings on both sides", () => {
    const empty = { ...view(), items: [{ topic_id: "refund", series: [] }] };
    expect(evalsMissedModel(explanation(), empty)).toBeNull();
    expect(evalsMissedModel(explanation(), { items: [] })).toBeNull();
  });

  it("opens the topic's Create eval step over the same days", () => {
    const path = createEvalPath(explanation());
    const [page, query] = path.split("?");
    expect(page).toBe("/dashboard/insights/p1/topics/want/refund");
    expect(Object.fromEntries(new URLSearchParams(query))).toEqual({
      source: "live",
      measure: "resolution_rate",
      start: "2026-12-05T00:00:00+00:00",
      end: "2026-12-19T00:00:00+00:00",
      action: "eval",
    });
  });

  // The design's Create eval drafts an eval seeded with the changed line.
  it("seeds the eval with the rule the prompt change took out", () => {
    const prompt = (diff) =>
      explanation({
        cause_event_id: "prompt:v24",
        events: [{ id: "prompt:v24", kind: "prompt", diff }],
      });
    const both = prompt([
      { op: "-", text: 'Only say a refund is done after it reads "issued".' },
      { op: "+", text: "Confirm the refund to the customer." },
    ]);
    expect(seededPasses(both)).toBe(
      'Only say a refund is done after it reads "issued".',
    );
    const query = new URLSearchParams(createEvalPath(both).split("?")[1]);
    expect(query.get("passes")).toBe(
      'Only say a refund is done after it reads "issued".',
    );
    expect(query.get("action")).toBe("eval");
    // Only lines put in: the eval passes when the reply does not follow it.
    const added = prompt([{ op: "+", text: "Keep replies under 80 words." }]);
    expect(seededPasses(added)).toBe(
      'The reply does not follow: "Keep replies under 80 words."',
    );
    // No prompt diff saved: nothing seeded.
    expect(seededPasses(explanation())).toBe("");
  });
});

describe("The Evals missed it strip", () => {
  it("shows the eval's two values and opens Create eval", () => {
    reads.answer = { isSuccess: true, data: view() };
    renderStrip();
    expect(reads.asked.at(-1)).toMatchObject({
      kind: "explore",
      enabled: true,
      params: { view: "evals", topic_id: "refund" },
    });
    const strip = screen.getByTestId("why-evals-missed");
    expect(strip).toHaveTextContent("Evals missed it · Task completion");
    expect(screen.getByTestId("why-evals-missed-values")).toHaveTextContent(
      "88% → 87%",
    );
    fireEvent.click(screen.getByRole("link", { name: "Create eval" }));
    expect(screen.getByTestId("where")).toHaveTextContent(
      "/dashboard/insights/p1/topics/want/refund?",
    );
    expect(screen.getByTestId("where")).toHaveTextContent("action=eval");
  });

  it("shows nothing while the read loads or when the eval kept up", () => {
    renderStrip();
    expect(screen.queryByTestId("why-evals-missed")).toBeNull();
    reads.answer = { isSuccess: true, data: view(0.6) };
    renderStrip();
    expect(screen.queryByTestId("why-evals-missed")).toBeNull();
  });
});
