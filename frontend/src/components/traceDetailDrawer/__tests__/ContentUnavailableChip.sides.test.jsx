import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ContentUnavailableChip from "../ContentUnavailableChip";
import {
  isSideUnavailable,
  knownUnavailableSides,
  unavailableSideForKey,
} from "../contentUnavailable";

const CHIP = "content-unavailable-chip";
const LABEL = "Full content unavailable — preview shown";

describe("ContentUnavailableChip sides and compact variant", () => {
  it("unit: marks a session's first or last message", () => {
    render(
      <ContentUnavailableChip sides={["first_message"]} subject="session" />,
    );
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(screen.getByText(LABEL)).toBeInTheDocument();
  });

  it("unit: compact renders only a labelled icon", () => {
    render(<ContentUnavailableChip sides={["output"]} compact />);
    expect(screen.getByTestId(CHIP)).toHaveAttribute("aria-label", LABEL);
    expect(screen.queryByText(LABEL)).toBeNull();
  });

  it("unit: compact renders nothing when every side is available", () => {
    const { container } = render(<ContentUnavailableChip sides={[]} compact />);
    expect(container).toBeEmptyDOMElement();
  });

  it("unit: helpers keep only known sides", () => {
    const sides = ["input", "metadata", "last_message"];
    expect(knownUnavailableSides(sides)).toEqual(["input", "last_message"]);
    expect(knownUnavailableSides(undefined)).toEqual([]);

    const session = { content_unavailable: ["first_message"] };
    expect(isSideUnavailable(session, "first_message")).toBe(true);
    expect(isSideUnavailable(session, "last_message")).toBe(false);
    expect(isSideUnavailable({}, "input")).toBe(false);
    expect(isSideUnavailable(null, "input")).toBe(false);
  });

  it("unit: maps a dotted key to the unavailable side it reads", () => {
    expect(unavailableSideForKey(["input"], "input.value")).toBe("input");
    expect(unavailableSideForKey(["input"], "input.mime_type")).toBeNull();
    expect(unavailableSideForKey(["input"], "output")).toBeNull();
  });
});
