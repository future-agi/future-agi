import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";

const mockAvailability = vi.fn();
vi.mock("src/api/agents/agentConnect", () => ({
  useConnectAvailability: () => mockAvailability(),
}));
vi.mock("src/sections/agent-playground/connect/GitHubConnectFlow", () => ({
  default: () => <div data-testid="github-flow" />,
}));
vi.mock("src/sections/agent-playground/connect/UploadConnectFlow", () => ({
  default: () => <div data-testid="upload-flow" />,
}));
vi.mock("src/sections/agent-playground/connect/PlatformConnectFlow", () => ({
  default: ({ platform, modality }) => (
    <div
      data-testid="platform-flow"
      data-platform={platform}
      data-modality={modality}
    />
  ),
}));

import ReadyAgentConnectSidebar from "../ReadyAgentConnectSidebar";

const theme = createTheme();

describe("ReadyAgentConnectSidebar (OME-1981)", () => {
  beforeEach(() => {
    mockAvailability.mockReset();
  });

  it("names HARNESS_AGENT_READING_ENABLED=true + INSTALLATION.md when code reading is disabled and does not offer Chat endpoint yet", () => {
    mockAvailability.mockReturnValue({
      data: { readingEnabled: false },
      isPending: false,
      isError: false,
    });

    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/simulate?connectReady=new"]}>
          <ReadyAgentConnectSidebar
            worldId="world-1"
            modality="text"
            onConnected={vi.fn()}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

    expect(
      screen.getByText(/HARNESS_AGENT_READING_ENABLED=true/),
    ).toBeInTheDocument();
    expect(screen.getByText(/INSTALLATION\.md/)).toBeInTheDocument();
    expect(screen.queryByText(/Chat endpoint/)).not.toBeInTheDocument();
    expect(screen.getByText("Retell AI")).toBeInTheDocument();
  });

  it("does not offer Chat endpoint for voice modality", () => {
    mockAvailability.mockReturnValue({
      data: { readingEnabled: false },
      isPending: false,
      isError: false,
    });

    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/simulate?connectReady=new"]}>
          <ReadyAgentConnectSidebar
            worldId="world-1"
            modality="voice"
            onConnected={vi.fn()}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

    expect(screen.queryByText("Chat endpoint")).not.toBeInTheDocument();
    expect(screen.getByText("Vapi")).toBeInTheDocument();
  });
});
