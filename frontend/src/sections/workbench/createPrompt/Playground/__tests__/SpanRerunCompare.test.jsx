import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import {
  SOURCE,
  completedRun,
  traceDetail,
  traceDetailNoMetrics,
} from "./spanRerunCompare.fixtures";

const mocks = vi.hoisted(() => ({
  getTraceDetail: vi.fn(),
  context: {},
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));
vi.mock("../../WorkbenchContext", () => ({
  usePromptWorkbenchContext: () => mocks.context,
}));

import PlaygroundSpanCompare, {
  readSpanCompareSource,
} from "../SpanRerunCompare";

const ready = (data) => ({ data, isLoading: false, isError: false });

const query = `?tab=Playground&compareSpan=${SOURCE.spanId}&compareTrace=${SOURCE.traceId}&compareProject=${SOURCE.projectId}`;

function renderAt(search = query) {
  return render(
    <MemoryRouter initialEntries={[`/dashboard/workbench/create/p1${search}`]}>
      <PlaygroundSpanCompare />
    </MemoryRouter>,
  );
}

// A run started on this page: running first, then the run's result.
function renderAfterRun(result, search = query) {
  mocks.context = { results: [emptyRun], promptGeneratingStatus: [true] };
  const view = renderAt(search);
  mocks.context = { results: [result], promptGeneratingStatus: [false] };
  view.rerender(
    <MemoryRouter initialEntries={[`/dashboard/workbench/create/p1${search}`]}>
      <PlaygroundSpanCompare />
    </MemoryRouter>,
  );
  return view;
}

const emptyRun = { output: [], isAnimating: false };

describe("Playground: rerun and compare with the source span", () => {
  beforeEach(() => {
    mocks.getTraceDetail.mockReset();
    mocks.getTraceDetail.mockReturnValue(ready(traceDetail));
    mocks.context = {
      results: [emptyRun],
      promptGeneratingStatus: [false],
    };
  });

  it("reads the source span from the URL, and nothing without one", () => {
    expect(readSpanCompareSource(new URLSearchParams(query))).toEqual(SOURCE);
    expect(
      readSpanCompareSource(new URLSearchParams("?tab=Playground")),
    ).toBeNull();
    expect(
      readSpanCompareSource(
        new URLSearchParams(`?compareSpan=${SOURCE.spanId}`),
      ),
    ).toBeNull();
  });

  it("renders nothing for a playground not opened from a span", () => {
    const { container } = renderAt("?tab=Playground");
    expect(container).toBeEmptyDOMElement();
    expect(mocks.getTraceDetail).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.anything(),
    );
  });

  it("reads the span through the trace drawer's scoped trace detail", () => {
    renderAt();
    expect(mocks.getTraceDetail).toHaveBeenCalledWith(SOURCE.traceId, {
      projectId: SOURCE.projectId,
    });
  });

  it("before a run, shows the original output and asks for a run", () => {
    renderAt();
    const original = screen.getByRole("region", { name: "Original output" });
    expect(
      within(original).getByText("Paris is the capital of France."),
    ).toBeInTheDocument();
    const fresh = screen.getByRole("region", { name: "New output" });
    expect(
      within(fresh).getByText("Run the prompt to compare."),
    ).toBeInTheDocument();
  });

  it("while running, says so in the new column", () => {
    mocks.context = { results: [emptyRun], promptGeneratingStatus: [true] };
    renderAt();
    const fresh = screen.getByRole("region", { name: "New output" });
    expect(within(fresh).getByText("Running…")).toBeInTheDocument();
  });

  it("after a run, shows both outputs side by side with latency, tokens and cost", () => {
    renderAfterRun(completedRun);

    const original = screen.getByRole("region", { name: "Original output" });
    const fresh = screen.getByRole("region", { name: "New output" });

    expect(
      within(original).getByText("Paris is the capital of France."),
    ).toBeInTheDocument();
    expect(within(fresh).getByText("Paris.")).toBeInTheDocument();

    const metric = (region, label) =>
      within(region).getByTestId(`metric-${label}`).textContent;

    expect(metric(original, "latency")).toBe("Latency1.4s");
    expect(metric(original, "prompt-tokens")).toBe("Prompt tokens21");
    expect(metric(original, "completion-tokens")).toBe("Completion tokens8");
    expect(metric(original, "total-tokens")).toBe("Total tokens29");
    expect(metric(original, "cost")).toBe("Cost$0.000012");

    expect(metric(fresh, "latency")).toBe("Latency820ms");
    expect(metric(fresh, "prompt-tokens")).toBe("Prompt tokens20");
    expect(metric(fresh, "completion-tokens")).toBe("Completion tokens4");
    expect(metric(fresh, "total-tokens")).toBe("Total tokens24");
    expect(metric(fresh, "cost")).toBe("Cost$0.000009");
  });

  it("reads an older run's seconds latency as seconds", () => {
    renderAfterRun({
      ...completedRun,
      output: [
        {
          ...completedRun.output[0],
          metadata: { responseTime: 2.5 },
        },
      ],
    });
    const fresh = screen.getByRole("region", { name: "New output" });
    expect(within(fresh).getByTestId("metric-latency").textContent).toBe(
      "Latency2.5s",
    );
  });

  it("shows a dash for every missing metric", () => {
    mocks.getTraceDetail.mockReturnValue(ready(traceDetailNoMetrics));
    renderAfterRun({
      ...completedRun,
      output: [{ ...completedRun.output[0], metadata: {} }],
    });
    for (const name of ["Original output", "New output"]) {
      const region = screen.getByRole("region", { name });
      for (const id of [
        "latency",
        "prompt-tokens",
        "completion-tokens",
        "total-tokens",
        "cost",
      ]) {
        expect(within(region).getByTestId(`metric-${id}`).textContent).toMatch(
          /—$/,
        );
      }
    }
  });

  it("links back to the source span in its trace", () => {
    renderAt();
    expect(
      screen.getByRole("link", { name: "View source span" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/observe/${SOURCE.projectId}/trace/${SOURCE.traceId}?span_id=${SOURCE.spanId}`,
    );
  });

  it("never shows span attributes such as headers with secrets", () => {
    renderAfterRun(completedRun);
    expect(screen.queryByText(/sk-live-SECRET/)).toBeNull();
  });

  it("says so when the source span can't be found", () => {
    mocks.getTraceDetail.mockReturnValue(
      ready({ ...traceDetail, observation_spans: [] }),
    );
    renderAt();
    expect(
      screen.getByText("Couldn't load the source span"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "View source span" }),
    ).toBeInTheDocument();
  });

  it("shows a loading state while the span loads", () => {
    mocks.getTraceDetail.mockReturnValue({
      data: undefined,
      isLoading: true,
      isError: false,
    });
    renderAt();
    expect(screen.getByLabelText("Loading source span")).toBeInTheDocument();
  });
  it("never shows an output loaded from a saved version as the new run", () => {
    // A span linked to a saved prompt opens it with its last saved output.
    mocks.context = {
      results: [completedRun],
      promptGeneratingStatus: [false],
    };
    renderAt();
    const fresh = screen.getByRole("region", { name: "New output" });
    expect(
      within(fresh).getByText("Run the prompt to compare."),
    ).toBeInTheDocument();
    expect(within(fresh).queryByText("Paris.")).toBeNull();
  });

  it("drops the compared run when another version's output replaces it", () => {
    const view = renderAfterRun(completedRun);
    expect(screen.getByText("Paris.")).toBeInTheDocument();
    mocks.context = {
      results: [
        {
          ...completedRun,
          output: [{ ...completedRun.output[0], id: "v2", text: "Saved v2." }],
        },
      ],
      promptGeneratingStatus: [false],
    };
    view.rerender(
      <MemoryRouter initialEntries={[`/dashboard/workbench/create/p1${query}`]}>
        <PlaygroundSpanCompare />
      </MemoryRouter>,
    );
    const fresh = screen.getByRole("region", { name: "New output" });
    expect(within(fresh).queryByText("Saved v2.")).toBeNull();
    expect(
      within(fresh).getByText("Run the prompt to compare."),
    ).toBeInTheDocument();
  });

  it("shows a failed run as a failure, not as the model's answer", () => {
    // The provider's stream error leaves isAnimating set; only the run's
    // loading status says the run ended.
    renderAfterRun({
      ...completedRun,
      isAnimating: true,
      output: [
        {
          ...completedRun.output[0],
          status: "error",
          text: "Template part not allowed",
        },
      ],
    });
    const fresh = screen.getByRole("region", { name: "New output" });
    expect(
      within(fresh).getByText("Run failed: Template part not allowed"),
    ).toBeInTheDocument();
    expect(within(fresh).getByTestId("metric-latency").textContent).toMatch(
      /—$/,
    );
  });

  it("shows the run's final answer without its thinking, as the output pane does", () => {
    renderAfterRun({
      ...completedRun,
      output: [
        {
          ...completedRun.output[0],
          text: "<thinking>work it out</thinking>raw streamed text",
          metadata: {
            ...completedRun.output[0].metadata,
            steps: [
              { kind: "model", text: "calling lookup" },
              { kind: "final", text: "<thinking>hmm</thinking>Paris, France." },
            ],
          },
        },
      ],
    });
    const fresh = screen.getByRole("region", { name: "New output" });
    expect(within(fresh).getByText("Paris, France.")).toBeInTheDocument();
    expect(within(fresh).queryByText(/raw streamed text/)).toBeNull();
    expect(within(fresh).queryByText(/hmm/)).toBeNull();
  });
});
