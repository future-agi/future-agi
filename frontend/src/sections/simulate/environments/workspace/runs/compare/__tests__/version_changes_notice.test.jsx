import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { act, renderWithRouter, screen, within } from "src/utils/test-utils";
import { mapCompareRun } from "src/api/simulate-environments/compareRuns";
import { compareRunsResponse } from "src/api/simulate-environments/_fixtures/compareRuns";

vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

const { default: axios } = await import("src/utils/axios");
const { default: VersionChangesNotice } = await import(
  "../version_changes_notice"
);

const version = (piece, label) =>
  label && { id: `${piece}-${label}`, label: label };

// A run as the compare endpoint sends it, through the page's own mapper.
const run = (ordinal, env, suite, { baseline = false, ...rest } = {}) => {
  const raw = compareRunsResponse().runs[0];
  return mapCompareRun({
    ...raw,
    is_baseline: baseline,
    ...rest,
    execution: {
      ...raw.execution,
      id: `run-${ordinal}`,
      ordinal,
      environment_version: version("env", env),
      suite_version: version("suite", suite),
    },
  });
};

const show = (runs) =>
  renderWithRouter(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <VersionChangesNotice envId="env-1" runs={runs} />
    </QueryClientProvider>,
    { route: "/" },
  );
const notice = () => screen.queryByTestId("compare-version-changes");

const ENV_DIFF = {
  summary: "",
  diff: {
    contract: { tools: { added: ["lookup_order"], removed: [], changed: [] } },
    actors: {},
    files: {},
  },
};
const SUITE_DIFF = {
  summary: "",
  diff: { added: ["late-parcel"], removed: [], changed: {} },
};

beforeEach(() => {
  axios.get.mockReset();
  axios.get.mockImplementation(async (url) => ({
    data: url.endsWith("/compare-runs/")
      ? { runs: [], rows: [] }
      : url.includes("/versions/suite/")
        ? SUITE_DIFF
        : ENV_DIFF,
  }));
});

