import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import SelectWorkspace from "./SelectWorkspace";

const h = vi.hoisted(() => ({ query: {}, refetch: vi.fn() }));
vi.mock("@tanstack/react-query", () => ({
  useMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => h.query,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "w1",
    currentWorkspaceDisplayName: "Production",
    updateWorkspaceName: vi.fn(),
  }),
}));
vi.mock("src/utils/Mixpanel", () => ({ Events: {}, trackEvent: vi.fn() }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/prototype", () => ({ isPrototypeMode: () => false }));

function mount() {
  render(
    <MemoryRouter>
      <SelectWorkspace
        open
        anchorEl={document.body}
        setOpen={vi.fn()}
        ref={{ current: null }}
      />
    </MemoryRouter>,
  );
  return within(screen.getByRole("group", { name: "Workspaces" }));
}

beforeEach(() => {
  h.refetch.mockReset();
  h.query = {
    data: undefined,
    isError: true,
    isOrgUnavailable: false,
    isPending: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
    refetch: h.refetch,
  };
});
afterEach(cleanup);

describe("workspace directory recovery", () => {
  it("explains a failed list and retries without closing the flyout", async () => {
    let finish;
    h.refetch.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const list = mount();
    expect(list.getByRole("alert")).toHaveTextContent(
      "Couldn't load workspaces.",
    );
    expect(
      list.queryByText("No workspaces available."),
    ).not.toBeInTheDocument();
    expect(
      list.getByRole("button", { name: "Create workspace" }),
    ).toBeVisible();

    await userEvent.click(list.getByRole("button", { name: "Try again" }));
    await userEvent.click(list.getByRole("button", { name: "Trying again…" }));
    expect(h.refetch).toHaveBeenCalledTimes(1);

    h.query = {
      ...h.query,
      isError: false,
      data: [{ id: "w1", name: "Production" }],
    };
    await act(async () => finish());
    expect(list.getByRole("button", { name: "Production" })).toBeVisible();
    expect(list.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("distinguishes a successful empty list from a failed request", () => {
    h.query = { ...h.query, isError: false, data: [] };
    const list = mount();
    expect(list.getByText("No workspaces available.")).toBeVisible();
    expect(list.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      list.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    expect(
      list.getByRole("button", { name: "Create workspace" }),
    ).toBeVisible();
  });

  it("does not offer a retry while the organization is unavailable", () => {
    h.query.isOrgUnavailable = true;
    const list = mount();
    expect(list.getByRole("alert")).toHaveTextContent(
      "Couldn't load workspaces.",
    );
    expect(
      list.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
  });
});
