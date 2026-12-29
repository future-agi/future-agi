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
vi.mock("src/components/tabs/tab-svg-icon", () => ({
  default: () => <i data-testid="tab-icon" />,
}));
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

describe("dataset tab labels by width", () => {
  it("drops the tab icons at 390 px so every label fits without clipping", () => {
    installViewport(390);
    mount();
    expect(screen.queryAllByTestId("tab-icon")).toHaveLength(0);
    expect(screen.getByRole("tab", { name: "Optimization" })).toBeTruthy();
  });

  it("keeps the tab icons at 1024 px", () => {
    installViewport(1024);
    mount();
    expect(screen.getAllByTestId("tab-icon")).toHaveLength(4);
  });
});
