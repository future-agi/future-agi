import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";

import axios, { endpoints } from "src/utils/axios";

import GroupsGrid from "../../Groups/GroupsGrid";
import DatasetTestMode from "../DatasetTestMode";
import FewShotExamples from "../FewShotExamples";

vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "OWNER" }),
}));
vi.mock(
  "src/sections/common/EvaluationDrawer/context/EvaluationContext",
  () => ({
    useEvaluationContext: () => ({
      setVisibleSection: vi.fn(),
      setCurrentTab: vi.fn(),
    }),
  }),
);
vi.mock("../../Groups/NewGroupDialog", () => ({ default: () => null }));
vi.mock("../../Groups/DeleteGroup", () => ({ default: () => null }));
vi.mock("../../EvalPlayground/EvalPlayground", () => ({ default: () => null }));
vi.mock("../useMapToVariable", () => ({
  useMapToVariable: () => ({
    renderRowMapAction: () => null,
    mapMenu: null,
    rowHoverSx: {},
  }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));

function mount(component) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>{component}</QueryClientProvider>,
  );
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function datasetList(name, total = 1) {
  return {
    data: {
      status: true,
      result: { datasets: [{ id: name, name }], total_count: total },
    },
  };
}

async function searchDataset(input, search, calls) {
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: search } });
  await waitFor(() => {
    expect(axios.get).toHaveBeenCalledTimes(calls);
    expect(axios.get).toHaveBeenLastCalledWith(
      endpoints.develop.getDatasets(),
      { params: { search_text: search, page: 0, page_size: 25 } },
    );
  });
}

beforeEach(() => vi.resetAllMocks());

