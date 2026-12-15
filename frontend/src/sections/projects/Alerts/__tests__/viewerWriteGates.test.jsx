/* eslint-disable react/prop-types */
import React from "react";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import RowActions from "../components/AlertsListView/RowActions";
import { useAlertStore } from "../store/useAlertStore";
import AnnotationLabelEmpty from "src/sections/annotations/labels/annotation-label-empty";
import TagEditor from "src/sections/project/TagEditor";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => (
    <span data-testid="icon" data-icon={icon} aria-hidden="true" />
  ),
}));

vi.mock("src/components/tag-picker", () => ({
  default: ({ disabled, disabledReason }) => (
    <button
      type="button"
      disabled={disabled}
      aria-label="Edit project tags"
      data-disabled-reason={disabledReason}
    >
      Tags
    </button>
  ),
}));

const renderWithRole = (ui, role) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <AuthContext.Provider value={{ role, authenticated: true }}>
        {ui}
      </AuthContext.Provider>
    </QueryClientProvider>,
  );
};

describe("Viewer write-action gates", () => {
  beforeEach(() => {
    useAlertStore.setState({
      selectedRows: [{ id: "a1", name: "Alert 1", is_muted: false }],
      selectedAll: false,
      excludingIds: [],
      totalRows: 1,
    });
  });

  it("disables Delete and Mute in Alerts selection bar for Viewer and workspace_viewer, enables for Member", () => {
    const { rerender } = renderWithRole(<RowActions />, "Viewer");
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Mute" })).toBeDisabled();

    rerender(
      <AuthContext.Provider value={{ role: "workspace_viewer", authenticated: true }}>
        <RowActions />
      </AuthContext.Provider>,
    );
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Mute" })).toBeDisabled();

    rerender(
      <AuthContext.Provider value={{ role: "Member", authenticated: true }}>
        <RowActions />
      </AuthContext.Provider>,
    );
    expect(screen.getByRole("button", { name: "Delete" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Mute" })).toBeEnabled();
  });

  it("disables Create label with a viewer tooltip in AnnotationLabelEmpty when canWrite is false", () => {
    renderWithRole(
      <AnnotationLabelEmpty onCreateClick={vi.fn()} canWrite={false} />,
      "Viewer",
    );
    const btn = screen.getByRole("button", { name: "Create label" });
    expect(btn).toBeDisabled();
    expect(btn.parentElement).toHaveAttribute(
      "aria-label",
      "Viewers can't create annotation labels. Ask a workspace admin for Member access.",
    );
  });

  it("disables TagEditor in list mode when readOnly is true", () => {
    renderWithRole(
      <TagEditor
        projectId="p1"
        projectName="Observe Proj"
        tags={["prod"]}
        variant="list"
        readOnly
      />,
      "Viewer",
    );
    const btn = screen.getByRole("button", { name: "Edit project tags" });
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute(
      "data-disabled-reason",
      "Viewers can't edit project tags. Ask a workspace admin for Member access.",
    );
  });
});
