import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { renderWithRouter, screen, within } from "src/utils/test-utils";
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
const run = (ordinal, env, suite, { baseline = false } = {}) => {
  const raw = compareRunsResponse().runs[0];
  return mapCompareRun({
    ...raw,
    is_baseline: baseline,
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
