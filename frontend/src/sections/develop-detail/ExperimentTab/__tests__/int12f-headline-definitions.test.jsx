/* eslint-disable react/prop-types */
import React, { useState } from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import ExperimentRunCards from "../ExperimentRunCards";
import SummaryHeader from "../SummaryHeader";
import { columnCatalog } from "../leaderboardColumns";

const run = {
  run_id: "example-run",
  experiment_name: "Example experiment",
  status: "completed",
  success_rate: { passed: 3, total: 4 },
  metrics: { latency_p50_s: 1.5 },
};

// AG Grid puts focus on its outer header element, not the custom header.
function GridHeader({ name, tip }) {
  const [header, setHeader] = useState(null);
  return (
    <div tabIndex={0} ref={setHeader} data-testid="grid-header">
      {header && (
        <SummaryHeader displayName={name} eGridHeader={header} tip={tip} />
      )}
    </div>
  );
}

const metrics = [
  ["success_rate", "Success rate", /counted tries that passed/i],
  ["latency_p50", "Median time", /half took longer/i],
];
const reveal = {
  hover: (el) => fireEvent.mouseOver(el),
  focus: (el) => act(() => el.focus()),
  touch: (el) => fireEvent.touchStart(el),
};

afterEach(cleanup);

describe.each(metrics)("%s definition", (id, name, definition) => {
  it.each(Object.keys(reveal))(
    "shows the phone explanation on %s",
    async (input) => {
      render(<ExperimentRunCards runs={[run]} onOpenRow={vi.fn()} />);
      const trigger = within(
        screen.getByTestId("experiment-run-card"),
      ).getByRole("button", { name });
      if (input === "touch") {
        fireEvent.touchStart(trigger);
        fireEvent.touchEnd(trigger);
        fireEvent.click(trigger);
      } else reveal[input](trigger);
      expect(
        await screen.findByRole("tooltip", {}, { timeout: 2000 }),
      ).toHaveTextContent(definition);
    },
  );

  it.each(Object.keys(reveal))(
    "shows the desktop explanation on %s",
    async (input) => {
      const col = columnCatalog([], []).find((c) => c.id === id);
      render(<GridHeader name={name} tip={col.description} />);
      const trigger =
        input === "focus"
          ? screen.getByTestId("grid-header")
          : screen.getByRole("columnheader");
      reveal[input](trigger);
      expect(
        await screen.findByRole("tooltip", {}, { timeout: 2000 }),
      ).toHaveTextContent(definition);
      if (input === "touch") fireEvent.touchEnd(trigger);
    },
  );
});
