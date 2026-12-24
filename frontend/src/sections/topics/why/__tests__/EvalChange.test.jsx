import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { ...actual.default, get: vi.fn() } };
});

import axios, { endpoints } from "src/utils/axios";
import { palette } from "src/theme/palette";
import EvalChange from "../EvalChange";
import {
  causeRows,
  changeDiffLines,
  evalChangeModel,
  evalDiffTitle,
} from "../whyApi";

const theme = createTheme({ palette: palette("light") });

const EVAL_EVENT = "eval:cfg-1:v4";
// What the eval lane saves for Tone v4: the rubric line it put in and its
// new judge model.
const RUBRIC = [
  { op: "+", text: "Penalise apologies without action." },
  { op: "-", text: "Judge model: gpt-5.1-mini" },
  { op: "+", text: "Judge model: claude-haiku-5-5" },
];
const toneV4 = (diff = {}) => ({
  id: EVAL_EVENT,
  kind: "eval",
  label: "Tone v4",
  at: "2026-11-27T10:30:00+00:00",
  diff: {
    config_id: "cfg-1",
    old_version_id: "v3-id",
    new_version_id: "v4-id",
    version: 4,
    old_version: 3,
    rubric: RUBRIC,
    ...diff,
  },
});
// The eval changed, named by timing: no waterfall row for it.
const measured = (event = toneV4(), extra = {}) => ({
  family: "measurement",
  verdict: { kind: "eval_changed" },
  cause_event_id: EVAL_EVENT,
  events: [event],
  ...extra,
});

describe("An eval change's rubric diff", () => {
  it("reads the rubric an eval change saved as diff lines", () => {
    expect(changeDiffLines(toneV4())).toEqual([
      { op: "add", text: "Penalise apologies without action." },
      { op: "del", text: "Judge model: gpt-5.1-mini" },
      { op: "add", text: "Judge model: claude-haiku-5-5" },
    ]);
    // A change that saved none has none; an eval's ids are not lines.
    expect(changeDiffLines(toneV4({ rubric: undefined }))).toEqual([]);
    expect(changeDiffLines({ kind: "model", diff: RUBRIC })).toEqual([]);
  });

  it("titles it with the versions it moved between", () => {
    expect(evalDiffTitle(toneV4())).toBe("Rubric (v3 → v4)");
    expect(evalDiffTitle(toneV4({ old_version: null }))).toBe("Rubric");
  });

  it("shows on its own for an eval change the waterfall has no row for", () => {
    expect(evalChangeModel(measured())).toEqual({
      eventId: EVAL_EVENT,
      lines: changeDiffLines(toneV4()),
      title: "Rubric (v3 → v4)",
    });
    // Not for another family, nor without a rubric diff.
    expect(evalChangeModel({ ...measured(), family: "agent" })).toBeNull();
    expect(evalChangeModel(measured(toneV4({ rubric: [] })))).toBeNull();
  });

  it("leaves it to the cause row when the waterfall has one", () => {
    const result = measured(toneV4(), {
      waterfall: [
        { kind: "anchor", label: "Before", value: 91 },
        {
          kind: "step",
          label: "Tone v4",
          d: -12,
          event_id: EVAL_EVENT,
          source: "eval",
        },
        { kind: "rest", label: "Not explained", d: 0, leads: null },
        { kind: "anchor", label: "After", value: 79 },
      ],
    });
    expect(evalChangeModel(result)).toBeNull();
    const [row] = causeRows(result);
    expect(row.diffKind).toBe("eval");
    expect(row.diffTitle).toBe("Rubric (v3 → v4)");
    expect(row.diff).toHaveLength(3);
  });

  it("draws What changed in the eval, with the rubric's lines", () => {
    render(
      <ThemeProvider theme={theme}>
        <EvalChange explanation={{ result: measured() }} />
      </ThemeProvider>,
    );
    const block = screen.getByTestId("why-eval-diff");
    expect(
      within(block).getByTestId("why-eval-diff-heading"),
    ).toHaveTextContent("What changed in the eval");
    expect(within(block).getByTestId("why-eval-diff-title")).toHaveTextContent(
      "Rubric (v3 → v4)",
    );
    const ops = [...block.querySelectorAll("[data-op]")].map((line) =>
      line.getAttribute("data-op"),
    );
    expect(ops).toEqual(["add", "del", "add"]);
    expect(block).toHaveTextContent("Penalise apologies without action.");
  });

  it("draws nothing when the eval change saved no rubric diff", () => {
    render(
      <ThemeProvider theme={theme}>
        <EvalChange
          explanation={{ result: measured(toneV4({ rubric: undefined })) }}
        />
      </ThemeProvider>,
    );
    expect(screen.queryByTestId("why-eval-change")).toBeNull();
  });
});

