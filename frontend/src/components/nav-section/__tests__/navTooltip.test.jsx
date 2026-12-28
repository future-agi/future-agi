import { describe, it, expect } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import VerticalNavList from "../vertical/nav-list";
import MiniNavList from "../mini/nav-list";
import HorizontalNavList from "../horizontal/nav-list";

const TIP = "Ask and Insights tabs for every project";
const hubItem = {
  title: "Insights",
  path: "/dashboard/insights",
  icon: <span />,
  tooltip: TIP,
};

const renderItem = (NavList, data = hubItem) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter initialEntries={["/dashboard/observe"]}>
        <NavList data={data} depth={1} slotProps={{}} />
      </MemoryRouter>
    </ThemeProvider>,
  );

describe.each([
  ["vertical", VerticalNavList, TIP],
  ["horizontal", HorizontalNavList, TIP],
  // The icon-only item's tooltip names it, so the title leads there.
  ["mini", MiniNavList, `Insights · ${TIP}`],
])("%s nav item with a tooltip", (_, NavList, shown) => {
  it("shows it on hover only, never as a visible caption", async () => {
    renderItem(NavList);
    expect(screen.queryByText(TIP)).toBeNull();
    expect(screen.queryByText(shown)).toBeNull();
    await userEvent.hover(screen.getByRole("link"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(shown);
  });

  it("keeps the title as the link's name", async () => {
    renderItem(NavList);
    const link = screen.getByRole("link", { name: "Insights" });
    await userEvent.hover(link);
    await screen.findByRole("tooltip");
    expect(link).toHaveAccessibleName("Insights");
    expect(link).toHaveAccessibleDescription(shown);
  });
});

describe.each([
  ["vertical", VerticalNavList],
  ["horizontal", HorizontalNavList],
])("%s nav item without a tooltip", (_, NavList) => {
  it("shows none on hover", async () => {
    renderItem(NavList, { ...hubItem, tooltip: undefined });
    await userEvent.hover(screen.getByRole("link", { name: "Insights" }));
    // Past the tooltip's enter delay.
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
