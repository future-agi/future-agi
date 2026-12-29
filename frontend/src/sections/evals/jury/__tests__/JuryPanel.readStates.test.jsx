import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import JuryPanel from "../JuryPanel";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn() },
}));
vi.mock("../../components/ModelSelector", () => ({
  default: () => <span>Saved child model</span>,
}));

const path = "/model-hub/eval-templates/parent/composite/";
const configUrl = `${path}jury/config/`;
const reportUrl = `${path}jury/`;
const noConfig = "No jury configured. Add a judge or check to get started.";
const noReport = "No saved jury evaluations yet.";
const configError = "The jury configuration could not be loaded. Try again.";
const reportError = "The jury report could not be loaded. Try again.";
const seat = { id: "safe", kind: "check", check_key: "safe", weight: 1 };
const emptyReport = { runs: [], run_id: null, seats: [] };
const clients = [];
const reply = (result) => ({ data: { result } });

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  render(
    <QueryClientProvider client={client}>
      <JuryPanel templateId="parent" childrenList={[]} editable />
    </QueryClientProvider>,
  );
  return client;
}

function savedReport(runId, kind) {
  const seats = [
    { ...seat, child_name: "Stored check", passed: runId === "run-a" },
  ];
  return {
    kind,
    run_id: runId,
    runs: [
      { run_id: "run-a", run_label: "First saved run" },
      { run_id: "run-b", run_label: "Second saved run" },
    ],
    complete: true,
    disagreement: false,
    seats,
    n: 1,
    split_rows: [],
    pairs: [],
    rows: [{ row_id: "row-a", row_number: 1, disagreement: false, seats }],
  };
}

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.resetAllMocks();
});

