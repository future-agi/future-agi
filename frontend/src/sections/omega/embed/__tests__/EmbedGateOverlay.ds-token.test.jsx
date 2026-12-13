import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

import { dsPalette } from "src/theme/ds-tokens";
import EmbedGateOverlay from "../EmbedGateOverlay";
import { EMBED_STATUS } from "../use-embed-session";

afterEach(cleanup);

function renderInMode(mode) {
  const theme = createTheme({ palette: dsPalette(mode) });
  return render(
    <ThemeProvider theme={theme}>
      <EmbedGateOverlay
        status={EMBED_STATUS.refused}
        label="Omega Console"
        copy={{
          refused: {
            title: "Omega Console needs to reconnect",
            body: "Your Omega Console session didn't start. Reconnect to try again.",
          },
        }}
        onRetry={vi.fn()}
      />
    </ThemeProvider>,
  );
}

describe("W21-CON-013: EmbedGateOverlay Reconnect button uses DS inverse token in Light and Dark modes", () => {
  it("renders Light-mode Reconnect button with monochrome DS inverse surface (never purple rgb(120, 87, 252))", () => {
    renderInMode("light");
    const button = screen.getByRole("button", { name: "Reconnect" });
    const style = window.getComputedStyle(button);
    expect(style.backgroundColor).toBe("rgb(24, 24, 27)");
    expect(style.backgroundColor).not.toBe("rgb(120, 87, 252)");
    expect(style.color).toBe("rgb(255, 255, 255)");
  });

  it("renders Dark-mode Reconnect button with light DS inverse surface and dark text", () => {
    renderInMode("dark");
    const button = screen.getByRole("button", { name: "Reconnect" });
    const style = window.getComputedStyle(button);
    expect(style.backgroundColor).toBe("rgb(250, 250, 250)");
    expect(style.color).toBe("rgb(10, 10, 11)");
  });
});
