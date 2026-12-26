import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";

const h = vi.hoisted(() => ({ noop: () => {}, Null: () => null }));
vi.mock("react-router", () => ({ useParams: () => ({ dataset: "d1" }) }));
vi.mock("react-router-dom", () => ({
  useSearchParams: () => [new URLSearchParams()],
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQuery: () => ({ data: { data: { result: { table: [{}] } } } }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: () => ({}),
}));
vi.mock("src/utils/Mixpanel/EventNames", () => ({ Events: {} }));
vi.mock("src/utils/Mixpanel/mixpanel", () => ({ trackEvent: h.noop }));
vi.mock("src/components/iconify/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color/svg-color", () => ({ default: h.Null }));
vi.mock("src/sections/common/filters/ExpressionFilterButton", () => ({
  default: h.Null,
}));
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/sections/common/ux/KeyCap", () => ({ KeyCap: h.Null }));
vi.mock("src/sections/common/ux/useShortcuts", () => ({ default: h.noop }));
vi.mock("src/sections/common/ux/CopyButton", () => ({ copyText: h.noop }));
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.noop }));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: h.noop,
}));
vi.mock("src/launch/launchSwitch", () => ({ isSurfaceShown: () => false }));
vi.mock("../../states", () => ({
  useDatasetOriginStore: () => ({ processingComplete: true }),
  useDevelopFilterStoreShallow: (sel) =>
    sel({ setDevelopFilterOpen: h.noop, isDevelopFilterOpen: false }),
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: null } }),
}));
vi.mock("../../DataTab/Splits/SplitFilterButton", () => ({
  default: () => <button type="button">Splits</button>,
}));
vi.mock("../../DataTab/DataGrid/ToolbarControls", () => ({
  FailedOnlyChip: h.Null,
}));
vi.mock("../../DataTab/DataGrid/useDataGridView", () => ({
  useDataGridView: () => ({ failedOnly: false }),
}));
vi.mock("../../DataTab/DataGrid/useDataToolbarView", () => ({
  default: () => ({
    gridView: { density: "comfortable" },
    search: "",
    setSearchExtended: h.noop,
    activeFilters: 0,
    viewState: {},
  }),
}));
vi.mock("../../DataTab/DataGrid/gridViewLink", () => ({
  gridViewHref: () => "",
}));
vi.mock("../../DataTab/DataGrid/useDataGridLayout", () => ({
  default: () => ({ prefs: {} }),
}));
vi.mock("../../DataTab/Versions/useVersionUrl", () => ({
  default: () => ({ toggleHistory: h.noop }),
}));
vi.mock("../../DataTab/DataGrid/GoToRowPopover", () => ({ default: h.Null }));
vi.mock("../../DataTab/DataGrid/CellPeekPopover", () => ({ default: h.Null }));
vi.mock("../../DataTab/DatapointDrawerV2/useRowViewUrl", () => ({
  default: () => ({ openRow: h.noop }),
}));

import DevelopBarLeftSection from "../DevelopBarLeftSection";

const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

const rootOf = () => screen.getByRole("textbox", { name: "Search rows" });
const wraps = (el) => {
  let node = el;
  while (node && node !== document.body) {
    if (getComputedStyle(node).flexWrap === "wrap") return node;
    node = node.parentElement;
  }
  return null;
};

describe("dataset toolbar left half by width", () => {
  it.each([390, 639])(
    "at %i px the controls wrap onto rows instead of overflowing",
    (width) => {
      installViewport(width);
      render(<DevelopBarLeftSection />);
      expect(wraps(rootOf())).not.toBeNull();
      expect(screen.queryByRole("button", { name: "Filter" })).toBeNull();
      expect(screen.getByRole("button", { name: "Splits" })).toBeTruthy();
    },
  );
  it.each([390, 639])(
    "at %i px no icon-only glyph is left: Filter folds into More",
    (width) => {
      installViewport(width);
      const { container } = render(<DevelopBarLeftSection />);
      // Filter is the action bar's `More ▾` row at this width.
      expect(screen.queryByRole("button", { name: "Filter" })).toBeNull();
      // Expression is the Filter panel's mode, not a toolbar button.
      expect(
        screen.queryByRole("button", { name: "Expression filter" }),
      ).toBeNull();
      // The filter panel opens under the toolbar row instead.
      const anchors = container.querySelectorAll(
        "[data-develop-filter-anchor]",
      );
      expect(anchors).toHaveLength(1);
      expect(anchors[0]).toContainElement(rootOf());
    },
  );
  it("at 1024 px it stays a single row", () => {
    installViewport(1024);
    render(<DevelopBarLeftSection />);
    expect(wraps(rootOf())).toBeNull();
    expect(screen.getByRole("button", { name: "Filter" })).toBeTruthy();
  });
  it("at 1440 px Filter keeps its label in the row", () => {
    installViewport(1440);
    render(<DevelopBarLeftSection />);
    expect(screen.getByRole("button", { name: "Filter" })).toHaveTextContent(
      "Filter",
    );
  });
});
