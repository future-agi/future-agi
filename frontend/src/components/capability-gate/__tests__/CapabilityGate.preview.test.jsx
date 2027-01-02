import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";

// Topics is granted by Insights: without it, the Topics tab shows the
// Topics upgrade card, not the Insights one.
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: () =>
        Promise.resolve({
          data: { features: { insights: { allowed: false } } },
        }),
    },
  };
});

import CapabilityGate from "../CapabilityGate";

function renderGate() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter>
          <CapabilityGate feature="insights" preview="topics">
            <div>topics page</div>
          </CapabilityGate>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("the Topics upgrade card", () => {
  it("shows Topics' own card when the Insights entitlement is missing", async () => {
    renderGate();
    expect(await screen.findByText("Upgrade to use Topics")).toBeVisible();
    expect(screen.queryByText("topics page")).toBeNull();
    expect(screen.queryByText("Upgrade to use Insights")).toBeNull();
  });
});
