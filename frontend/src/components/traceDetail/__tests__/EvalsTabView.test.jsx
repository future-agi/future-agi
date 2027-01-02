import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import EvalsTabView from "../EvalsTabView";

const timedOut = {
  id: "e1",
  eval_name: "Resolution",
  score: null,
  status: "timed_out",
  explanation: "Scoring timed out: no progress for 10 minutes.",
  spanId: "span-1",
};

// The Score header and the row's score cell share one width.
const scoreHeader = () => screen.getByText("Score");
const widthOf = (el) => getComputedStyle(el).width;

describe("EvalsTabView — the View span column", () => {
  it("shows View span in a trace span drawer, which can jump to the span", () => {
    const onSelectSpan = vi.fn();
    render(<EvalsTabView evals={[timedOut]} onSelectSpan={onSelectSpan} />);

    fireEvent.click(screen.getByText("View span"));
    expect(onSelectSpan).toHaveBeenCalledWith("span-1");
    expect(screen.getAllByTestId("eval-actions-column")).toHaveLength(2);
    expect(widthOf(scoreHeader())).toBe("15%");
  });

  it("drops the empty column and widens Score in a drawer with no span jump", () => {
    render(<EvalsTabView evals={[timedOut]} showSpanColumn={false} />);

    expect(screen.queryByText("View span")).toBeNull();
    expect(screen.queryByTestId("eval-actions-column")).toBeNull();
    expect(widthOf(scoreHeader())).toBe("40%");
    expect(widthOf(screen.getByTestId("eval-score-cell"))).toBe("40%");
  });

  it("shows a timed-out eval's state and expands to its reason", () => {
    render(<EvalsTabView evals={[timedOut]} showSpanColumn={false} />);

    expect(screen.getByText("Timed out")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Resolution"));
    expect(
      screen.getByText("Scoring timed out: no progress for 10 minutes."),
    ).toBeInTheDocument();
  });

  it("distinguishes required vs optional evaluations and shows configured thresholds without affecting plain or removed rows", () => {
    render(
      <EvalsTabView
        evals={[
          {
            id: "ev-req",
            eval_name: "Task completion",
            score: 65,
            passed: false,
            required: true,
            passThreshold: 0.7,
          },
          {
            id: "ev-opt",
            eval_name: "Tone",
            score: 80,
            passed: true,
            required: false,
            optional: true,
            passThreshold: 0.5,
          },
          {
            id: "ev-can-fail",
            eval_name: "Politeness",
            score: 20,
            passed: false,
            required: false,
            optional: false,
            passThreshold: null,
          },
          {
            id: "ev-removed",
            eval_name: "Legacy check",
            score: 0,
            passed: false,
            required: true,
            removed: true,
          },
          {
            id: "ev-plain",
            eval_name: "Trace eval",
            score: 90,
          },
        ]}
        showSpanColumn={false}
      />,
    );

    expect(screen.getAllByTestId("required-eval-marker")).toHaveLength(1);
    expect(screen.getByTestId("required-eval-marker")).toHaveTextContent(
      "Required",
    );
    expect(screen.getAllByTestId("optional-eval-marker")).toHaveLength(1);
    expect(screen.getByTestId("optional-eval-marker")).toHaveTextContent(
      "Optional",
    );
    expect(screen.getAllByTestId("removed-eval-marker")).toHaveLength(1);
    expect(screen.getByText("pass ≥ 70%")).toBeInTheDocument();
    expect(screen.getByText("pass ≥ 50%")).toBeInTheDocument();
    expect(screen.getAllByText(/^pass ≥/)).toHaveLength(2);
  });
});


it("counts only verdicts and sends Falcon only finished failures", () => {
  const onFix = vi.fn();
  const pass = { id: "pass", eval_name: "Correct", passed: true, score: 40 };
  const fail = { id: "fail", eval_name: "Tone", passed: false, score: 70 };
  const running = { id: "running", eval_name: "Safety", status: "running", score: 0 };
  const queued = { id: "pending", eval_name: "Style", status: "pending" };
  render(
    <EvalsTabView
      evals={[pass, running, queued, fail]}
      showFixWithFalcon
      onFixWithFalcon={onFix}
    />,
  );
  expect(screen.getByText("1/2 passed")).toBeInTheDocument();
  expect(screen.getByText("2 in progress")).toBeInTheDocument();
  fireEvent.click(screen.getByText("Fix with AI"));
  expect(onFix).toHaveBeenCalledWith({
    level: "span",
    allEvals: [pass, fail],
    failingEvals: [fail],
  });
});

it("does not offer a fix or a pass rate while the only judge is running", () => {
  render(
    <EvalsTabView
      evals={[{ id: "running", eval_name: "Safety", status: "running" }]}
      showFixWithFalcon
    />,
  );
  expect(screen.queryByText(/passed/)).toBeNull();
  expect(screen.queryByText("Fix with AI")).toBeNull();
});
