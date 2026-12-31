import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import ConfirmDeleteDatasets from "../ConfirmDeleteDatasets";
import { datasetDeleteDependencies, deleteConfirmCopy } from "../datasetList";
import { deleteConfirmCopy as baseHeaderDeleteConfirmCopy, deleteConfirmCopyWithDependencies as headerDeleteConfirmCopy } from "src/sections/develop-detail/DevelopBar/deleteConfirmCopy";
import { fetchDatasetDeleteDependencies } from "../hooks/useDatasetDeleteDependencies";
import { isSurfaceShown, setLaunchOverrideForTest } from "src/launch/launchSwitch";

vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return { ...actual, default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() } };
});

const DS_UI_ID = "11111111-1111-4111-8111-111111111111";
const DS_OTHER_ID = "22222222-2222-4222-8222-222222222222";

// Real origin/dev GetDatasetsView payload shape (no guessed leaderboard/result fields)
const REAL_DEV_DATASET_ROW = {
  id: DS_UI_ID,
  name: "Golden Benchmark",
  number_of_datapoints: 42,
  number_of_experiments: 0,
  number_of_optimisations: 1,
  derived_datasets: 2,
  created_at: "2026-12-01 10:00",
  dataset_type: "generative_llm",
  source: "build",
  updated_at: "2026-12-10T10:00:00Z",
};

// The launch guard refuses the leaderboards route (no lane has claimed it), so
// asking for it made every delete warn about leaderboards nobody can have.
describe("deleting a dataset in a build without leaderboards", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setLaunchOverrideForTest({ launch: true, showUnreleased: false });
    axios.get.mockImplementation(async (url) => {
      if (url !== endpoints.develop.datasetRuns.list(DS_UI_ID))
        throw new Error(`Unexpected GET ${url}`);
      return {
        data: {
          status: true,
          result: { results: [], count: 0, has_more: false, offset: 0 },
        },
      };
    });
  });
  afterEach(() => setLaunchOverrideForTest(null));

  it("counts no leaderboards and never asks for them", async () => {
    // The surface says shown; only the route says whether it can be read.
    expect(isSurfaceShown("exp.leaderboards")).toBe(true);
    expect(
      await fetchDatasetDeleteDependencies([REAL_DEV_DATASET_ROW]),
    ).toEqual({ leaderboards: 0, results: 0 });
    expect(axios.get.mock.calls.map(([url]) => url)).toEqual([
      endpoints.develop.datasetRuns.list(DS_UI_ID),
    ]);
  });

  it("still says so when the stored results can't be counted", async () => {
    axios.get.mockRejectedValue(new Error("Network unavailable"));
    expect(
      await fetchDatasetDeleteDependencies([REAL_DEV_DATASET_ROW]),
    ).toEqual({ leaderboards: 0, results: null });
  });

  it("does not warn about an empty dataset", async () => {
    render(
      <ConfirmDeleteDatasets
        open
        onClose={vi.fn()}
        onConfirm={vi.fn()}
        isLoading={false}
        datasets={[{ ...REAL_DEV_DATASET_ROW, derived_datasets: 0 }]}
      />,
    );
    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    // The warning waits for the counts: let them arrive first.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(
      screen.queryByTestId("dataset-delete-impact-warning"),
    ).not.toBeInTheDocument();
  });
});

