import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import SideDrawer, { SIDE_DRAWER_WIDTHS } from "../SideDrawer";

const theme = createTheme();

function renderDrawer(props) {
  return render(
    <ThemeProvider theme={theme}>
      <SideDrawer open {...props}>
        <div>Drawer body</div>
      </SideDrawer>
    </ThemeProvider>,
  );
}

describe("SideDrawer", () => {
  it("exports standard DS widths (480 / 640 / 960)", () => {
    expect(SIDE_DRAWER_WIDTHS).toEqual({ sm: 480, md: 640, lg: 960 });
  });

  it.each([
    ["sm", "480px"],
    ["md", "640px"],
    ["lg", "960px"],
  ])("renders size=%s at %s clamped to 100vw", (size, expectedWidth) => {
    renderDrawer({ size });
    const paper = document.querySelector(".MuiDrawer-paper");
    expect(paper).toBeTruthy();
    const styles = window.getComputedStyle(paper);
    expect(styles.width).toBe(expectedWidth);
    expect(styles.maxWidth).toBe("100vw");
    expect(screen.getByText("Drawer body")).toBeInTheDocument();
  });

  it("invokes onClose on Escape key", () => {
    const onClose = vi.fn();
    renderDrawer({ onClose });
    const presentation = document.querySelector(".MuiDrawer-root");
    fireEvent.keyDown(presentation, { key: "Escape", code: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
