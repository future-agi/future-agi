// At 390 px the dataset grid scrolls sideways: a column whose left edge has
// scrolled out of view keeps its name in the part still shown, so its header
// never reads as a blank strip with an orphan menu button.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import CustomDevelopDetailColumn from "src/sections/common/CustomDevelopDetailColumn";
import { headerLabelLayout } from "../stickyHeaderLabel";

afterEach(cleanup);

const fakeGrid = (scrollLeft = 0) => {
  const listeners = {};
  return {
    listeners,
    api: {
      getHorizontalPixelRange: () => ({
        left: scrollLeft,
        right: scrollLeft + 390,
      }),
      addEventListener: (type, fn) => {
        (listeners[type] ??= new Set()).add(fn);
      },
      removeEventListener: (type, fn) => listeners[type]?.delete(fn),
      isDestroyed: () => false,
    },
    scroll: (left) =>
      act(() => {
        listeners.bodyScroll?.forEach((fn) =>
          fn({ direction: "horizontal", left }),
        );
      }),
  };
};

const column = (left, width, pinned = null) => ({
  getLeft: () => left,
  getActualWidth: () => width,
  getPinned: () => pinned,
});

const mountHeader = (api, col) =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <CustomDevelopDetailColumn
        displayName="expected_answer"
        col={{ id: "c-a", name: "expected_answer", originType: "OTHERS" }}
        showColumnMenu={vi.fn()}
        eGridHeader={{ style: {} }}
        api={api}
        column={col}
        versioned
        datasetId="d1"
      />
    </ThemeProvider>,
  );

const headerBox = () =>
  screen.getByText("expected_answer").closest("[data-label-shift]");

describe("dataset grid header on a sideways scroll", () => {
  it("moves the label into the part of the column still in view", () => {
    const grid = fakeGrid(0);
    mountHeader(grid.api, column(240, 240));
    expect(headerBox()).toBeNull();

    grid.scroll(360);
    const box = headerBox();
    expect(box).not.toBeNull();
    expect(box).toHaveAttribute("data-label-shift", "120");
    expect(box.style.paddingLeft).toBe("128px");
    expect(screen.getByText("expected_answer")).toBeVisible();
  });

  it("puts the label back once the column's left edge is in view", () => {
    const grid = fakeGrid(360);
    mountHeader(grid.api, column(240, 240));
    expect(headerBox()).not.toBeNull();
    grid.scroll(100);
    expect(headerBox()).toBeNull();
  });

  it("leaves a pinned column's label where it is", () => {
    const grid = fakeGrid(500);
    mountHeader(grid.api, column(0, 80, "left"));
    expect(headerBox()).toBeNull();
  });

  it("gives the label priority at the column's right edge", () => {
    expect(
      headerLabelLayout({ scrollLeft: 470, left: 240, width: 240 }),
    ).toMatchObject({
      shift: 230,
      compact: true,
    });
    expect(
      headerLabelLayout({ scrollLeft: 0, left: 240, width: 240 }).shift,
    ).toBe(0);
  });
});
