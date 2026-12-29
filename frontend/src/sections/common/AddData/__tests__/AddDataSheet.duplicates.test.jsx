import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { openAddData, closeAddData } from "../addDataStore";
import AddDataSheet from "../AddDataSheet";
import { servedMatchCount } from "../mappingModel";
import { allDuplicatesSentence } from "../PreviewPane";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      get: (...args) => mocks.get(...args),
      post: (...args) => mocks.post(...args),
      put: vi.fn(),
      patch: vi.fn(),
      delete: vi.fn(),
    },
  };
});

vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, gridWritesClassic: () => false };
});

vi.mock("src/api/develop/develop-detail", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useDevelopDatasetList: () => ({
      data: [{ datasetId: "ds-1", name: "Existing Dataset" }],
    }),
    useGetDatasetColumns: () => ({ data: [] }),
  };
});

const IMPORTS = "/model-hub/datasets/imports/";
const COLUMNS = [
  { name: "input", data_type: "text" },
  { name: "output", data_type: "text" },
  { name: "session_id", data_type: "text" },
];
const NO_SESSIONS =
  "No sessions in this window. Widen the range, or check that your traces set session.id.";
const NO_TRACES = "No traces in this window. Widen the range.";

const sessionItem = (id) => ({
  temp_id: id,
  status: "new",
  session_id: id,
  cells: { input: "Where is my refund?", output: "Sent.", session_id: id },
});

// The served preview lists only what it adds; the sessions or traces the
// dataset already holds are counted in `summary.skip_duplicates`.
const servedPreview = ({ items = [], skipped = 0 }) => ({
  preview_id: "preview-1",
  columns: COLUMNS,
  items,
  total: items.length,
  summary: {
    add: items.length,
    skip_duplicates: skipped,
    needs_review: items.length,
    rejected: 0,
  },
});

const openAddRows = (kind, preview) => {
  mocks.post.mockImplementation((url) =>
    Promise.resolve({ data: { result: url === IMPORTS ? preview : {} } }),
  );
  openAddData({
    source: { kind, project_id: "proj-1" },
    target: { dataset_id: "ds-1" },
  });
  render(<AddDataSheet />);
};

