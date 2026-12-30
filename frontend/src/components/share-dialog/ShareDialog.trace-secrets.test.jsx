import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
  act,
} from "src/utils/test-utils";
import ShareDialog from "./ShareDialog";

const mocks = vi.hoisted(() => ({
  useGetSharedLinks: vi.fn(),
  useGetSharedLinkDetail: vi.fn(),
  useCreateSharedLink: vi.fn(),
  useUpdateSharedLink: vi.fn(),
  useAddSharedLinkAccess: vi.fn(),
  useRemoveSharedLinkAccess: vi.fn(),
}));
vi.mock("src/api/shared-links", () => mocks);
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const link = {
  id: "link-1",
  resource_type: "trace",
  resource_id: "trace-1",
  token: null,
  access_type: "public",
  is_active: true,
};
let query;
let create;
let update;
let lifecycleRequests;
const dialog = (props = {}) => (
  <ShareDialog
    open
    onClose={vi.fn()}
    resourceType="trace"
    resourceId="trace-1"
    {...props}
  />
);

beforeEach(() => {
  vi.clearAllMocks();
  query = {
    data: [link],
    isLoading: false,
    isError: false,
    dataUpdatedAt: 1,
    refetch: vi.fn(async () => ({ data: query.data, isError: false })),
  };
  create = {
    mutate: vi.fn(),
    mutateAsync: vi.fn().mockResolvedValue({
      data: { result: { ...link, id: "fresh-link", token: "synthetic-fresh" } },
    }),
    reset: vi.fn(),
    data: null,
  };
  lifecycleRequests = [];
  update = {
    mutate: vi.fn(),
    mutateAsync: vi.fn(
      () =>
        new Promise((resolve, reject) => {
          lifecycleRequests.push({ resolve, reject });
        }),
    ),
    reset: vi.fn(),
  };
  mocks.useGetSharedLinks.mockImplementation(() => query);
  mocks.useCreateSharedLink.mockImplementation(() => create);
  mocks.useUpdateSharedLink.mockImplementation(() => update);
  mocks.useGetSharedLinkDetail.mockReturnValue({
    data: { ...link, access_list: [] },
  });
  mocks.useAddSharedLinkAccess.mockReturnValue({ mutate: vi.fn() });
  mocks.useRemoveSharedLinkAccess.mockReturnValue({ mutate: vi.fn() });
});

it("does not rotate on open; confirms explicit new link and retains issuance through refetch", async () => {
  const view = render(dialog());
  const rotate = await screen.findByRole("button", { name: "Create new link" });
  await waitFor(() => expect(rotate).toBeEnabled());
  expect(create.mutate).not.toHaveBeenCalled();
  expect(update.mutateAsync).not.toHaveBeenCalled();
  fireEvent.click(rotate);
  const confirm = screen.getByRole("dialog", { name: "Create new link?" });
  expect(
    within(confirm).getByText(/old link will stop working/i),
  ).toBeInTheDocument();
  fireEvent.click(
    within(confirm).getByRole("button", { name: "Create new link" }),
  );
  expect(update.mutateAsync).toHaveBeenCalledWith({
    id: link.id,
    operation: "rotate",
  });
  await act(async () =>
    lifecycleRequests[0].resolve({
      data: { result: { ...link, token: "synthetic-once" } },
    }),
  );
  query = { ...query, data: [{ ...link }], dataUpdatedAt: Date.now() + 1000 };
  view.rerender(dialog());
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Copy" })).toBeEnabled(),
  );
  expect(
    screen.getByText(`${window.location.origin}/shared/synthetic-once`),
  ).toBeInTheDocument();
});

it("retains a newly created token when the list replaces it with redacted metadata", async () => {
  create.data = { data: { result: { ...link, token: "synthetic-created" } } };
  const view = render(dialog());
  query = { ...query, data: [{ ...link }], dataUpdatedAt: Date.now() + 1000 };
  view.rerender(dialog());
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Copy" })).toBeEnabled(),
  );
  expect(
    screen.getByText(`${window.location.origin}/shared/synthetic-created`),
  ).toBeInTheDocument();
});

it("confirms revoke, disables the old link immediately and never auto-creates after revoke", async () => {
  query.data = [{ ...link, token: "synthetic-old" }];
  const view = render(dialog());
  const revoke = await screen.findByRole("button", { name: "Revoke link" });
  await waitFor(() => expect(revoke).toBeEnabled());
  fireEvent.click(revoke);
  expect(update.mutateAsync).not.toHaveBeenCalled();
  const confirm = screen.getByRole("dialog", { name: "Revoke link?" });
  fireEvent.click(within(confirm).getByRole("button", { name: "Revoke link" }));
  await act(async () => lifecycleRequests[0].resolve({ data: { result: {} } }));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled(),
  );
  expect(screen.queryByText(/shared\/synthetic-old/)).not.toBeInTheDocument();
  query = { ...query, data: [], dataUpdatedAt: Date.now() + 1000 };
  view.rerender(dialog());
  fireEvent.click(screen.getByRole("button", { name: "Recheck" }));
  await act(async () => {});
  expect(create.mutate).not.toHaveBeenCalled();
});

