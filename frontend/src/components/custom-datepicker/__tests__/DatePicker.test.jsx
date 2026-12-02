import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CustomDateRangePicker from "../DatePicker";

const noop = () => {};

function renderPicker(props) {
  return render(
    <CustomDateRangePicker
      open={false}
      onClose={noop}
      anchorEl={document.body}
      setDateFilter={vi.fn()}
      setDateOption={vi.fn()}
      {...props}
    />,
  );
}

const MARCH = [
  new Date("2026-03-10T12:00:00Z"),
  new Date("2026-04-10T12:00:00Z"),
];
const AUGUST = [
  new Date("2026-08-10T12:00:00Z"),
  new Date("2026-09-10T12:00:00Z"),
];

describe("CustomDateRangePicker seeding effect", () => {
  it("seeds the calendars from value on the open false→true transition", () => {
    const { rerender } = renderPicker({ value: MARCH });
    rerender(
      <CustomDateRangePicker
        open
        onClose={noop}
        anchorEl={document.body}
        setDateFilter={vi.fn()}
        setDateOption={vi.fn()}
        value={MARCH}
      />,
    );
    expect(screen.getByText("March 2026")).toBeInTheDocument();
    expect(screen.getByText("April 2026")).toBeInTheDocument();
  });

  it("does NOT reseed when value changes while already open", () => {
    const { rerender } = renderPicker({ value: MARCH });
    // open false→true: seeds March
    rerender(
      <CustomDateRangePicker
        open
        onClose={noop}
        anchorEl={document.body}
        setDateFilter={vi.fn()}
        setDateOption={vi.fn()}
        value={MARCH}
      />,
    );
    expect(screen.getByText("March 2026")).toBeInTheDocument();

    // value changes while still open → must keep March, not jump to August
    rerender(
      <CustomDateRangePicker
        open
        onClose={noop}
        anchorEl={document.body}
        setDateFilter={vi.fn()}
        setDateOption={vi.fn()}
        value={AUGUST}
      />,
    );
    expect(screen.getByText("March 2026")).toBeInTheDocument();
    expect(screen.queryByText("August 2026")).not.toBeInTheDocument();
  });

  it("ignores a malformed value (no seed, Done stays disabled, no crash)", () => {
    const bad = [new Date("nope"), new Date("nope")];
    const { rerender } = renderPicker({ value: bad });
    rerender(
      <CustomDateRangePicker
        open
        onClose={noop}
        anchorEl={document.body}
        setDateFilter={vi.fn()}
        setDateOption={vi.fn()}
        value={bad}
      />,
    );
    expect(screen.getByRole("button", { name: "Done" })).toBeDisabled();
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

  function renderOpen(props) {
    return render(
      <CustomDateRangePicker
        open
        onClose={noop}
        anchorEl={document.body}
        setDateFilter={vi.fn()}
        setDateOption={vi.fn()}
        {...props}
      />,
    );
  }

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
    const [nov30] = screen.getAllByRole("button", { name: "30" });
    expect(nov30).toBeEnabled();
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
  });
});
