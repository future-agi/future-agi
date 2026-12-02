import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ContentUnavailableChip from "../ContentUnavailableChip";
import {
  isSideUnavailable,
  knownUnavailableSides,
} from "../contentUnavailable";

describe("ContentUnavailableChip sides and compact variant", () => {
  it("unit: marks a session's first or last message", () => {
    render(<ContentUnavailableChip sides={["first_message"]} subject="session" />);
    expect(screen.getByTestId("content-unavailable-chip")).toBeInTheDocument();
    expect(
      screen.getByText("Full content unavailable — preview shown"),
    ).toBeInTheDocument();
  });

  it("unit: compact renders only a labelled icon", () => {
    render(<ContentUnavailableChip sides={["output"]} compact />);
    const marker = screen.getByTestId("content-unavailable-chip");
    expect(marker).toHaveAttribute(
      "aria-label",
      "Full content unavailable — preview shown",
    );
    expect(
      screen.queryByText("Full content unavailable — preview shown"),
    ).toBeNull();
  });

  it("unit: compact renders nothing when every side is available", () => {
    const { container } = render(<ContentUnavailableChip sides={[]} compact />);
    expect(container).toBeEmptyDOMElement();
  });

  it("unit: helpers keep only known sides", () => {
    expect(knownUnavailableSides(["input", "metadata", "last_message"])).toEqual(
      ["input", "last_message"],
    );
    expect(knownUnavailableSides(undefined)).toEqual([]);
    expect(
      isSideUnavailable({ content_unavailable: ["first_message"] }, "first_message"),
    ).toBe(true);
    expect(
      isSideUnavailable({ content_unavailable: ["first_message"] }, "last_message"),
    ).toBe(false);
    expect(isSideUnavailable({}, "input")).toBe(false);
    expect(isSideUnavailable(null, "input")).toBe(false);
  });
});
