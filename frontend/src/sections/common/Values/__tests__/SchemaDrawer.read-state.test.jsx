import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import SchemaDrawer from "../SchemaDrawer";

const { readDataset, putSchema, refreshGrid } = vi.hoisted(() => ({
  readDataset: vi.fn(),
  putSchema: vi.fn(),
  refreshGrid: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: { put: putSchema } }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (_, { dataset_id }) => `/model-hub/datasets/${dataset_id}/schema/`,
  uncontractedApiPath: (_, { dataset_id }) =>
    `/model-hub/datasets/${dataset_id}/schema/`,
}));
vi.mock("src/api/develop/develop-detail", async () => {
  const { useQuery } = await import("@tanstack/react-query");
  return {
    // Keep real query transitions, cache and refetch failure semantics. Only
    // transport is replaced; no launch-visibility override is needed to mount.
    useGetDatasetDetail: (id, options, params) =>
      useQuery({
        queryKey: ["get-dataset-detail", id, params],
        queryFn: readDataset,
        ...options,
      }),
  };
});
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSet: () => ({ addOp: vi.fn() }),
}));
vi.mock("../ColumnFromPathDialog", () => ({ default: () => null }));
vi.mock("../TransformsSection", () => ({ default: () => null }));

const DATASET_ID = "schema-read-fixture";
const DEFINITION = {
  type: "object",
  properties: { question: { type: "string" } },
  required: ["question"],
};
const EMPTY = {
  metadata: { dataset_name: "Schema fixture", total_rows: 0 },
  column_config: [],
  table: [],
  dataset_config: {},
};
const STORED = {
  metadata: { dataset_name: "Schema fixture", total_rows: 1 },
  column_config: [
    { id: "question", name: "question", role: "input", data_type: "text" },
  ],
  table: [{ row_id: "sample-row", question: { cell_value: "Original" } }],
  dataset_config: {
    schema: { declared: DEFINITION, enforce: "off", preset: "inferred" },
  },
};
// The only row misses its required value, so enabling the preview asks first.
const MISMATCHED = {
  ...STORED,
  table: [{ row_id: "sample-row", question: { cell_value: "" } }],
};
const UNAVAILABLE = "Dataset schema could not be loaded. Refresh to try again.";
const STALE =
  "Refresh failed. Showing the last loaded sample. Refresh before saving.";
const TestSchemaDrawer = /** @type {import("react").ComponentType<any>} */ (
  SchemaDrawer
);
let queryClient;

beforeEach(() => {
  vi.clearAllMocks();
  queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity },
      mutations: { retry: false },
    },
  });
  // DatasetSchemaView.put (model_hub/views/dataset_schema.py) answers what it
  // stored.
  putSchema.mockImplementation(async (_url, body) => ({
    data: { status: true, result: body },
  }));
});

afterEach(() => {
  cleanup();
  queryClient.clear();
});

function openDrawer() {
  const onClose = vi.fn();
  render(
    <QueryClientProvider client={queryClient}>
      <TestSchemaDrawer open datasetId={DATASET_ID} onClose={onClose} />
    </QueryClientProvider>,
  );
  return onClose;
}

function expectNoAbsentSchemaClaim() {
  expect(
    screen.queryByText(
      "No schema yet. Pick a starting point and press Declare.",
    ),
  ).not.toBeInTheDocument();
}

function expectNoWriteControl() {
  const declare = screen.queryByRole("button", {
    name: "Declare",
    exact: true,
  });
  if (declare) expect(declare).toBeDisabled();
  expect(putSchema).not.toHaveBeenCalled();
}

