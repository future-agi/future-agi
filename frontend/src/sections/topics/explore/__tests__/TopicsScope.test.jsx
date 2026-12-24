import React, { useState } from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import {
  NoMatches,
  ScopeChips,
  ScopeFilter,
  annotationValueLabels,
  hubAiPlaceholder,
  hubFilterConfig,
} from "../TopicsScope";

// The Topics Filter pill, its applied-filter chips and the empty state the
// filters can lead to.

const panel = vi.hoisted(() => ({ props: null }));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: (props) => {
    panel.props = props;
    return <div data-testid="filter-panel" />;
  },
}));

const ROWS = [
  {
    field: "model",
    fieldName: "Model",
    fieldType: "string",
    operator: "in",
    value: ["gpt-5.1-mini"],
  },
  {
    field: "latency",
    fieldName: "Latency",
    fieldType: "number",
    operator: "greater_than",
    value: "2000",
  },
];
const FILTERS = [
  {
    column_id: "model",
    display_name: "Model",
    filter_config: {
      filter_type: "text",
      filter_op: "in",
      filter_value: ["gpt-5.1-mini"],
    },
  },
  {
    column_id: "latency",
    display_name: "Latency",
    filter_config: {
      filter_type: "number",
      filter_op: "greater_than",
      filter_value: 2000,
    },
  },
];

// The pill and the chips share where the panel shows, as the page does.
function Scope({ rows = ROWS, filters = FILTERS, onApply = vi.fn(), ...rest }) {
  const [anchor, setAnchor] = useState(null);
  return (
    <>
      <ScopeFilter
        projectId="p1"
        rows={rows}
        onApply={onApply}
        anchor={anchor}
        onAnchor={setAnchor}
        {...rest}
      />
      <ScopeChips
        rows={rows}
        filters={filters}
        onApply={onApply}
        onAnchor={setAnchor}
      />
    </>
  );
}
Scope.propTypes = {
  rows: PropTypes.array,
  filters: PropTypes.array,
  onApply: PropTypes.func,
};

describe("a thumbs annotation's chip", () => {
  it("names the value as its picker does, not the stored value", () => {
    const helpful = {
      column_id: "label-helpful",
      display_name: "Helpful",
      filter_config: {
        filter_type: "text",
        filter_op: "in",
        filter_value: ["thumbs_up"],
        col_type: "ANNOTATION",
      },
    };
    const row = {
      field: "label-helpful",
      fieldName: "Helpful",
      operator: "in",
      value: ["thumbs_up"],
    };
    render(<Scope rows={[row]} filters={[helpful]} />);
    const chips = screen.getByTestId("topics-filter-chips");
    expect(chips).toHaveTextContent("Thumbs Up");
    expect(chips).not.toHaveTextContent("thumbs_up");
    expect(annotationValueLabels([helpful])).toEqual({
      "label-helpful": { thumbs_up: "Thumbs Up", thumbs_down: "Thumbs Down" },
    });
    expect(annotationValueLabels(FILTERS)).toEqual({});
  });
});

describe("the Filter pill", () => {
  it("shows a red dot while filters apply, and no count text", () => {
    render(<Scope />);
    const pill = screen.getByRole("button", { name: "Filter · 2 applied" });
    expect(pill).toHaveTextContent(/^Filter$/);
    expect(within(pill).getByTestId("filter-dot")).toBeInTheDocument();
  });

  it("has no dot with no filters", () => {
    render(<Scope rows={[]} filters={[]} />);
    expect(screen.getByRole("button", { name: "Filter" })).toBeVisible();
    expect(screen.queryByTestId("filter-dot")).toBeNull();
  });

  it("opens the panel with the hub's Ask AI example in the project's words", async () => {
    render(<Scope units={{ one: "run", many: "runs" }} />);
    fireEvent.click(screen.getByRole("button", { name: "Filter · 2 applied" }));
    expect(await screen.findByTestId("filter-panel")).toBeInTheDocument();
    expect(panel.props.aiPlaceholder).toBe(
      "Ask AI — e.g. 'show runs with errors'",
    );
    expect(panel.props.modeMemoryKey).toBe("insights-hub");
    expect(panel.props.valueListWords).toBe(true);
    // The hub's property picker, as the design draws it.
    expect(panel.props.designedPicker).toBe(true);
    expect(
      screen.getByRole("button", { name: "Filter · 2 applied" }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  it("keeps the panel mounted when it closes, so a pending edit is applied", async () => {
    render(<Scope />);
    fireEvent.click(screen.getByRole("button", { name: "Filter · 2 applied" }));
    expect(await screen.findByTestId("filter-panel")).toBeInTheDocument();
    expect(panel.props.open).toBe(true);
    // Esc or a click away: the panel is told it closed (and flushes its
    // pending edit) instead of being unmounted with the edit in it.
    act(() => panel.props.onClose());
    expect(screen.getByTestId("filter-panel")).toBeInTheDocument();
    expect(panel.props.open).toBe(false);
    expect(
      screen.getByRole("button", { name: "Filter · 2 applied" }),
    ).toHaveAttribute("aria-expanded", "false");
  });

  it("gives a voice project its calls' fields", () => {
    expect(hubFilterConfig("traces", true)).toMatchObject({
      tab: "voiceCalls",
      propertyNamespace: "voice_calls",
      isSimulator: true,
    });
    expect(hubFilterConfig("sessions").tab).toBeUndefined();
    expect(hubAiPlaceholder()).toBe(
      "Ask AI — e.g. 'show sessions with errors'",
    );
  });
});

describe("the applied-filter chips", () => {
  it("removes one filter with its ×", () => {
    const onApply = vi.fn();
    render(<Scope onApply={onApply} />);
    const chips = screen.getByTestId("topics-filter-chips");
    const value = within(chips).getByText("gpt-5.1-mini");
    const chip = value.closest(".MuiChip-root");
    fireEvent.click(chip.querySelector(".MuiChip-deleteIcon"));
    expect(onApply).toHaveBeenCalledWith([ROWS[1]]);
  });

  it("clears every filter", () => {
    const onApply = vi.fn();
    render(<Scope onApply={onApply} />);
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(onApply).toHaveBeenCalledWith([]);
  });

  it("opens the panel from a chip and from +", async () => {
    render(<Scope />);
    fireEvent.click(screen.getByText("gpt-5.1-mini"));
    expect(await screen.findByTestId("filter-panel")).toBeInTheDocument();
    expect(panel.props.anchorEl).toBeInstanceOf(HTMLElement);
    expect(panel.props.anchorEl.closest(".MuiChip-root")).not.toBeNull();
    act(() => panel.props.onClose());
    fireEvent.click(screen.getByRole("button", { name: "Add filter" }));
    expect(await screen.findByTestId("filter-panel")).toBeInTheDocument();
    expect(panel.props.anchorEl).toHaveAttribute("aria-label", "Add filter");
  });

  it("offers no Save in the hub", () => {
    render(<Scope />);
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });
});

describe("no matching sessions", () => {
  it("names the state, with the filters in words on its title", () => {
    const onEdit = vi.fn();
    const onClear = vi.fn();
    render(
      <NoMatches
        many="calls"
        note="Model is gpt-5.1-mini"
        onEdit={onEdit}
        onClear={onClear}
      />,
    );
    expect(screen.getByText("No matching calls")).toHaveAttribute(
      "title",
      "Model is gpt-5.1-mini",
    );
    fireEvent.click(screen.getByRole("button", { name: "Edit filters" }));
    expect(onEdit).toHaveBeenCalledWith(expect.any(HTMLElement));
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(onClear).toHaveBeenCalled();
  });
});
