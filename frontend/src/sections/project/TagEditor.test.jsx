import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

const axiosGetMock = vi.hoisted(() => vi.fn());
const axiosPatchMock = vi.hoisted(() => vi.fn());
const fetchAllObserveProjectsMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGetMock, patch: axiosPatchMock },
  endpoints: {
    project: { projectExperimentDetail: (id) => `/tracer/project/${id}/` },
  },
}));

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: fetchAllObserveProjectsMock,
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

import TagEditor from "./TagEditor";

const LIST_KEY = ["observe-projects", { page: 0 }];

const makeClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });

const renderWithClient = (ui, queryClient = makeClient()) => ({
  queryClient,
  ...render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  ),
});

// A grid row as ObserveListView renders it: tags come from the cached list
// page, and the list query itself never fetches in these tests.
const ListFedRow = ({ projectId }) => {
  const { data } = useQuery({
    queryKey: LIST_KEY,
    queryFn: () => new Promise(() => {}),
    enabled: false,
  });
  const row = data?.rows.find((r) => r.id === projectId);
  return <TagEditor projectId={projectId} tags={row?.tags ?? []} />;
};
ListFedRow.propTypes = { projectId: PropTypes.string.isRequired };

const seedList = (queryClient) =>
  queryClient.setQueryData(LIST_KEY, {
    rows: [
      { id: "p1", tags: ["prod"] },
      { id: "p2", tags: ["other"] },
    ],
    totalRows: 2,
  });

const detailCalls = () =>
  axiosGetMock.mock.calls.filter(([url]) =>
    String(url).startsWith("/tracer/project/"),
  );

// Chips are the inline display; the popover list renders in a portal.
const chipLabels = (container) =>
  Array.from(container.querySelectorAll(".MuiChip-label")).map(
    (el) => el.textContent,
  );

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const addTagFromPopover = async (container, tag) => {
  fireEvent.click(container.querySelector(".MuiChip-label"));
  fireEvent.click(await screen.findByText(tag));
};

