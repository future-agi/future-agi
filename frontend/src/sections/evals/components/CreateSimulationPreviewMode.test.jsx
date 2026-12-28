import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CreateSimulationPreviewMode from "./CreateSimulationPreviewMode";

vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("CreateSimulationPreviewMode variable mapping", () => {
  it("keeps a cleared variable empty when the preview data changes", () => {
    const ready = vi.fn();
    const ui = (agentName) => (
      <CreateSimulationPreviewMode
        variables={["agent.name"]}
        onReadyChange={ready}
        previewData={{ agent_definition: { agent_name: agentName } }}
      />
    );
    const { rerender } = render(ui("Support bot"));
    const input = screen.getByPlaceholderText("Search field...");
    expect(input).toHaveValue("agent.name");
    expect(ready).toHaveBeenLastCalledWith(true, {
      "agent.name": "agent.name",
    });

    fireEvent.change(input, { target: { value: "" } });
    rerender(ui("Billing bot"));

    expect(screen.getByText('"Billing bot"')).toBeInTheDocument();
    expect(input).toHaveValue("");
    expect(ready).toHaveBeenLastCalledWith(false, { "agent.name": "" });
  });
});
