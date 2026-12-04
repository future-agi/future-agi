import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";

vi.mock("src/hooks/useCapabilities", async (orig) => ({
  ...(await orig()),
  useCapabilities: () => ({ data: {} }),
}));

import SelectionBar from "../SelectionBar";

vi.mock("src/hooks/useCapabilities", () => ({
  useCapabilities: () => ({ data: undefined }),
}));

// Base handlers — each test overrides the ones it asserts on.
const base = () => ({
  count: 3,
  onClear: vi.fn(),
  onDelete: vi.fn(),
  onRun: vi.fn(),
  trials: 1,
  onTrialsChange: vi.fn(),
});

describe("SelectionBar", () => {
  it("shows the count pill and clears through the ✕", () => {
    const props = base();
    render(<SelectionBar {...props} />);

    expect(screen.getByText("3")).toBeInTheDocument();
    expect(screen.getByText("scenarios selected")).toBeInTheDocument();

    // MUI applies the ✕'s aria-label as its accessible name.
    fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(props.onClear).toHaveBeenCalledTimes(1);
  });

  it("wires Delete to its handler and shows no Edit button", () => {
    const props = base();
    render(<SelectionBar {...props} />);

    // Editing is per-row (the pencil drawer), not a bulk action — the bar
    // carries no Edit button.
    expect(screen.queryByText("Edit")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("Delete"));
    expect(props.onDelete).toHaveBeenCalledTimes(1);
  });

  it("runs the selection × the current k", () => {
    const props = { ...base(), trials: 1 };
    render(<SelectionBar {...props} />);

    fireEvent.click(screen.getByText(/Run simulation \(3\)/));
    expect(props.onRun).toHaveBeenCalledWith(1);
  });

  it("picks a repeats preset from the popover", () => {
    const props = base();
    render(<SelectionBar {...props} />);

    fireEvent.click(screen.getByText(/Repeats:/));
    // Preset rows read "1×", "3×", "5×", "8×".
    fireEvent.click(screen.getByText("5×"));
    expect(props.onTrialsChange).toHaveBeenCalledWith(5);
  });

  it("accepts a custom repeats value and refuses one above 20 instead of clamping it", () => {
    const props = base();
    render(<SelectionBar {...props} />);

    fireEvent.click(screen.getByText(/Repeats:/));
    fireEvent.click(screen.getByText("Custom…"));
    fireEvent.change(screen.getByRole("spinbutton"), {
      target: { value: "99" },
    });
    expect(screen.getByText("Up to 20 repeats")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set" })).toBeDisabled();
    fireEvent.change(screen.getByRole("spinbutton"), {
      target: { value: "12" },
    });
    fireEvent.click(screen.getByText("Set"));
    expect(props.onTrialsChange).toHaveBeenCalledWith(12);
  });

  it("offers the select-all-matching escalation and calls onSelectAll", () => {
    const props = base();
    const onSelectAll = vi.fn();
    render(
      <SelectionBar
        {...props}
        matching={{ mode: "include", total: 60, pageCount: 25, onSelectAll }}
      />,
    );

    fireEvent.click(
      screen.getByRole("button", { name: /Select all 60 matching/ }),
    );
    expect(onSelectAll).toHaveBeenCalledTimes(1);
  });

  it("states the whole-match scope in all-mode and drops the escalation link", () => {
    const props = { ...base(), count: 60 };
    render(
      <SelectionBar
        {...props}
        matching={{
          mode: "all",
          total: 60,
          pageCount: 25,
          onSelectAll: vi.fn(),
        }}
      />,
    );

    expect(
      screen.getByText(/All 60 matching scenarios selected/),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Select all/ }),
    ).not.toBeInTheDocument();
  });

  it("hides Repeats / Run when their handlers are absent", () => {
    render(<SelectionBar count={2} onClear={vi.fn()} onDelete={vi.fn()} />);
    expect(screen.queryByText(/Repeats:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Run simulation/)).not.toBeInTheDocument();
    // Delete + Clear are always available.
    expect(screen.getByText("Delete")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Clear selection" }),
    ).toBeInTheDocument();
  });
});

describe("SelectionBar — Run while the environment can't run", () => {
  it("keeps Run on the bar, disabled, with the reason on hover", async () => {
    const props = {
      ...base(),
      onRun: undefined,
      runBlockedReason: "Add scenarios on the Scenarios tab",
    };
    render(<SelectionBar {...props} />);
    const run = screen.getByRole("button", { name: /Run simulation/ });
    expect(run).toBeDisabled();
    fireEvent.mouseOver(run.parentElement);
    expect(
      await screen.findByText("Add scenarios on the Scenarios tab"),
    ).toBeInTheDocument();
  });

  it("shows no Run at all when nothing says why", () => {
    render(<SelectionBar {...base()} onRun={undefined} />);
    expect(screen.queryByRole("button", { name: /Run simulation/ })).toBeNull();
  });
});
