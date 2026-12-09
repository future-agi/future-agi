import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import React from "react";
import ObserveTabBar from "../ObserveTabBar";
import { ObserveHeaderContext } from "src/sections/project/context/ObserveHeaderContext";

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/api/project/saved-views", () => ({
  useGetSavedViews: () => ({ data: { custom_views: [] } }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
  getOwnViewNames: () => [],
}));

const renderBar = ({ activeTab = "traces", projectSource, onTabChange }) =>
  render(
    <ObserveHeaderContext.Provider
      value={{
        headerConfig: {},
        setHeaderConfig: () => {},
        activeViewConfig: null,
        setActiveViewConfig: () => {},
        registerGetViewConfig: () => {},
        getViewConfig: () => ({}),
      }}
    >
      <ObserveTabBar
        projectId="p1"
        activeTab={activeTab}
        onTabChange={onTabChange ?? (() => {})}
        projectSource={projectSource}
      />
    </ObserveHeaderContext.Provider>,
  );

describe("ObserveTabBar — Score analytics tab", () => {
  it("opens Score analytics", () => {
    const onTabChange = vi.fn();
    renderBar({ onTabChange });
    fireEvent.click(screen.getByRole("button", { name: /^Score analytics/ }));
    expect(onTabChange).toHaveBeenLastCalledWith("scores");
  });

  it("offers no Create view on Score analytics", () => {
    renderBar({ activeTab: "scores" });
    expect(document.querySelector("[data-create-view-btn]")).toBeNull();
  });

  it("is not offered on simulator projects", () => {
    renderBar({ projectSource: "simulator" });
    expect(
      screen.queryByRole("button", { name: /^Score analytics/ }),
    ).toBeNull();
  });
});
