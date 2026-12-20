import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { htmlTreeAsString } from "@sentry/core";
import { replayIntegration } from "@sentry-internal/replay";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  userEvent,
} from "src/utils/test-utils";
import { createSentryReplay } from "src/utils/sentry-replay";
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

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn((options) => ({ name: "Replay", options })),
}));

const BLOCKED = "[data-sentry-block], .ph-no-capture";

// A ui.click recording event as Sentry Replay builds it: the clicked element
// is the nearest button or link around the target, and the message is
// written from the live element by htmlTreeAsString, as Replay calls it. The
// node is what Replay copies for an element it records in full (its class,
// title and text), the most it can carry.
const replayClick = (target) => {
  const element = target.closest("button,a") || target;
  const attributes = { class: element.getAttribute("class") };
  if (element.hasAttribute("title")) {
    attributes.title = element.getAttribute("title");
  }
  return {
    type: 5,
    timestamp: 1,
    data: {
      tag: "breadcrumb",
      payload: {
        timestamp: 1,
        type: "default",
        category: "ui.click",
        message: htmlTreeAsString(element, { maxStringLength: 200 }),
        data: {
          nodeId: 7,
          node: {
            id: 7,
            tagName: element.tagName.toLowerCase(),
            textContent: element.textContent,
            attributes,
          },
        },
      },
    },
  };
};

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
    // Sentry Replay's block attribute and the PostHog recorder's default
    // block class, both on the element that shows the link: each recorder
    // keeps only its size and class.
    expect(link).toHaveAttribute("data-sentry-block", "");
    expect(link).toHaveClass("ph-no-capture");
    expect(link).not.toHaveAttribute("title");
    expect(link).not.toHaveAttribute("aria-label");
    // Nothing around it is blocked, and the Copy button stays recorded
    // beside it.
    expect(link.parentElement.closest(BLOCKED)).toBeNull();
    const copy = screen.getByRole("button", { name: "Copy" });
    expect(copy.closest(BLOCKED)).toBeNull();
    expect(copy.parentElement).toBe(link.parentElement);
  });

  it("shows the whole share link, wrapped rather than cut off", async () => {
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
    // The whole address is the element's text.
    expect(link).toHaveTextContent(
      `${window.location.origin}/shared/synthetic-replay-token`,
    );
    // Not MUI's noWrap, which keeps it on one line cut off with an ellipsis.
    expect(link).not.toHaveClass("MuiTypography-noWrap");
    expect(getComputedStyle(link).textOverflow).not.toBe("ellipsis");
    expect(getComputedStyle(link).whiteSpace).not.toBe("nowrap");
    // Both block marks, and no title or label repeating the link.
    expect(link).toHaveAttribute("data-sentry-block", "");
    expect(link).toHaveClass("ph-no-capture");
    expect(link).not.toHaveAttribute("title");
    expect(link).not.toHaveAttribute("aria-label");
  });

  it("sends a click on the share link to Replay without the link", async () => {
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
    // No title: Replay writes an element's title into its click breadcrumb
    // from the live element, which the block does not reach.
    expect(link).not.toHaveAttribute("title");
    const targets = [];
    const onClick = (event) => targets.push(event.target);
    document.addEventListener("click", onClick);
    fireEvent.click(link);
    document.removeEventListener("click", onClick);
    expect(targets).toHaveLength(1);
    expect(targets[0]).toBe(link);

    createSentryReplay();
    const { beforeAddRecordingEvent } =
      vi.mocked(replayIntegration).mock.calls.at(-1)[0];
    const click = replayClick(targets[0]);
    const recorded = beforeAddRecordingEvent(click);
    expect(recorded.data.payload.message).toBe(click.data.payload.message);
    expect(recorded.data.payload.message).toContain(".ph-no-capture");
    expect(JSON.stringify(recorded)).not.toContain("synthetic-replay-token");

    // A blocked element that does carry a title: the breadcrumb leaves the
    // title out of its message and node.
    link.setAttribute("title", link.textContent);
    const titled = replayClick(link);
    expect(titled.data.payload.message).toContain("synthetic-replay-token");
    const scrubbed = beforeAddRecordingEvent(titled);
    const { message, data } = scrubbed.data.payload;
    expect(message).not.toContain("title=");
    expect(data.node.attributes).toEqual({ class: link.getAttribute("class") });
    expect(JSON.stringify(scrubbed)).not.toContain("synthetic-replay-token");
  });

  it("keeps the people with access list recorded in session replay", async () => {
    mocks.useCreateSharedLink.mockReturnValue({
      mutate: createMutate,
      isPending: false,
      data: {
        data: {
          result: {
            id: "link-created",
            token: "synthetic-replay-token",
            access_type: "restricted",
            access_list: [{ id: "access-1", email: "viewer@example.com" }],
          },
        },
      },
    });
    mocks.useGetSharedLinkDetail.mockReturnValue({
      data: {
        id: "link-created",
        access_list: [{ id: "access-1", email: "viewer@example.com" }],
      },
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    });

    renderDialog();

    const link = await screen.findByText(/\/shared\/synthetic-replay-token/);
    expect(link).toHaveAttribute("data-sentry-block");
    expect(link).toHaveClass("ph-no-capture");
    // Only the link is blocked: an invited address is not a link value.
    const email = screen.getByText("viewer@example.com");
    expect(email.closest("[data-sentry-block], .ph-no-capture")).toBeNull();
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