describe("VersionChangesNotice", () => {
  it("names the environment versions when only the environment changed", () => {
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v3", "v6")]);
    expect(notice()).toHaveTextContent(
      "The environment changed between these runs, so a score can move without the agent changing.",
    );
    expect(notice()).toHaveTextContent("Run 8: environment v4 → v3.");
    expect(notice()).not.toHaveTextContent("scenarios v");
  });

  it("names the scenario versions when only the scenarios changed", () => {
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v4", "v5")]);
    expect(notice()).toHaveTextContent(
      "The scenarios changed between these runs, so a score can move without the agent changing.",
    );
    expect(notice()).toHaveTextContent("Run 8: scenarios v6 → v5.");
    expect(notice()).not.toHaveTextContent("environment v");
  });

  it("names both when both changed", () => {
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v3", "v5")]);
    expect(notice()).toHaveTextContent(
      "Run 8: environment v4 → v3 and scenarios v6 → v5.",
    );
  });

  it("shows nothing when the versions are the same", () => {
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v4", "v6")]);
    expect(notice()).toBeNull();
  });

  it("claims nothing about a run from before versioning", () => {
    show([run(10, "v4", "v6", { baseline: true }), run(8, null, null)]);
    expect(notice()).toBeNull();
  });

  it("lists only the runs that differ from the baseline", () => {
    show([
      run(10, "v4", "v6", { baseline: true }),
      run(9, "v4", "v6"),
      run(8, "v4", "v5"),
      run(7, "v3", "v6"),
    ]);
    const lines = within(notice()).getAllByRole("listitem");
    expect(lines).toHaveLength(2);
    expect(lines[0]).toHaveTextContent("Run 8: scenarios v6 → v5.");
    expect(lines[1]).toHaveTextContent("Run 7: environment v4 → v3.");
  });

  it("opens what changed from the baseline's versions to the run's", async () => {
    const user = userEvent.setup();
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v3", "v5")]);
    expect(axios.get).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("button", { name: "View changes for Run 8" }),
    );
    const drawer = await screen.findByRole("dialog", { name: "What changed" });
    expect(drawer).toHaveTextContent(
      "Run 8 compared with Run 10, the baseline",
    );
    const environment = within(drawer).getByTestId(
      "version-changes-environment",
    );
    expect(await within(environment).findByText("lookup_order")).toBeVisible();
    expect(environment).toHaveTextContent("Environmentv4v3");
    const suite = within(drawer).getByTestId("version-changes-suite");
    expect(await within(suite).findByText("late-parcel")).toBeVisible();
    expect(suite).toHaveTextContent("Scenariosv6v5");
    // Against the baseline's version, not each version's own parent.
    expect(
      axios.get.mock.calls
        .filter(([url]) => url.endsWith("/diff/"))
        .map(([url, { params }]) => [url, params]),
    ).toEqual([
      [
        "/simulate/api/harness-environments/env-1/versions/environment/env-v3/diff/",
        { against: "env-v4" },
      ],
      [
        "/simulate/api/harness-environments/env-1/versions/suite/suite-v5/diff/",
        { against: "suite-v6" },
      ],
    ]);
  });

  it("names each changed scenario with its result in both runs", async () => {
    const user = userEvent.setup();
    const suiteDiff = {
      added: [],
      removed: [{ key: "old-case", reason: "Duplicate" }],
      changed: { "late-parcel": ["ideal_outcome", "max_turns"] },
    };
    const row = {
      row_id: "late-parcel",
      scenario_key: "late-parcel",
      scenario: "Parcel stuck for a week",
      results: {
        "run-10": { result: "passed" },
        "run-8": { result: "failed" },
      },
    };
    const comparison = {
      runs: [10, 8].map((ordinal) => ({ execution: { id: `run-${ordinal}` } })),
      rows: [row],
    };
    axios.get.mockImplementation(async (url) => ({
      data: url.endsWith("/compare-runs/") ? comparison : { diff: suiteDiff },
    }));
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v4", "v5")]);
    await user.click(
      screen.getByRole("button", { name: "View changes for Run 8" }),
    );
    expect(await screen.findByText("Parcel stuck for a week")).toBeVisible();
    const suite = screen.getByTestId("version-changes-suite");
    expect(suite).toHaveTextContent("Ideal outcome, Max turns changed");
    expect(suite).toHaveTextContent("PassedFailed");
    // Not in the comparison: its key, and no result.
    expect(suite).toHaveTextContent("old-caseRemoved · Duplicate––");
  });

  const openChanges = async (suiteDiff, compareRuns) => {
    axios.get.mockImplementation(async (url) =>
      url.endsWith("/compare-runs/")
        ? compareRuns()
        : { data: { diff: suiteDiff } },
    );
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v4", "v5")]);
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "View changes for Run 8" }));
    return screen.findByTestId("version-changes-suite");
  };
  const CHANGED = {
    added: [],
    removed: [],
    changed: { "late-parcel": ["max_turns"] },
  };

  it("asks for the two runs' scenarios itself, unfiltered and ungrouped", async () => {
    await openChanges(CHANGED, () => ({ data: { runs: [], rows: [] } }));
    await screen.findByText("late-parcel");
    const [, { params }] = axios.get.mock.calls.find(([url]) =>
      url.endsWith("/compare-runs/"),
    );
    expect(params).toMatchObject({
      runs: "run-10,run-8",
      page: 1,
      page_size: 100,
      search: "",
      filters: "{}",
    });
    expect(params).not.toHaveProperty("group_by");
  });

  it("says what changed while the names and results load", async () => {
    const suite = await openChanges(CHANGED, () => new Promise(() => {}));
    expect(await within(suite).findByText("Max turns changed")).toBeVisible();
    expect(within(suite).getByRole("table")).toHaveAttribute(
      "aria-busy",
      "true",
    );
    expect(suite).not.toHaveTextContent("late-parcel");
    expect(suite).not.toHaveTextContent("–");
  });

  it("still shows the changes when the names and results can't load", async () => {
    const suite = await openChanges(CHANGED, () =>
      Promise.reject({ statusCode: 400 }),
    );
    expect(await within(suite).findByText("late-parcel")).toBeVisible();
    expect(suite).toHaveTextContent("late-parcelMax turns changed––");
    expect(screen.queryByText("Couldn't load the changes.")).toBeNull();
  });

  it("keeps the keys up while it asks again about a run being graded", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let asked = 0;
      const suite = await openChanges(CHANGED, () => {
        asked += 1;
        return asked === 1
          ? Promise.reject({
              statusCode: 409,
              error: "comparison_run_unfinished",
            })
          : new Promise(() => {});
      });
      expect(await within(suite).findByText("late-parcel")).toBeVisible();
      await act(() => vi.advanceTimersByTimeAsync(6_000));
      expect(asked).toBe(2);
      expect(within(suite).getByText("late-parcel")).toBeVisible();
    } finally {
      vi.useRealTimers();
    }
  });

  it("lists a scenario that came back, even when nothing else changed", async () => {
    const suite = await openChanges(
      { added: [], removed: [], changed: {}, restored: ["late-parcel"] },
      () => ({ data: { runs: [], rows: [] } }),
    );
    expect(await within(suite).findByText("late-parcel")).toBeVisible();
    expect(suite).toHaveTextContent("late-parcelRestored");
  });

  it("shows each run's pass rate as its pill does, baseline first", async () => {
    const counts = { passed: 0, scored: 0 };
    show([
      run(10, "v4", "v6", {
        baseline: true,
        scenario_pass_rate: 85,
        scenario_result_counts: { passed: 34, scored: 40 },
      }),
      // Its calls have a rate, but no scenario was scored.
      run(8, "v3", "v6", {
        scenario_pass_rate: null,
        scenario_result_counts: counts,
      }),
    ]);
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "View changes for Run 8" }));
    expect(
      await screen.findByRole("dialog", { name: "What changed" }),
    ).toHaveTextContent("Run 10Baseline85%8Run 8Compared run–");
  });

  it("marks a rule's old wording removed and its new wording added", async () => {
    axios.get.mockResolvedValue({
      data: {
        diff: {
          contract: {
            rules: {
              removed: ["Refund within 30 days."],
              added: ["Refund within 14 days."],
            },
          },
          files: {},
        },
      },
    });
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v3", "v6")]);
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "View changes for Run 8" }));
    const removed = await screen.findByText("Refund within 30 days.");
    expect(removed.closest("del")).toHaveTextContent("−Refund within 30 days.");
    expect(
      screen.getByText("Refund within 14 days.").closest("ins"),
    ).toHaveTextContent("+Refund within 14 days.");
  });

  it("says so, with a retry, when the changes can't load", async () => {
    const user = userEvent.setup();
    axios.get.mockRejectedValue({ statusCode: 404 });
    show([run(10, "v4", "v6", { baseline: true }), run(8, "v3", "v6")]);
    await user.click(
      screen.getByRole("button", { name: "View changes for Run 8" }),
    );
    expect(await screen.findByText("Couldn't load the changes.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
  });
});
