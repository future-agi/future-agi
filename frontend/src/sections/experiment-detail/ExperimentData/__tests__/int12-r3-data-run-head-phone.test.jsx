// At 390 px the compare Data tab's Output run header stacks `#3 Baseline` on
// one line and the run name on the next, without the `Upload` source word,
// so the Baseline badge is never pushed past the column's visible edge.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { ResultRunColumnHeader } from "../CustomExperimentColumnHeader";

const RUN = {
  run_id: "r3",
  id: "r3",
  label: "#3",
  name: "claude-sonnet",
  experiment_name: "claude-sonnet",
  source: "upload",
  kind: "upload",
  status: "Completed",
  progress: { done: 20, total: 20, scored: 20, status: "Completed" },
};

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

beforeEach(() => viewport(true));
afterEach(cleanup);

describe("Data tab Output run header at 390 px", () => {
  it("puts #3 and Baseline on one line and the run name on the next", () => {
    render(
      <ResultRunColumnHeader
        run={RUN}
        color={{ solid: "#7B5CF5" }}
        isBaseline
      />,
    );
    const head = screen.getByTestId("result-run-head-phone");
    const top = within(head).getByTestId("result-run-head-top");
    expect(top).toHaveTextContent("#3");
    expect(top).toHaveTextContent("Baseline");
    // No source word and no name squeezed into the chip line.
    expect(top).not.toHaveTextContent(/Upload/i);
    expect(top).not.toHaveTextContent("claude-sonnet");
    const name = within(head).getByTestId("result-run-head-name");
    expect(name).toHaveTextContent("claude-sonnet");
    expect(
      top.compareDocumentPosition(name) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("keeps the wide header at desktop width", () => {
    viewport(false);
    render(
      <ResultRunColumnHeader
        run={RUN}
        color={{ solid: "#7B5CF5" }}
        isBaseline
      />,
    );
    expect(screen.queryByTestId("result-run-head-phone")).toBeNull();
  });
});
