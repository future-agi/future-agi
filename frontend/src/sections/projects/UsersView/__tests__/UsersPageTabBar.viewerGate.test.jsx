/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";

const { mockCanEdit, deleteMock, enqueueSnackbarMock } = vi.hoisted(() => ({
  mockCanEdit: vi.fn(() => false),
  deleteMock: vi.fn(),
  enqueueSnackbarMock: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => enqueueSnackbarMock(...args),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: mockCanEdit() }),
}));

vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => mockCanEdit(),
}));

vi.mock("src/api/project/saved-views", () => ({
  useGetWorkspaceSavedViews: () => ({
    data: {
      custom_views: [
        {
          id: "v-1",
          name: "My View",
          can_edit: true,
          can_delete: true,
          config: {},
        },
      ],
    },
  }),
  useCreateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useDeleteWorkspaceSavedView: () => ({ mutate: deleteMock }),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children, title }) => <span data-tooltip={title}>{children}</span>,
}));
vi.mock("src/components/observe-tabs/FixedTab", () => ({
  default: ({ label }) => <button type="button">{label}</button>,
}));
vi.mock("src/components/observe-tabs/CustomViewTab", () => ({
  default: ({ view, canManage, onClose }) => (
    <div data-testid={`custom-view-${view.id}`}>
      <span>{view.name}</span>
      {canManage && view.can_delete && (
        <button
          type="button"
          data-testid={`close-view-${view.id}`}
          onClick={() => onClose?.(view.id)}
        >
          close
        </button>
      )}
    </div>
  ),
}));
vi.mock("src/components/traceDetail/SaveViewDialog", () => ({
  default: () => <div data-testid="save-view-popover" />,
}));

import UsersPageTabBar from "../UsersPageTabBar";

describe("UsersPageTabBar viewer gate", () => {
  beforeEach(() => {
    mockCanEdit.mockReset();
    deleteMock.mockReset();
    enqueueSnackbarMock.mockReset();
  });

  it("disables Save current view and hides tab close control when readOnly", () => {
    mockCanEdit.mockReturnValue(false);
    render(
      <UsersPageTabBar
        activeTab="all"
        onTabChange={vi.fn()}
        getConfig={() => ({})}
        applyConfig={vi.fn()}
      />,
    );

    expect(document.querySelector("[data-create-view-btn]")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.queryByTestId("save-view-popover")).not.toBeInTheDocument();
    expect(screen.queryByTestId("close-view-v-1")).not.toBeInTheDocument();
  });

  it("renders Save current view and surfaces error snackbar when delete fails for editors", async () => {
    mockCanEdit.mockReturnValue(true);
    deleteMock.mockImplementation((_id, opts) => {
      opts?.onError?.(new Error("forbidden"));
    });

    render(
      <UsersPageTabBar
        activeTab="all"
        onTabChange={vi.fn()}
        getConfig={() => ({})}
        applyConfig={vi.fn()}
      />,
    );

    expect(document.querySelector("[data-create-view-btn]")).not.toBeNull();
    expect(screen.getByTestId("save-view-popover")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("close-view-v-1"));
    expect(enqueueSnackbarMock).toHaveBeenCalledWith(
      expect.stringContaining("forbidden"),
      { variant: "error" },
    );
  });
});
