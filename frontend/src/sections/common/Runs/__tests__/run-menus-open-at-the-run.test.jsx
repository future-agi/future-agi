// The menu of a run in "Runs in this view" and the baseline list next to it
// opened in the top left corner of the window, over the product switcher:
// opening them took the hover tooltip away, React built the chip again, and
// they hung on the chip that was no longer on the page.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// A view restricted to its own runs reads no other list.
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({ data: undefined, isLoading: false }),
  usePinBaseline: () => ({ mutate: vi.fn() }),
  useUnpinBaseline: () => ({ mutate: vi.fn() }),
}));

import BaselinePicker from "../BaselinePicker";
import RunChip from "../RunChip";

// As results_catalog.project_run sends a run.
const run = (n) => ({
  run_id: `061d3901-f278-4763-8199-922b7248e1${n}`,
  experiment_id: "0a20d99c-2c03-493a-b46b-e904de42f121",
  experiment_name: "Prompt versions",
  ordinal: n,
  label: `#${n}`,
  name: "Describe v2-gpt-4o",
  status: "completed",
  task_kind: "prompt",
  kind: "execution",
  source: "native",
  progress: { status: "Completed", unit: "examples", total: 4, done: 4 },
});
const AT = { top: 220, bottom: 250, left: 420, right: 700 };
const NOWHERE = { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 };

const realRect = Element.prototype.getBoundingClientRect;
beforeEach(() => {
  window.innerWidth = 1680;
  window.innerHeight = 1000;
  // As a browser answers: an element that left the page is nowhere.
  Element.prototype.getBoundingClientRect = function rect() {
    return this.isConnected ? { ...AT, width: 280, height: 30 } : NOWHERE;
  };
});
afterEach(() => {
  cleanup();
  Element.prototype.getBoundingClientRect = realRect;
});

const opensUnder = (popup) => {
  const { top, left } = popup.closest(".MuiPopover-paper").style;
  expect({ top, left }).toEqual({ top: "250px", left: "420px" });
};

describe("menus in Runs in this view", () => {
  it("opens a run's menu under the run", () => {
    render(
      <RunChip
        run={run(14)}
        size="medium"
        menu={[{ label: "Show run details", onClick: vi.fn() }]}
      />,
    );
    const chip = screen.getByRole("button", { name: /#14/ });

    fireEvent.click(chip);

    expect(chip.isConnected).toBe(true);
    opensUnder(screen.getByRole("menu"));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("opens the run's menu again after an item was taken", () => {
    const onClick = vi.fn();
    render(
      <RunChip run={run(14)} menu={[{ label: "Show run details", onClick }]} />,
    );
    const chip = screen.getByRole("button", { name: /#14/ });
    fireEvent.click(chip);
    fireEvent.click(screen.getByRole("menuitem", { name: "Show run details" }));
    expect(onClick).toHaveBeenCalledTimes(1);

    fireEvent.click(chip);
    opensUnder(screen.getByRole("menu"));
  });

  it("opens the baseline list under its button", () => {
    const runs = [run(14), run(13)];
    render(
      <BaselinePicker
        datasetId="fa20d99c-2c03-493a-b46b-e904de42f120"
        value={runs[0].run_id}
        runsInView={runs}
        restrictTo={runs.map((r) => r.run_id)}
        onChange={vi.fn()}
      />,
    );
    const button = screen.getByRole("button", { name: /Change baseline/ });

    fireEvent.click(button);

    expect(button.isConnected).toBe(true);
    opensUnder(document.querySelector(".MuiPopover-paper"));
  });
});
