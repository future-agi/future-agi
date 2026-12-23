import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import {
  setLaunchOverrideForTest,
  isLaunchBuild,
} from "src/launch/launchSwitch";
import {
  isRealBackend,
  setRealBackendForTests,
} from "src/sections/develop/realBackendCaps";
import { DatasetExportDialog } from "../ExportDialog";

const net = vi.hoisted(() => ({ get: vi.fn() }));
// With splits shown the dialog also reads the dataset's splits list; every
// other read is a row read.
const isSplitsList = (url) =>
  !url.includes("/get-dataset-table/") && url.includes("split");
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: net.get },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
const originalCreate = window.URL.createObjectURL;
const originalRevoke = window.URL.revokeObjectURL;
let saved;
beforeEach(() => {
  setRealBackendForTests(null);
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: [],
  });
  net.get.mockReset();
  net.get.mockImplementation(async (url) => {
    if (isSplitsList(url)) return { data: { result: { splits: [] } } };
    expect(url).toContain("/get-dataset-table/");
    return {
      data: {
        result: {
          column_config: [
            {
              id: "c1",
              name: "Question",
              data_type: "text",
              origin_type: "OTHERS",
            },
          ],
          table: [{ row_id: "r1", c1: { cell_value: "readable fixture" } }],
          metadata: { total_rows: 1, has_more: false, dataset_name: "Fixture" },
        },
      },
    };
  });
  saved = [];
  window.URL.createObjectURL = vi.fn((blob) => {
    saved.push(blob);
    return "blob:fixture";
  });
  window.URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  setRealBackendForTests(null);
  vi.restoreAllMocks();
  window.URL.createObjectURL = originalCreate;
  window.URL.revokeObjectURL = originalRevoke;
});
const mount = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const close = vi.fn();
  const element = () => (
    <QueryClientProvider client={client}>
      <DatasetExportDialog
        open
        datasetId="dataset-a"
        onClose={close}
        {...props}
      />
    </QueryClientProvider>
  );
  const view = render(element());
  return { close, rerender: () => view.rerender(element()) };
};
it("offers every export format while CSV still downloads real-backend rows", async () => {
  const { close } = mount();
  expect(isLaunchBuild()).toBe(true);
  expect(isRealBackend()).toBe(true);
  expect(screen.getAllByRole("radio").map((input) => input.value)).toEqual([
    "csv",
    "json",
    "jsonl",
    "parquet",
    "openai_ft",
    "openai_evals",
  ]);
  await waitFor(() =>
    expect(screen.getByTestId("export-download")).toBeEnabled(),
  );
  // The download is every row; a launch build offers no split to choose.
  expect(screen.getByText("All current rows")).toBeInTheDocument();
  expect(screen.queryByTestId("export-rows")).not.toBeInTheDocument();
  expect(net.get.mock.calls.some(([url]) => isSplitsList(url))).toBe(false);
  fireEvent.click(screen.getByTestId("export-download"));
  expect(close).toHaveBeenCalledOnce();
  expect(saved).toHaveLength(1);
  const text = await new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.readAsText(saved[0]);
  });
  expect(text).toContain("readable fixture");
  const rowReads = net.get.mock.calls.filter(([url]) => !isSplitsList(url));
  expect(rowReads.length).toBeGreaterThan(0);
  expect(rowReads.every(([url]) => url.includes("/get-dataset-table/"))).toBe(
    true,
  );
});
// One version as DatasetVersionReadSerializer answers it.
const datasetVersion = (number, isLatest) => ({
  id: `version-${number}`,
  dataset: "dataset-a",
  parent_version: `version-${number - 1}`,
  created_by: { id: "user-a", name: "Member" },
  organization: "org-a",
  workspace: "workspace-a",
  content_hash: "",
  description: "",
  metadata: {},
  source_revision: "",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  item_count: 1,
  tags: [],
  number,
  is_latest: isLatest,
  row_count: 1,
  counts: { added: 0, modified: 1, deleted: 0, split_changes: 0 },
  labels: [],
  environment_labels: [],
  label_moves: [],
});
// A saved version's rows as build_version_table answers them.
const versionTable = (number) => ({
  table: [
    {
      row_id: "r1",
      order: 0,
      c1: {
        cell_id: null,
        cell_value: `fixture of v${number}`,
        metadata: {
          response_time_ms: null,
          token_count: null,
          annotation: null,
        },
        status: "pass",
        value_infos: [],
        feedback_info: {},
      },
      version_item_id: "item-1",
      row_meta: {
        source: null,
        split_ids: [],
        metadata: {},
        created_at: null,
        updated_at: null,
        change: null,
      },
    },
  ],
  column_config: [
    {
      id: "c1",
      name: "Question",
      eval_tag: [],
      is_frozen: null,
      is_visible: true,
      data_type: "text",
      source_type: "text",
      origin_type: "OTHERS",
      source_id: null,
      average_score: null,
      order_index: 0,
      status: "Completed",
      metadata: { run_prompt: false, run_prompt_id: [] },
      choices_map: {},
      reason_column: false,
      is_numeric_eval: false,
      is_numeric_eval_percentage: false,
    },
  ],
  metadata: {
    dataset_name: "Fixture",
    total_rows: 1,
    total_pages: 1,
    page_size: 500,
    current_page_index: 0,
    has_more: false,
    next_page_index: null,
    next_cursor: null,
    is_exact: true,
    snapshot_bound: false,
    error_messages: [],
    status: { dataset_status: "Completed" },
    splits: [],
    as_of: {
      number,
      latest_number: 6,
      compare: "none",
      change: null,
      latest_view: false,
    },
  },
  dataset_config: {},
  synthetic_dataset: false,
  is_processing_data: false,
});
it("names the older version whose rows the file holds", async () => {
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: ["dataset.versions"],
  });
  const latestRead = net.get.getMockImplementation();
  net.get.mockImplementation(async (url, config) => {
    if (url.endsWith("/versions/"))
      return {
        data: {
          status: true,
          result: {
            dataset_id: "dataset-a",
            versions: [datasetVersion(6, true), datasetVersion(5, false)],
            limit: 100,
            offset: 0,
            has_more: false,
          },
        },
      };
    if (url.endsWith("/versions/version-5/table/"))
      return { data: { status: true, result: versionTable(5) } };
    return latestRead(url, config);
  });
  mount({ versionNumber: 5 });
  expect(await screen.findByText("All rows of v5")).toBeInTheDocument();
  expect(screen.queryByText("All current rows")).not.toBeInTheDocument();
  await waitFor(() =>
    expect(screen.getByTestId("export-download")).toBeEnabled(),
  );
  fireEvent.click(screen.getByTestId("export-download"));
  expect(saved).toHaveLength(1);
  const text = await new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.readAsText(saved[0]);
  });
  expect(text).toContain("fixture of v5");
  expect(text).not.toContain("readable fixture");
});
it("keeps an advanced selection chosen when the claim list changes", async () => {
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: ["dataset.export"],
  });
  const { rerender } = mount();
  expect(screen.getAllByRole("radio").map((input) => input.value)).toEqual([
    "csv",
    "json",
    "jsonl",
    "parquet",
    "openai_ft",
    "openai_evals",
  ]);
  await waitFor(() =>
    expect(screen.getByTestId("export-download")).toBeEnabled(),
  );
  fireEvent.click(
    screen.getAllByRole("radio").find((input) => input.value === "json"),
  );
  expect(screen.getByTestId("export-file-name").textContent).toMatch(/\.json$/);
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: [],
  });
  rerender();
  expect(screen.getAllByRole("radio").map((input) => input.value)).toEqual([
    "csv",
    "json",
    "jsonl",
    "parquet",
    "openai_ft",
    "openai_evals",
  ]);
  expect(screen.getByTestId("export-file-name").textContent).toMatch(/\.json$/);
  expect(isRealBackend()).toBe(true);
});
it("preserves the current-row export failure and retry control", async () => {
  net.get.mockRejectedValue(new Error("offline fixture"));
  mount();
  await screen.findByText(/Couldn't read the rows/);
  expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
  expect(screen.getByTestId("export-download")).toBeDisabled();
  expect(saved).toEqual([]);
});
