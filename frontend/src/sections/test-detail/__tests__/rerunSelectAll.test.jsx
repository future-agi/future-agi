// A rerun places and pays for calls, and the server reads `select_all` as every
// call of the run. So "select all" over a searched or filtered table must send
// the calls the table shows, never the whole run. The grid, its select-all
// checkbox, the selection bar and the window are the real ones; only the two
// endpoints are answered here.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";

const EXECUTION = "2d0c8a52-6a51-4b0e-8a0f-5b1f3f6f7c22";
const toast = vi.hoisted(() => vi.fn());

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => toast(...args),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: () => [null, () => {}],
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ executionId: "2d0c8a52-6a51-4b0e-8a0f-5b1f3f6f7c22" }),
}));
vi.mock("../TestDetailDrawer/TestDetailSideDrawer", () => ({
  default: () => null,
}));
vi.mock("../TestDetailConfigureEval", () => ({ default: () => null }));
vi.mock("../../test/TestEvaluationDrawer", () => ({ default: () => null }));

import RerunModal from "../RerunModal";
import TestDetailContextProvider from "../TestDetailContextProvider";
import TestDetailSelection from "../TestDetailSelection";
import TestRunDetailGrid from "../TestRunDetailGrid";
import { useTestDetailStore } from "../states";

const FILTER = {
  column_id: "call_type",
  filter_config: {
    filter_type: "categorical",
    filter_op: "in",
    filter_value: ["Inbound"],
  },
};

let calls;
const call = (id, text) => ({ id, status: "completed", text });

// GET /simulate/test-executions/<id>/: the paged calls of the run.
const readCalls = (url, { params = {} } = {}) => {
  if (url !== endpoints.testExecutions.list(EXECUTION))
    return Promise.resolve({ data: {} });
  const { page = 1, limit = 30, search = "" } = params;
  const found = calls.filter((c) => c.text.includes(search));
  const last = page * limit >= found.length;
  return Promise.resolve({
    data: {
      count: found.length,
      next: last ? null : `http://test/?page=${page + 1}`,
      previous: null,
      results: found.slice((page - 1) * limit, page * limit),
      total_pages: Math.max(1, Math.ceil(found.length / limit)),
      current_page: page,
      column_order: [],
      error_messages: [],
      status: "completed",
      provider: "vapi",
      agent_type: "voice",
    },
  });
};

const rerunAnswer = (_url, body) =>
  Promise.resolve({
    data: {
      message: "Bulk call execution rerun prepared and initiated successfully",
      test_execution_id: EXECUTION,
      rerun_type: body.rerun_type,
      total_processed: 1,
      successful_reruns: [],
      failed_reruns: [],
      success_count: 1,
      failure_count: 0,
      dispatch_error: null,
    },
  });

const sentReruns = () =>
  axios.post.mock.calls
    .filter(
      ([url]) => url === endpoints.testExecutions.rerunExecution(EXECUTION),
    )
    .map(([, body]) => body);

beforeEach(() => {
  calls = [
    call("call-1", "refund asked"),
    call("call-2", "greeting"),
    call("call-3", "refund refused"),
    call("call-4", "greeting"),
    call("call-5", "greeting"),
  ];
  toast.mockReset();
  vi.spyOn(axios, "get").mockImplementation(readCalls);
  vi.spyOn(axios, "post").mockImplementation(rerunAnswer);
});

afterEach(() => {
  cleanup();
  axios.get.mockRestore();
  axios.post.mockRestore();
  useTestDetailStore.getState().reset();
});

