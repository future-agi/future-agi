import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const net = vi.hoisted(() => ({ get: vi.fn() }));
// With splits shown (the shipped default) the dialog also reads the dataset's
// splits list; every other read is a row read.
const isSplitsList = (url) =>
  !url.includes("/get-dataset-table/") && url.includes("split");
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: net.get },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
import { DatasetExportDialog } from "../ExportDialog";

const mount = (props = {}) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <DatasetExportDialog
        open
        datasetId="dataset-export"
        onClose={() => {}}
        {...props}
      />
    </QueryClientProvider>,
  );
beforeEach(() => {
  setRealBackendForTests(true);
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: ["dataset.export"],
  });
  net.get.mockReset();
  net.get.mockImplementation(async (url, { params } = {}) => {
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
          table:
            params.current_page_index === 0
              ? [
                  { row_id: "r1", c1: { cell_value: "one" } },
                  { row_id: "r2", c1: { cell_value: "two" } },
                ]
              : [{ row_id: "r3", c1: { cell_value: "three" } }],
          metadata: {
            total_rows: 3,
            has_more: params.current_page_index === 0,
            dataset_name: "Fixture",
          },
        },
      },
    };
  });
});
afterEach(() => {
  cleanup();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
  vi.restoreAllMocks();
});
it("keeps ordinary CSV and real rows available alongside the advanced formats", async () => {
  // MAIN-RULING-EXPORT-CONTRACT: the claim gates advanced formats, not CSV.
  // Only current-row reads and a CSV download may occur with the gate closed.
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: [],
  });
  const originalCreate = window.URL.createObjectURL;
  const originalRevoke = window.URL.revokeObjectURL;
  const saved = [];
  window.URL.createObjectURL = vi.fn((blob) => {
    saved.push(blob);
    return "blob:csv-export";
  });
  window.URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  try {
    mount();
    expect(screen.getByTestId("dataset-export-dialog")).toBeInTheDocument();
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
    expect(screen.getByTestId("export-file-name")).toHaveTextContent(
      /^fixture\.csv$/,
    );
    expect(screen.queryByTestId("export-version")).not.toBeInTheDocument();
    // Splits are shown, so the Rows choice is offered; "All" is the default.
    expect(screen.getByRole("combobox", { name: "Rows" })).toHaveTextContent(
      /^All/,
    );
    expect(screen.getByTestId("export-rows")).toHaveValue("all");
    fireEvent.click(screen.getByTestId("export-download"));
    expect(saved).toHaveLength(1);
    expect(saved[0].type).toBe("text/csv");
    const text = await new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.readAsText(saved[0]);
    });
    for (const value of ["one", "two", "three"]) expect(text).toContain(value);
    // No advanced-format endpoint or format parameter can slip through: the
    // only other read is the splits list.
    const rowReads = net.get.mock.calls.filter(([url]) => !isSplitsList(url));
    expect(rowReads).toHaveLength(2);
    const otherReads = net.get.mock.calls.filter(([url]) => isSplitsList(url));
    expect(otherReads).toHaveLength(1);
    expect(otherReads[0][0]).toContain("/splits/");
    for (const [url, { params }] of rowReads) {
      expect(url).toContain("/get-dataset-table/");
      expect(params.filters).toBe("[]");
      expect(params).not.toHaveProperty("format");
    }
  } finally {
    window.URL.createObjectURL = originalCreate;
    window.URL.revokeObjectURL = originalRevoke;
  }
});
const listsFor = (url) => {
  if (url.includes("/get-dataset-table/")) return null;
  if (url.includes("split")) return { data: { result: { splits: [] } } };
  return { data: { result: [] } };
};
it("offers advanced formats and the grid filter when only export is claimed", async () => {
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: ["dataset.export"],
  });
  mount({
    currentFilter: {
      filters: [{ column_id: "foreign" }],
      search: "selected",
      label: "Selected rows",
    },
    versionNumber: 9,
  });
  await waitFor(() =>
    expect(screen.getByTestId("export-download")).toBeEnabled(),
  );
  // MAIN-RULING-EXPORT-CONTRACT: the open format gate exposes all five
  // advanced writers; real-backend mode does not impose a CSV/JSON-only cap.
  expect(screen.getAllByRole("radio").map((input) => input.value)).toEqual([
    "csv",
    "json",
    "jsonl",
    "parquet",
    "openai_ft",
    "openai_evals",
  ]);
  // Versions are not claimed: no Version choice. The grid's selection is
  // offered, and it is the default.
  expect(
    screen.queryByRole("combobox", { name: "Version" }),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Rows" })).toHaveTextContent(
    "Selected rows",
  );
  const reads = net.get.mock.calls.filter(([u]) =>
    u.includes("/get-dataset-table/"),
  );
  // The selection is what the rows read carries, search included.
  expect(
    reads.some(
      ([, { params }]) =>
        params.filters === JSON.stringify([{ column_id: "foreign" }]) &&
        JSON.parse(params.search).key === "selected",
    ),
  ).toBe(true);
});
it.each([
  ["splits", ["dataset.export", "dataset.splits"], false],
  ["versions", ["dataset.export", "dataset.versions"], true],
  ["both", ["dataset.export", "dataset.versions", "dataset.splits"], true],
])(
  "offers the Rows choice, and a Version choice only when versions are claimed (%s)",
  async (_label, madeReal, hasVersion) => {
    setLaunchOverrideForTest({ launch: true, showUnreleased: false, madeReal });
    const table = net.get.getMockImplementation();
    net.get.mockImplementation(
      async (url, config) => listsFor(url) ?? table(url, config),
    );
    mount();
    expect(await screen.findByRole("combobox", { name: "Rows" })).toBeVisible();
    expect(Boolean(screen.queryByRole("combobox", { name: "Version" }))).toBe(
      hasVersion,
    );
    expect(screen.queryByText("All current rows")).not.toBeInTheDocument();
  },
);
it("re-authorizes on reopening instead of exporting cached rows after a refusal", async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const content = (open) => (
    <QueryClientProvider client={client}>
      <DatasetExportDialog
        open={open}
        datasetId="dataset-export"
        onClose={() => {}}
      />
    </QueryClientProvider>
  );
  const view = render(content(true));
  await waitFor(() =>
    expect(screen.getByTestId("export-download")).toBeEnabled(),
  );
  view.rerender(content(false));
  net.get.mockRejectedValue(new Error("Dataset no longer accessible"));
  view.rerender(content(true));
  await screen.findByText(/Couldn't read the rows/);
  expect(screen.getByTestId("export-download")).toBeDisabled();
});
it("exports every paginated row as JSON with exact values", async () => {
  const saved = [];
  window.URL.createObjectURL = vi.fn((blob) => {
    saved.push(blob);
    return "blob:export";
  });
  window.URL.revokeObjectURL = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  mount();
  await waitFor(() =>
    expect(screen.getByTestId("export-download")).toBeEnabled(),
  );
  fireEvent.click(screen.getByRole("radio", { name: /^JSON\s/ }));
  fireEvent.click(screen.getByTestId("export-download"));
  const text = await new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.readAsText(saved[0]);
  });
  const body = JSON.parse(text);
  expect(body.meta.row_count).toBe(3);
  expect(body.rows.map((row) => row.row_id)).toEqual(["r1", "r2", "r3"]);
  expect(body.rows.map((row) => row.fields.Question)).toEqual([
    "one",
    "two",
    "three",
  ]);
});
