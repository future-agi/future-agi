// A run's full results opened from a leaderboard lit Datasets in the nav
// (its page sits under /dashboard/develop/<dataset>). The page keeps the
// Leaderboards item lit, and only that item, while it carries `from=` the board.
import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import VerticalNavList from "../vertical/nav-list";
import MiniNavList from "../mini/nav-list";
import { navPathname } from "src/routes/hooks/use-active-link";

const datasets = {
  title: "Datasets",
  path: "/dashboard/develop",
  activeExcludes: ["/dashboard/develop/leaderboards"],
  icon: <span />,
};
const leaderboards = {
  title: "Leaderboards",
  path: "/dashboard/develop/leaderboards",
  icon: <span />,
};

const BOARD = "/dashboard/develop/leaderboards/b1?sort=acc";
const FULL_RESULTS = `/dashboard/develop/d1/compare/data?runs=r3&from=${encodeURIComponent(BOARD)}`;

const renderAt = (NavList, url) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter initialEntries={[url]}>
        <NavList data={datasets} depth={1} slotProps={{}} />
        <NavList data={leaderboards} depth={1} slotProps={{}} />
      </MemoryRouter>
    </ThemeProvider>,
  );

// NavItem puts the active class on the link or the button inside it.
const isActive = (path) => {
  const link = screen
    .getAllByRole("link")
    .find((a) => a.getAttribute("href") === path);
  expect(link).toBeTruthy();
  return link.classList.contains("active") || !!link.querySelector(".active");
};
const LEADERBOARDS = "/dashboard/develop/leaderboards";
const DATASETS = "/dashboard/develop";

describe("navPathname", () => {
  it("is the board's path for a page opened from a leaderboard", () => {
    expect(
      navPathname(
        "/dashboard/develop/d1/compare/data",
        `?from=${encodeURIComponent(BOARD)}`,
      ),
    ).toBe("/dashboard/develop/leaderboards/b1");
  });

  it("is the page's own path otherwise", () => {
    expect(navPathname("/dashboard/develop/d1/compare/data", "?runs=r3")).toBe(
      "/dashboard/develop/d1/compare/data",
    );
    expect(
      navPathname(
        "/dashboard/develop/d1/compare/data",
        `?from=${encodeURIComponent("/dashboard/develop/d1?tab=experiments")}`,
      ),
    ).toBe("/dashboard/develop/d1/compare/data");
    expect(
      navPathname(
        "/dashboard/develop/d1",
        `?from=${encodeURIComponent("/dashboard/develop/leaderboardsx")}`,
      ),
    ).toBe("/dashboard/develop/d1");
  });
});

describe.each([
  ["vertical", VerticalNavList],
  ["mini", MiniNavList],
])("%s nav on a page opened from a leaderboard", (_, NavList) => {
  it("lights Leaderboards and not Datasets", () => {
    renderAt(NavList, FULL_RESULTS);
    expect(isActive(LEADERBOARDS)).toBe(true);
    expect(isActive(DATASETS)).toBe(false);
  });

  it("lights Datasets for the same page opened from its dataset", () => {
    renderAt(NavList, "/dashboard/develop/d1/compare/data?runs=r3");
    expect(isActive(DATASETS)).toBe(true);
    expect(isActive(LEADERBOARDS)).toBe(false);
  });
});
