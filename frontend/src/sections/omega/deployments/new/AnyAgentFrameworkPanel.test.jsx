import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import AnyAgentFrameworkPanel, { detectFromInput } from "./AnyAgentFrameworkPanel";

describe("AnyAgentFrameworkPanel detectFromInput", () => {
  it("returns explicit need-more-info state for bare GitHub URLs instead of guessing Python", () => {
    const result = detectFromInput(
      "https://github.com/langchain-ai/new-langgraphjs-project",
    );
    expect(result).toEqual({
      id: null,
      needsMoreInfo: true,
      evidence: expect.stringMatching(/need more info/i),
    });
  });

  it("returns explicit need-more-info state for empty langgraph graphs object", () => {
    const result = detectFromInput('{"graphs":{}}');
    expect(result).toEqual({
      id: null,
      needsMoreInfo: true,
      evidence: expect.stringMatching(/need more info/i),
    });
  });

  it("returns explicit need-more-info state for bare langgraph.json path without entries", () => {
    const result = detectFromInput(
      "https://github.com/langchain-ai/new-langgraphjs-project/blob/main/langgraph.json",
    );
    expect(result).toEqual({
      id: null,
      needsMoreInfo: true,
      evidence: expect.stringMatching(/need more info/i),
    });
  });

  it("returns explicit need-more-info state for mixed Python and JS/TS graph entries", () => {
    const result = detectFromInput(
      '{"graphs":{"py_agent":"./agent.py:graph","js_agent":"./src/agent.ts:graph"}}',
    );
    expect(result).toEqual({
      id: null,
      needsMoreInfo: true,
      evidence: expect.stringMatching(/mixed python and js\/ts/i),
    });
  });

  it("auto-detects pure Python and pure JS/TS langgraph.json manifests accurately", () => {
    expect(
      detectFromInput('{"graphs":{"agent":"./src/agent.py:graph"}}'),
    ).toEqual({
      id: "langgraph-py",
      evidence: "langgraph.json Python graph entry",
    });
    expect(
      detectFromInput('{"graphs":{"agent":"./src/agent.ts:graph"}}'),
    ).toEqual({
      id: "langgraph-js",
      evidence: "langgraph.json JS/TS graph entry",
    });
  });

  it("renders need-more-info banner without auto-selecting Python on ambiguous input", () => {
    render(<AnyAgentFrameworkPanel />);
    const input = screen.getByTestId("any-agent-detect-input");
    fireEvent.change(input, { target: { value: '{"graphs":{}}' } });

    expect(screen.getByTestId("any-agent-detect-needs-info")).toBeInTheDocument();
    expect(
      screen.getByText(/Need more info to auto-detect runtime/i),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("any-agent-detect-evidence")).toBeNull();
  });
});