describe("Add rows when the dataset already holds what matched", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setRealBackendForTests(true);
    mocks.get.mockResolvedValue({
      data: { result: { projects: [{ id: "proj-1", name: "Support Prod" }] } },
    });
  });

  afterEach(() => {
    closeAddData();
    setRealBackendForTests(null);
    cleanup();
  });

  it("says every matching session is already in the dataset, not that the window is empty", async () => {
    openAddRows("sessions", servedPreview({ skipped: 3 }));

    expect(
      await screen.findByTestId("add-data-all-duplicates-notice"),
    ).toHaveTextContent("All 3 matching sessions are already in this dataset.");
    expect(screen.getByTestId("add-data-summary-add")).toHaveTextContent(
      "Add 0 rows",
    );
    expect(screen.getByTestId("add-data-summary-skip")).toHaveTextContent(
      "skip 3 duplicates (already imported)",
    );
    // The count and the source list say what matched, not what is added.
    expect(screen.getByTestId("add-data-match-count")).toHaveTextContent(
      "3 sessions match",
    );
    expect(screen.getByRole("radio", { name: /Sessions/ })).toHaveTextContent(
      /Sessions\s*3$/,
    );
    expect(screen.queryByText(NO_SESSIONS)).toBeNull();
    expect(screen.queryByText(/How to set it/)).toBeNull();
    // Nothing is listed, so there is no mapping to warn about.
    expect(screen.queryByTestId("add-data-automap")).toBeNull();
    expect(screen.queryByText(/Fills nothing yet/)).toBeNull();
    expect(screen.getByTestId("add-data-commit")).toBeDisabled();
  });

  it("says every matching trace is already in the dataset", async () => {
    openAddRows("traces", servedPreview({ skipped: 6 }));

    expect(
      await screen.findByTestId("add-data-all-duplicates-notice"),
    ).toHaveTextContent("All 6 matching traces are already in this dataset.");
    expect(screen.getByTestId("add-data-match-count")).toHaveTextContent(
      "6 traces match",
    );
    expect(screen.getByRole("radio", { name: /Traces/ })).toHaveTextContent(
      /Traces\s*6$/,
    );
    expect(screen.queryByText(NO_TRACES)).toBeNull();
    expect(screen.queryByText(/Fills nothing yet/)).toBeNull();
    expect(screen.getByTestId("add-data-commit")).toBeDisabled();
  });

  it("keeps the singular for one match that is already imported", async () => {
    openAddRows("sessions", servedPreview({ skipped: 1 }));

    expect(
      await screen.findByTestId("add-data-all-duplicates-notice"),
    ).toHaveTextContent("The matching session is already in this dataset.");
    expect(screen.getByTestId("add-data-match-count")).toHaveTextContent(
      "1 session matches",
    );
    expect(screen.getByTestId("add-data-summary-skip")).toHaveTextContent(
      "skip 1 duplicate (already imported)",
    );
  });

  it("counts the duplicates in what matched when some sessions are new", async () => {
    openAddRows(
      "sessions",
      servedPreview({ items: [sessionItem("sess-old-404")], skipped: 3 }),
    );

    expect(await screen.findAllByTestId("add-data-item")).toHaveLength(1);
    expect(screen.getByTestId("add-data-summary-add")).toHaveTextContent(
      "Add 1 row",
    );
    expect(screen.getByTestId("add-data-summary-skip")).toHaveTextContent(
      "skip 3 duplicates (already imported)",
    );
    expect(screen.getByTestId("add-data-match-count")).toHaveTextContent(
      "4 sessions match",
    );
    expect(screen.getByRole("radio", { name: /Sessions/ })).toHaveTextContent(
      /Sessions\s*4$/,
    );
    expect(screen.queryByTestId("add-data-all-duplicates-notice")).toBeNull();
    expect(screen.queryByText(NO_SESSIONS)).toBeNull();
    // The listed row has cells, so the mapping line describes them.
    expect(screen.getByTestId("add-data-automap")).toHaveTextContent(
      "Fills input, output, session_id · every column filled",
    );
    await waitFor(() =>
      expect(screen.getByTestId("add-data-commit")).toBeEnabled(),
    );
  });

  it("keeps the empty state when no session is in the window", async () => {
    openAddRows("sessions", servedPreview({}));

    expect(await screen.findByText(NO_SESSIONS)).toBeInTheDocument();
    expect(screen.getByText(/How to set it/)).toBeInTheDocument();
    expect(screen.getByTestId("add-data-match-count")).toHaveTextContent(
      "0 sessions match",
    );
    expect(screen.queryByTestId("add-data-all-duplicates-notice")).toBeNull();
    // The mapping line stays for an empty window.
    expect(screen.getByTestId("add-data-automap")).toHaveTextContent(
      /^Fills nothing yet/,
    );
  });

  it("keeps the empty state when no trace is in the window", async () => {
    openAddRows("traces", servedPreview({}));

    expect(await screen.findByText(NO_TRACES)).toBeInTheDocument();
    expect(screen.getByTestId("add-data-match-count")).toHaveTextContent(
      "0 traces match",
    );
    expect(screen.queryByTestId("add-data-all-duplicates-notice")).toBeNull();
  });
});

describe("what a served preview matched", () => {
  it("adds the skipped duplicates to the rows it lists", () => {
    expect(servedMatchCount(servedPreview({ skipped: 3 }))).toBe(3);
    expect(
      servedMatchCount(
        servedPreview({ items: [sessionItem("a")], skipped: 3 }),
      ),
    ).toBe(4);
    expect(servedMatchCount(servedPreview({}))).toBe(0);
    expect(servedMatchCount(null)).toBeNull();
  });

  it("names this dataset for duplicates the preview only counts", () => {
    expect(allDuplicatesSentence([], "Golden", "trace", 6)).toBe(
      "All 6 matching traces are already in this dataset.",
    );
    expect(allDuplicatesSentence([], "Golden", "session", 1)).toBe(
      "The matching session is already in this dataset.",
    );
  });
});
