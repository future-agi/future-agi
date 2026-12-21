import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  useMutation,
  useQuery,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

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
// With `listFn` the list query is live (an active observer that does not read
// on mount, staleTime Infinity), so tests can count list reads.
const ListFedRow = ({ projectId, listFn }) => {
  const { data } = useQuery({
    queryKey: LIST_KEY,
    queryFn: listFn ?? (() => new Promise(() => {})),
    enabled: Boolean(listFn),
    staleTime: Infinity,
  });
  const row = data?.rows.find((r) => r.id === projectId);
  return <TagEditor projectId={projectId} tags={row?.tags ?? []} />;
};
ListFedRow.propTypes = {
  projectId: PropTypes.string.isRequired,
  listFn: PropTypes.func,
};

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

  it("sends a queued header save to the project it was made for after a switch", async () => {
    axiosGetMock.mockImplementation((url) =>
      Promise.resolve({
        data: {
          status: true,
          result: { id: url.includes("/p2/") ? "p2" : "p1", tags: ["x"] },
        },
      }),
    );
    fetchAllObserveProjectsMock.mockResolvedValue([
      { id: "p9", tags: ["a", "b"] },
    ]);
    const first = deferred();
    axiosPatchMock
      .mockReturnValueOnce(first.promise)
      .mockResolvedValue({ data: { result: { tags: ["x", "a", "b"] } } });

    const queryClient = makeClient();
    const { container, rerender } = renderWithClient(
      <TagEditor projectId="p1" />,
      queryClient,
    );
    await waitFor(() => expect(chipLabels(container)).toEqual(["x"]));
    await addTagFromPopover(container, "a");
    fireEvent.click(await screen.findByText("b"));
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(1));

    // The header switches project while the second save is still queued.
    rerender(
      <QueryClientProvider client={queryClient}>
        <TagEditor projectId="p2" />
      </QueryClientProvider>,
    );
    first.resolve({ data: { result: { tags: ["x", "a"] } } });

    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(2));
    expect(axiosPatchMock.mock.calls[1]).toEqual([
      "/tracer/project/p1/tags/",
      { tags: ["x", "a", "b"] },
    ]);
  });

  it("does not save from a picker left open after the header switched to an unloaded project", async () => {
    const secondProject = deferred();
    axiosGetMock.mockImplementation((url) =>
      url.includes("/p2/")
        ? secondProject.promise
        : Promise.resolve({
            data: { status: true, result: { id: "p1", tags: ["x"] } },
          }),
    );
    fetchAllObserveProjectsMock.mockResolvedValue([{ id: "p9", tags: ["a"] }]);
    const queryClient = makeClient();
    const { container, rerender } = renderWithClient(
      <TagEditor projectId="p1" />,
      queryClient,
    );
    await waitFor(() => expect(chipLabels(container)).toEqual(["x"]));
    fireEvent.click(container.querySelector(".MuiChip-label"));
    await screen.findByText("a");

    rerender(
      <QueryClientProvider client={queryClient}>
        <TagEditor projectId="p2" />
      </QueryClientProvider>,
    );
    fireEvent.click(await screen.findByText("a"));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(axiosPatchMock).not.toHaveBeenCalled();
  });

  it("rolls a header back to the server's tags when a save and the one queued behind it both fail", async () => {
    // The first read answers; the follow-up read after the failures stays
    // pending, so only the rollback can set what the header shows.
    axiosGetMock
      .mockResolvedValueOnce({
        data: { status: true, result: { id: "p1", tags: ["x"] } },
      })
      .mockReturnValue(new Promise(() => {}));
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
    second.reject(new Error("Request failed with status 500"));

    // Not the first save's unsaved ["x", "a"]: what the server confirmed.
    await waitFor(() => expect(detailCalls()).toHaveLength(2));
    expect(headerTags()).toEqual(["x"]);
  });

  it("rolls a header back to the earlier save's confirmed tags when the queued save fails", async () => {
    axiosGetMock
      .mockResolvedValueOnce({
        data: { status: true, result: { id: "p1", tags: ["x"] } },
      })
      .mockReturnValue(new Promise(() => {}));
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

    first.resolve({
      data: { status: true, result: { id: "p1", tags: ["x", "a"] } },
    });
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(2));
    expect(headerTags()).toEqual(["x", "a", "b"]);
    expect(detailCalls()).toHaveLength(1);

    second.reject(new Error("Request failed with status 500"));
    // The server confirmed ["x", "a"]; the failed save's "b" is dropped.
    await waitFor(() => expect(detailCalls()).toHaveLength(2));
    expect(headerTags()).toEqual(["x", "a"]);
  });

  it("still rolls a failed header save back while another kind of save for the project is pending", async () => {
    axiosGetMock
      .mockResolvedValueOnce({
        data: { status: true, result: { id: "p1", tags: ["x"] } },
      })
      .mockReturnValue(new Promise(() => {}));
    fetchAllObserveProjectsMock.mockResolvedValue([{ id: "p9", tags: ["a"] }]);
    axiosPatchMock.mockRejectedValue(new Error("Request failed with status 500"));
    // E.g. an annotation save, whose variables also carry the projectId.
    const OtherSave = () => {
      const other = useMutation({ mutationFn: () => new Promise(() => {}) });
      React.useEffect(() => {
        other.mutate({ projectId: "p1" });
        // eslint-disable-next-line react-hooks/exhaustive-deps
      }, []);
      return null;
    };

    const { container, queryClient } = renderWithClient(
      <>
        <OtherSave />
        <TagEditor projectId="p1" />
      </>,
    );
    const headerTags = () =>
      queryClient.getQueryData(["project-detail", "p1"])?.data?.result?.tags;
    await waitFor(() => expect(chipLabels(container)).toEqual(["x"]));
    await waitFor(() => expect(queryClient.isMutating()).toBe(1));

    await addTagFromPopover(container, "a");
    // Rolled back and refreshed as if the tag save were alone.
    await waitFor(() => expect(detailCalls()).toHaveLength(2));
    expect(headerTags()).toEqual(["x"]);
  });

  it("keeps the header disabled with a reason when its tags fail to load, until a read succeeds", async () => {
    axiosGetMock
      .mockRejectedValueOnce(new Error("Request failed with status 500"))
      .mockResolvedValue({
        data: { status: true, result: { id: "p1", tags: ["prod"] } },
      });
    const { container, queryClient } = renderWithClient(
      <TagEditor projectId="p1" />,
    );
    const editArea = () => container.querySelector('[aria-label="Edit tags"]');
    await waitFor(() =>
      expect(queryClient.getQueryState(["project-detail", "p1"]).status).toBe(
        "error",
      ),
    );
    expect(editArea()).toHaveAttribute("aria-disabled", "true");
    fireEvent.mouseOver(editArea());
    expect(await screen.findByText("Tags could not be loaded")).toBeTruthy();
    fireEvent.click(editArea());
    expect(screen.queryByPlaceholderText("Search tags")).toBeNull();
    expect(axiosPatchMock).not.toHaveBeenCalled();

    // A later read (focus, remount or reconnect) re-enables it.
    await queryClient.refetchQueries({ queryKey: ["project-detail", "p1"] });
    await waitFor(() =>
      expect(editArea()).toHaveAttribute("aria-disabled", "false"),
    );
    expect(chipLabels(container)).toEqual(["prod"]);
  });

  it("does not let a header opened during a grid save keep the pre-save tags", async () => {
    const patch = deferred();
    axiosPatchMock.mockReturnValue(patch.promise);
    const firstRead = deferred();
    axiosGetMock.mockReturnValueOnce(firstRead.promise).mockResolvedValue({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    const queryClient = makeClient();
    seedList(queryClient);

    const { container, rerender } = renderWithClient(
      <div data-testid="row">
        <ListFedRow projectId="p1" />
      </div>,
      queryClient,
    );
    await addTagFromPopover(container, "staging");
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(1));

    // The project header opens while the grid save is in flight.
    rerender(
      <QueryClientProvider client={queryClient}>
        <div data-testid="row">
          <ListFedRow projectId="p1" />
        </div>
        <TagEditor projectId="p1" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(detailCalls()).toHaveLength(1));

    patch.resolve({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    // The header's first read (it may have been served before the save) is
    // sent again; the stale answer that lands later is ignored.
    await waitFor(() => expect(detailCalls()).toHaveLength(2));
    firstRead.resolve({
      data: { status: true, result: { id: "p1", tags: ["prod"] } },
    });
    await waitFor(() =>
      expect(
        queryClient.getQueryData(["project-detail", "p1"])?.data?.result?.tags,
      ).toEqual(["prod", "staging"]),
    );
  });

  it("lets a header save made during a grid save keep the grid's tag", async () => {
    axiosGetMock.mockResolvedValue({
      data: { status: true, result: { id: "p1", tags: ["prod"] } },
    });
    fetchAllObserveProjectsMock.mockResolvedValue([
      { id: "p9", tags: ["grid", "head"] },
    ]);
    const gridSave = deferred();
    axiosPatchMock
      .mockReturnValueOnce(gridSave.promise)
      .mockResolvedValue({ data: { result: { tags: ["prod", "grid", "head"] } } });
    const queryClient = makeClient();
    seedList(queryClient);

    renderWithClient(
      <>
        <div data-testid="row">
          <ListFedRow projectId="p1" />
        </div>
        <div data-testid="header">
          <TagEditor projectId="p1" />
        </div>
      </>,
      queryClient,
    );
    const row = screen.getByTestId("row");
    const header = screen.getByTestId("header");
    await waitFor(() => expect(chipLabels(header)).toEqual(["prod"]));

    // Grid adds "grid" (in flight).
    fireEvent.click(row.querySelector(".MuiChip-label"));
    fireEvent.click(await screen.findByText("grid"));
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(document.activeElement || document.body, {
      key: "Escape",
    });

    // The header shows the pending grid tag and adds "head" on top of it.
    await waitFor(() => expect(chipLabels(header)).toEqual(["prod", "grid"]));
    fireEvent.click(header.querySelector(".MuiChip-label"));
    const options = await screen.findAllByText("head");
    fireEvent.click(options[options.length - 1]);

    gridSave.resolve({
      data: { status: true, result: { id: "p1", tags: ["prod", "grid"] } },
    });
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(2));
    expect(axiosPatchMock.mock.calls[1]).toEqual([
      "/tracer/project/p1/tags/",
      { tags: ["prod", "grid", "head"] },
    ]);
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
    // An active list observer: invalidating with the default refetch type
    // would call this.
    const listFn = vi.fn(() => new Promise(() => {}));

    const { container } = renderWithClient(
      <ListFedRow projectId="p1" listFn={listFn} />,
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
    expect(listFn).not.toHaveBeenCalled();
    expect(detailCalls()).toHaveLength(0);
  });

  it("re-runs a list read the save interrupted, after the save lands", async () => {
    const patch = deferred();
    axiosPatchMock.mockReturnValue(patch.promise);
    const queryClient = makeClient();
    seedList(queryClient);
    const staleRead = deferred();
    const freshRows = {
      rows: [
        { id: "p1", tags: ["prod", "staging"] },
        { id: "p2", tags: ["other"] },
      ],
      totalRows: 2,
    };
    const listFn = vi
      .fn()
      .mockReturnValueOnce(staleRead.promise)
      .mockResolvedValue(freshRows);

    const { container } = renderWithClient(
      <ListFedRow projectId="p1" listFn={listFn} />,
      queryClient,
    );
    await addTagFromPopover(container, "staging");
    await waitFor(() => expect(axiosPatchMock).toHaveBeenCalledTimes(1));

    // A list read (e.g. a reload) starts while the save is in flight.
    queryClient.refetchQueries({ queryKey: LIST_KEY });
    await waitFor(() => expect(listFn).toHaveBeenCalledTimes(1));

    patch.resolve({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    // The interrupted read is sent again after the save, not dropped.
    await waitFor(() => expect(listFn).toHaveBeenCalledTimes(2));
    staleRead.resolve({
      rows: [
        { id: "p1", tags: ["prod"] },
        { id: "p2", tags: ["other"] },
      ],
      totalRows: 2,
    });
    await waitFor(() =>
      expect(
        queryClient.isFetching({ queryKey: ["observe-projects"] }),
      ).toBe(0),
    );
    expect(queryClient.getQueryData(LIST_KEY)).toEqual(freshRows);
    expect(chipLabels(container)).toEqual(["prod", "staging"]);
  });

  it("re-runs a page's first list read that was in flight when a placeholder row saved", async () => {
    axiosPatchMock.mockResolvedValue({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    const queryClient = makeClient();
    const NEXT_PAGE = ["observe-projects", { page: 1 }];
    const firstRead = deferred();
    const freshPage = { rows: [{ id: "p1", tags: ["prod", "staging"] }] };
    const pageFn = vi
      .fn()
      .mockReturnValueOnce(firstRead.promise)
      .mockResolvedValue(freshPage);
    // The next page loading (no data yet) while the row on screen is the
    // previous page's, kept as placeholder data.
    const NextPage = () => {
      useQuery({ queryKey: NEXT_PAGE, queryFn: pageFn, staleTime: Infinity });
      return null;
    };
    const placeholderTags = ["prod"];

    const { container } = renderWithClient(
      <>
        <NextPage />
        <TagEditor projectId="p1" tags={placeholderTags} />
      </>,
      queryClient,
    );
    await waitFor(() => expect(pageFn).toHaveBeenCalledTimes(1));

    await addTagFromPopover(container, "staging");
    // The read that started before the save is sent again after it.
    await waitFor(() => expect(pageFn).toHaveBeenCalledTimes(2));
    firstRead.resolve({ rows: [{ id: "p1", tags: ["prod"] }] });
    await waitFor(() =>
      expect(queryClient.isFetching({ queryKey: NEXT_PAGE })).toBe(0),
    );
    expect(queryClient.getQueryData(NEXT_PAGE)).toEqual(freshPage);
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

  it("opens a list cell read-only and reads suggestions only once editing starts", async () => {
    renderWithClient(
      <TagEditor
        projectId="p1"
        projectName="Shop"
        tags={["prod"]}
        variant="list"
      />,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "View tags for project Shop, 1 tag" }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Tags (1)" }),
    ).toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(fetchAllObserveProjectsMock).not.toHaveBeenCalled();
    expect(axiosPatchMock).not.toHaveBeenCalled();
    expect(detailCalls()).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "Edit tags" }));
    await waitFor(() =>
      expect(fetchAllObserveProjectsMock).toHaveBeenCalledTimes(1),
    );
    expect(
      await screen.findByRole("checkbox", { name: "staging" }),
    ).toBeInTheDocument();
  });

  it("pauses a list cell whose list refresh failed and retries the list", async () => {
    const onRetryList = vi.fn();
    renderWithClient(
      <TagEditor
        projectId="p1"
        projectName="Shop"
        tags={["prod"]}
        variant="list"
        listRefreshFailed
        onRetryList={onRetryList}
      />,
    );

    fireEvent.click(
      screen.getByRole("button", {
        name: "View tags for project Shop, 1 tag (couldn't refresh)",
      }),
    );
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Showing the last known tags.");
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(onRetryList).toHaveBeenCalledTimes(1);

    const edit = screen.getByRole("button", { name: "Edit tags" });
    expect(edit).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(edit);
    expect(screen.queryByPlaceholderText("Search tags")).toBeNull();
    expect(fetchAllObserveProjectsMock).not.toHaveBeenCalled();
    expect(axiosPatchMock).not.toHaveBeenCalled();
  });

  // Only list cells pause on a failed refresh; the header keeps its earlier
  // rule and waits only until its tags have loaded once.
  it("keeps a header's last tags and lets it save after a refresh fails", async () => {
    const prod = {
      data: { status: true, result: { id: "p1", tags: ["prod"] } },
    };
    axiosGetMock
      .mockResolvedValueOnce(prod)
      .mockRejectedValueOnce(new Error("Request failed with status 500"))
      .mockResolvedValue(prod);
    axiosPatchMock.mockResolvedValue({
      data: { status: true, result: { id: "p1", tags: ["prod", "staging"] } },
    });
    const { container, queryClient } = renderWithClient(
      <TagEditor projectId="p1" projectName="Shop" />,
    );
    await waitFor(() => expect(chipLabels(container)).toEqual(["prod"]));

    await queryClient.refetchQueries({ queryKey: ["project-detail", "p1"] });
    const state = queryClient.getQueryState(["project-detail", "p1"]);
    expect(state?.status).toBe("error");
    expect(chipLabels(container)).toEqual(["prod"]);

    fireEvent.click(
      screen.getByRole("button", { name: "Edit tags for project Shop, 1 tag" }),
    );
    fireEvent.click(await screen.findByRole("checkbox", { name: "staging" }));
    await waitFor(() =>
      expect(axiosPatchMock).toHaveBeenCalledWith("/tracer/project/p1/tags/", {
        tags: ["prod", "staging"],
      }),
    );
  });
});
