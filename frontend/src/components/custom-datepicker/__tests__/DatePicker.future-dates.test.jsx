import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CustomDateRangePicker from "../DatePicker";

// Local wall-clock times only: the cap is the end of the local day and these
// suites run under several time zones. At NOW, with no seeded value or a
// November one, the left calendar shows November 2026 and the right December.
const NOW = new Date(2026, 10, 18, 10, 0, 0);

// The props callers pass: Task Usage, Eval Usage and LLM Tracing use the
// default half-open convention; Performance uses inclusive-local.
const HALF_OPEN = {};
const INCLUSIVE_LOCAL = { rangeConvention: "inclusive-local" };

function pickerProps(overrides) {
  return {
    open: true,
    onClose: vi.fn(),
    anchorEl: document.body,
    setDateFilter: vi.fn(),
    setDateOption: vi.fn(),
    ...overrides,
  };
}

const dayButtons = (day) =>
  screen.getAllByRole("button", { name: String(day), exact: true });
const novemberDay = (day) => dayButtons(day)[0];
const decemberDay = (day) => dayButtons(day)[1];
const done = () => screen.getByRole("button", { name: "Done" });

function type(label, value) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

describe("CustomDateRangePicker blocks dates after today", () => {
  // Fake only Date so the Popover transitions still run on real timers.
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    [
      "half-open",
      HALF_OPEN,
      [
        new Date(2026, 10, 17).toISOString(),
        new Date(2026, 10, 19).toISOString(),
      ],
    ],
    [
      "inclusive-local",
      INCLUSIVE_LOCAL,
      ["2026-11-17 00:00:00", "2026-11-18 00:00:00"],
    ],
  ])(
    "%s: disables later days and applies a clicked range ending today",
    (_name, callerProps, expected) => {
      const props = pickerProps(callerProps);
      render(<CustomDateRangePicker {...props} />);
      expect(novemberDay(19)).toBeDisabled();
      expect(decemberDay(1)).toBeDisabled();
      expect(novemberDay(18)).toBeEnabled();

      fireEvent.click(novemberDay(17));
      fireEvent.click(novemberDay(19));
      fireEvent.click(novemberDay(18));
      fireEvent.click(done());
      expect(props.setDateFilter).toHaveBeenCalledExactlyOnceWith(expected);
    },
  );

  it.each([
    [
      "half-open",
      HALF_OPEN,
      [
        new Date(2026, 10, 2).toISOString(),
        new Date(2026, 10, 5).toISOString(),
      ],
    ],
    [
      "inclusive-local",
      INCLUSIVE_LOCAL,
      ["2026-11-02 00:00:00", "2026-11-04 00:00:00"],
    ],
  ])(
    "%s: refuses typed future dates with a message and never applies the saved range",
    (_name, callerProps, saved) => {
      const props = pickerProps({ ...callerProps, value: saved });
      render(<CustomDateRangePicker {...props} />);
      expect(screen.getByLabelText("End Date")).toHaveValue("2026-11-04");

      type("End Date", "2026-11-25");
      expect(screen.getByLabelText("End Date")).toHaveValue("");
      expect(
        screen.getByText("End date can't be after today"),
      ).toBeInTheDocument();
      expect(done()).toBeDisabled();
      fireEvent.click(done());
      expect(props.setDateFilter).not.toHaveBeenCalled();

      type("Start Date", "2026-12-01");
      expect(screen.getByLabelText("Start Date")).toHaveValue("");
      expect(
        screen.getByText("Start date can't be after today"),
      ).toBeInTheDocument();

      type("Start Date", "2026-11-10");
      type("End Date", "2026-11-18");
      expect(
        screen.queryByText(/can't be after today/),
      ).not.toBeInTheDocument();
      expect(done()).toBeEnabled();
    },
  );

  it.each([
    ["Performance", INCLUSIVE_LOCAL],
    ["Usage", HALF_OPEN],
  ])(
    "%s: the Today preset still applies byte for byte",
    (_name, callerProps) => {
      // What both callers store for Today at NOW: today to the next midnight.
      const today = ["2026-11-18 00:00:00", "2026-11-19 00:00:00"];
      const props = pickerProps({ ...callerProps, value: today });
      render(<CustomDateRangePicker {...props} />);
      expect(novemberDay(19)).toBeDisabled();

      fireEvent.click(done());
      expect(props.setDateFilter).toHaveBeenCalledExactlyOnceWith(today);
    },
  );

  it("lets a caller that opts out pick future dates", () => {
    const { unmount } = render(<CustomDateRangePicker {...pickerProps()} />);
    expect(novemberDay(25)).toBeDisabled();
    unmount();

    const props = pickerProps({ allowFutureDates: true });
    render(<CustomDateRangePicker {...props} />);
    expect(novemberDay(25)).toBeEnabled();
    type("Start Date", "2026-11-18");
    type("End Date", "2026-11-25");
    expect(screen.queryByText(/can't be after today/)).not.toBeInTheDocument();
    fireEvent.click(done());
    expect(props.setDateFilter).toHaveBeenCalledExactlyOnceWith([
      new Date(2026, 10, 18).toISOString(),
      new Date(2026, 10, 26).toISOString(),
    ]);
  });

  it("moves the cap to the new day when reopened after midnight", () => {
    vi.setSystemTime(new Date(2026, 10, 18, 23, 59));
    const props = pickerProps();
    const { rerender } = render(<CustomDateRangePicker {...props} />);
    expect(novemberDay(19)).toBeDisabled();

    rerender(<CustomDateRangePicker {...props} open={false} />);
    vi.setSystemTime(new Date(2026, 10, 19, 0, 1));
    rerender(<CustomDateRangePicker {...props} />);
    expect(novemberDay(19)).toBeEnabled();
    expect(novemberDay(20)).toBeDisabled();
  });
});

describe("CustomDateRangePicker future-date guard", () => {
  // Fake only Date so MUI Popover transitions still run on real timers.
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-02T10:00:00"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  const renderOpen = (props) =>
    render(<CustomDateRangePicker {...pickerProps(props)} />);

  // Default layout: left = December 2026 (current), right = January 2027.
  it("disables days after today and keeps today selectable", () => {
    renderOpen();
    const [dec2] = screen.getAllByRole("button", { name: "2" });
    const [dec3, jan3] = screen.getAllByRole("button", { name: "3" });

    expect(dec2).toBeEnabled();
    expect(dec3).toBeDisabled();
    expect(jan3).toBeDisabled();
  });

  it("keeps past months fully selectable", () => {
    renderOpen({
      value: [new Date("2026-11-10T12:00:00"), new Date("2026-11-20T12:00:00")],
    });
    // Seeded layout: left = November 2026, right = December 2026.
    expect(screen.getByText("November 2026")).toBeInTheDocument();
    const [nov30, dec30] = screen.getAllByRole("button", { name: "30" });
    expect(nov30).toBeEnabled();
    expect(dec30).toBeDisabled();
  });

  it("ignores clicks on future days", () => {
    renderOpen();
    const [dec2] = screen.getAllByRole("button", { name: "2" });
    const [dec3] = screen.getAllByRole("button", { name: "3" });

    fireEvent.click(dec2);
    fireEvent.click(dec3);

    expect(screen.getByLabelText("Start Date")).toHaveValue("2026-12-02");
    expect(screen.getByLabelText("End Date")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Done" })).toBeDisabled();
  });

  it("accepts a range ending today", () => {
    const setDateFilter = vi.fn();
    renderOpen({ setDateFilter });
    const [dec1] = screen.getAllByRole("button", { name: "1" });
    const [dec2] = screen.getAllByRole("button", { name: "2" });
    const [dec3] = screen.getAllByRole("button", { name: "3" });
    expect(dec3).toBeDisabled();

    fireEvent.click(dec1);
    fireEvent.click(dec2);
    fireEvent.click(screen.getByRole("button", { name: "Done" }));

    // Half-open local-day bounds: the end is the start of tomorrow.
    expect(setDateFilter).toHaveBeenCalledWith([
      new Date(2026, 11, 1).toISOString(),
      new Date(2026, 11, 3).toISOString(),
    ]);
  });

  it("rejects typed future start and end dates", () => {
    renderOpen();
    const startInput = screen.getByLabelText("Start Date");
    const endInput = screen.getByLabelText("End Date");

    fireEvent.change(startInput, { target: { value: "2026-12-03" } });
    fireEvent.change(endInput, { target: { value: "2027-01-15" } });

    expect(startInput).toHaveValue("");
    expect(endInput).toHaveValue("");
    expect(screen.getByRole("button", { name: "Done" })).toBeDisabled();
  });

  it("accepts typed dates up to and including today", () => {
    renderOpen();
    const startInput = screen.getByLabelText("Start Date");
    const endInput = screen.getByLabelText("End Date");

    fireEvent.change(startInput, { target: { value: "2026-11-15" } });
    fireEvent.change(endInput, { target: { value: "2026-12-02" } });

    expect(startInput).toHaveValue("2026-11-15");
    expect(endInput).toHaveValue("2026-12-02");
    expect(screen.getByRole("button", { name: "Done" })).toBeEnabled();

    // The next day is past the cap.
    fireEvent.change(endInput, { target: { value: "2026-12-03" } });
    expect(endInput).toHaveValue("");
    expect(screen.getByRole("button", { name: "Done" })).toBeDisabled();
  });
});
