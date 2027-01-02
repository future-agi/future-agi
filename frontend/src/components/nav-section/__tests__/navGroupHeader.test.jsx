import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { describe, expect, it } from "vitest";

import { palette } from "src/theme/palette";
import { NavSectionVertical } from "src/components/nav-section";

const theme = createTheme({ palette: palette("light") });

function renderNav(data, label = "Main navigation") {
  render(
    <MemoryRouter initialEntries={["/dashboard/prompt"]}>
      <ThemeProvider theme={theme}>
        <NavSectionVertical data={data} label={label} />
      </ThemeProvider>
    </MemoryRouter>,
  );
  return screen.getByRole("navigation", { name: label });
}

describe("NavSectionVertical group headers", () => {
  it("renders group headers as static non-clickable labels", () => {
    const nav = renderNav([
      {
        subheader: "BUILD",
        items: [
          { title: "Prompts", path: "/dashboard/prompt" },
          { title: "Datasets", path: "/dashboard/datasets" },
        ],
      },
    ]);

    const header = within(nav).getByText("Build");
    expect(header.classList.contains("MuiListSubheader-root")).toBe(true);
    expect(header.tagName).toBe("DIV");
    expect(header.getAttribute("role")).toBeNull();
    expect(header.getAttribute("tabindex")).toBeNull();
    expect(window.getComputedStyle(header).cursor).not.toBe("pointer");
    expect(within(nav).queryByRole("button", { name: /build/i })).toBeNull();

    // Clicking the static heading leaves every group link intact.
    fireEvent.click(header);
    expect(within(nav).getByRole("link", { name: "Prompts" })).toBeVisible();
    expect(within(nav).getByRole("link", { name: "Datasets" })).toBeVisible();
  });

  it("preserves computed subheader typography and height for parity", () => {
    const nav = renderNav([
      {
        subheader: "Observe",
        items: [{ title: "Tracing", path: "/dashboard/observe" }],
      },
    ]);

    const header = nav.querySelector(".MuiListSubheader-root");
    const style = window.getComputedStyle(header);
    expect(style.fontSize).toBe("10px");
    expect(style.fontWeight).toBe("500");
    expect(style.height).toBe("18px");
    expect(style.color).not.toBe("");
  });

  it("omits the subheader element when a group has no subheader", () => {
    const nav = renderNav([
      {
        items: [{ title: "Home", path: "/dashboard/home" }],
      },
    ]);

    expect(nav.querySelector(".MuiListSubheader-root")).toBeNull();
    expect(within(nav).getByRole("link", { name: "Home" })).toBeInTheDocument();
  });
});
