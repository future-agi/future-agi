import React from "react";
import { render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import DrawerToolbar from "../DrawerToolbar";
import { cssAtWidth } from "./phoneWidth.helpers";

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isEE: false }),
}));
vi.mock("src/components/iconify", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ icon }) => <span data-icon={icon} />,
}));

const TABS = [
  { id: "trace", label: "Trace", icon: "solar:link-linear", isDefault: true },
  { id: "view-1", label: "Slow LLM calls" },
];

const renderToolbar = () =>
  render(
    <DrawerToolbar
      tabs={TABS}
      activeTabId="trace"
      onTabChange={vi.fn()}
      onCreateTab={vi.fn()}
      onFilterOpen={vi.fn()}
      onDisplayOpen={vi.fn()}
      rightSlot={<button type="button">Tree</button>}
    />,
  );

// The bar (tabs on the left, Filter / Display / layout on the right) and its
// tab group, found from the controls the user sees.
const parts = () => {
  const traceTab = screen.getByText("Trace");
  const tabsGroup = screen.getByRole("button", {
    name: "Create new view",
  }).parentElement;
  const bar = tabsGroup.parentElement;
  return { traceTab, tabsGroup, bar };
};

describe("trace drawer toolbar at phone width", () => {
  afterEach(() => vi.restoreAllMocks());

  it("moves Filter and Display under the tabs instead of over them", () => {
    renderToolbar();
    const { bar, tabsGroup } = parts();
    expect(bar).toContainElement(screen.getByText("Display"));

    // The row wraps, and the tab group takes its own width (not 0), so the
    // actions drop below rather than cover the "Trace" tab.
    expect(cssAtWidth(bar, "flex-wrap", 390)).toBe("wrap");
    expect(cssAtWidth(tabsGroup, "flex", 390)).toBe("1 1 auto");
    // The custom tabs still scroll sideways inside it.
    let scroller = screen.getByText("Slow LLM calls");
    while (
      scroller !== tabsGroup &&
      cssAtWidth(scroller, "overflow-x", 390) !== "auto"
    ) {
      scroller = scroller.parentElement;
    }
    expect(scroller).not.toBe(tabsGroup);
  });

  it("keeps the desktop toolbar on one row as today", () => {
    renderToolbar();
    const { bar, tabsGroup } = parts();
    expect(cssAtWidth(bar, "flex-wrap", 1440)).toBe("");
    expect(cssAtWidth(tabsGroup, "flex", 1440)).toBe("1");
  });
});
