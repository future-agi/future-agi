import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";

import AnyAgentFrameworkPanel from "../new/AnyAgentFrameworkPanel";

const VERIFIED_FRAMEWORK_IDS = [
  "omega",
  "langgraph-js",
  "crewai",
  "mastra",
  "mcp-server",
  "custom-http",
];

const PREVIEW_FRAMEWORK_IDS = [
  "langgraph-py",
  "openai-agents",
  "claude-agent-sdk",
  "pydantic-ai",
  "google-adk",
  "autogen-agentchat",
  "strands-agents",
];

describe("AnyAgentFrameworkPanel preview labels", () => {
  it("renders Preview badges on unverified frameworks and omits them on verified frameworks", () => {
    render(<AnyAgentFrameworkPanel />);

    const renderedTiles = screen.getAllByTestId(/^framework-tile-/);
    expect(renderedTiles).toHaveLength(
      VERIFIED_FRAMEWORK_IDS.length + PREVIEW_FRAMEWORK_IDS.length,
    );

    for (const id of VERIFIED_FRAMEWORK_IDS) {
      const tile = screen.getByTestId(`framework-tile-${id}`);
      expect(
        within(tile).queryByTestId(`framework-preview-badge-${id}`),
      ).toBeNull();
      expect(within(tile).queryByText("Preview")).toBeNull();
    }

    for (const id of PREVIEW_FRAMEWORK_IDS) {
      const tile = screen.getByTestId(`framework-tile-${id}`);
      const badge = within(tile).getByTestId(`framework-preview-badge-${id}`);
      expect(badge).toHaveTextContent("Preview");
    }
  });

  it("still allows selecting a preview-labeled framework tile", () => {
    const onSelectFramework = vi.fn();
    render(<AnyAgentFrameworkPanel onSelectFramework={onSelectFramework} />);

    fireEvent.click(screen.getByTestId("framework-tile-langgraph-py"));
    expect(onSelectFramework).toHaveBeenCalledWith("langgraph-py");
  });
});
