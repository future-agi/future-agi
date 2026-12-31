/* eslint-disable react/prop-types */
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import RightAnswerExplore from "../RightAnswerExplore";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    optimization: {
      getRightAnsColumns: (m, o) =>
        `/model-hub/optimize-dataset/${m}/column-config/right-answers/${o}/`,
      updateRightAnsColumns: (m, o) =>
        `/model-hub/optimize-dataset/${m}/column-config/right-answers/${o}/`,
      getOptimizeRightAnswer: (m, o) =>
        `/model-hub/optimize-dataset/${m}/right-answers/${o}/`,
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div data-testid="loading-screen" />,
}));

vi.mock("../../datasets/DatasetHeader", () => ({
  default: ({ onEditColumnClick }) =>
    onEditColumnClick ? (
      <button type="button" onClick={onEditColumnClick}>
        Edit Columns
      </button>
    ) : null,
}));

vi.mock("../../datasets/CustomizeColumnsModal", () => ({
  default: ({ open, onSaveClick, onClose }) =>
    open ? (
      <div role="dialog" aria-label="Customize Columns">
        <button
          type="button"
          onClick={() => onSaveClick([{ value: "input", enabled: true }])}
        >
          Save Columns
        </button>
        <button type="button" onClick={onClose}>
          Close Columns
        </button>
      </div>
    ) : null,
}));

vi.mock("../../optimize/OptimizeDetailDrawer", () => ({
  default: () => null,
}));

vi.mock("../RightAnswerTable", () => ({
  default: ({ datasetPointData, fetchNextPage }) => (
    <div>
      <ul>
        {datasetPointData.map((row) => (
          <li key={row.id}>{row.input}</li>
        ))}
      </ul>
      <button type="button" onClick={() => fetchNextPage()}>
        LoadMore
      </button>
    </div>
  ),
}));

const clients = [];

const pageReply = (results, { page = 1, next = null } = {}) => ({
  data: { results, current_page: page, next },
});

function mount({
  modelId = "model-1",
  selectedOptimization = { id: "opt-1" },
  client: sharedClient,
} = {}) {
  const client =
    sharedClient ??
    new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
  if (!sharedClient) clients.push(client);
  const view = render(
    <MemoryRouter
      initialEntries={[`/dashboard/models/${modelId}/optimize/opt-1`]}
    >
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/models/:id/optimize/:optimizeId"
            element={
              <RightAnswerExplore selectedOptimization={selectedOptimization} />
            }
          />
        </Routes>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { client, ...view };
}

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  axios.get.mockReset();
  axios.post.mockReset();
  vi.clearAllMocks();
});

