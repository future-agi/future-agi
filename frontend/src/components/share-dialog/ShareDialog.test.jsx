import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { render, screen, waitFor, userEvent } from "src/utils/test-utils";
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

function renderDialog() {
  return render(
    <ShareDialog
      open
      onClose={vi.fn()}
      resourceType="trace"
      resourceId="trace-123"
    />,
  );
}

describe("ShareDialog", () => {
  let createMutate;
  let updateMutate;
  let addAccessMutate;
  let removeAccessMutate;

  beforeEach(() => {
    createMutate = vi.fn();
    updateMutate = vi.fn();
    addAccessMutate = vi.fn();
    removeAccessMutate = vi.fn();
    vi.clearAllMocks();

    mocks.useGetSharedLinks.mockReturnValue({
      data: [],
      isLoading: false,
      isError: false,
      refetch: vi.fn().mockResolvedValue({ data: [], isSuccess: true }),
    });
    mocks.useGetSharedLinkDetail.mockReturnValue({
      data: null,
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });
    mocks.useCreateSharedLink.mockReturnValue({
      mutate: createMutate,
      isPending: false,
      data: null,
    });
    mocks.useUpdateSharedLink.mockReturnValue({
      mutate: updateMutate,
      isPending: false,
    });
    mocks.useAddSharedLinkAccess.mockReturnValue({
      mutate: addAccessMutate,
      isPending: false,
    });
    mocks.useRemoveSharedLinkAccess.mockReturnValue({
      mutate: removeAccessMutate,
      isPending: false,
    });
  });

  it("uses a just-created link for invite mutations before the list refetch lands", async () => {
    mocks.useCreateSharedLink.mockReturnValue({
      mutate: createMutate,
      isPending: false,
      data: {
        data: {
          result: {
            id: "link-created",
            token: "created-token",
            access_type: "restricted",
            access_list: [],
          },
        },
      },
    });

    renderDialog();

    await waitFor(() =>
      expect(createMutate).toHaveBeenCalledWith({
        resource_type: "trace",
        resource_id: "trace-123",
        access_type: "restricted",
      }),
    );
    expect(screen.getByText(/\/shared\/created-token/)).toBeInTheDocument();

    addAccessMutate.mockImplementation((_payload, options) => {
      options?.onSuccess?.({
        data: {
          result: [{ id: "access-created", email: "viewer@example.com" }],
        },
      });
    });

    const user = userEvent.setup();
    await user.type(
      screen.getByPlaceholderText("name@email.com"),
      "viewer@example.com",
    );
    await user.click(screen.getByRole("button", { name: "Invite" }));

    expect(addAccessMutate).toHaveBeenCalledWith(
      {
        linkId: "link-created",
        emails: ["viewer@example.com"],
      },
      expect.objectContaining({
        onSuccess: expect.any(Function),
        onError: expect.any(Function),
      }),
    );
    expect(screen.getByText("People with access (1)")).toBeInTheDocument();
    expect(screen.getByText("viewer@example.com")).toBeInTheDocument();
  });

  it("keeps the share link out of session replay", async () => {
    mocks.useCreateSharedLink.mockReturnValue({
      mutate: createMutate,
      isPending: false,
      data: {
        data: {
          result: {
            id: "link-created",
            token: "synthetic-replay-token",
            access_type: "restricted",
            access_list: [],
          },
        },
      },
    });

    renderDialog();

    const link = await screen.findByText(/\/shared\/synthetic-replay-token/);
    // The PostHog recorder's default block class: replay records neither the
    // text nor the title attribute of this element.
    expect(link).toHaveClass("ph-no-capture");
    expect(link).toHaveAttribute(
      "title",
      expect.stringContaining("/shared/synthetic-replay-token"),
    );
  });

  it("does not optimistically add an invite when no tokenized link exists yet", async () => {
    mocks.useCreateSharedLink.mockReturnValue({
      mutate: createMutate,
      isPending: true,
      data: null,
    });

    renderDialog();

    const user = userEvent.setup();
    await user.type(
      screen.getByPlaceholderText("name@email.com"),
      "pending@example.com",
    );
    await user.keyboard("{Enter}");

    expect(addAccessMutate).not.toHaveBeenCalled();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Share link is still being generated",
      { variant: "warning" },
    );
    expect(screen.queryByText("pending@example.com")).not.toBeInTheDocument();
  });

  it("updates access mode through the created link before refetch", async () => {
    mocks.useCreateSharedLink.mockReturnValue({
      mutate: createMutate,
      isPending: false,
      data: {
        data: {
          result: {
            id: "link-created",
            token: "created-token",
            access_type: "restricted",
            access_list: [],
          },
        },
      },
    });

    renderDialog();

    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: /Anyone with the link/i }),
    );

    expect(updateMutate).toHaveBeenCalledWith(
      { id: "link-created", access_type: "public" },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("removes server access through the active shared link id", async () => {
    const activeLink = {
      id: "link-active",
      token: "active-token",
      access_type: "restricted",
      is_active: true,
      access_list: [
        {
          id: "access-viewer",
          email: "viewer@example.com",
        },
      ],
    };
    mocks.useGetSharedLinks.mockReturnValue({
      data: [activeLink],
      isLoading: false,
      isError: false,
    });
    mocks.useGetSharedLinkDetail.mockReturnValue({
      data: activeLink,
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });

    renderDialog();

    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", {
        name: "Remove access for viewer@example.com",
      }),
    );

    expect(removeAccessMutate).toHaveBeenCalledWith(
      {
        linkId: "link-active",
        accessId: "access-viewer",
      },
      expect.objectContaining({
        onSuccess: expect.any(Function),
        onError: expect.any(Function),
      }),
    );
  });
});
