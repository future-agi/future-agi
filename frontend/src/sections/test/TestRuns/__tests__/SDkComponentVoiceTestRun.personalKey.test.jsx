import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import SimulationSnippet from "../SDkComponentVoiceTestRun";

vi.mock("src/sections/keys/view/PersonalKeySnippet", () => ({
  default: ({ children }) => (
    <div data-testid="personal-key-snippet">{children}</div>
  ),
  PersonalKeyControl: () => <div data-testid="personal-key-control" />,
}));

vi.mock("src/sections/project/NewProject/InstructionCodeCopy", () => ({
  default: ({ text }) => <pre data-testid="code-copy">{text}</pre>,
}));

vi.mock("src/sections/project/NewProject/InstructionTitle", () => ({
  default: ({ title }) => <h3>{title}</h3>,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn().mockResolvedValue({
      data: {
        result: {
          installation_guide: "pip install futureagi",
          run_test_id: "run-123",
          sdk_code: "client.run()",
        },
      },
    }),
  },
  endpoints: {
    runTests: {
      getVoiceSDKCode: (id) => `/simulate/run-tests/${id}/sdk-code/`,
    },
  },
}));

describe("SDkComponentVoiceTestRun", () => {
  it("wraps the snippet in PersonalKeySnippet and renders PersonalKeyControl", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/tests/run-123"]}>
          <Routes>
            <Route
              path="/tests/:testId"
              element={<SimulationSnippet agentType="chat" />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(screen.getByTestId("personal-key-snippet")).toBeInTheDocument();
    expect(
      await screen.findByTestId("personal-key-control"),
    ).toBeInTheDocument();
  });
});
