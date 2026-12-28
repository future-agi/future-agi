import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// The shared Insights helpers import the app's axios; nothing here calls it.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: { project: {}, runResultsV3: {} },
}));

// The server's count and price for a run of four finished trials.
const PRICED = {
  data: {
    calls: 4,
    maxCalls: 500,
    credits: { estimate: 0.19, limited: false },
  },
  isSuccess: true,
  isLoading: false,
  isError: false,
};

const mocks = vi.hoisted(() => ({
  configs: { data: [], isLoading: false, isError: false },
  cost: null,
  startRunReport: vi.fn(),
  previewRunReport: vi.fn(),
  fetchRunConfigs: vi.fn(),
}));

vi.mock("src/api/simulate-environments/runInsights", () => ({
  runInsightsKeys: {
    configs: (id) => ["run-insights", id, "configs"],
    cost: (id) => ["run-insights", id, "cost"],
  },
  useRunInsightsConfigs: () => mocks.configs,
  useRunReportCost: () => mocks.cost,
  startRunReport: (...args) => mocks.startRunReport(...args),
  previewRunReport: (...args) => mocks.previewRunReport(...args),
  fetchRunConfigs: (...args) => mocks.fetchRunConfigs(...args),
  runConfigBody: (draft) => ({ lens: draft.lens, question: draft.question }),
}));

// The run's call index, which the report view reads for scenarios.
vi.mock("../../evaluate/useRunCallIndex", () => ({
  default: () => ({
    byId: new Map(
      ["c1", "c2", "c3", "c4"].map((id) => [id, { id, status: "passed" }]),
    ),
    count: 4,
    complete: true,
    failedIds: ["c1", "c2"],
    passedIds: ["c3", "c4"],
    isLoading: false,
  }),
}));

vi.mock("../RunReportView", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ configId, startedRunId, onStartedSeen }) => (
    <>
      <div>Report {configId}</div>
      <div>{`opened on run ${startedRunId ?? "latest"}`}</div>
      <button type="button" onClick={onStartedSeen}>
        report caught up
      </button>
    </>
  ),
}));

const { default: RunInsightsTab } = await import("../RunInsightsTab");

