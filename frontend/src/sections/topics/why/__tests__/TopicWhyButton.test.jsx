import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import TopicWhyButton from "../TopicWhyButton";
import { startExplanation } from "../whyList";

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

// Where Start analysis leads: what the Why page is handed.
function Landed() {
  const { state } = useLocation();
  return (
    <div data-testid="landed">
      {JSON.stringify({
        scopeId: state?.scopeId,
        filterWords: state?.filterWords,
      })}
    </div>
  );
}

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
    // The window is named as the button that opens it.
    expect(
      screen.getByRole("dialog", { name: "Explain this change" }),
    ).toBeVisible();
  });

  it("hands the explanation its filters in words, which the server never returns", async () => {
    vi.mocked(startExplanation).mockResolvedValue({ id: "e9" });
    const status = {
      column_id: "status",
      display_name: "Status",
      filter_config: {
        col_type: "SYSTEM_METRIC",
        filter_type: "text",
        filter_op: "equals",
        filter_value: "ERROR",
      },
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/topic"]}>
            <Routes>
              <Route
                path="/topic"
                element={
                  <TopicWhyButton
                    projectId="p1"
                    topicId="refund"
                    lens="want"
                    measure="resolution_rate"
                    start="2026-01-01T00:00:00Z"
                    end="2026-01-15T00:00:00Z"
                    name="Refunds"
                    filters={[status]}
                  />
                }
              />
              <Route path="*" element={<Landed />} />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Explain this change" }),
    );
    // What it reads, by the names the topic's page gives them.
    expect(
      screen.getByText(
        "Resolution rate · this topic's sessions · 1 active filter",
      ),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Start analysis" }));
    const landed = await screen.findByTestId("landed");
    const body = vi.mocked(startExplanation).mock.calls[0][0];
    expect(body.topic_filters).toEqual([status]);
    expect(JSON.parse(landed.textContent)).toEqual({
      scopeId: "e9",
      filterWords: ["Status is ERROR"],
    });
  });
});