describe("jury read states", () => {
  it("shows empty states only after each delayed read succeeds", async () => {
    const config = deferred();
    const report = deferred();
    axios.get.mockImplementation((url) =>
      url === configUrl ? config.promise : report.promise,
    );
    mount();
    expect(screen.getByText("Loading jury…")).toHaveAttribute("role", "status");
    expect(screen.getByText("Loading jury report…")).toHaveAttribute(
      "role",
      "status",
    );
    expect(screen.queryByText(noConfig)).not.toBeInTheDocument();
    expect(screen.queryByText(noReport)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add check" })).toBeDisabled();

    await act(async () => config.resolve(reply({ seats: [] })));
    await screen.findByText(noConfig);
    expect(screen.getByRole("button", { name: "Add check" })).toBeEnabled();
    expect(screen.getByText("Loading jury report…")).toBeInTheDocument();
    expect(screen.queryByText(noReport)).not.toBeInTheDocument();

    await act(async () => report.resolve(reply(emptyReport)));
    await screen.findByText(noReport);
    expect(screen.queryByText("Loading jury…")).not.toBeInTheDocument();
    expect(screen.queryByText("Loading jury report…")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(axios.get.mock.calls).toEqual([
      [configUrl],
      [reportUrl, { params: {} }],
    ]);
  });

  it("keeps a failed configuration distinct from empty and permits retry", async () => {
    let fail = true;
    axios.get.mockImplementation(async (url) => {
      if (url !== configUrl) return reply(emptyReport);
      if (fail) throw new Error("offline");
      return reply({ seats: [] });
    });
    mount();
    await screen.findByText(configError);
    expect(screen.queryByText(noConfig)).not.toBeInTheDocument();
    expect(screen.getByText(noReport)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add check" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save jury" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Run saved jury" }),
    ).toBeDisabled();

    fail = false;
    fireEvent.click(
      screen.getByRole("button", { name: "Retry configuration" }),
    );
    await screen.findByText(noConfig);
    expect(screen.queryByText(configError)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add check" })).toBeEnabled();
    expect(axios.get.mock.calls.filter(([url]) => url === configUrl)).toEqual([
      [configUrl],
      [configUrl],
    ]);
    expect(axios.put).not.toHaveBeenCalled();
  });

  it("keeps a failed report distinct from empty without blocking saved seats", async () => {
    let fail = true;
    axios.get.mockImplementation(async (url) => {
      if (url === configUrl) return reply({ seats: [seat] });
      if (fail) throw new Error("offline");
      return reply(savedReport("run-a", "individual"));
    });
    mount();
    await screen.findByText(reportError);
    expect(screen.queryByText(noReport)).not.toBeInTheDocument();
    expect(screen.queryByText(noConfig)).not.toBeInTheDocument();
    expect(screen.getByRole("group", { name: "safe" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Run saved jury" }),
    ).toBeEnabled();

    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry report" }));
    const table = await screen.findByRole("table", { name: "Jury verdicts" });
    expect(within(table).getByText("Pass")).toBeInTheDocument();
    expect(screen.queryByText(reportError)).not.toBeInTheDocument();
    expect(axios.get.mock.calls.filter(([url]) => url === reportUrl)).toEqual([
      [reportUrl, { params: {} }],
      [reportUrl, { params: {} }],
    ]);
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("shows both read failures instead of masking either one as empty", async () => {
    axios.get.mockRejectedValue(new Error("offline"));
    mount();
    await screen.findByText(configError);
    await screen.findByText(reportError);
    expect(screen.getAllByRole("alert")).toHaveLength(2);
    expect(screen.queryByText(noConfig)).not.toBeInTheDocument();
    expect(screen.queryByText(noReport)).not.toBeInTheDocument();
  });

  it.each([
    ["individual", "Jury run", "Jury verdicts"],
    ["dataset", "Dataset jury run", "Dataset row jury verdicts"],
  ])(
    "retains the selected %s run through pending, failure and retry",
    async (kind, label, tableName) => {
      const selected = deferred();
      let retry = false;
      axios.get.mockImplementation((url, options) => {
        if (url === configUrl) return Promise.resolve(reply({ seats: [seat] }));
        if (options.params.run_id === "run-b") {
          return retry
            ? Promise.resolve(reply(savedReport("run-b", kind)))
            : selected.promise;
        }
        return Promise.resolve(reply(savedReport("run-a", kind)));
      });
      mount();
      const table = await screen.findByRole("table", { name: tableName });
      expect(within(table).getByText("Pass")).toBeInTheDocument();
      fireEvent.mouseDown(screen.getByRole("combobox", { name: label }));
      fireEvent.click(
        await screen.findByRole("option", { name: "Second saved run" }),
      );

      await screen.findByText("Loading jury report…");
      expect(screen.getByText("Selected jury run: run-b")).toBeInTheDocument();
      expect(screen.queryByText(noReport)).not.toBeInTheDocument();
      expect(
        screen.queryByRole("table", { name: tableName }),
      ).not.toBeInTheDocument();
      await act(async () => selected.reject(new Error("offline")));
      await screen.findByText(reportError);
      expect(screen.getByText("Selected jury run: run-b")).toBeInTheDocument();
      expect(screen.queryByText(noReport)).not.toBeInTheDocument();
      expect(
        screen.queryByRole("table", { name: tableName }),
      ).not.toBeInTheDocument();

      retry = true;
      fireEvent.click(screen.getByRole("button", { name: "Retry report" }));
      const recovered = await screen.findByRole("table", { name: tableName });
      expect(within(recovered).getByText("Fail")).toBeInTheDocument();
      expect(within(recovered).queryByText("Pass")).not.toBeInTheDocument();
      expect(screen.getByRole("combobox", { name: label })).toHaveTextContent(
        "Second saved run",
      );
      expect(screen.queryByText(reportError)).not.toBeInTheDocument();
      expect(
        axios.get.mock.calls.filter(([, options]) => options?.params.run_id),
      ).toEqual([
        [reportUrl, { params: { run_id: "run-b" } }],
        [reportUrl, { params: { run_id: "run-b" } }],
      ]);
      expect(axios.post).not.toHaveBeenCalled();
    },
  );

  it("does not present stale empty data as success after a refresh fails", async () => {
    axios.get.mockImplementation(async (url) =>
      reply(url === configUrl ? { seats: [] } : emptyReport),
    );
    const client = mount();
    await screen.findByText(noConfig);
    await screen.findByText(noReport);
    axios.get.mockRejectedValue(new Error("offline"));
    await act(async () => client.invalidateQueries());
    await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
    expect(screen.getByText(configError)).toBeInTheDocument();
    expect(screen.getByText(reportError)).toBeInTheDocument();
    expect(screen.queryByText(noConfig)).not.toBeInTheDocument();
    expect(screen.queryByText(noReport)).not.toBeInTheDocument();
  });
});
