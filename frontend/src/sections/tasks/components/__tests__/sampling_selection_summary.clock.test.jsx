import React from "react";
import { expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SavedTaskSelection, {
  formatUtcWindow,
  SamplingWindow,
} from "../sampling_selection_summary";

const START = "2026-11-28T07:18:00Z";
const END = "2026-11-28T09:18:00Z";

it("formats both window bounds in UTC without a zone suffix", () => {
  expect(formatUtcWindow(START, END)).toBe(
    "Nov 28, 2026 07:18 – Nov 28, 2026 09:18",
  );
});

it("reports a missing end as Not set", () => {
  expect(formatUtcWindow(START, undefined)).toBe(
    "Nov 28, 2026 07:18 – Not set",
  );
});

it("keeps the fixed window header text unchanged", () => {
  render(<SamplingWindow start={START} end={END} />);
  const expected =
    "Fixed window: Nov 28, 2026 07:18 – Nov 28, 2026 09:18 (UTC)";
  expect(screen.getByText(expected).textContent).toBe(expected);
});

it("shows the saved fixed window in 24-hour UTC time", () => {
  render(
    <SavedTaskSelection
      task={{
        row_type: "spans",
        run_type: "historical",
        sampling_rate: 100,
        spans_limit: 10,
        filters_applied: {
          start_date: "2026-11-28T03:00:00Z",
          end_date: "2026-11-28T17:00:00Z",
        },
      }}
    />,
  );
  expect(screen.getByLabelText("Saved data selection")).toHaveTextContent(
    "Fixed window: Nov 28, 2026 03:00 – Nov 28, 2026 17:00 (UTC)",
  );
});
