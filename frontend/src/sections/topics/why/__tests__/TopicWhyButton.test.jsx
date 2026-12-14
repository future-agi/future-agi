import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import TopicWhyButton from "../TopicWhyButton";

vi.mock("../whyList", () => ({
  startExplanation: vi.fn(),
  useWhyInTopics: () => ({ on: true }),
  whyListKeys: { list: (id) => ["why", id] },
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => true,
}));

const theme = createTheme({ palette: palette("light") });

describe("Topic explain button", () => {
  it("offers to explain this change, and asks before it starts", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <TopicWhyButton
              projectId="p1"
              topicId="refund"
              lens="want"
              measure="resolution_rate"
              start="2026-01-01T00:00:00Z"
              end="2026-01-15T00:00:00Z"
              name="Refunds"
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Explain this change" }),
    );
    expect(screen.getByRole("dialog")).toHaveTextContent("Explain this topic");
  });
});