// `known` seeds the run's report list in the cache, as the tab's own read leaves it (this
// file stubs that read); null leaves it unloaded.
const renderTab = (props = {}, { known = [] } = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (known) client.setQueryData(["run-insights", "ex1", "configs"], known);
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const view = render(
    <QueryClientProvider client={client}>
      <RunInsightsTab
        executionId="ex1"
        runLabel="Run 2"
        onOpenCall={vi.fn()}
        onShowCalls={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );
  return { ...view, invalidate };
};

// The rail's New report comes first; the empty state's is the last one.
const emptyStateNew = () =>
  screen.getAllByRole("button", { name: "New report" }).at(-1);

beforeEach(() => {
  mocks.configs = { data: [], isLoading: false, isError: false };
  mocks.cost = PRICED;
  mocks.startRunReport.mockReset();
  mocks.fetchRunConfigs.mockReset();
  mocks.fetchRunConfigs.mockResolvedValue([]);
  mocks.startRunReport.mockResolvedValue({ config_id: "cfg1", run_id: "r1" });
});

describe("RunInsightsTab", () => {
  it("shows the shared empty state first, and the builder only when asked", () => {
    renderTab();
    expect(screen.getByText("No reports yet")).toBeInTheDocument();
    expect(
      screen.getByText(/reads this run's trials, groups them into categories/),
    ).toBeInTheDocument();
    expect(screen.queryByText("What do you want to know?")).toBeNull();
    // The templates stay in the rail.
    expect(screen.getByText("Start from a template")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /How do conversations end\?/ }),
    ).toBeInTheDocument();
  });

  it("opens New report on the failures template, over every finished trial", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(emptyStateNew());
    expect(screen.getByText("What do you want to know?")).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: /Where is the agent failing\?/ }),
    ).toHaveAttribute("aria-checked", "true");
    // No choice of trials: the server's count of the run's finished ones.
    expect(screen.queryByText("Which trials")).toBeNull();
    expect(
      screen.getByText("Every finished trial of Run 2: 4."),
    ).toBeInTheDocument();
    expect(screen.getByText(/4 trials · about/)).toBeInTheDocument();
  });

  it("runs the report with its setup alone, then opens it", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    await waitFor(() => expect(mocks.startRunReport).toHaveBeenCalled());
    const started = mocks.startRunReport.mock.calls[0][0];
    expect(started).toEqual({
      executionId: "ex1",
      configId: null,
      draft: expect.objectContaining({
        lens: "failures",
        question: "Where is the agent failing?",
      }),
    });
    expect(await screen.findByText("Report cfg1")).toBeInTheDocument();
  });

  it("starts a rail template on its own card", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(
      screen.getByRole("button", { name: /How do conversations end\?/ }),
    );
    expect(
      screen.getByRole("radio", { name: /How do conversations end\?/ }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      screen.getByText("Every finished trial of Run 2: 4."),
    ).toBeInTheDocument();
  });

  it("shows the server's refusal of a run larger than a report reads", async () => {
    mocks.cost = {
      data: undefined,
      isSuccess: false,
      isLoading: false,
      isError: true,
      error: {
        statusCode: 400,
        code: "too_many_calls",
        result:
          "A report reads every call and can take at most 500; this run has 612.",
      },
    };
    const user = userEvent.setup();
    renderTab();
    await user.click(emptyStateNew());
    expect(
      screen.getByText(/can take at most 500; this run has 612\./),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run report" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Preview on 3 trials" }),
    ).toBeDisabled();
  });

  it("waits for a question of your own", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(
      screen.getByRole("button", { name: /Ask your own question/ }),
    );
    const run = screen.getByRole("button", { name: "Run report" });
    expect(run).toBeDisabled();
    await user.type(
      screen.getByRole("textbox", { name: "Your question" }),
      "Why do refunds fail?",
    );
    expect(run).toBeEnabled();
  });

  it("opens the newest saved report", () => {
    mocks.configs = {
      data: [
        { id: "cfg2", name: "Where is the agent failing?" },
        { id: "cfg1", name: "What are callers asking for?" },
      ],
      isLoading: false,
      isError: false,
    };
    renderTab();
    expect(screen.getByText("Report cfg2")).toBeInTheDocument();
    expect(screen.queryByText("No reports yet")).toBeNull();
  });

  it("keeps Run report off when reports can't be started here", async () => {
    const user = userEvent.setup();
    renderTab({ disabledReason: "Wait for this run to finish." });
    await user.click(emptyStateNew());
    expect(screen.getByRole("button", { name: "Run report" })).toBeDisabled();
    expect(
      screen.getByText("Wait for this run to finish."),
    ).toBeInTheDocument();
  });

  // A report started again keeps its config, so the view stays and would show the last run
  // until the list refetched: it opens on the run the server just made.
  it("opens the started report on its new run", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));

    expect(await screen.findByText("Report cfg1")).toBeInTheDocument();
    expect(screen.getByText("opened on run r1")).toBeInTheDocument();
  });

  // The start can't be taken back once sent, but a person who cancelled has left the builder:
  // the report is kept, and the page stays where they went.
  it("does not open a report whose start finished after Cancel", async () => {
    const user = userEvent.setup();
    let finish;
    mocks.startRunReport.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    await waitFor(() => expect(mocks.startRunReport).toHaveBeenCalled());
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    await act(async () => finish({ config_id: "cfg1", run_id: "r1" }));

    expect(screen.queryByText("Report cfg1")).toBeNull();
    expect(screen.getByText("No reports yet")).toBeInTheDocument();
  });

  it("offers a retry when the run's trials could not be counted", async () => {
    const user = userEvent.setup();
    const refetch = vi.fn();
    mocks.cost = {
      data: undefined,
      error: new Error("network down"),
      isSuccess: false,
      isLoading: false,
      isError: true,
      refetch,
    };
    renderTab();
    await user.click(emptyStateNew());

    await user.click(screen.getByRole("button", { name: "Retry" }));

    expect(refetch).toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Run report" })).toBeDisabled();
  });

  it("prices a report in the run's $1 credits, from the server's cents", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(emptyStateNew());

    expect(
      screen.getByText("4 trials · about 0.0019 credits"),
    ).toBeInTheDocument();
  });

  it("gives a refused report's price once, in the server's words", async () => {
    const user = userEvent.setup();
    // As the server words 130 cents, in $1 credits.
    const message =
      "This report needs about 1.3 credits; you have 0.2 left this month. Upgrade your plan in billing to run it.";
    mocks.cost = {
      ...PRICED,
      data: {
        ...PRICED.data,
        credits: { estimate: 130, limited: true, message },
      },
    };
    renderTab();
    await user.click(emptyStateNew());

    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.getByText("4 trials")).toBeInTheDocument();
  });

  it("says why a report is held back for credits even when the server gave no words", async () => {
    const user = userEvent.setup();
    mocks.cost = {
      ...PRICED,
      data: {
        ...PRICED.data,
        credits: { estimate: 3, limited: true, message: null },
      },
    };
    renderTab();
    await user.click(emptyStateNew());

    expect(
      screen.getByText(/credits don.t cover this report/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open billing" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run report" })).toBeDisabled();
  });

  it("sends no one to billing when the credit check itself was unavailable", async () => {
    const user = userEvent.setup();
    mocks.cost = {
      ...PRICED,
      data: {
        ...PRICED.data,
        credits: {
          estimate: 3,
          limited: true,
          unavailable: true,
          message: "Credits could not be checked just now.",
        },
      },
    };
    renderTab();
    await user.click(emptyStateNew());

    expect(
      screen.getByText("Credits could not be checked just now."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Open billing" })).toBeNull();
  });

  // A start whose answer never came back may still have made its report. A second start
  // would make and charge another, so the list is read first and the made one is opened.
  it("opens the report a lost start made instead of starting a second", async () => {
    const user = userEvent.setup();
    mocks.startRunReport.mockRejectedValueOnce(new Error("network down"));
    renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Run report" })).toBeEnabled(),
    );
    mocks.fetchRunConfigs.mockResolvedValue([
      {
        id: "cfg-made",
        lens: "failures",
        question: "Where is the agent failing?",
        latest_run: { id: "r-made" },
      },
    ]);

    await user.click(screen.getByRole("button", { name: "Run report" }));

    expect(await screen.findByText("Report cfg-made")).toBeInTheDocument();
    expect(mocks.startRunReport).toHaveBeenCalledTimes(1);
  });

  it("starts again after a lost start when the list shows no report made", async () => {
    const user = userEvent.setup();
    mocks.startRunReport.mockRejectedValueOnce(new Error("network down"));
    renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Run report" })).toBeEnabled(),
    );

    await user.click(screen.getByRole("button", { name: "Run report" }));

    expect(await screen.findByText("Report cfg1")).toBeInTheDocument();
    expect(mocks.startRunReport).toHaveBeenCalledTimes(2);
  });

  it("starts again without reading the list after the server refused a start", async () => {
    const user = userEvent.setup();
    mocks.startRunReport.mockRejectedValueOnce(
      // As the app's axios rejects: the body and a statusCode, no response.
      { message: "refused", statusCode: 400 },
    );
    renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Run report" })).toBeEnabled(),
    );

    await user.click(screen.getByRole("button", { name: "Run report" }));

    expect(await screen.findByText("Report cfg1")).toBeInTheDocument();
    expect(mocks.fetchRunConfigs).not.toHaveBeenCalled();
    expect(mocks.startRunReport).toHaveBeenCalledTimes(2);
  });

  // Cancel leaves the builder, but the request is not dropped: the server makes and charges the
  // report either way, so the list and the price are read again once it answers, not before
  // (a read taken before it answers would miss the report).
  it("refreshes the list and the price once a cancelled start answers", async () => {
    const user = userEvent.setup();
    let finish;
    mocks.startRunReport.mockImplementation(
      (_args, signal) =>
        new Promise((resolve, reject) => {
          finish = resolve;
          signal?.addEventListener("abort", () =>
            reject(
              Object.assign(new Error("canceled"), { name: "CanceledError" }),
            ),
          );
        }),
    );
    const { invalidate } = renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    await waitFor(() => expect(mocks.startRunReport).toHaveBeenCalled());
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(invalidate).not.toHaveBeenCalled();

    await act(async () => finish({ config_id: "cfg1", run_id: "r1" }));

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-insights", "ex1", "configs"],
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["run-insights", "ex1", "cost"],
    });
  });

  // Opening another report is a choice to leave the started one: coming back to it reads its
  // own latest run, not the run this visit started.
  it("forgets the started run when another report is opened", async () => {
    const user = userEvent.setup();
    mocks.configs = {
      data: [
        { id: "cfg2", name: "Report B" },
        { id: "cfg1", name: "Report A" },
      ],
      isLoading: false,
      isError: false,
    };
    mocks.startRunReport.mockResolvedValue({ config_id: "cfg2", run_id: "r9" });
    renderTab();
    await user.click(screen.getAllByRole("button", { name: "New report" })[0]);
    await user.click(screen.getByRole("button", { name: "Run report" }));
    expect(await screen.findByText("opened on run r9")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Report A/ }));
    await user.click(screen.getByRole("button", { name: /Report B/ }));

    expect(screen.getByText("opened on run latest")).toBeInTheDocument();
  });

  // The started run only bridges the list's lag: once the report shows it as its latest,
  // the view goes back to the report's own latest run, so a newer run is not hidden.
  it("goes back to the report's latest run once it has caught up with the started one", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    expect(await screen.findByText("opened on run r1")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "report caught up" }));

    expect(screen.getByText("opened on run latest")).toBeInTheDocument();
  });

  it("says a preview uses credits", async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(emptyStateNew());

    expect(screen.getByText(/Preview uses credits/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Preview on 3 trials" }),
    ).toBeEnabled();
  });

  it("holds the preview when the credits don't cover it, and says why", async () => {
    const user = userEvent.setup();
    mocks.cost = {
      ...PRICED,
      data: {
        ...PRICED.data,
        credits: {
          estimate: 3,
          limited: true,
          message: "You have 0.1 credits left this month.",
        },
      },
    };
    renderTab();
    await user.click(emptyStateNew());

    expect(
      screen.getByRole("button", { name: "Preview on 3 trials" }),
    ).toBeDisabled();
    expect(
      screen.getByText(/You have 0.1 credits left this month./),
    ).toBeInTheDocument();
  });

  it("starts again without reading the list after a refusal of any status", async () => {
    const user = userEvent.setup();
    mocks.startRunReport
      .mockRejectedValueOnce({ message: "no credits", statusCode: 402 })
      .mockRejectedValueOnce({ message: "busy", statusCode: 409 });
    renderTab();
    await user.click(emptyStateNew());
    for (let attempt = 0; attempt < 2; attempt += 1) {
      // eslint-disable-next-line no-await-in-loop
      await user.click(screen.getByRole("button", { name: "Run report" }));
      // eslint-disable-next-line no-await-in-loop
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Run report" }),
        ).toBeEnabled(),
      );
    }
    await user.click(screen.getByRole("button", { name: "Run report" }));

    expect(await screen.findByText("Report cfg1")).toBeInTheDocument();
    expect(mocks.fetchRunConfigs).not.toHaveBeenCalled();
    expect(mocks.startRunReport).toHaveBeenCalledTimes(3);
  });

  // With no list in the cache the reports known before the start are not known: every report
  // would look new, so a retry posts again rather than opening one that was already there.
  it("posts again after a lost start when the report list was never loaded", async () => {
    const user = userEvent.setup();
    mocks.startRunReport.mockRejectedValueOnce(new Error("network down"));
    renderTab({}, { known: null });
    await user.click(emptyStateNew());
    await user.click(screen.getByRole("button", { name: "Run report" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Run report" })).toBeEnabled(),
    );
    mocks.fetchRunConfigs.mockResolvedValue([
      {
        id: "cfg-old",
        lens: "failures",
        question: "Where is the agent failing?",
        latest_run: { id: "r-old" },
      },
    ]);

    await user.click(screen.getByRole("button", { name: "Run report" }));

    expect(await screen.findByText("Report cfg1")).toBeInTheDocument();
    expect(mocks.startRunReport).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("Report cfg-old")).toBeNull();
  });
});