describe("dataset deletion confirmation dependencies (real dev contract)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("reads only real origin/dev fields and leaves unverified leaderboard/result counts null instead of fabricating 0", () => {
    const deps = datasetDeleteDependencies([REAL_DEV_DATASET_ROW]);
    expect(deps).toEqual({
      experiments: 0,
      versions: 0,
      derivedDatasets: 2,
      leaderboards: null,
      results: null,
    });

    // Guessed fields absent from origin/dev API are ignored
    const withGuessed = datasetDeleteDependencies([
      {
        ...REAL_DEV_DATASET_ROW,
        numberOfLeaderboards: 99,
        storedResultsCount: 88,
      },
    ]);
    expect(withGuessed.leaderboards).toBeNull();
    expect(withGuessed.results).toBeNull();

    const listCopy = deleteConfirmCopy([REAL_DEV_DATASET_ROW], {
      includeUnknownDownstreamWarning: true,
    });
    expect(listCopy.blocked).toBe(false);
    expect(listCopy.hasUnknownDownstream).toBe(true);
    expect(listCopy.body).toMatch(/may stop linked leaderboards or stored results/i);
    expect(listCopy.body).not.toMatch(/\b0 leaderboards\b/i);
    expect(listCopy.body).not.toMatch(/\b0 stored results\b/i);

    const headerCopy = headerDeleteConfirmCopy([REAL_DEV_DATASET_ROW], {
      includeUnknownDownstreamWarning: true,
    });
    expect(headerCopy.hasUnknownDownstream).toBe(true);
    expect(headerCopy.body).toMatch(/may stop linked leaderboards or stored results/i);
  });

  it("handles verified-zero dependencies cleanly when tenant-scoped APIs confirm 0 leaderboards and 0 stored results", () => {
    const item = {
      ...REAL_DEV_DATASET_ROW,
      name: "Clean set",
      derived_datasets: 0,
    };
    const deps = datasetDeleteDependencies([item], {
      leaderboards: 0,
      results: 0,
    });
    expect(deps).toEqual({
      experiments: 0,
      versions: 0,
      derivedDatasets: 0,
      leaderboards: 0,
      results: 0,
    });

    const listCopy = deleteConfirmCopy([item], {
      leaderboards: 0,
      results: 0,
      includeUnknownDownstreamWarning: true,
    });
    expect(listCopy.blocked).toBe(false);
    expect(listCopy.hasUnknownDownstream).toBe(false);
    expect(listCopy.body).toBe("You can undo for a few seconds.");

    const headerCopy = headerDeleteConfirmCopy([item], {
      leaderboards: 0,
      results: 0,
      includeUnknownDownstreamWarning: true,
    });
    expect(headerCopy.blocked).toBe(false);
    expect(headerCopy.hasUnknownDownstream).toBe(false);
    expect(headerCopy.body).toBe("This action cannot be undone.");
    expect(baseHeaderDeleteConfirmCopy([item]).body).toBe("This action cannot be undone.");
  });

  it("warns about discovered leaderboards, stored results, and the experiments deleted with the dataset on both list and header copy", () => {
    const items = [
      {
        ...REAL_DEV_DATASET_ROW,
        id: DS_UI_ID,
        name: "Alpha",
        number_of_experiments: 2,
        latest_version: { number: 4 },
      },
      {
        ...REAL_DEV_DATASET_ROW,
        id: DS_OTHER_ID,
        name: "Beta",
        number_of_experiments: 1,
        latest_version: { number: 2 },
      },
    ];
    const copy = deleteConfirmCopy(items, { leaderboards: 5, results: 20 });
    expect(copy.blocked).toBe(false);
    expect(copy.dependencies).toEqual({
      experiments: 3,
      versions: 6,
      derivedDatasets: 4,
      leaderboards: 5,
      results: 20,
    });
    expect(copy.body).toMatch(
      /^3 experiments on these datasets will be deleted too\. /,
    );
    expect(copy.body).toMatch(/5 leaderboards/);
    expect(copy.body).toMatch(/20 stored results/);
    expect(copy.body).toMatch(/Export/i);

    const headerCopy = headerDeleteConfirmCopy([items[0]], {
      experiments: 0,
      leaderboards: 1,
      results: 1,
    });
    expect(headerCopy.body).toMatch(/1 leaderboard/);
    expect(headerCopy.body).toMatch(/1 stored result/);
    expect(headerCopy.body).toMatch(/Export/i);

    const headerWithExperiments = headerDeleteConfirmCopy([items[0]], {
      leaderboards: 0,
      results: 0,
    });
    expect(headerWithExperiments.title).toBe('Delete "Alpha"?');
    expect(headerWithExperiments.body).toMatch(
      /^2 experiments on this dataset will be deleted too\. /,
    );
    expect(headerWithExperiments.blocked).toBe(false);
  });

  it("discovers real workspace leaderboards and stored results via origin/dev APIs and renders them in ConfirmDeleteDatasets", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url === endpoints.develop.w5.leaderboards) {
        return {
          data: {
            status: true,
            result: {
              results: [
                {
                  id: "lb-1",
                  name: "Support Board",
                  dataset_ids: [DS_UI_ID],
                  datasets: [{ id: DS_UI_ID, name: "Golden Benchmark" }],
                },
                {
                  id: "lb-2",
                  name: "Multi Board",
                  dataset_ids: [DS_OTHER_ID, DS_UI_ID],
                  datasets: [
                    { id: DS_OTHER_ID, name: "Other" },
                    { id: DS_UI_ID, name: "Golden Benchmark" },
                  ],
                },
                {
                  id: "lb-unrelated",
                  name: "Unrelated Board",
                  dataset_ids: [DS_OTHER_ID],
                  datasets: [{ id: DS_OTHER_ID, name: "Other" }],
                },
              ],
              count: 3,
              snapshot: "a".repeat(64),
              next: null,
            },
          },
        };
      }
      if (url === endpoints.develop.datasetRuns.list(DS_UI_ID)) {
        return {
          data: {
            status: true,
            result: {
              results: [{ id: "run-1" }],
              count: 15,
              has_more: true,
              offset: 0,
            },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    const fetched = await fetchDatasetDeleteDependencies([REAL_DEV_DATASET_ROW]);
    expect(fetched).toEqual({ leaderboards: 2, results: 15 });

    const onExport = vi.fn();
    const onConfirm = vi.fn();
    render(
      <ConfirmDeleteDatasets
        open
        onClose={vi.fn()}
        onConfirm={onConfirm}
        onExport={onExport}
        isLoading={false}
        datasets={[REAL_DEV_DATASET_ROW]}
      />,
    );

    expect(screen.getByText('Delete "Golden Benchmark"?')).toBeVisible();
    await waitFor(() => {
      const depRow = screen.getByTestId("dataset-delete-dependencies");
      expect(depRow).toHaveTextContent("2 derived datasets");
      expect(depRow).toHaveTextContent("2 leaderboards");
      expect(depRow).toHaveTextContent("15 stored results");
    });

    expect(
      screen.getByTestId("dataset-delete-impact-warning"),
    ).toHaveTextContent(
      /Leaderboards referencing this dataset will lose rankings/i,
    );

    fireEvent.click(screen.getByTestId("dataset-delete-export"));
    expect(onExport).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("shows an honest non-zero-claiming warning when dependency APIs fail instead of hiding impact as 0", async () => {
    axios.get.mockRejectedValue(new Error("Network unavailable"));

    render(
      <ConfirmDeleteDatasets
        open
        onClose={vi.fn()}
        onConfirm={vi.fn()}
        isLoading={false}
        datasets={[REAL_DEV_DATASET_ROW]}
      />,
    );

    await waitFor(() => {
      expect(
        screen.getByTestId("dataset-delete-impact-warning"),
      ).toHaveTextContent(/Could not verify linked leaderboards or stored results/i);
    });
    expect(screen.queryByText(/0 leaderboards/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/0 stored results/i)).not.toBeInTheDocument();
  });

  it("hides impact warning when tenant-scoped APIs confirm 0 linked leaderboards and 0 stored results", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url === endpoints.develop.w5.leaderboards) {
        return {
          data: {
            status: true,
            result: {
              results: [],
              count: 0,
              snapshot: "b".repeat(64),
              next: null,
            },
          },
        };
      }
      if (url === endpoints.develop.datasetRuns.list(DS_UI_ID)) {
        return {
          data: {
            status: true,
            result: { results: [], count: 0, has_more: false, offset: 0 },
          },
        };
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    render(
      <ConfirmDeleteDatasets
        open
        onClose={vi.fn()}
        onConfirm={vi.fn()}
        isLoading={false}
        datasets={[{ ...REAL_DEV_DATASET_ROW, derived_datasets: 0 }]}
      />,
    );

    await waitFor(() => {
      expect(
        screen.queryByTestId("dataset-delete-impact-warning"),
      ).not.toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("dataset-delete-dependencies"),
    ).not.toBeInTheDocument();
  });
});
