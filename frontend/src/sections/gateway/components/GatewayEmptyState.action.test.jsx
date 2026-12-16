import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import GatewayEmptyState from "./GatewayEmptyState";

const wrap = (ui) =>
  render(<ThemeProvider theme={createTheme()}>{ui}</ThemeProvider>);

describe("GatewayEmptyState action (ruling D2)", () => {
  it("offers one primary, filled action inside the tile", () => {
    wrap(
      <GatewayEmptyState
        icon="keys"
        title="No API keys yet"
        description="Create a key."
        actionLabel="Create key"
        onAction={() => {}}
      />,
    );
    const button = screen.getByRole("button", { name: "Create key" });
    expect(button.className).toMatch(/MuiButton-contained/);
    expect(button.className).not.toMatch(/MuiButton-outlined/);
  });

  it("renders no button when no action is given", () => {
    wrap(<GatewayEmptyState icon="keys" title="No API keys yet" />);
    expect(screen.queryByRole("button")).toBeNull();
  });
});
