import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CallLogsCellRenderer from "../CallLogsCellRenderer";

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
  it("unit: marks a call whose root input is only the stored preview", () => {
    renderCallDetails({ content_unavailable: ["input"] });
    expect(screen.getByTestId("content-unavailable-chip")).toHaveAttribute(
      "aria-label",
      "Full content unavailable — preview shown",
    );
    expect(screen.getByText("11/30/2026", { exact: false })).toBeVisible();
  });

  it("unit: shows no marker for a call with its full content", () => {
    renderCallDetails({});
    expect(
      screen.queryByTestId("content-unavailable-chip"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("11/30/2026", { exact: false })).toBeVisible();
  });

  it("unit: ignores sides it does not know", () => {
    renderCallDetails({ content_unavailable: ["metadata"] });
    expect(
      screen.queryByTestId("content-unavailable-chip"),
    ).not.toBeInTheDocument();
  });
});
