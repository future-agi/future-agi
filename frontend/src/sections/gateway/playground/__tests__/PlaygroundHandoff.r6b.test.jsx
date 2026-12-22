import { HelmetProvider } from "react-helmet-async";
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import PlaygroundHandoff from "../PlaygroundHandoff";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

describe("Playground handoff when the Prompts lookup fails", () => {
  it("offers Try lookup again and never says Retry", async () => {
    api.get.mockRejectedValue(new Error("Lookup unavailable"));
    render(
      <HelmetProvider>
        <QueryClientProvider client={new QueryClient()}>
          <ThemeProvider
            theme={createTheme({ palette: palette("light"), typography })}
          >
            <MemoryRouter
              initialEntries={[
                "/dashboard/gateway/playground?model=gpt-4o&prompt=Hi",
              ]}
            >
              <Routes>
                <Route
                  path="/dashboard/gateway/playground"
                  element={<PlaygroundHandoff />}
                />
              </Routes>
            </MemoryRouter>
          </ThemeProvider>
        </QueryClientProvider>
      </HelmetProvider>,
    );
    await screen.findByText("Could not look up the Prompts model");
    expect(
      screen.getByRole("button", { name: "Try lookup again" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\bretry/i)).toBeNull();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
  });
});
