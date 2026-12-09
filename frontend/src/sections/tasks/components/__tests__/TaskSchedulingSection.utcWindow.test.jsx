import React from "react";
import PropTypes from "prop-types";
import { afterAll, beforeAll, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import { fireEvent, render, screen } from "src/utils/test-utils";
import TaskSchedulingSection from "../TaskSchedulingSection";

const START = "2026-11-28T07:18:00Z";
const END = "2026-11-28T09:18:00Z";

beforeAll(() => vi.stubEnv("TZ", "America/Los_Angeles"));
afterAll(() => vi.unstubAllEnvs());

function HistoricalScheduling({ endDate }) {
  const { control } = useForm({
    defaultValues: {
      runType: "historical",
      datePreset: "Custom",
      startDate: START,
      endDate,
    },
  });
  return <TaskSchedulingSection control={control} isEdit />;
}
HistoricalScheduling.propTypes = { endDate: PropTypes.string.isRequired };

const windowLabel = () => screen.getByText("Time window");

it("shows both bounds in UTC even when the browser date differs", () => {
  expect(new Date(START).getDate()).toBe(27);
  render(<HistoricalScheduling endDate={END} />);

  expect(windowLabel().textContent).toBe(
    "Time window (Nov 28, 2026 07:18 – Nov 28, 2026 09:18 UTC)",
  );
  expect(screen.getByText(/^\(Nov 28, 2026/)).toHaveStyle({
    overflowWrap: "anywhere",
  });
});

it("shows only the label for an invalid end until a range is picked", () => {
  render(<HistoricalScheduling endDate="not a date" />);

  expect(windowLabel().textContent).toBe("Time window");
  fireEvent.click(screen.getByRole("button", { name: "30 min" }));
  expect(windowLabel()).toHaveTextContent(/^Time window \(.* UTC\)$/);
});

it("shows only the label when the end precedes the start", () => {
  render(<HistoricalScheduling endDate="2026-11-28T07:17:00Z" />);

  expect(windowLabel().textContent).toBe("Time window");
});

it("shows both bounds when the start and end are equal", () => {
  render(<HistoricalScheduling endDate={START} />);

  expect(windowLabel().textContent).toBe(
    "Time window (Nov 28, 2026 07:18 – Nov 28, 2026 07:18 UTC)",
  );
});
