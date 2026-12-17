// The AI Gateway rail draws its group labels the way the Future AGI sidebar
// does (nav-section-vertical): an 11 px label on its own, with no rule line
// running beside it. A group whose only item carries the group's own name
// ("Guardrails" over "Guardrails") shows the item without the label.
import React from "react";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { NavSectionVertical } from "src/components/nav-section";
import GatewayRail from "../GatewayRail";

vi.mock("src/routes/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  usePathname: () => "/dashboard/gateway/providers",
}));

const groups = [
  {
    id: "providers",
    subheader: "Providers, tools and keys",
    items: [
      {
        title: "Providers",
        path: "/dashboard/gateway/providers",
        icon: "providers",
      },
      {
        title: "Fallbacks",
        path: "/dashboard/gateway/fallbacks",
        icon: "fallbacks",
      },
    ],
  },
  {
    id: "guardrails",
    subheader: "Guardrails",
    items: [
      {
        title: "Guardrails",
        path: "/dashboard/gateway/guardrails",
        icon: "guardrails",
      },
    ],
  },
  {
    id: "observability",
    subheader: "Observe",
    items: [{ title: "Logs", path: "/dashboard/gateway/logs", icon: "logs" }],
  },
];

const theme = createTheme({ palette: palette("light") });

function renderRail() {
  render(
    <MemoryRouter>
      <ThemeProvider theme={theme}>
        <GatewayRail groups={groups} />
      </ThemeProvider>
    </MemoryRouter>,
  );
  return screen.getByRole("navigation", { name: "AI Gateway" });
}

function faLabelStyle() {
  const { unmount } = render(
    <MemoryRouter>
      <ThemeProvider theme={theme}>
        <NavSectionVertical
          label="Main navigation"
          data={[
            {
              subheader: "Observe",
              items: [{ title: "Tracing", path: "/dashboard/observe" }],
            },
          ]}
        />
      </ThemeProvider>
    </MemoryRouter>,
  );
  const label = screen
    .getByRole("navigation", { name: "Main navigation" })
    .querySelector(".MuiListSubheader-root");
  const style = window.getComputedStyle(label);
  const out = {
    fontSize: style.fontSize,
    fontWeight: style.fontWeight,
    color: style.color,
    height: style.height,
  };
  unmount();
  return out;
}

describe("AI Gateway rail group labels", () => {
  it("draw no rule line beside a label", () => {
    const rail = renderRail();
    expect(rail.querySelector(".MuiDivider-root")).toBeNull();
    expect(rail.querySelector("hr")).toBeNull();
  });

  it("use the Future AGI sidebar's label size, weight, colour and height", () => {
    const fa = faLabelStyle();
    const rail = renderRail();
    const label = within(rail)
      .getByText("Observe")
      .closest(".MuiListSubheader-root");
    const style = window.getComputedStyle(label);
    expect({
      fontSize: style.fontSize,
      fontWeight: style.fontWeight,
      color: style.color,
      height: style.height,
    }).toEqual(fa);
  });

  it("drop a label that only repeats its one item's name", () => {
    const rail = renderRail();
    const group = within(rail).getByRole("group", { name: "Guardrails" });
    expect(group.querySelector(".MuiListSubheader-root")).toBeNull();
    expect(
      within(group).getByRole("link", { name: "Guardrails" }),
    ).toBeInTheDocument();
    // Labels that name more than their item stay.
    expect(within(rail).getByText("Providers, tools and keys")).toBeTruthy();
    expect(
      within(rail).getByText("Observe").closest(".MuiListSubheader-root"),
    ).not.toBeNull();
  });
});
