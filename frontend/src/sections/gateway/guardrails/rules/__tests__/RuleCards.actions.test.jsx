import React from "react";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderPage } from "../../__tests__/helpers";
import RuleCards from "../RuleCards";

describe("Guardrail rule cards: thresholds", () => {
  const card = (threshold) => ({
    id: "toxicity",
    ruleName: "toxicity",
    label: "Toxicity",
    kind: "custom",
    stage: "request",
    action: "block",
    threshold,
    triggers: 0,
    blocked: 0,
  });

  it("leaves a zero threshold off the card", () => {
    renderPage(<RuleCards onOpen={() => {}} rows={[card(0)]} />);
    expect(screen.queryByText(/Threshold/)).toBeNull();
    expect(screen.getByText("Action Block")).toBeInTheDocument();
  });

  it("prints a set threshold plainly", () => {
    renderPage(<RuleCards onOpen={() => {}} rows={[card(0.7)]} />);
    expect(
      screen.getByText("Action Block · Threshold 0.70"),
    ).toBeInTheDocument();
  });
});
