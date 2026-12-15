import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";
import RequestDetailDrawer from "./RequestDetailDrawer";

// Controls ruling A3/A4: page-level buttons are 32px high with a 6px radius
// (compact 28px is for dense table cells only).

vi.mock("./hooks/useRequestDetail", () => ({
  default: () => ({
    data: {
      result: {
        id: "log-1",
        request_id: "req-1",
        model: "gpt-4o-mini",
        provider: "openai",
        status_code: 200,
        started_at: new Date(2026, 10, 24, 6, 41, 12).toISOString(),
        metadata: {},
        attempts: [],
        billing: {},
        agent: {},
        routing: {},
      },
    },
    isLoading: false,
    error: null,
    refetch: () => {},
  }),
}));
vi.mock("../guardrails/FeedbackWidget", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const theme = createTheme({
  palette: palette("light"),
  typography,
  customShadows: customShadows("light"),
  shape: dsShape,
});
theme.components = componentsOverrides(theme);

const px = (name) => {
  const style = getComputedStyle(screen.getByRole("button", { name }));
  return [style.height, style.borderRadius];
};

describe("Request drawer buttons are 32px, radius 6 (G2b)", () => {
  it("Copy request link, Previous and Next", () => {
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <RequestDetailDrawer
            open
            logId="log-1"
            onClose={vi.fn()}
            onNavigate={vi.fn()}
            navigation={{
              ready: true,
              previousId: "a",
              nextId: "b",
              position: 2,
              count: 3,
            }}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    for (const name of [
      "Copy request link",
      "Previous request",
      "Next request",
    ]) {
      const [height, radius] = px(name);
      expect([name, height]).toEqual([name, "32px"]);
      expect([name, radius]).toEqual([name, "6px"]);
    }
  });
});
