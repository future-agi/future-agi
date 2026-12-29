import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { apiPath } from "src/api/contracts/api-surface";
import { enqueueSnackbar } from "notistack";
import { useGetProjectDetails } from "src/api/project/project-detail";
import TagEditor from "./TagEditor";

// The observe header's tag editor and the project pages read the same
// GET /tracer/project/{id}/ response. They share one query so a page load
// sends one request, and each reader keeps the data shape it had before.

const axiosMock = vi.hoisted(() => ({ get: vi.fn(), patch: vi.fn() }));

vi.mock("src/utils/axios", async () => {
  const { apiPath: path } = await import("src/api/contracts/api-surface");
  return {
    default: axiosMock,
    endpoints: {
      project: {
        projectExperimentDetail: (id) => path("/tracer/project/{id}/", { id }),
        projectObserveList: "/tracer/project/list_projects/",
        listProjects: () => "/tracer/project/list_project_ids/",
      },
    },
  };
});

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const PROJECT_ID = "project-1";
const DETAIL_URL = apiPath("/tracer/project/{id}/", { id: PROJECT_ID });

const detailResponse = (tags) => ({
  status: 200,
  data: {
    status: true,
    result: {
      id: PROJECT_ID,
      name: "Checkout agent",
      source: "observe",
      tags,
    },
  },
});

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const detailGets = () =>
  axiosMock.get.mock.calls.filter(([url]) => url === DETAIL_URL);

// Project detail answers come from this list in order; any other GET (the
// tag suggestions list) fails, which the editor already handles.
let detailAnswers;
const routeGets = () =>
  axiosMock.get.mockImplementation((url) => {
    if (url !== DETAIL_URL) return Promise.reject(new Error("not stubbed"));
    const next = detailAnswers.shift();
    return next ? next() : Promise.reject(new Error("no detail answer"));
  });

// Reads the project detail the way the observe pages do (keepPrevious on).
const ProjectDetailProbe = ({ projectId }) => {
  const { data } = useGetProjectDetails(projectId, true, true);
  return (
    <div data-testid="probe">
      {data ? `${data.name}|${data.source}|${(data.tags || []).join(",")}` : ""}
    </div>
  );
};

ProjectDetailProbe.propTypes = { projectId: PropTypes.string.isRequired };

let queryClient;

const renderHeader = () =>
  render(
    <QueryClientProvider client={queryClient}>
      <ProjectDetailProbe projectId={PROJECT_ID} />
      <TagEditor projectId={PROJECT_ID} />
    </QueryClientProvider>,
  );

