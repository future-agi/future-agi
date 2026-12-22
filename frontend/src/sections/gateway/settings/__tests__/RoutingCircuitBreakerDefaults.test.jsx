import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import RoutingConfigTab from "../RoutingConfigTab";

const theme = createTheme();

describe("RoutingConfigTab circuit breaker defaults", () => {
  it("uses the canonical success_threshold default of 2 matching FallbacksSection", () => {
    render(
      <ThemeProvider theme={theme}>
        <RoutingConfigTab
          config={{ circuit_breaker: { enabled: true } }}
          onChange={vi.fn()}
          onSave={vi.fn()}
        />
      </ThemeProvider>,
    );

    const successField = screen.getByLabelText(/success threshold/i);
    expect(successField.value).toBe("2");
  });
});
