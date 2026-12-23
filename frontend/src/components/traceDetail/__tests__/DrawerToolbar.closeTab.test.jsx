import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render } from "src/utils/test-utils";

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true, isEE: false }),
}));
vi.mock("src/components/iconify", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ icon, onClick }) => (
    <button type="button" data-icon={icon} onClick={onClick} />
  ),
}));

import DrawerToolbar from "../DrawerToolbar";

const TABS = [
  { id: "trace", label: "Trace", isDefault: true },
  { id: "mine", label: "Mine" },
  { id: "shared", label: "Shared", canClose: false },
];

describe("DrawerToolbar close button", () => {
  it.each([
    ["draggable", { onReorderTabs: vi.fn() }],
    ["fixed", {}],
  ])("is left out of %s tabs that cannot be closed", (_label, props) => {
    const onCloseTab = vi.fn();
    const { container } = render(
      <DrawerToolbar
        tabs={TABS}
        activeTabId="trace"
        onTabChange={vi.fn()}
        onCloseTab={onCloseTab}
        hideFilter
        hideDisplay
        {...props}
      />,
    );

    const closeButtons = container.querySelectorAll(
      '[data-icon="solar:close-linear"]',
    );
    expect(closeButtons).toHaveLength(1);
    fireEvent.click(closeButtons[0]);
    expect(onCloseTab.mock.calls).toEqual([["mine"]]);
  });
});
