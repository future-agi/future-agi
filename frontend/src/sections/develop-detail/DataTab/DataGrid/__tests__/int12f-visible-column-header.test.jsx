import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import CustomDevelopDetailColumn from "src/sections/common/CustomDevelopDetailColumn";
import EmptyColumnHeader from "../EmptyColumnHeader";

const theme = createTheme({ palette: palette("light") });
const NAME = "expected_answer";

function mountHeader({ left = 240, width = 240, collapsed = false } = {}) {
  const header = document.createElement("div");
  header.setAttribute("role", "columnheader");
  header.style.width = `${width}px`;
  document.body.append(header);
  const listeners = new Map();
  let scrollLeft = 0;
  const api = {
    getHorizontalPixelRange: () => ({
      left: scrollLeft,
      right: scrollLeft + 390,
    }),
    addEventListener: (event, callback) => listeners.set(event, callback),
    removeEventListener: (event) => listeners.delete(event),
  };
  const column = { getLeft: () => left, getActualWidth: () => width };
  const showColumnMenu = vi.fn();
  const onExpand = vi.fn();
  const props = {
    api,
    column,
    col: { id: "a", dataType: "text", stats: { empty_count: 9, total: 10 } },
    displayName: NAME,
    eGridHeader: header,
    showColumnMenu,
    onExpand,
  };
  const Component = collapsed ? EmptyColumnHeader : CustomDevelopDetailColumn;
  render(
    <ThemeProvider theme={theme}>
      <Component {...props} versioned />
    </ThemeProvider>,
    { container: header },
  );
  return {
    header,
    view: within(header),
    onExpand,
    scroll: (next) =>
      act(() => {
        scrollLeft = next;
        listeners.get("bodyScroll")?.({ direction: "horizontal", left: next });
      }),
  };
}

afterEach(cleanup);

const menuName = `${NAME} column menu`;
const headerPadding = (header, side) =>
  parseFloat(getComputedStyle(header.firstElementChild)[`padding${side}`]);

describe("Dataset header at 390 px", () => {
  it("puts the title inside a narrow left remainder rather than leaving only the menu", () => {
    const { header, view, scroll } = mountHeader();
    expect(view.getByRole("button", { name: menuName })).toBeVisible();

    // A header spanning 240–480 now shares just 30 px with the viewport.
    scroll(450);
    const paddingLeft = headerPadding(header, "Left");
    expect(paddingLeft).toBeGreaterThanOrEqual(450 - 240);
    expect(paddingLeft).toBeLessThanOrEqual(450 - 240 + 4);
    expect(view.getByText(NAME)).toBeVisible();
    expect(
      view.queryByRole("button", { name: menuName }),
    ).not.toBeInTheDocument();

    // The remaining width is allocated to the title, not offscreen content.
    expect(
      240 - paddingLeft - headerPadding(header, "Right"),
    ).toBeGreaterThanOrEqual(24);
    scroll(478);
    expect(
      view.queryByRole("button", { name: menuName }),
    ).not.toBeInTheDocument();
    scroll(240);
    expect(view.getByRole("button", { name: menuName })).toBeVisible();
  });

  it("fits the label allocation to a column clipped on the right", () => {
    const { header, view, scroll } = mountHeader({ left: 370, width: 120 });
    // Only 20 px are visible at first, so the last 100 px must not be used.
    expect(headerPadding(header, "Right")).toBeGreaterThanOrEqual(100);
    expect(
      view.queryByRole("button", { name: menuName }),
    ).not.toBeInTheDocument();
    scroll(100);
    expect(view.getByRole("button", { name: menuName })).toBeVisible();
  });

  it("aligns a collapsed column label and keeps its expand action", () => {
    const { header, view, scroll, onExpand } = mountHeader({
      left: 240,
      width: 132,
      collapsed: true,
    });
    scroll(342);
    const paddingLeft = headerPadding(header, "Left");
    expect(paddingLeft).toBeGreaterThanOrEqual(342 - 240);
    expect(paddingLeft).toBeLessThanOrEqual(342 - 240 + 4);
    expect(view.getByText(NAME)).toBeVisible();
    expect(
      view.queryByText("9 of 10 empty", { exact: true }),
    ).not.toBeInTheDocument();
    fireEvent.click(view.getByRole("button", { name: /click to expand/i }));
    expect(onExpand).toHaveBeenCalledOnce();
  });
});
