import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import AnyAgentFrameworkPanel from "../new/AnyAgentFrameworkPanel";

const paste = (value) =>
  fireEvent.change(screen.getByTestId("any-agent-detect-input"), {
    target: { value },
  });

const tiles = () =>
  screen.getAllByTestId(/^framework-tile-/).map((tile) => tile.dataset.testid);

describe("AnyAgentFrameworkPanel offers what the engine builds", () => {
  it("shows Omega, and LangGraph (JS/TS) once it is released", () => {
    const { rerender } = render(<AnyAgentFrameworkPanel />);
    expect(tiles()).toEqual(["framework-tile-omega"]);
    expect(screen.getByTestId("frameworks-not-yet")).toHaveTextContent(
      "LangGraph (JS/TS)",
    );
    paste('{"graphs":{"agent":"./src/graph.ts:graph"}}');
    expect(screen.getByTestId("any-agent-detect-evidence")).toHaveTextContent(
      "LangGraph (JS/TS) can't be deployed here yet.",
    );

    rerender(<AnyAgentFrameworkPanel langgraphReleased />);
    expect(tiles()).toEqual([
      "framework-tile-omega",
      "framework-tile-langgraph-js",
    ]);
    expect(screen.getByTestId("frameworks-not-yet")).not.toHaveTextContent(
      "LangGraph (JS/TS)",
    );
  });

  it("names the rest as not yet", () => {
    render(<AnyAgentFrameworkPanel langgraphReleased />);

    const notYet = screen.getByTestId("frameworks-not-yet");
    expect(notYet).toHaveTextContent(/^Not yet: /);
    for (const name of [
      "LangGraph (Python)",
      "CrewAI",
      "Mastra",
      "MCP Server",
      "Custom HTTP / Docker",
      "OpenAI Agents SDK",
    ]) {
      expect(notYet).toHaveTextContent(name);
    }
  });

  it.each([
    ['{"dependencies":{"@mastra/core":"1.0.0"}}', "Mastra"],
    ["crewai==0.100.0", "CrewAI"],
    ["FROM python:3.12 # Dockerfile", "Custom HTTP / Docker"],
    ['{"graphs":{"agent":"./agent.py:graph"}}', "LangGraph (Python)"],
  ])("says that %s does not deploy yet", (text, name) => {
    render(<AnyAgentFrameworkPanel />);
    paste(text);
    expect(screen.getByTestId("any-agent-detect-evidence")).toHaveTextContent(
      `${name} can't be deployed here yet.`,
    );
  });

  it.each([
    ['{"graphs":{"agent":"./src/graph.ts:graph"}}', "LangGraph (JS/TS)"],
    ["omega.studio.json", "Omega"],
  ])("says that %s deploys", (text, name) => {
    render(<AnyAgentFrameworkPanel langgraphReleased />);
    paste(text);
    expect(screen.getByTestId("any-agent-detect-evidence")).toHaveTextContent(
      `${name}: you can deploy this.`,
    );
  });
});