describe("SchemaDrawer read states", () => {
  it("shows an initial failure instead of indefinite sampling or an absent schema", async () => {
    readDataset.mockRejectedValue(new Error("Read unavailable"));
    const close = openDrawer();
    expect(await screen.findByRole("alert")).toHaveTextContent(UNAVAILABLE);
    expect(screen.queryByText("· sampling rows…")).not.toBeInTheDocument();
    expectNoAbsentSchemaClaim();
    expectNoWriteControl();
    expect(
      screen.getByRole("button", { name: "Refresh", exact: true }),
    ).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Close", exact: true }));
    expect(close).toHaveBeenCalledTimes(1);
  });

  it("shows loading without asserting that the declaration is absent", () => {
    readDataset.mockReturnValue(new Promise(() => {}));
    openDrawer();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Loading dataset schema…",
    );
    expect(
      screen.getByRole("button", { name: "Refresh", exact: true }),
    ).toBeDisabled();
    expectNoAbsentSchemaClaim();
    expectNoWriteControl();
  });

  it("distinguishes a successful empty sample from unavailable data", async () => {
    readDataset.mockResolvedValue(EMPTY);
    openDrawer();
    expect(
      await screen.findByText("No rows to infer a schema from yet."),
    ).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Declare", exact: true }),
    ).toBeEnabled();
    fireEvent.click(
      screen.getByRole("button", { name: "Declared", exact: true }),
    );
    expect(
      screen.getByText(
        "No schema yet. Pick a starting point and press Declare.",
      ),
    ).toBeVisible();
    expect(putSchema).not.toHaveBeenCalled();
  });

  it("retries an initial failure and restores the exact stored schema without writing", async () => {
    readDataset
      .mockRejectedValueOnce(new Error("Read unavailable"))
      .mockResolvedValue(STORED);
    openDrawer();
    expect(await screen.findByRole("alert")).toHaveTextContent(UNAVAILABLE);
    fireEvent.click(
      screen.getByRole("button", { name: "Refresh", exact: true }),
    );
    const editor = await screen.findByRole("textbox", {
      name: "Declared schema",
      exact: true,
    });
    expect(JSON.parse(editor.value)).toEqual(DEFINITION);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Declare", exact: true }),
    ).toBeEnabled();
    expect(readDataset).toHaveBeenCalledTimes(2);
    expect(putSchema).not.toHaveBeenCalled();
  });

  it("retains a draft after refresh failure and blocks stale saves including an open confirmation", async () => {
    readDataset
      .mockResolvedValueOnce(MISMATCHED)
      .mockRejectedValueOnce(new Error("Refresh unavailable"))
      .mockResolvedValue(MISMATCHED);
    openDrawer();
    const editor = await screen.findByRole("textbox", {
      name: "Declared schema",
      exact: true,
    });
    const edited = { ...DEFINITION, title: "Retained draft" };
    const text = JSON.stringify(edited, null, 2);
    fireEvent.change(editor, { target: { value: text } });
    fireEvent.click(
      screen.getByRole("button", { name: "Refresh", exact: true }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Preview mismatches", exact: true }),
    );
    expect(
      await screen.findByRole("alert", { hidden: true }),
    ).toHaveTextContent(STALE);
    expect(editor).toHaveValue(text);
    expect(editor).toBeDisabled();
    for (const name of [
      "Declare",
      "Save",
      "Preview mismatches",
      "Enable preview",
    ]) {
      const button = screen.getByRole("button", {
        name,
        exact: true,
        hidden: true,
      });
      expect(button).toBeDisabled();
      fireEvent.click(button);
    }
    expect(putSchema).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: "Cancel", exact: true }),
    );
    // MUI restores the drawer's accessibility only after the dialog exits.
    fireEvent.click(
      await screen.findByRole("button", { name: "Refresh", exact: true }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("alert")).not.toBeInTheDocument(),
    );
    expect(editor).toHaveValue(text);
    expect(editor).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Save", exact: true }));
    await waitFor(() => expect(putSchema).toHaveBeenCalledTimes(1));
    expect(putSchema).toHaveBeenCalledWith(
      `/model-hub/datasets/${DATASET_ID}/schema/`,
      {
        declared: edited,
        enforce: "off",
        preset: "inferred",
      },
    );
    await waitFor(() => expect(refreshGrid).toHaveBeenCalledTimes(1));
  });
});

describe("SchemaDrawer mismatch choices", () => {
  const NOTE = /set to reject rows that don't match, but file imports/;
  const choices = async () =>
    within(
      await screen.findByRole("group", { name: "Schema enforcement" }),
    ).getAllByRole("button");

  it("offers Off and Preview mismatches, and no rejection the server does not make", async () => {
    readDataset.mockResolvedValue(STORED);
    openDrawer();
    expect((await choices()).map((choice) => choice.textContent)).toEqual([
      "Off",
      "Preview mismatches",
    ]);
    expect(screen.getByRole("button", { name: "Off" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  });

  it("opens a dataset stored as reject, says what is not checked and writes only on a choice", async () => {
    const stored = { ...STORED.dataset_config.schema, enforce: "reject" };
    readDataset.mockResolvedValue({
      ...STORED,
      dataset_config: { schema: stored },
    });
    openDrawer();
    const buttons = await choices();
    expect(buttons).toHaveLength(2);
    for (const button of buttons)
      expect(button).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText(NOTE)).toBeVisible();
    expect(putSchema).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Off" }));
    await waitFor(() =>
      expect(putSchema).toHaveBeenCalledExactlyOnceWith(
        `/model-hub/datasets/${DATASET_ID}/schema/`,
        { ...stored, enforce: "off" },
      ),
    );
  });
});