describe("TagEditor shares the project detail request", () => {
  beforeEach(() => {
    axiosMock.get.mockReset();
    axiosMock.patch.mockReset();
    detailAnswers = [];
    routeGets();
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });

  it("sends one project detail request for the page and the tag editor", async () => {
    const pending = deferred();
    detailAnswers.push(() => pending.promise);
    renderHeader();

    await waitFor(() => expect(detailGets()).toHaveLength(1));
    pending.resolve(detailResponse(["prod", "beta"]));

    await waitFor(() =>
      expect(screen.getByTestId("probe")).toHaveTextContent(
        "Checkout agent|observe|prod,beta",
      ),
    );
    expect(screen.getByText("prod")).toBeInTheDocument();
    expect(screen.getByText("beta")).toBeInTheDocument();
    expect(axiosMock.get).toHaveBeenCalledTimes(1);
    expect(axiosMock.get).toHaveBeenCalledWith(DETAIL_URL);
  });

  it("reads tags from a response without a result envelope", async () => {
    detailAnswers.push(async () => ({
      data: { id: PROJECT_ID, tags: ["legacy"] },
    }));
    render(
      <QueryClientProvider client={queryClient}>
        <TagEditor projectId={PROJECT_ID} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("legacy")).toBeInTheDocument();
    expect(detailGets()).toHaveLength(1);
  });

  it("adds a tag optimistically without changing the project detail shape", async () => {
    detailAnswers.push(async () => detailResponse(["prod"]));
    const patch = deferred();
    axiosMock.patch.mockImplementation(() => patch.promise);
    renderHeader();
    await waitFor(() =>
      expect(screen.getByTestId("probe")).toHaveTextContent(
        "Checkout agent|observe|prod",
      ),
    );

    fireEvent.click(screen.getByText("prod"));
    const input = await screen.findByPlaceholderText(
      "Type new tag and press Enter",
    );
    fireEvent.change(input, { target: { value: "beta" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() =>
      expect(screen.getByTestId("probe")).toHaveTextContent(
        "Checkout agent|observe|prod,beta",
      ),
    );
    expect(axiosMock.patch).toHaveBeenCalledWith(
      apiPath("/tracer/project/{id}/tags/", { id: PROJECT_ID }),
      { tags: ["prod", "beta"] },
    );
    const cached = queryClient.getQueryData(["project-detail", PROJECT_ID]);
    expect(cached.status).toBe(200);
    expect(cached.data.status).toBe(true);
    expect(cached.data.result).toEqual({
      id: PROJECT_ID,
      name: "Checkout agent",
      source: "observe",
      tags: ["prod", "beta"],
    });

    // After the save, one refetch serves both readers.
    detailAnswers.push(async () => detailResponse(["prod", "beta"]));
    patch.resolve({ data: { result: { tags: ["prod", "beta"] } } });
    await waitFor(() => expect(detailGets()).toHaveLength(2));
    await waitFor(() =>
      expect(queryClient.isFetching({ queryKey: ["project-detail"] })).toBe(0),
    );
    expect(detailGets()).toHaveLength(2);
  });

  it("keeps the page's first project detail read and blocks edits until it lands", async () => {
    const pending = deferred();
    detailAnswers.push(() => pending.promise);
    const { container } = renderHeader();
    await waitFor(() => expect(detailGets()).toHaveLength(1));

    // Until the read lands the editor has no tags to build on, so a save
    // would replace the project's tags with only the new one: it is disabled.
    const editArea = container.querySelector('[aria-label="Edit tags"]');
    expect(editArea).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(editArea);
    expect(
      screen.queryByPlaceholderText("Type new tag and press Enter"),
    ).toBeNull();
    expect(axiosMock.patch).not.toHaveBeenCalled();

    pending.resolve(detailResponse(["prod"]));
    await waitFor(() =>
      expect(screen.getByTestId("probe")).toHaveTextContent(
        "Checkout agent|observe|prod",
      ),
    );
    expect(editArea).toHaveAttribute("aria-disabled", "false");
    expect(detailGets()).toHaveLength(1);
  });

  it("restores the project detail when saving tags fails", async () => {
    detailAnswers.push(async () => detailResponse(["prod"]));
    const refetch = deferred();
    detailAnswers.push(() => refetch.promise);
    axiosMock.patch.mockRejectedValue(new Error("save failed"));
    renderHeader();
    await waitFor(() =>
      expect(screen.getByTestId("probe")).toHaveTextContent(
        "Checkout agent|observe|prod",
      ),
    );
    const before = queryClient.getQueryData(["project-detail", PROJECT_ID]);

    fireEvent.click(screen.getByText("prod"));
    const input = await screen.findByPlaceholderText(
      "Type new tag and press Enter",
    );
    fireEvent.change(input, { target: { value: "beta" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(axiosMock.patch).toHaveBeenCalledTimes(1));
    // The follow-up read is still pending, so only onError's restore can
    // have put the pre-save detail back.
    await waitFor(() => expect(detailGets()).toHaveLength(2));
    expect(screen.getByTestId("probe").textContent).toBe(
      "Checkout agent|observe|prod",
    );
    expect(
      queryClient.getQueryData(["project-detail", PROJECT_ID]).data,
    ).toEqual(before.data);
    expect(enqueueSnackbar).toHaveBeenCalledWith("Failed to update tags", {
      variant: "error",
    });

    refetch.resolve(detailResponse(["prod"]));
    await waitFor(() =>
      expect(queryClient.isFetching({ queryKey: ["project-detail"] })).toBe(0),
    );
    expect(screen.getByTestId("probe").textContent).toBe(
      "Checkout agent|observe|prod",
    );
  });
});
