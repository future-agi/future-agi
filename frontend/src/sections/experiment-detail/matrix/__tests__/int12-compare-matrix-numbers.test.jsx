// The compare Matrix rounds amounts and latency (`$0.0013`, never
// `$0.0013333333333`), names evaluators in words, and at phone width stacks
// the role chip above the run name with the pick box in its own column.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { MatrixColumnHeader } from "../MatrixHeader";
import MatrixHoverCard from "../MatrixHoverCard";
import { trialTooltip } from "../MatrixCell";

const run = (id, label, name) => ({ run_id: id, id, label, name });
const stats = (over = {}) => ({
  label: "#3",
  name: "claude-sonnet",
  k: 1,
  attempts: 20,
  passAt1: { rate: 0.9, pass: 18, n: 20 },
  passAt1Text: "90.0% (18/20)",
  costPerRow: 0.0012,
  costText: "$0.0012",
  p50: 914.4,
  p50Text: "914 ms",
  better: 1,
  worse: 9,
  ...over,
});
const color = { solid: "#7B5CF5", soft: "#EEE9FE" };

function viewport(phone) {
  window.matchMedia.mockImplementation((query) => ({
    matches: phone && /max-width:\s*599\.95px/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

beforeEach(() => viewport(false));
afterEach(cleanup);

describe("compare Matrix numbers", () => {
  it("rounds the run header's spend per solved task to $0.0013", () => {
    render(
      <MatrixColumnHeader
        run={run("r3", "#3", "claude-sonnet")}
        stats={stats({ costPerRow: 0.0012 })}
        color={color}
        isBaseline
        baselineLabel="#3"
      />,
    );
    expect(screen.getByText("$0.0013")).toBeInTheDocument();
    expect(screen.queryByText(/0\.00133/)).not.toBeInTheDocument();
  });

  it("rounds the run header's spend per task when the amount is a long float", () => {
    render(
      <MatrixColumnHeader
        run={run("r4", "#4", "llama-3.1-70b")}
        stats={stats({
          costPerRow: 0.0016000000000000003,
          costText: "$0.0016000000000000003",
          passAt1: { rate: 0.5, pass: 10, n: 20 },
          passAt1Text: "50.0% (10/20)",
        })}
        color={color}
        baselineLabel="#3"
      />,
    );
    expect(screen.getByText("$0.0016")).toBeInTheDocument();
    expect(screen.getByText("$0.0032")).toBeInTheDocument();
    expect(screen.queryByText(/0\.00160/)).not.toBeInTheDocument();
  });

  it("rounds a trial's tooltip and names its evaluator in words", () => {
    const text = trialTooltip(
      {
        trials: [false],
        trace_summary: [{ status: "completed", trial_number: 1 }],
        failed_evals: [["answer_correctness"]],
        cost_usd: [0.0013333333333],
        wall_ms: [914.4],
      },
      0,
    );
    expect(text).toContain("Answer correctness failed");
    expect(text).not.toContain("✕");
    expect(text).toContain("$0.0013");
    expect(text).toContain("914 ms");
    expect(text).not.toMatch(/0\.00133/);
    expect(text).not.toContain("answer_correctness");
  });

  it("rounds the hover card's spend and time", () => {
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    render(
      <MatrixHoverCard
        open
        anchorEl={anchor}
        row={{ row_id: "row-3", label: "3", title: "How do I switch?" }}
        runLabel="#3"
        cell={{
          trials: [true],
          trace_summary: [{ status: "completed", trial_number: 1 }],
          failed_evals: [[]],
          cost_usd: [0.00133333333333],
          wall_ms: [1234],
        }}
      />,
    );
    expect(screen.getByText("$0.0013 · 1.2 s")).toBeInTheDocument();
    expect(screen.queryByText(/0\.00133/)).not.toBeInTheDocument();
    anchor.remove();
  });
});

describe("compare Matrix run header at phone width", () => {
  it("stacks the role chip above the run name, with the pick box in its own column", async () => {
    viewport(true);
    render(
      <MatrixColumnHeader
        run={run("r4", "#4", "llama-3.1-70b")}
        stats={stats({ label: "#4", name: "llama-3.1-70b" })}
        color={color}
        baselineLabel="#3"
        roleText="New"
        onPick={() => {}}
        onRemove={() => {}}
      />,
    );
    const head = await screen.findByTestId("matrix-run-head-phone");
    const main = within(head).getByTestId("matrix-run-head-main");
    const pick = within(head).getByTestId("matrix-run-head-pick");
    // The pick box sits in its own 40 px column, never inside the chip box.
    const box = within(pick).getByRole("checkbox", {
      name: "Pick #4 to compare",
    });
    expect(main).not.toContainElement(box);
    expect(pick).toHaveStyle({ width: "40px" });
    // Role chip first, then the run name (clamped to 2 lines, wrapping).
    const role = within(main).getByTestId("matrix-role-chip");
    expect(role).toHaveTextContent("Candidate");
    const name = within(main).getByTestId("matrix-run-name");
    expect(name).toHaveTextContent("llama-3.1-70b");
    expect(
      role.compareDocumentPosition(name) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(name).toHaveStyle({ WebkitLineClamp: "2" });
    expect(name).not.toHaveStyle({ whiteSpace: "nowrap" });
    // The role chip holds only its words: no checkbox, no other badge.
    expect(within(role).queryByRole("checkbox")).toBeNull();
    expect(role).not.toHaveTextContent("#4");
  });

  it("shows the run name without repeating the model from the provenance line", () => {
    viewport(true);
    const model = "claude-sonnet-4-5";
    render(
      <MatrixColumnHeader
        run={{
          ...run("r4", "#4", `Claude Code × ${model}`),
          target: { model },
        }}
        stats={stats({ label: "#4" })}
        color={color}
        baselineLabel="#3"
      />,
    );
    const head = screen.getByTestId("matrix-run-head-phone");
    expect(within(head).getByTestId("matrix-run-name")).toHaveTextContent(
      /^Claude Code$/,
    );
    expect(screen.getByText(model)).toBeInTheDocument();
  });

  it("labels the baseline's role chip Baseline", async () => {
    viewport(true);
    render(
      <MatrixColumnHeader
        run={run("r3", "#3", "claude-sonnet")}
        stats={stats()}
        color={color}
        isBaseline
        baselineLabel="#3"
        roleText="Baseline · current"
        onPick={() => {}}
      />,
    );
    const head = await screen.findByTestId("matrix-run-head-phone");
    expect(within(head).getByTestId("matrix-role-chip")).toHaveTextContent(
      /^Baseline$/,
    );
  });
});
