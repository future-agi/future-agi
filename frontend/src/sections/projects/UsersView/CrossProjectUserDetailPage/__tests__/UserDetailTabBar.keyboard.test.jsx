/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { renderWithRouter, screen, userEvent } from "src/utils/test-utils";

const { savedViews, header, queryClient } = vi.hoisted(() => ({
  savedViews: {
    custom_views: [
      {
        id: "v1",
        name: "Slow traces",
        visibility: "personal",
        is_owner: true,
        can_edit: true,
        can_delete: false,
        config: { sub_tab: "traces" },
      },
    ],
  },
  header: { getViewConfig: () => ({}), setActiveViewConfig: () => {} },
  queryClient: { getQueryData: () => undefined },
}));

vi.mock("src/api/project/saved-views", () => ({
  SAVED_VIEWS_KEY: "saved-views",
  useGetWorkspaceSavedViews: () => ({ data: savedViews }),
  useCreateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useDeleteWorkspaceSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => header,
}));
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => queryClient,
}));
vi.mock("src/components/traceDetail/SaveViewDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => children,
}));

import UserDetailTabBar from "../UserDetailTabBar";

const renderBar = (activeTab) => {
  const onTabChange = vi.fn();
  renderWithRouter(
    <UserDetailTabBar activeTab={activeTab} onTabChange={onTabChange} />,
    { route: `/dashboard/users/bob?userTab=${activeTab}` },
  );
  return onTabChange;
};

const tab = (name) => screen.getByRole("tab", { name });

describe("UserDetailTabBar keyboard", () => {
  it("reaches every tab with the arrow keys and opens one with Enter", async () => {
    const onTabChange = renderBar("sessions");
    expect(
      screen.getByRole("tablist", { name: "User detail views" }),
    ).toContainElement(tab(/^Slow traces/));

    await userEvent.tab();
    expect(tab("Sessions")).toHaveFocus();
    await userEvent.keyboard("{End}");
    expect(tab(/^Slow traces/)).toHaveFocus();
    await userEvent.keyboard("{ArrowLeft}");
    expect(tab("Trace")).toHaveFocus();
    expect(onTabChange).not.toHaveBeenCalled();

    await userEvent.keyboard("{Enter}");
    expect(onTabChange).toHaveBeenCalledWith("traces", "traces");
  });

  it("stays reachable when the open view is not in the list", async () => {
    renderBar("view-gone");
    await userEvent.tab();
    expect(tab("Sessions")).toHaveFocus();
  });
});
