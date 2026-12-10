import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CallLogsCellRenderer from "../CallLogsCellRenderer";

const CHIP = "content-unavailable-chip";
const LABEL = "Full content unavailable";
const DATE_TEXT = "11/30/2026";

// The voice list emits `content_unavailable` for an items_v1 root whose
// promoted input/output attribute could not be rebuilt (the attribute is
// absent from the row). The first column marks that call.
const renderCallDetails = (row) =>
  render(
    <CallLogsCellRenderer
      value=""
      column={{ colId: "call_summary" }}
      data={{ created_at: "2026-11-30T12:00:00Z", ...row }}
    />,
  );

describe("CallLogsCellRenderer content_unavailable marker", () => {
  it("unit: marks a call whose root input could not be loaded", () => {
    renderCallDetails({ content_unavailable: ["input"] });
    expect(screen.getByTestId(CHIP)).toHaveAttribute("aria-label", LABEL);
    expect(screen.getByText(DATE_TEXT, { exact: false })).toBeVisible();
  });

  it("unit: shows no marker for a call with its full content", () => {
    const { container } = renderCallDetails({});
    expect(screen.queryByTestId(CHIP)).not.toBeInTheDocument();
    expect(screen.getByText(DATE_TEXT, { exact: false })).toBeVisible();
    expect(
      screen.getByText(DATE_TEXT, { exact: false }).parentElement,
    ).toBe(container.firstChild);
  });

  it("unit: ignores sides it does not know", () => {
    const { container } = renderCallDetails({
      content_unavailable: ["metadata"],
    });
    expect(screen.queryByTestId(CHIP)).not.toBeInTheDocument();
    expect(screen.getByText(DATE_TEXT, { exact: false })).toBeVisible();
    expect(
      screen.getByText(DATE_TEXT, { exact: false }).parentElement,
    ).toBe(container.firstChild);
  });

  it("unit: marks a call with both sides unavailable once", () => {
    renderCallDetails({ content_unavailable: ["input", "output"] });
    expect(screen.getAllByTestId(CHIP)).toHaveLength(1);
  });

  it("unit: shows no marker outside the first column", () => {
    render(
      <CallLogsCellRenderer
        value={90}
        column={{ colId: "duration_seconds" }}
        data={{
          created_at: "2026-11-30T12:00:00Z",
          content_unavailable: ["input", "output"],
        }}
      />,
    );
    expect(screen.queryByTestId(CHIP)).not.toBeInTheDocument();
    expect(screen.getByText("1:30")).toBeInTheDocument();
  });
});
