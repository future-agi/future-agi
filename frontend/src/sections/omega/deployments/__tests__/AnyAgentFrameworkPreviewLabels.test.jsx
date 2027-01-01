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

const refusal = () => screen.queryByTestId("any-agent-detect-evidence");
const info = () => screen.getByTestId("any-agent-detect-needs-info");
const NEEDED =
  "A project deploys when it has omega.studio.json, omega.workflow.json or omega.agent.json at its top level.";

describe("AnyAgentFrameworkPanel offers what the engine builds", () => {
  it("shows Omega, and LangGraph (JS/TS) once it is released", () => {
    const { container, rerender } = render(<AnyAgentFrameworkPanel />);
    expect(tiles()).toEqual(["framework-tile-omega"]);
    // A part that is not released is not mentioned, and not denied either.
    paste('{"graphs":{"agent":"./src/graph.ts:graph"}}');
    expect(info()).toHaveTextContent(NEEDED);
    expect(container).not.toHaveTextContent(/LangGraph|langgraph\.json/);

    rerender(<AnyAgentFrameworkPanel langgraphReleased />);
    expect(tiles()).toEqual([
      "framework-tile-omega",
      "framework-tile-langgraph-js",
    ]);
    expect(refusal()).toHaveTextContent(
      /^This is a LangGraph \(JS\/TS\) project file\. To deploy the project, choose its folder or a \.tar\.gz of it\.$/,
    );
  });

  it("names no project that it cannot deploy", () => {
    const { container } = render(<AnyAgentFrameworkPanel langgraphReleased />);
    expect(container).not.toHaveTextContent(
      /not yet|Python|CrewAI|Mastra|AutoGen|MCP|Docker|Agents? SDK/i,
    );
  });

  it("refuses only a project file that settles it, as a plain fact", () => {
    const python = '{"graphs":{"agent":"./agent.py:graph"}}';
    const { rerender } = render(<AnyAgentFrameworkPanel />);
    paste(python);
    expect(refusal()).toHaveTextContent(
      /^This server builds Omega projects only\.$/,
    );
    rerender(<AnyAgentFrameworkPanel langgraphReleased />);
    expect(refusal()).toHaveTextContent(
      "LangGraph (Python): this server builds JavaScript and TypeScript graphs only.",
    );
  });

  it.each([
    [
      "a package.json that depends on another SDK",
      '{"name":"shop","dependencies":{"@omega/core":"1.9.0","@modelcontextprotocol/sdk":"1.12.1"}}',
    ],
    [
      "a script with a well-known word in its name",
      '{"name":"shop","scripts":{"autogenerate":"node gen.js"}}',
    ],
    ["a requirements file", "crewai==0.100.0"],
    ["any other JSON", '{"entries":[]}'],
  ])("does not refuse %s, and says what decides", (_what, text) => {
    render(<AnyAgentFrameworkPanel />);
    paste(text);
    expect(refusal()).toBeNull();
    expect(info()).toHaveTextContent(NEEDED);
  });

  it("says that a Dockerfile is not used", () => {
    render(<AnyAgentFrameworkPanel langgraphReleased />);
    paste(
      "# syntax=docker/dockerfile:1\nARG V=22\nFROM node:22-slim\nCOPY . .",
    );
    expect(info()).toHaveTextContent(
      "A Dockerfile is not used here. A project deploys when it has omega.studio.json, omega.workflow.json, omega.agent.json or langgraph.json at its top level.",
    );
  });

  it.each([
    [
      "the contents of omega.studio.json",
      '{"name":"shop","entries":[{"id":"greet","module":"./greet.ts"}]}',
    ],
    ["the name of a project file", "omega.agent.json"],
  ])("knows %s", (_what, text) => {
    render(<AnyAgentFrameworkPanel />);
    paste(text);
    expect(refusal()).toHaveTextContent(
      /^This is an Omega project file\. To deploy the project, choose its folder or a \.tar\.gz of it\.$/,
    );
  });
});