describe("evaluation option read states", () => {
  it("shows a retryable few-shot read failure without losing saved selections", async () => {
    axios.get.mockRejectedValueOnce(new Error("private server detail"));
    const onChange = vi.fn();
    mount(
      <FewShotExamples
        selectedDatasets={[{ id: "own", name: "Reference answers" }]}
        onChange={onChange}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Datasets could not be loaded.",
    );
    expect(screen.getByText("Reference answers")).toBeInTheDocument();
    expect(screen.queryByText("No datasets found")).not.toBeInTheDocument();
    expect(screen.queryByText("private server detail")).not.toBeInTheDocument();
    axios.get.mockResolvedValueOnce({
      data: {
        status: true,
        result: { datasets: [{ id: "own", name: "Reference answers" }] },
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
    );
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(onChange).not.toHaveBeenCalled();
  });

  it("shows the few-shot empty state only after a successful read", async () => {
    axios.get.mockResolvedValue({
      data: { status: true, result: { datasets: [] } },
    });
    mount(<FewShotExamples onChange={vi.fn()} />);
    fireEvent.mouseDown(screen.getByRole("combobox"));
    expect(await screen.findByText("No datasets found")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows a retryable dataset picker failure rather than an empty list", async () => {
    axios.get.mockRejectedValueOnce(new Error("private server detail"));
    mount(<DatasetTestMode templateId="eval" />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Datasets could not be loaded.",
    );
    expect(screen.queryByText("No datasets found")).not.toBeInTheDocument();
    axios.get.mockResolvedValueOnce({
      data: {
        status: true,
        result: {
          datasets: [{ id: "own", name: "Reference answers" }],
          total_count: 1,
        },
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
    );
    fireEvent.mouseDown(
      screen.getByPlaceholderText("Choose from dataset list"),
    );
    expect(
      await screen.findByRole("option", { name: "Reference answers" }),
    ).toBeInTheDocument();
    expect(axios.get).toHaveBeenLastCalledWith(
      endpoints.develop.getDatasets(),
      { params: { search_text: null, page: 0, page_size: 25 } },
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("shows the dataset picker empty state only after a successful read", async () => {
    axios.get.mockResolvedValue({
      data: { status: true, result: { datasets: [], total_count: 0 } },
    });
    mount(<DatasetTestMode templateId="eval" />);
    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    fireEvent.mouseDown(
      screen.getByPlaceholderText("Choose from dataset list"),
    );
    expect(await screen.findByText("No datasets found")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("ignores a superseded search failure after the current search succeeds", async () => {
    const earlier = deferred();
    const current = deferred();
    axios.get
      .mockResolvedValueOnce(datasetList("Initial answers"))
      .mockReturnValueOnce(earlier.promise)
      .mockReturnValueOnce(current.promise);
    mount(<DatasetTestMode templateId="eval" />);
    const input = screen.getByPlaceholderText("Choose from dataset list");
    fireEvent.mouseDown(input);
    await screen.findByRole("option", { name: "Initial answers" });
    await searchDataset(input, "Earlier", 2);
    await searchDataset(input, "Current", 3);
    await act(async () => current.resolve(datasetList("Current answers")));
    expect(
      screen.getByRole("option", { name: "Current answers" }),
    ).toBeInTheDocument();
    await act(async () => earlier.reject(new Error("private server detail")));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
    expect(input).toHaveValue("Current");
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Current answers"]);
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("ignores superseded search results and pagination metadata", async () => {
    const earlier = deferred();
    axios.get
      .mockResolvedValueOnce(datasetList("Initial answers"))
      .mockReturnValueOnce(earlier.promise)
      .mockResolvedValueOnce(datasetList("Current answers"));
    mount(<DatasetTestMode templateId="eval" />);
    const input = screen.getByPlaceholderText("Choose from dataset list");
    fireEvent.mouseDown(input);
    await screen.findByRole("option", { name: "Initial answers" });
    await searchDataset(input, "Earlier", 2);
    await searchDataset(input, "Current", 3);
    await screen.findByRole("option", { name: "Current answers" });
    await act(async () => earlier.resolve(datasetList("Earlier answers", 50)));
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Current answers"]);
    fireEvent.scroll(screen.getByRole("listbox"));
    expect(axios.get).toHaveBeenCalledTimes(3);
    expect(input).toHaveValue("Current");
  });

  it("keeps the current search loading when an earlier request fails", async () => {
    const earlier = deferred();
    const current = deferred();
    axios.get
      .mockResolvedValueOnce(datasetList("Initial answers"))
      .mockReturnValueOnce(earlier.promise)
      .mockReturnValueOnce(current.promise);
    mount(<DatasetTestMode templateId="eval" />);
    const input = screen.getByPlaceholderText("Choose from dataset list");
    fireEvent.mouseDown(input);
    await screen.findByRole("option", { name: "Initial answers" });
    await searchDataset(input, "Earlier", 2);
    await searchDataset(input, "Current", 3);
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    await act(async () => earlier.reject(new Error("private server detail")));
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await act(async () => current.resolve(datasetList("Current answers")));
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("clears the obsolete retry before the next search is dispatched", async () => {
    axios.get
      .mockRejectedValueOnce(new Error("private server detail"))
      .mockResolvedValueOnce(datasetList("Current answers"));
    mount(<DatasetTestMode templateId="eval" />);
    await screen.findByRole("alert");
    const input = screen.getByPlaceholderText("Choose from dataset list");
    fireEvent.mouseDown(input);
    fireEvent.change(input, { target: { value: "Current" } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledTimes(1);
    await screen.findByRole("option", { name: "Current answers" });
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it("shows a retryable group read failure rather than a first-use screen", async () => {
    axios.get.mockRejectedValueOnce(new Error("private server detail"));
    mount(<GroupsGrid isEvalsView />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Groups could not be loaded.",
    );
    expect(screen.queryByText("No groups yet")).not.toBeInTheDocument();
    expect(screen.queryByText("Groups (0)")).not.toBeInTheDocument();
    axios.get.mockResolvedValueOnce({
      data: {
        status: true,
        result: { data: [], total_count: 0, total_pages: 0 },
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No groups yet")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it("shows the groups empty state only after a successful read", async () => {
    axios.get.mockResolvedValue({
      data: {
        status: true,
        result: { data: [], total_count: 0, total_pages: 0 },
      },
    });
    mount(<GroupsGrid isEvalsView />);
    expect(await screen.findByText("No groups yet")).toBeInTheDocument();
    expect(screen.getByText("Groups (0)")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