describe("TagEditor", () => {
  beforeEach(() => {
    axiosGetMock.mockReset();
    axiosPatchMock.mockReset();
    fetchAllObserveProjectsMock.mockReset();
    fetchAllObserveProjectsMock.mockResolvedValue([
      { id: "p1", tags: ["prod"] },
      { id: "p2", tags: ["staging"] },
    ]);
    vi.mocked(enqueueSnackbar).mockClear();
  });

  it("renders a grid row's tags from the list without reading the project", async () => {
    const { container } = renderWithClient(
      <TagEditor projectId="p1" tags={["prod", "beta"]} />,
    );

    expect(chipLabels(container)).toEqual(["prod", "beta"]);
    // Give any stray query a chance to fire before asserting it did not.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(detailCalls()).toHaveLength(0);
  });

  it("renders no chips and reads nothing when the list row has no tags", async () => {
    const { container } = renderWithClient(
      <TagEditor projectId="p1" tags={[]} />,
    );

    expect(chipLabels(container)).toEqual([]);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(detailCalls()).toHaveLength(0);
  });

  it("reads the project once when no list tags are passed (project header)", async () => {
    axiosGetMock.mockResolvedValue({
      data: { status: true, result: { id: "p1", tags: ["header-tag"] } },
    });

    renderWithClient(<TagEditor projectId="p1" />);

    expect(await screen.findByText("header-tag")).toBeInTheDocument();
    expect(detailCalls()).toEqual([["/tracer/project/p1/"]]);
  });

  it("keeps a header's queued second save on screen when the first save lands", async () => {
    axiosGetMock
      .mockResolvedValueOnce({
        data: { status: true, result: { id: "p1", tags: ["x"] } },
      })
      .mockResolvedValue({
        data: { status: true, result: { id: "p1", tags: ["x", "a", "b"] } },
      });
    fetchAllObserveProjectsMock.mockResolvedValue([
      { id: "p9", tags: ["a", "b"] },
    ]);
    const first = deferred();
    const second = deferred();
    axiosPatchMock
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { container, queryClient } = renderWithClient(
      <TagEditor projectId="p1" />,
    );
    // The header shows its tags from the shared detail (two chips, then "+N").
    const headerTags = () =>
      queryClient.getQueryData(["project-detail", "p1"])?.data?.result?.tags;
    await waitFor(() => expect(chipLabels(container)).toEqual(["x"]));

    await addTagFromPopover(container, "a");
    fireEvent.click(await screen.findByText("b"));
    await waitFor(() => expect(headerTags()).toEqual(["x", "a", "b"]));
    expect(chipLabels(container)).toEqual(["x", "a"]);
    expect(container).toHaveTextContent("+1");
    // Saves for one project run one after another.
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(1));

    first.resolve({
      data: { status: true, result: { id: "p1", tags: ["x", "a"] } },
    });
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(2));
    expect(axiosPatchMock.mock.calls[1]).toEqual([
      "/tracer/project/p1/tags/",
      { tags: ["x", "a", "b"] },
    ]);
    // The first save's result neither replaces nor refetches the tags the
    // queued save is about to write.
    expect(headerTags()).toEqual(["x", "a", "b"]);
    expect(detailCalls()).toHaveLength(1);

    second.resolve({
      data: { status: true, result: { id: "p1", tags: ["x", "a", "b"] } },
    });
    await waitFor(() => expect(detailCalls()).toHaveLength(2));
    await waitFor(() => expect(headerTags()).toEqual(["x", "a", "b"]));
  });

  it("does not revert a header's queued second save when the first save fails", async () => {
    axiosGetMock
      .mockResolvedValueOnce({
        data: { status: true, result: { id: "p1", tags: ["x"] } },
      })
      .mockResolvedValue({
        data: { status: true, result: { id: "p1", tags: ["x", "a", "b"] } },
      });
    fetchAllObserveProjectsMock.mockResolvedValue([
      { id: "p9", tags: ["a", "b"] },
    ]);
    const first = deferred();
    const second = deferred();
    axiosPatchMock
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    const { container, queryClient } = renderWithClient(
      <TagEditor projectId="p1" />,
    );
    const headerTags = () =>
      queryClient.getQueryData(["project-detail", "p1"])?.data?.result?.tags;
    await waitFor(() => expect(chipLabels(container)).toEqual(["x"]));

    await addTagFromPopover(container, "a");
    fireEvent.click(await screen.findByText("b"));
    await waitFor(() => expect(headerTags()).toEqual(["x", "a", "b"]));

    first.reject(new Error("Request failed with status 500"));
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(2));
    expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to update tags", {
      variant: "error",
    });
    // The queued save's tags stay; no revert to the pre-edit ["x"].
    expect(headerTags()).toEqual(["x", "a", "b"]);
    expect(detailCalls()).toHaveLength(1);

    second.resolve({
      data: { status: true, result: { id: "p1", tags: ["x", "a", "b"] } },
    });
    await waitFor(() => expect(detailCalls()).toHaveLength(2));
    await waitFor(() => expect(headerTags()).toEqual(["x", "a", "b"]));
  });

  it("keeps the header disabled until its tags have loaded, so a save cannot drop them", async () => {
    const firstRead = deferred();
    axiosGetMock.mockReturnValueOnce(firstRead.promise);

    const { container } = renderWithClient(
      <TagEditor projectId="p1" />,
    );
    const editArea = () => container.querySelector('[aria-label="Edit tags"]');
    await waitFor(() => expect(detailCalls()).toHaveLength(1));
    expect(editArea()).toHaveAttribute("aria-disabled", "true");

    // Clicking before the read lands opens nothing and saves nothing.
    fireEvent.click(editArea());
    expect(screen.queryByPlaceholderText("Search tags")).toBeNull();
    expect(axiosPatchMock).not.toHaveBeenCalled();

    firstRead.resolve({
      data: { status: true, result: { id: "p1", tags: ["prod"] } },
    });
    await waitFor(() =>
      expect(editArea()).toHaveAttribute("aria-disabled", "false"),
    );
    expect(chipLabels(container)).toEqual(["prod"]);
  });

  it("updates a cached project detail when a grid row saves", async () => {
    axiosPatchMock.mockResolvedValue({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    const queryClient = makeClient();
    seedList(queryClient);
    queryClient.setQueryData(["project-detail", "p1"], {
      data: { status: true, result: { id: "p1", name: "Shop", tags: ["prod"] } },
    });

    const { container } = renderWithClient(
      <ListFedRow projectId="p1" />,
      queryClient,
    );
    await addTagFromPopover(container, "staging");

    await waitFor(() =>
      expect(
        queryClient.getQueryData(["project-detail", "p1"]).data.result,
      ).toEqual({ id: "p1", name: "Shop", tags: ["prod", "staging"] }),
    );
  });

  it("shows a list-fed row's save while pending and after it lands, without refetching the list", async () => {
    const patch = deferred();
    axiosPatchMock.mockReturnValue(patch.promise);
    const queryClient = makeClient();
    seedList(queryClient);

    const { container } = renderWithClient(
      <ListFedRow projectId="p1" />,
      queryClient,
    );
    expect(chipLabels(container)).toEqual(["prod"]);

    await addTagFromPopover(container, "staging");

    await waitFor(() =>
      expect(axiosPatchMock).toHaveBeenCalledWith("/tracer/project/p1/tags/", {
        tags: ["prod", "staging"],
      }),
    );
    expect(chipLabels(container)).toEqual(["prod", "staging"]);

    patch.resolve({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });

    await waitFor(() =>
      expect(queryClient.getQueryData(LIST_KEY).rows).toEqual([
        { id: "p1", tags: ["prod", "staging"] },
        { id: "p2", tags: ["other"] },
      ]),
    );
    expect(chipLabels(container)).toEqual(["prod", "staging"]);
    // A grid row creates no project detail entry of its own.
    expect(queryClient.getQueryData(["project-detail", "p1"])).toBeUndefined();
    // The list is marked stale, not refetched at once (a lagging replica
    // could put the old tags back).
    await waitFor(() =>
      expect(queryClient.getQueryState(LIST_KEY).isInvalidated).toBe(true),
    );
    expect(queryClient.isFetching({ queryKey: ["observe-projects"] })).toBe(0);
    expect(detailCalls()).toHaveLength(0);
  });

  it("drops a list refetch started before the save so it cannot restore the old tags", async () => {
    const patch = deferred();
    axiosPatchMock.mockReturnValue(patch.promise);
    const queryClient = makeClient();
    seedList(queryClient);

    const { container } = renderWithClient(
      <ListFedRow projectId="p1" />,
      queryClient,
    );

    await addTagFromPopover(container, "staging");
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(1));

    // A list refetch (e.g. on window focus) starts while the save is pending
    // and will answer with the pre-save tags.
    const staleRead = deferred();
    const refetch = queryClient
      .fetchQuery({ queryKey: LIST_KEY, queryFn: () => staleRead.promise })
      .catch(() => "cancelled");

    patch.resolve({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    await expect(refetch).resolves.toBe("cancelled");

    staleRead.resolve({
      rows: [
        { id: "p1", tags: ["prod"] },
        { id: "p2", tags: ["other"] },
      ],
      totalRows: 2,
    });
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(queryClient.getQueryData(LIST_KEY).rows[0]).toEqual({
      id: "p1",
      tags: ["prod", "staging"],
    });
    expect(chipLabels(container)).toEqual(["prod", "staging"]);
  });

  it("keeps a saved tag on a row whose list value cannot be patched (placeholder page)", async () => {
    axiosPatchMock.mockResolvedValue({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    // A fixed tags array stands in for the previous page kept on screen as
    // placeholder data: no cache patch reaches it.
    const placeholderTags = ["prod"];

    const { container } = renderWithClient(
      <TagEditor projectId="p1" tags={placeholderTags} />,
    );

    await addTagFromPopover(container, "staging");

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(chipLabels(container)).toEqual(["prod", "staging"]),
    );
    // Still shown once the save has fully settled.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(chipLabels(container)).toEqual(["prod", "staging"]);
  });

  it("puts a list-fed row back to the list's tags and reports it when the save fails", async () => {
    const patch = deferred();
    axiosPatchMock.mockReturnValue(patch.promise);
    const queryClient = makeClient();
    seedList(queryClient);

    const { container } = renderWithClient(
      <ListFedRow projectId="p1" />,
      queryClient,
    );

    await addTagFromPopover(container, "staging");
    await waitFor(() =>
      expect(chipLabels(container)).toEqual(["prod", "staging"]),
    );

    patch.reject(new Error("Request failed with status 500"));

    await waitFor(() => expect(chipLabels(container)).toEqual(["prod"]));
    expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to update tags", {
      variant: "error",
    });
    expect(queryClient.getQueryData(LIST_KEY).rows[0]).toEqual({
      id: "p1",
      tags: ["prod"],
    });
  });
});
