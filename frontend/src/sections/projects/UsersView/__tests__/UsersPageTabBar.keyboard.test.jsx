/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

const { savedViews } = vi.hoisted(() => ({
  savedViews: { data: { custom_views: [] } },
}));

vi.mock("src/api/project/saved-views", () => ({
  useGetWorkspaceSavedViews: () => ({ data: savedViews.data }),
  useCreateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useDeleteWorkspaceSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/components/traceDetail/SaveViewDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => children,
}));

import UsersPageTabBar from "../UsersPageTabBar";

const view = (id, name) => ({
  id,
  name,
  visibility: "personal",
  is_owner: true,
  can_edit: true,
  can_delete: false,
  config: {},
});

const renderBar = (activeTab) => {
  const onTabChange = vi.fn();
  render(
    <UsersPageTabBar
      activeTab={activeTab}
      onTabChange={onTabChange}
      getConfig={() => ({})}
      applyConfig={() => {}}
    />,
  );
  return onTabChange;
};

const tab = (name) => screen.getByRole("tab", { name });

describe("UsersPageTabBar keyboard", () => {
  beforeEach(() => {
    savedViews.data = {
      custom_views: [view("v1", "Big spenders"), view("v2", "New this week")],
    };
  });

  it("reaches every tab with the arrow keys and opens one with Enter", async () => {
    const onTabChange = renderBar("all");
    expect(
      screen.getByRole("tablist", { name: "User views" }),
    ).toContainElement(tab(/^New this week/));

    await userEvent.tab();
    expect(tab("All Users")).toHaveFocus();
    await userEvent.keyboard("{ArrowRight}");
    expect(tab(/^Big spenders/)).toHaveFocus();
    await userEvent.keyboard("{End}");
    expect(tab(/^New this week/)).toHaveFocus();
    // Past the last tab, focus wraps to the first.
    await userEvent.keyboard("{ArrowRight}");
    expect(tab("All Users")).toHaveFocus();
    await userEvent.keyboard("{ArrowLeft}");
    expect(tab(/^New this week/)).toHaveFocus();
    expect(onTabChange).not.toHaveBeenCalled();

    await userEvent.keyboard("{Enter}");
    expect(onTabChange).toHaveBeenCalledWith("view-v2");
  });

  it("stays reachable when the open view is not in the list", async () => {
    renderBar("view-gone");
    await userEvent.tab();
    expect(tab("All Users")).toHaveFocus();
    expect(tab("All Users")).toHaveAttribute("aria-selected", "false");
  });

  it("leaves the browser's Alt+Left alone", async () => {
    renderBar("all");
    await userEvent.tab();
    await userEvent.keyboard("{Alt>}{ArrowLeft}{/Alt}");
    expect(tab("All Users")).toHaveFocus();
  });
});
