// One way in to filtering on the dataset page: the toolbar has a single
// Filter control (folded into More on a phone); the expression filter is
// the Filter panel's Expression mode, not a second toolbar button.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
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
  default: ({ showLabel }) => (
    <button type="button" aria-label="Expression filter">
      {showLabel ? "Expression" : null}
    </button>
  ),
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
vi.mock("src/launch/launchSwitch", () => ({
  isSurfaceShown: (id) => id === "dataset.filtersSystem.expressions",
}));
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

// Every toolbar control that filters rows by value (Filter, Expression).
const filterControls = (root) =>
  within(root)
    .queryAllByRole("button")
    .filter((b) =>
      /filter|expression/i.test(
        `${b.getAttribute("aria-label") ?? ""} ${b.textContent}`,
      ),
    );

describe("dataset toolbar has one filter entry", () => {
  it("at 1440 px the toolbar shows exactly one filter control, Filter", () => {
    installViewport(1440);
    const { container } = render(<DevelopBarLeftSection />);
    const controls = filterControls(container);
    expect(controls).toHaveLength(1);
    expect(controls[0]).toHaveTextContent("Filter");
    expect(
      screen.queryByRole("button", { name: /expression/i }),
    ).not.toBeInTheDocument();
  });

  it("at 390 px no filter control sits in the toolbar row (Filter is in More)", () => {
    installViewport(390);
    const { container } = render(<DevelopBarLeftSection />);
    expect(filterControls(container)).toHaveLength(0);
  });
});
