import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ModelOverview, { OrgServedOverview } from "../ModelOverview";

const theme = createTheme({ palette: palette("light"), typography });

const sampleRow = {
  id: "openai/gpt-4o-mini",
  name: "GPT-4o Mini",
  vendorName: "OpenAI",
  capabilities: ["tools"],
  ownRoutes: [],
  model: {
    description: "Fast multimodal model.",
    context_length: 128000,
    input_per_mtok: 0.15,
    output_per_mtok: 0.6,
  },
};

function renderWithProviders(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ThemeProvider theme={theme}>{ui}</ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ModelOverview playground CTA copy", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders Try in playground in sentence case without arrows or emoji", () => {
    const onTry = vi.fn();
    renderWithProviders(
      <ModelOverview row={sampleRow} onTryInPlayground={onTry} />,
    );

    const cta = screen.getByTestId("overview-try-playground-cta");
    expect(cta).toHaveTextContent(/^Try in playground$/);
    expect(cta.textContent).not.toMatch(/[→←]/u);

    fireEvent.click(cta);
    expect(onTry).toHaveBeenCalledTimes(1);
  });

  it("uses the same sentence-case CTA in OrgServedOverview", () => {
    const onTry = vi.fn();
    renderWithProviders(
      <OrgServedOverview row={sampleRow} onTryInPlayground={onTry} />,
    );

    const cta = screen.getByTestId("overview-try-playground-cta");
    expect(cta).toHaveTextContent(/^Try in playground$/);
    expect(cta.textContent).not.toMatch(/[→←]/u);
  });
});