describe("RightAnswerExplore error recovery and cache isolation", () => {
  it("isolates cache across models and optimizations", async () => {
    axios.get.mockResolvedValue({ data: { columns: [] } });
    let resolveOpt2;
    const opt2Pending = new Promise((resolve) => {
      resolveOpt2 = resolve;
    });
    axios.post.mockImplementation((url) => {
      if (url.includes("model-1/right-answers/opt-1")) {
        return Promise.resolve(
          pageReply([{ id: "r1", input: "Row from M1 Opt1" }]),
        );
      }
      if (url.includes("model-1/right-answers/opt-2")) {
        return opt2Pending;
      }
      return Promise.resolve(
        pageReply([{ id: "r3", input: "Row from M2 Opt2" }]),
      );
    });

    const first = mount({
      modelId: "model-1",
      selectedOptimization: { id: "opt-1" },
    });
    expect(await screen.findByText("Row from M1 Opt1")).toBeInTheDocument();
    first.unmount();

    const second = mount({
      modelId: "model-1",
      selectedOptimization: { id: "opt-2" },
      client: first.client,
    });
    await waitFor(() => {
      expect(axios.post).toHaveBeenCalledTimes(2);
    });
    expect(screen.queryByText("Row from M1 Opt1")).not.toBeInTheDocument();
    await act(async () => {
      resolveOpt2(pageReply([{ id: "r2", input: "Row from M1 Opt2" }]));
    });
    expect(await screen.findByText("Row from M1 Opt2")).toBeInTheDocument();
    expect(screen.queryByText("Row from M1 Opt1")).not.toBeInTheDocument();
    second.unmount();

    mount({
      modelId: "model-2",
      selectedOptimization: { id: "opt-2" },
      client: first.client,
    });
    expect(await screen.findByText("Row from M2 Opt2")).toBeInTheDocument();
    expect(screen.queryByText("Row from M1 Opt2")).not.toBeInTheDocument();
  });

  it("shows ErrorState on 500 load and recovers on Retry", async () => {
    axios.get.mockResolvedValue({ data: { columns: [] } });
    axios.post
      .mockRejectedValueOnce({
        statusCode: 500,
        result: "Traceback: ClickHouse error",
      })
      .mockResolvedValueOnce(pageReply([{ id: "r1", input: "Hello world" }]));

    const { client } = mount();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load optimization rows");
    expect(alert).toHaveTextContent(
      "Couldn't load optimization rows. Try again in a moment.",
    );
    expect(alert).not.toHaveTextContent("Traceback");

    const rowQuery = client
      .getQueryCache()
      .find({ queryKey: ["right-answer-explore", "model-1", "opt-1"] });
    expect(rowQuery.meta).toEqual({ errorHandled: true });
    expect(axios.post).toHaveBeenCalledWith(
      "/model-hub/optimize-dataset/model-1/right-answers/opt-1/",
      { page: 1, limit: 15 },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await screen.findByText("Hello world")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows safe backend detail for flattened 400 load errors", async () => {
    axios.get.mockResolvedValue({ data: { columns: [] } });
    axios.post.mockRejectedValueOnce({
      statusCode: 400,
      result: "Optimization run is unavailable.",
    });

    mount();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Optimization run is unavailable.");
  });

  it("handles missing results field after data settles", async () => {
    axios.get.mockResolvedValue({ data: { columns: [] } });
    axios.post.mockResolvedValueOnce({
      data: { current_page: 1, next: null },
    });

    const { client } = mount();

    await waitFor(() => {
      const q = client
        .getQueryCache()
        .find({ queryKey: ["right-answer-explore", "model-1", "opt-1"] });
      expect(q?.state.status).toBe("success");
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("pauses next-page retries on scroll until Retry is clicked", async () => {
    axios.get.mockResolvedValue({ data: { columns: [] } });
    axios.post
      .mockResolvedValueOnce(
        pageReply([{ id: "r1", input: "Row 1" }], {
          page: 1,
          next: "?page=2",
        }),
      )
      .mockRejectedValueOnce({ statusCode: 500 })
      .mockResolvedValueOnce(
        pageReply([{ id: "r2", input: "Row 2" }], {
          page: 2,
          next: null,
        }),
      );

    mount();

    await screen.findByText("Row 1");
    fireEvent.click(screen.getByRole("button", { name: "LoadMore" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Couldn't load more optimization rows. Try again in a moment.",
    );
    expect(screen.getByText("Row 1")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "LoadMore" }));
    expect(axios.post).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await screen.findByText("Row 2")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps cached rows on refetch failure and retries", async () => {
    axios.get.mockResolvedValue({ data: { columns: [] } });
    axios.post
      .mockResolvedValueOnce(pageReply([{ id: "r1", input: "Row 1" }]))
      .mockRejectedValueOnce({ statusCode: 500 })
      .mockResolvedValueOnce(pageReply([{ id: "r3", input: "Row 3" }]));

    const { client } = mount();

    await screen.findByText("Row 1");

    await act(async () => {
      await client.invalidateQueries({
        queryKey: ["right-answer-explore", "model-1", "opt-1"],
      });
    });

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Couldn't refresh optimization rows. Try again in a moment.",
    );
    expect(screen.getByText("Row 1")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await screen.findByText("Row 3")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("handles column save error with a loaded column cache", async () => {
    axios.get.mockResolvedValue({ data: { columns: [] } });
    axios.post.mockImplementation((url) => {
      if (url.includes("column-config")) {
        return Promise.reject({
          statusCode: 500,
          result: "Traceback: save failed",
        });
      }
      return Promise.resolve(pageReply([{ id: "r1", input: "Row 1" }]));
    });

    mount();

    await screen.findByText("Row 1");
    fireEvent.click(screen.getByRole("button", { name: "Edit Columns" }));
    fireEvent.click(screen.getByRole("button", { name: "Save Columns" }));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Couldn't update columns. Try again.",
        { variant: "error" },
      );
    });
  });

  it("shows a column-load error and retries the columns query", async () => {
    let columnCalls = 0;
    axios.get.mockImplementation(() => {
      columnCalls += 1;
      return columnCalls === 1
        ? Promise.reject({ statusCode: 500 })
        : Promise.resolve({ data: { columns: [] } });
    });
    axios.post.mockResolvedValue(pageReply([{ id: "r1", input: "Row 1" }]));

    mount();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Couldn't load columns. Try again in a moment.",
    );
    expect(
      screen.queryByRole("button", { name: "Edit Columns" }),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(columnCalls).toBe(2));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Edit Columns" }),
    ).toBeInTheDocument();
  });

  it("does not open column editor before columns load", async () => {
    axios.get.mockRejectedValue({ statusCode: 500 });
    axios.post.mockResolvedValue(pageReply([{ id: "r1", input: "Row 1" }]));

    mount();

    await screen.findByText("Row 1");
    expect(
      screen.queryByRole("button", { name: "Edit Columns" }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("skips fetches safely when selectedOptimization is missing", () => {
    mount({ selectedOptimization: null });
    expect(axios.get).not.toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalled();
    expect(screen.queryByTestId("loading-screen")).not.toBeInTheDocument();
  });
});