it.each(["revoked", "inactive"])(
  "requires confirmation to create a fresh restricted link when %s",
  async (state) => {
    if (state === "inactive") query.data = [{ ...link, is_active: false }];
    else
      create.data = { data: { result: { ...link, token: "synthetic-old" } } };
    render(dialog());
    if (state === "revoked") {
      const revoke = await screen.findByRole("button", { name: "Revoke link" });
      await waitFor(() => expect(revoke).toBeEnabled());
      fireEvent.click(revoke);
      fireEvent.click(
        within(screen.getByRole("dialog", { name: "Revoke link?" })).getByRole(
          "button",
          { name: "Revoke link" },
        ),
      );
      await act(async () =>
        lifecycleRequests[0].resolve({ data: { result: {} } }),
      );
    }
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled(),
    );
    expect(screen.queryByText(/shared\/synthetic-old/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Revoke link" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Anyone with the link/ }),
    ).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(await screen.findByRole("button", { name: "Recheck" }));
    await act(async () => {});
    expect(create.mutate).not.toHaveBeenCalled();
    expect(create.mutateAsync).not.toHaveBeenCalled();
    const fresh = screen.getByRole("button", { name: "Create new link" });
    await waitFor(() => expect(fresh).toBeEnabled());
    fireEvent.click(fresh);
    let confirm = screen.getByRole("dialog", { name: "Create new link?" });
    expect(
      within(confirm).getByText(/revoked links will stay revoked/i),
    ).toBeInTheDocument();
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(create.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(fresh);
    confirm = screen.getByRole("dialog", { name: "Create new link?" });
    fireEvent.click(
      within(confirm).getByRole("button", { name: "Create new link" }),
    );
    await waitFor(() => expect(create.mutateAsync).toHaveBeenCalledTimes(1));
    expect(create.mutateAsync).toHaveBeenCalledWith({
      resource_type: "trace",
      resource_id: "trace-1",
      access_type: "restricted",
    });
    expect(update.mutateAsync).toHaveBeenCalledTimes(
      state === "revoked" ? 1 : 0,
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Copy" })).toBeEnabled(),
    );
    expect(
      screen.getByText(`${window.location.origin}/shared/synthetic-fresh`),
    ).toBeInTheDocument();
  },
);

it("ignores a rotation completion after switching resources", async () => {
  const view = render(dialog());
  const rotate = await screen.findByRole("button", { name: "Create new link" });
  await waitFor(() => expect(rotate).toBeEnabled());
  fireEvent.click(rotate);
  fireEvent.click(
    within(screen.getByRole("dialog", { name: "Create new link?" })).getByRole(
      "button",
      { name: "Create new link" },
    ),
  );
  view.rerender(dialog({ resourceId: "trace-2" }));
  await act(async () =>
    lifecycleRequests[0].resolve({
      data: { result: { ...link, token: "synthetic-stale" } },
    }),
  );
  expect(screen.queryByText(/synthetic-stale/)).not.toBeInTheDocument();
});

it.each(["close", "unmount"])(
  "ignores rotation completion after %s",
  async (exit) => {
    const view = render(dialog());
    const rotate = await screen.findByRole("button", {
      name: "Create new link",
    });
    await waitFor(() => expect(rotate).toBeEnabled());
    fireEvent.click(rotate);
    fireEvent.click(
      within(
        screen.getByRole("dialog", { name: "Create new link?" }),
      ).getByRole("button", { name: "Create new link" }),
    );
    const request = lifecycleRequests[0];
    if (exit === "unmount") view.unmount();
    else view.rerender(dialog({ open: false }));
    const reads = query.refetch.mock.calls.length;
    await act(async () =>
      request.resolve({
        data: { result: { ...link, token: "synthetic-late" } },
      }),
    );
    expect(query.refetch).toHaveBeenCalledTimes(reads);
    expect(screen.queryByText(/synthetic-late/)).not.toBeInTheDocument();
  },
);

it("hides a possibly invalidated bearer after a lost rotation response", async () => {
  query.data = [{ ...link, token: "synthetic-before-error" }];
  render(dialog());
  const rotate = await screen.findByRole("button", { name: "Create new link" });
  await waitFor(() => expect(rotate).toBeEnabled());
  fireEvent.click(rotate);
  fireEvent.click(
    within(screen.getByRole("dialog", { name: "Create new link?" })).getByRole(
      "button",
      { name: "Create new link" },
    ),
  );
  await act(async () =>
    lifecycleRequests[0].reject(new Error("synthetic-private-error")),
  );
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled(),
  );
  expect(
    screen.queryByText(/shared\/synthetic-before-error/),
  ).not.toBeInTheDocument();
  expect(screen.queryByText(/synthetic-private-error/)).not.toBeInTheDocument();
  expect(screen.getByText(/Couldn't confirm the change/)).toBeInTheDocument();
});

it("retains a newly created session token across redacted list refetch and offers rotate/revoke", async () => {
  const sessionLink = {
    ...link,
    id: "session-link-1",
    resource_type: "session",
    resource_id: "session-1",
    token: null,
  };
  query.data = [sessionLink];
  create.data = {
    data: {
      result: { ...sessionLink, token: "synthetic-session-created" },
    },
  };

  const view = render(
    dialog({
      resourceType: "session",
      resourceId: "session-1",
      projectId: "proj-1",
    }),
  );
  query = {
    ...query,
    data: [{ ...sessionLink }],
    dataUpdatedAt: Date.now() + 1000,
  };
  view.rerender(
    dialog({
      resourceType: "session",
      resourceId: "session-1",
      projectId: "proj-1",
    }),
  );

  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Copy" })).toBeEnabled(),
  );
  expect(
    screen.getByText(
      `${window.location.origin}/shared/synthetic-session-created`,
    ),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Create new link" }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Revoke link" }),
  ).toBeInTheDocument();
});