describe("An eval change's one example, scored both ways", () => {
  const TRACE = "trace-flipped";
  // The run's trace: the request and the reply Tone v4 fails.
  const DETAIL = {
    observation_spans: [
      {
        observation_span: {
          id: "root",
          input: JSON.stringify([
            { role: "user", content: "My parcel never came." },
          ]),
          output: "Sorry about that. Apologies for the trouble.",
        },
        children: [],
      },
    ],
  };
  const rescore = (example) => ({
    id: "r1",
    status: "completed",
    old: { label: "Tone v3", version: 3 },
    new: { label: "Tone v4", version: 4 },
    rows: { before: 200, after: 200 },
    answered: 400,
    scores: {},
    days: [],
    split: null,
    example,
  });
  let scrolled;
  const original = Element.prototype.scrollIntoView;

  beforeEach(() => {
    scrolled = [];
    Element.prototype.scrollIntoView = vi.fn(function scroll() {
      scrolled.push(this);
    });
    axios.get.mockReset();
    axios.get.mockImplementation((url) =>
      url === endpoints.project.getTrace(TRACE)
        ? Promise.resolve({ data: { result: DETAIL } })
        : Promise.reject(new Error("Not found")),
    );
  });

  afterEach(() => {
    Element.prototype.scrollIntoView = original;
  });

  const renderChange = (example) => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <EvalChange
              explanation={{
                project_id: "p1",
                result: measured(),
                rescore: rescore(example),
              }}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
  };

  it("shows one run with both verdicts and links its reply to the rubric line", async () => {
    renderChange({ trace_id: TRACE, side: "after" });
    const example = screen.getByTestId("why-rescore-example");
    expect(within(example).getByText("One example")).toBeInTheDocument();
    expect(within(example).getByText("Tone v3 · Pass")).toBeInTheDocument();
    expect(within(example).getByText("Tone v4 · Fail")).toBeInTheDocument();
    expect(
      within(example).getByRole("link", { name: "Open the example run" }),
    ).toHaveAttribute("href", `/dashboard/observe/p1/trace/${TRACE}`);
    // The request and the reply, read from the run's trace; the reply fails.
    const reply = await within(example).findByText(
      "Sorry about that. Apologies for the trouble.",
    );
    expect(within(example).getByText("My parcel never came.")).toBeVisible();
    expect(reply.closest("[data-fails]")).toHaveAttribute("data-fails", "true");
    expect(axios.get).toHaveBeenCalledWith(endpoints.project.getTrace(TRACE), {
      params: { project_id: "p1" },
    });
    // Rubric line opens the line of the rubric the reply follows.
    fireEvent.click(
      within(example).getByRole("button", { name: "Rubric line" }),
    );
    expect(scrolled).toHaveLength(1);
    expect(scrolled[0]).toHaveTextContent("Penalise apologies without action.");
  });

  it("shows no example without a run the new version failed", () => {
    renderChange(null);
    expect(screen.getByTestId("why-rescore")).toBeInTheDocument();
    expect(screen.queryByTestId("why-rescore-example")).toBeNull();
  });
});
