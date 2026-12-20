import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import MetricStrip from "./MetricStrip";

vi.mock("src/components/tooltip/isTruncated", () => ({
  isTruncated: (el) => el.textContent.length > 20,
}));

describe("MetricStrip", () => {
  it("shows a cut-off value in full on hover, and leaves short ones alone", async () => {
    const name =
      "v5 · Add 8 skip-the-draft scenarios (cooperative and skeptical)";
    render(
      <MetricStrip
        wrap
        items={[
          { key: "scenarios", label: "Scenarios", value: name },
          { key: "evals", label: "Evaluations", value: "4" },
        ]}
      />,
    );

    fireEvent.mouseEnter(screen.getByText("4"));
    expect(screen.queryByRole("tooltip")).toBeNull();

    fireEvent.mouseEnter(screen.getByText(name));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(name);
  });
});
