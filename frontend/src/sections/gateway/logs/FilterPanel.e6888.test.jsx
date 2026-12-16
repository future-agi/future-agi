import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import FilterPanel from "./FilterPanel";

// A flag the gateway does not run (no response cache, no guardrail check)
// shows disabled and says it is off, instead of being hidden.

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => ["claude-3-opus", "gpt-4o"],
}));

vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: [], tags: [] } }),
}));

const renderPanel = (props = {}) =>
  render(
    <FilterPanel
      open
      onClose={vi.fn()}
      filters={{}}
      onApply={vi.fn()}
      managedOffered={false}
      {...props}
    />,
  );

// A flag the gateway does not run shows as off, disabled, not hidden.
describe("FilterPanel flags the gateway does not run (E688-8)", () => {
  it("shows Cache hit as disabled with cache off", () => {
    renderPanel({ hideCacheHits: true });
    expect(screen.getByLabelText("Cache hit")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByText(/cache off/i)).toBeInTheDocument();
    expect(screen.getByLabelText("Guardrail triggered")).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("shows Guardrail triggered as disabled with guardrails off", () => {
    renderPanel({ hideGuardrails: true });
    expect(screen.getByLabelText("Guardrail triggered")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByText(/guardrails off/i)).toBeInTheDocument();
  });

  it("keeps an applied value editable while the feature is off", () => {
    renderPanel({ hideCacheHits: true, filters: { cacheHit: "true" } });
    expect(screen.getByLabelText("Cache hit")).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });
});
