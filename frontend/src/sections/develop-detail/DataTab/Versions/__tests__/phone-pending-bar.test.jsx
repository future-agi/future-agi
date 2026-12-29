import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";

const h = vi.hoisted(() => ({ save: vi.fn() }));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ pendingChanges: true }),
}));
vi.mock("src/utils/axios", () => ({
  default: { delete: vi.fn() },
  endpoints: { develop: { deleteColumn: () => "x" } },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/api/develop/dataset-versions", () => ({
  latestOf: () => ({ id: "v1", number: 4 }),
  useDatasetVersions: () => ({ data: [{ id: "v1", number: 4 }] }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../PendingChangesGate", () => ({
  useOpenSaveVersion: () => h.save,
}));
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => children,
}));

import PendingChangesBar from "../PendingChangesBar";
import { useChangeSetStore } from "../changeSetStore";
import { useVersionDialogs } from "../versionDialogsStore";
import { useOverlayOpen } from "src/sections/common/ux/useFabGutter";

// What the Falcon bubble reads: true means it is hidden.
const FabProbe = () => (
  <span data-testid="fab-hidden">{String(useOverlayOpen())}</span>
);

const addRows = (n) =>
  act(() => {
    for (let i = 0; i < n; i += 1)
      useChangeSetStore
        .getState()
        .addOp("d1", { op: "add_row", temp_id: `new-${i}`, cells: {} });
  });

const theme = createTheme({ palette: palette("light") });
const mount = () =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={["/d/d1"]}>
        <Routes>
          <Route
            path="/d/:dataset"
            element={
              <>
                <PendingChangesBar />
                <FabProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

// The value the element's own style rules declare for a property, last
// rule wins. jsdom's computed style drops negative margins (its parser
// accepts only zero or positive margin values), so a computed
// margin-bottom of -52px reads as "".
const declared = (el, property) => {
  let value = "";
  const visit = (rules) => {
    for (const rule of Array.from(rules ?? [])) {
      if (rule.cssRules) visit(rule.cssRules);
      if (!rule.selectorText || !rule.style) continue;
      try {
        if (!el.matches(rule.selectorText)) continue;
      } catch {
        continue;
      }
      const v = rule.style.getPropertyValue(property).trim();
      if (v) value = v;
    }
  };
  for (const sheet of Array.from(document.styleSheets)) visit(sheet.cssRules);
  return value;
};

const original = window.matchMedia;
beforeEach(() => useChangeSetStore.setState({ sets: {} }));
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

describe("unsaved changes bar by width", () => {
  it.each([390, 639])(
    "at %i px it reads a short line and both buttons stay reachable",
    (width) => {
      installViewport(width);
      addRows(3);
      mount();
      const bar = screen.getByRole("status", { name: "Unsaved changes" });
      expect(bar).toHaveTextContent("3 unsaved changes");
      expect(bar).not.toHaveTextContent("added");
      expect(bar).not.toHaveTextContent("on top of");
      expect(screen.getByRole("button", { name: "Discard" })).toBeTruthy();
      expect(
        screen.getByRole("button", { name: "Review & save version" }),
      ).toBeTruthy();
      expect(getComputedStyle(bar).flexWrap).toBe("wrap");
    },
  );

  it("at 390 px the bar sits fully inside the page, not in the strip under it", () => {
    installViewport(390);
    addRows(3);
    mount();
    const wrap = screen.getByRole("status", {
      name: "Unsaved changes",
    }).parentElement;
    expect(getComputedStyle(wrap).bottom).toBe("0px");
  });

  it.each([1024, 1440])(
    "at %i px the bar takes its own room under the grid and stays pinned in view",
    (width) => {
      installViewport(width);
      addRows(3);
      mount();
      const wrap = screen.getByRole("status", {
        name: "Unsaved changes",
      }).parentElement;
      expect(getComputedStyle(wrap).bottom).toBe("0px");
      expect(declared(wrap, "margin-bottom")).not.toMatch(/^-/);
      expect(wrap).toHaveTextContent("Unsaved changes");
    },
  );

  it("uses the singular for one change", () => {
    installViewport(390);
    addRows(1);
    mount();
    expect(screen.getByRole("status")).toHaveTextContent("1 unsaved change");
    expect(screen.getByRole("status")).not.toHaveTextContent("changes");
  });

  it("at 1024 px it keeps the full detail line on one row", () => {
    installViewport(1024);
    addRows(3);
    mount();
    const bar = screen.getByRole("status", { name: "Unsaved changes" });
    expect(bar).toHaveTextContent("3 added");
    expect(bar).toHaveTextContent("on top of v4");
    expect(getComputedStyle(bar).flexWrap).not.toBe("wrap");
  });
});

describe("Falcon bubble and the unsaved changes bar", () => {
  it("at 390 px the bubble is hidden while the bar shows and back after", () => {
    installViewport(390);
    mount();
    expect(screen.getByTestId("fab-hidden")).toHaveTextContent("false");
    addRows(2);
    expect(screen.getByTestId("fab-hidden")).toHaveTextContent("true");
    act(() => useChangeSetStore.getState().discard("d1"));
    expect(screen.getByTestId("fab-hidden")).toHaveTextContent("false");
  });

  it("at 1024 px the bubble stays (the bar sits in its own strip)", () => {
    installViewport(1024);
    mount();
    addRows(2);
    expect(screen.getByTestId("fab-hidden")).toHaveTextContent("false");
  });
});

describe("unsaved changes bar under the Save version dialog", () => {
  afterEach(() => useVersionDialogs.setState({ save: null }));

  it("steps aside at 390 px while Save version is open", () => {
    installViewport(390);
    addRows(2);
    mount();
    expect(
      screen.getByRole("status", { name: "Unsaved changes" }),
    ).toBeTruthy();
    act(() => useVersionDialogs.getState().openSave("d1"));
    expect(
      screen.queryByRole("status", { name: "Unsaved changes" }),
    ).toBeNull();
    act(() => useVersionDialogs.getState().closeSave());
    expect(
      screen.getByRole("status", { name: "Unsaved changes" }),
    ).toBeTruthy();
  });

  it("stays in place at 1440 px, where the dialog does not cover it", () => {
    installViewport(1440);
    addRows(2);
    mount();
    act(() => useVersionDialogs.getState().openSave("d1"));
    expect(
      screen.getByRole("status", { name: "Unsaved changes" }),
    ).toBeTruthy();
  });
});
