// Experiments tab on a phone: the run cards carry a checkbox, so "Select two
// or more runs to compare them" can be acted on, and a tooltip there shows
// its words with no empty key cap beside them.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ExperimentRunCards from "../ExperimentRunCards";
import { KeyHintTitle } from "src/sections/common/ux/KeyHintTooltip";

vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));

const DATASET_ID = "7f3c0a11-0000-4000-8000-0000000000f2";

const run = (n, extra = {}) => ({
  run_id: `run-${n}`,
  dataset_id: DATASET_ID,
  experiment_id: `exp-${n}`,
  experiment_name: `nightly ${n}`,
  ordinal: n,
  label: `#${n}`,
  name: `#${n}`,
  status: "completed",
  kind: "execution",
  config: { kind: "upload" },
  success_rate: { passed: 3, total: 4 },
  progress: { done: 4 },
  metrics: { cost_usd: 0.4, latency_p50_s: 1.5, aggregates: {} },
  ...extra,
});

// The card's checkbox reads `Select <number> <name>` (`#1` leads when the
// run's number differs from its name).
const SELECT_1 = /^Select (#1 )?nightly 1$/;
const SELECT_2 = /^Select (#2 )?nightly 2$/;

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: max ? width <= Number(max[1]) : false,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

const wrap = (ui) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter>{ui}</MemoryRouter>
    </ThemeProvider>,
  );

afterEach(() => {
  cleanup();
  setViewport(1440);
});

describe("phone run cards can be ticked for Compare", () => {
  it("gives every card a named checkbox and says what ticking is for", () => {
    wrap(
      <ExperimentRunCards
        runs={[run(1), run(2)]}
        onOpenRow={vi.fn()}
        selectedIds={[]}
        onToggleSelect={vi.fn()}
      />,
    );
    const cards = screen.getAllByTestId("experiment-run-card");
    expect(within(cards[0]).getByRole("checkbox")).toHaveAccessibleName(
      SELECT_1,
    );
    expect(within(cards[1]).getByRole("checkbox")).toHaveAccessibleName(
      SELECT_2,
    );
    expect(screen.getByTestId("run-cards-select-hint")).toHaveTextContent(
      "Select two or more runs to compare them.",
    );
  });

  it("ticking a card hands that run to the tab", () => {
    const onToggleSelect = vi.fn();
    wrap(
      <ExperimentRunCards
        runs={[run(1), run(2)]}
        onOpenRow={vi.fn()}
        selectedIds={[]}
        onToggleSelect={onToggleSelect}
      />,
    );
    fireEvent.click(screen.getByRole("checkbox", { name: SELECT_2 }));
    expect(onToggleSelect).toHaveBeenCalledTimes(1);
    expect(onToggleSelect.mock.calls[0][0].run_id).toBe("run-2");
  });

  it("shows which cards are ticked and drops the hint once one is", () => {
    wrap(
      <ExperimentRunCards
        runs={[run(1), run(2)]}
        onOpenRow={vi.fn()}
        selectedIds={["run-1"]}
        onToggleSelect={vi.fn()}
      />,
    );
    expect(screen.getByRole("checkbox", { name: SELECT_1 })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: SELECT_2 })).not.toBeChecked();
    const [first, second] = screen.getAllByTestId("experiment-run-card");
    expect(first).toHaveAttribute("data-selected", "true");
    expect(second).toHaveAttribute("data-selected", "false");
    expect(screen.queryByTestId("run-cards-select-hint")).toBeNull();
  });

  it("keeps cards without a checkbox where the tab passes no toggle", () => {
    wrap(<ExperimentRunCards runs={[run(1), run(2)]} onOpenRow={vi.fn()} />);
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByTestId("run-cards-select-hint")).toBeNull();
  });
});

describe("the Compare tooltip on a phone", () => {
  const TIP = "Select two or more runs to compare them";

  it("is its words only, with no key cap box", () => {
    setViewport(390);
    const { container } = wrap(
      <KeyHintTitle title={TIP} action="compareSelected" />,
    );
    expect(screen.getByText(TIP)).toBeTruthy();
    expect(container.querySelectorAll("kbd")).toHaveLength(0);
    expect(container).toHaveTextContent(new RegExp(`^${TIP}$`));
  });

  it("keeps the C key cap on a wide window", () => {
    setViewport(1440);
    const { container } = wrap(
      <KeyHintTitle title={TIP} action="compareSelected" />,
    );
    const caps = Array.from(container.querySelectorAll("kbd"));
    expect(caps.map((c) => c.textContent)).toEqual(["C"]);
  });

  it("draws the key cap with no fill of its own, so its key reads on the tooltip", () => {
    // A plain tooltip gives every element inside it the tooltip's text
    // colour; a cap filled with the neutral surface showed as an empty box.
    setViewport(1440);
    render(
      <ThemeProvider
        theme={createTheme({ palette: { background: { neutral: "#FAFAFA" } } })}
      >
        <KeyHintTitle title={TIP} action="compareSelected" />
      </ThemeProvider>,
    );
    const cap = screen.getByText("C");
    expect(cap.tagName).toBe("KBD");
    expect(cap).not.toHaveStyle({ backgroundColor: "#FAFAFA" });
  });
});