describe("select all over the calls of a run", () => {
  const row = (id) => document.querySelector(`.ag-row[row-id="${id}"]`);
  const tickAll = () =>
    fireEvent.click(
      document.querySelector(
        '.ag-header-cell[col-id="ag-Grid-SelectionColumn"] input[type="checkbox"]',
      ),
    );
  const openRun = async () => {
    render(
      <TestDetailContextProvider>
        <TestRunDetailGrid />
        <TestDetailSelection agentType="voice" />
      </TestDetailContextProvider>,
    );
    await waitFor(() => expect(row("call-5")).not.toBeNull());
  };
  const searchFor = async (text) => {
    act(() => useTestDetailStore.getState().setSearch(text));
    await waitFor(
      () => {
        expect(row("call-1")).not.toBeNull();
        expect(row("call-2")).toBeNull();
      },
      { timeout: 5000 },
    );
  };
  const rerun = async (count) => {
    fireEvent.click(
      await screen.findByRole("button", { name: `Rerun test (${count})` }),
    );
    expect(screen.getByText(`${count} rows selected`)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(sentReruns()).toHaveLength(1));
  };

  it("reruns only the calls a search left in the table", async () => {
    await openRun();
    await searchFor("refund");
    tickAll();
    await rerun(2);
    expect(sentReruns()).toEqual([
      {
        select_all: false,
        call_execution_ids: ["call-1", "call-3"],
        rerun_type: "call_and_eval",
      },
    ]);
  });

  it("reruns the whole run when nothing narrows the table", async () => {
    await openRun();
    tickAll();
    await rerun(5);
    expect(sentReruns()).toEqual([
      { select_all: true, call_execution_ids: [], rerun_type: "call_and_eval" },
    ]);
  });

  it("ends when the search changes, so it never means other calls", async () => {
    await openRun();
    tickAll();
    await screen.findByRole("button", { name: "Rerun test (5)" });
    await searchFor("refund");
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /^Rerun test/ })).toBeNull(),
    );
    expect(useTestDetailStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: [],
    });
  });
});

describe("RerunModal for a select-all", () => {
  const openModal = (props) => {
    const onClose = vi.fn();
    const utils = render(
      <RerunModal
        open
        onClose={onClose}
        selectedNodes={[]}
        selectAll
        executionId={EXECUTION}
        agentType="voice"
        {...props}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    return { ...utils, onClose };
  };
  const manyCalls = () =>
    Array.from({ length: 120 }, (_, i) => call(`call-${i}`, "refund"));

  it("names every matching call over several pages, without the ones left out", async () => {
    calls = [...manyCalls(), call("other", "greeting")];
    openModal({
      selectedNodes: ["call-7"],
      selectedCount: 119,
      getView: () => ({
        totalRowCount: 120,
        search: "refund",
        filters: [FILTER],
      }),
    });
    await waitFor(() => expect(sentReruns()).toHaveLength(1));
    const [{ select_all: all, call_execution_ids: ids }] = sentReruns();
    expect(all).toBe(false);
    expect(ids).toHaveLength(119);
    expect(ids).toContain("call-119");
    expect(ids).not.toContain("call-7");
    expect(ids).not.toContain("other");
    // Read with the table's own search and filters.
    const reads = axios.get.mock.calls.map(([, config]) => config.params);
    expect(reads.map((params) => params.page)).toEqual([1, 2]);
    reads.forEach((params) => {
      expect(params.search).toBe("refund");
      expect(JSON.parse(params.filters)).toEqual([FILTER]);
    });
  });

  it.each([
    [
      "more calls match than the window announced",
      { search: "refund", filters: [], totalRowCount: 120 },
    ],
    [
      "the search was cleared after the calls were selected",
      { search: "", filters: [], totalRowCount: 121 },
    ],
  ])("sends nothing when %s", async (_name, view) => {
    calls = manyCalls();
    const { onClose } = openModal({ selectedCount: 3, getView: () => view });
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(sentReruns()).toEqual([]);
    expect(toast).toHaveBeenCalledWith(
      "The calls in the table changed. Nothing was rerun. Select them again.",
      { variant: "warning" },
    );
  });

  it("sends nothing when the calls cannot be read", async () => {
    axios.get.mockRejectedValue(new Error("500"));
    const { onClose } = openModal({
      selectedCount: 2,
      getView: () => ({ search: "refund", filters: [], totalRowCount: 2 }),
    });
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Couldn't read the selected calls. Nothing was rerun. Try again.",
        { variant: "error" },
      ),
    );
    expect(sentReruns()).toEqual([]);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("sends nothing when the window is closed while the calls are read", async () => {
    let answer;
    axios.get.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { unmount } = openModal({
      selectedCount: 2,
      getView: () => ({ search: "refund", filters: [], totalRowCount: 2 }),
    });
    unmount();
    const page = await readCalls(endpoints.testExecutions.list(EXECUTION), {
      params: { search: "refund" },
    });
    await act(async () => answer(page));
    expect(sentReruns()).toEqual([]);
    expect(toast).not.toHaveBeenCalled();
  });
});
