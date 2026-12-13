import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import RuleCards from "../RuleCards";

describe("Rule cards (g24d words)", () => {
  it("prints the rule's display name and never its catalog id", () => {
    render(
      <RuleCards
        onOpen={() => {}}
        rows={[
          {
            id: "pii-detection",
            ruleName: "pii-detection",
            label: "PII detection",
            kind: "pii",
            stage: "pre",
            action: "block",
            threshold: 0.8,
            triggers: 3,
            blocked: 1,
          },
        ]}
      />,
    );
    expect(screen.getByText("PII detection")).toBeInTheDocument();
    expect(screen.queryByText("pii-detection")).toBeNull();
  });
});
