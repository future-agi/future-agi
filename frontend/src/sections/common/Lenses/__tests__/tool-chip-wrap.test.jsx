import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ToolChip } from "../TranscriptDiff";

describe("ToolChip lane wrapping", () => {
  it("keeps the hover trigger shrinkable inside its lane", () => {
    render(
      <ToolChip
        tool={{
          name: "confirm_invoice",
          status: "ok",
          args: { invoice_id: "DEMO-001" },
          result: true,
        }}
      />,
    );

    expect(screen.getByRole("button")).toHaveStyle(
      "display: inline-flex; max-width: 100%; min-width: 0;",
    );
  });
});
