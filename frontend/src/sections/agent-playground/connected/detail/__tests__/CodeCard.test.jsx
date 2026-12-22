import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import CodeCard from "../code/CodeCard";

vi.mock("src/api/agents/agentDetail", () => ({
  useCodeTree: () => ({
    isLoading: false,
    isError: false,
    data: {
      subfolder: "",
      files: [{ path: "agent.py", size: 120, kind: "text" }],
    },
  }),
  useCodeChanges: () => ({ data: null }),
  useCodeFile: () => ({ data: null, isLoading: false, isError: false }),
}));

vi.mock("../code/FileTree", () => ({
  default: () => <div data-testid="file-tree" />,
}));

vi.mock("../code/FileViewer", () => ({
  default: () => <div data-testid="file-viewer" />,
}));

vi.mock("../code/FileDiff", () => ({
  default: () => <div data-testid="file-diff" />,
}));

describe("CodeCard", () => {
  it("labels the section as Agent code and explains it in one line", () => {
    render(
      <MemoryRouter>
        <CodeCard agentId="agent-1" versionId="ver-1" versionLabel="v1" />
      </MemoryRouter>,
    );

    expect(screen.getByText("Agent code · 1 file · v1")).toBeInTheDocument();
    expect(
      screen.getByText("The agent's own source files stored for this version."),
    ).toBeInTheDocument();
  });
});
