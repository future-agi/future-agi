import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";

vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useMutation: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/utils/axios", () => ({ default: {}, endpoints: { develop: {} } }));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "owner" }),
}));
vi.mock("src/components/tabs/tab-svg-icon", () => ({ default: () => null }));
vi.mock("src/launch/launchSwitch", () => ({ isDatasetTabShown: () => true }));

import DevelopBar from "../DevelopBar";

const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

const mount = () =>
  render(
    <DevelopBar
      currentTab="data"
      setCurrentTab={() => {}}
      rowSelected={[]}
      setRowSelected={() => {}}
      tabRef={{ current: null }}
    />,
  );

describe("dataset tab strip by width", () => {
  it.each([390, 639])(
    "at %i px the tab strip scrolls inside itself and keeps every tab",
    (width) => {
      installViewport(width);
      const { container } = mount();
      expect(container.querySelector(".MuiTabs-scrollableX")).not.toBeNull();
      for (const name of ["Data", "Experiments", "Summary", "Optimization"])
        expect(screen.getByRole("tab", { name })).toBeTruthy();
    },
  );
  it("at 1024 px the strip is the standard one", () => {
    installViewport(1024);
    const { container } = mount();
    expect(container.querySelector(".MuiTabs-scrollableX")).toBeNull();
    expect(screen.getAllByRole("tab")).toHaveLength(4);
  });
});
