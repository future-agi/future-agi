import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AnnotatorPerformace from "../AnnotatorPerformace";

describe("AnnotatorPerformace", () => {
  it("renders unknown when avgTime is NaN, null, or undefined and mins when finite", () => {
    render(
      <AnnotatorPerformace
        annotatorList={[
          { name: "Alice Rivera", annotations: 12, avgTime: Number.NaN },
          { name: "Bob Chen", annotations: 5, avgTime: null },
          { name: "Carol Patel", annotations: 8, avgTime: 1.75 },
        ]}
      />,
    );

    expect(screen.getAllByText("unknown")).toHaveLength(2);
    expect(screen.getByText("1.75 mins")).toBeInTheDocument();
    expect(screen.queryByText("0 mins")).not.toBeInTheDocument();
    expect(screen.queryByText(/NaN/)).not.toBeInTheDocument();
  });
});
