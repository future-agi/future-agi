import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
// jsdom lays nothing out, so the test reads where the menu is asked to open.
const menuSpy = vi.hoisted(() => vi.fn());
vi.mock("@mui/material", async (importOriginal) => {
  const actual = await importOriginal();
  const { createElement } = await import("react");
  return {
    ...actual,
    Menu: (props) => {
      menuSpy(props);
      return createElement(actual.Menu, props);
    },
  };
});

import TopicRowMenu from "../TopicRowMenu";

const theme = createTheme({ palette: palette("light"), typography });
const topic = { id: "refund", name: "Refund status", sessions: 12500 };

const openMenu = (props = {}) => {
  render(
    <ThemeProvider theme={theme}>
      <TopicRowMenu
        topic={topic}
        onOpen={vi.fn()}
        onExplain={vi.fn()}
        onCheck={vi.fn()}
        {...props}
      />
    </ThemeProvider>,
  );
  fireEvent.click(
    screen.getByRole("button", { name: "Refund status actions" }),
  );
  return menuSpy.mock.calls.at(-1)[0];
};

beforeEach(() => {
  menuSpy.mockClear();
});

describe("A topic row's ⋯ menu", () => {
  it("opens beside its row when the row stays marked while it is open", () => {
    const onToggle = vi.fn();
    const menu = openMenu({ live: true, onToggle });
    expect(menu.open).toBe(true);
    expect(menu.anchorOrigin).toEqual({
      vertical: "center",
      horizontal: "left",
    });
    expect(menu.transformOrigin).toEqual({
      vertical: "center",
      horizontal: "right",
    });
    expect(onToggle).toHaveBeenLastCalledWith(true);
  });

  it("keeps opening below the ⋯ on a row that is not marked", () => {
    const menu = openMenu();
    expect(menu.open).toBe(true);
    expect(menu.anchorOrigin).toEqual({
      vertical: "bottom",
      horizontal: "right",
    });
    expect(menu.transformOrigin).toEqual({
      vertical: "top",
      horizontal: "right",
    });
  });
});
