import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ShareDialog from "./ShareDialog";

const mocks = vi.hoisted(() => ({
  useGetSharedLinks: vi.fn(),
  useGetSharedLinkDetail: vi.fn(),
  useCreateSharedLink: vi.fn(),
  useUpdateSharedLink: vi.fn(),
  useAddSharedLinkAccess: vi.fn(),
  useRemoveSharedLinkAccess: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/api/shared-links", () => ({
  useGetSharedLinks: mocks.useGetSharedLinks,
  useGetSharedLinkDetail: mocks.useGetSharedLinkDetail,
  useCreateSharedLink: mocks.useCreateSharedLink,
  useUpdateSharedLink: mocks.useUpdateSharedLink,
  useAddSharedLinkAccess: mocks.useAddSharedLinkAccess,
  useRemoveSharedLinkAccess: mocks.useRemoveSharedLinkAccess,
}));

const activeLink = {
  id: "link-1",
  resource_type: "dashboard",
  resource_id: "dash-1",
  token: "tok-abc",
  access_type: "restricted",
  is_active: true,
  expires_at: null,
};

function renderDialog() {
  return render(
    <ShareDialog
      open
      onClose={vi.fn()}
      resourceType="dashboard"
      resourceId="dash-1"
    />,
  );
}

describe("ShareDialog link expiration control", () => {
  let updateMutate;
  let refetchLinks;

  beforeEach(() => {
    updateMutate = vi.fn();
    refetchLinks = vi.fn().mockResolvedValue({ data: [activeLink], isSuccess: true });
    vi.clearAllMocks();

    mocks.useGetSharedLinks.mockReturnValue({
      data: [activeLink],
      isLoading: false,
      isError: false,
      dataUpdatedAt: 1000,
      refetch: refetchLinks,
    });
    mocks.useGetSharedLinkDetail.mockReturnValue({
      data: { ...activeLink, access_list: [] },
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });
    mocks.useCreateSharedLink.mockReturnValue({
      mutate: vi.fn(),
      mutateAsync: vi.fn(),
      isPending: false,
      data: null,
    });
    mocks.useUpdateSharedLink.mockReturnValue({
      mutate: updateMutate,
      mutateAsync: vi.fn(),
      isPending: false,
      reset: vi.fn(),
    });
    mocks.useAddSharedLinkAccess.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    });
    mocks.useRemoveSharedLinkAccess.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    });
  });

  it("shows Never expires when the link has no expires_at", () => {
    renderDialog();
    const select = screen.getByLabelText("Link expiration");
    expect(select).toHaveValue("never");
    expect(screen.getByText("Never expires")).toBeInTheDocument();
  });

  it("displays an existing server expires_at timestamp", () => {
    mocks.useGetSharedLinks.mockReturnValue({
      data: [{ ...activeLink, expires_at: "2027-01-15T00:00:00Z" }],
      isLoading: false,
      isError: false,
      dataUpdatedAt: 1000,
      refetch: refetchLinks,
    });

    renderDialog();
    const select = screen.getByLabelText("Link expiration");
    expect(select).toHaveValue("custom");
    expect(screen.getAllByText("Expires Jan 15, 2027").length).toBeGreaterThan(0);
  });

  it("patches expires_at when selecting a preset and updates after server confirmation", () => {
    updateMutate.mockImplementation((payload, { onSuccess }) => {
      onSuccess({
        data: { result: { ...activeLink, expires_at: payload.expires_at } },
      });
    });

    renderDialog();
    const before = Date.now();
    const select = screen.getByLabelText("Link expiration");
    fireEvent.change(select, { target: { value: "7d" } });

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const [payload] = updateMutate.mock.calls[0];
    expect(payload.id).toBe("link-1");
    expect(typeof payload.expires_at).toBe("string");
    const deltaDays = (Date.parse(payload.expires_at) - before) / (24 * 60 * 60 * 1000);
    expect(deltaDays).toBeGreaterThan(6.9);
    expect(deltaDays).toBeLessThan(7.1);
    expect(select).toHaveValue("7d");
  });

  it("patches expires_at: null when clearing an existing expiration", () => {
    const expiringLink = { ...activeLink, expires_at: "2027-01-15T00:00:00Z" };
    mocks.useGetSharedLinks.mockReturnValue({
      data: [expiringLink],
      isLoading: false,
      isError: false,
      dataUpdatedAt: 1000,
      refetch: refetchLinks,
    });
    updateMutate.mockImplementation((_payload, { onSuccess }) => {
      onSuccess({ data: { result: { ...expiringLink, expires_at: null } } });
    });

    renderDialog();
    const select = screen.getByLabelText("Link expiration");
    fireEvent.change(select, { target: { value: "never" } });

    expect(updateMutate).toHaveBeenCalledWith(
      { id: "link-1", expires_at: null },
      expect.any(Object),
    );
    expect(select).toHaveValue("never");
    expect(screen.getByText("Never expires")).toBeInTheDocument();
  });

  it("rereads the server state when updating expires_at fails", async () => {
    updateMutate.mockImplementation((_payload, { onError }) => {
      onError(new Error("network"));
    });

    renderDialog();
    const select = screen.getByLabelText("Link expiration");
    fireEvent.change(select, { target: { value: "30d" } });

    await waitFor(() => {
      expect(refetchLinks).toHaveBeenCalled();
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Couldn't confirm the expiration change. Showing the current setting.",
        { variant: "warning" },
      );
    });
  });
});
