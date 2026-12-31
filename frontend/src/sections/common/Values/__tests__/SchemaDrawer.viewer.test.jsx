// Every reader may open a dataset's schema. Saving one needs workspace write
// access (scoped_dataset(write=True)), so a Viewer's Declare is off, with the
// reason, and nothing is sent.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import SchemaDrawer from "../SchemaDrawer";

const { dataset, putSchema } = vi.hoisted(() => ({
  dataset: { current: null },
  putSchema: vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: { put: putSchema } }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (_, { dataset_id }) => `/model-hub/datasets/${dataset_id}/schema/`,
  uncontractedApiPath: (_, { dataset_id }) =>
    `/model-hub/datasets/${dataset_id}/schema/`,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({
    data: dataset.current,
    refetch: vi.fn(),
    isFetching: false,
    isError: false,
    dataUpdatedAt: 0,
  }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSet: () => ({ addOp: vi.fn() }),
}));
vi.mock("../ColumnFromPathDialog", () => ({ default: () => null }));
vi.mock("../TransformsSection", () => ({ default: () => null }));

const REASON =
  "Viewers can't change a dataset's schema. Ask a workspace admin for Member access.";
const DATASET = {
  metadata: { dataset_name: "Support", total_rows: 1 },
  column_config: [
    { id: "question", name: "question", role: "input", data_type: "text" },
  ],
  table: [{ row_id: "row", question: { cell_value: "Hi" } }],
  dataset_config: {},
};
const DECLARED = {
  ...DATASET,
  // What DatasetSchemaView.put stores.
  dataset_config: {
    schema: {
      declared: {
        type: "object",
        properties: { question: { type: "string" } },
        required: ["question"],
      },
      enforce: "off",
      preset: "inferred",
    },
  },
};

const openAs = (role) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AuthContext.Provider value={{ authenticated: true, role }}>
        <SchemaDrawer open datasetId="d1" onClose={vi.fn()} />
      </AuthContext.Provider>
    </QueryClientProvider>,
  );

beforeEach(() => {
  dataset.current = DATASET;
  putSchema.mockReset();
  putSchema.mockImplementation(async (_url, body) => ({
    data: { status: true, result: body },
  }));
});

describe("the schema drawer by role", () => {
  it.each(["workspace_viewer", "Viewer"])(
    "keeps Declare off for %s, with the reason",
    (role) => {
      openAs(role);
      expect(screen.getByRole("button", { name: "Declare" })).toBeDisabled();
      expect(screen.getByLabelText(REASON)).toBeInTheDocument();
    },
  );

  it("shows a Viewer a declared schema they cannot change", () => {
    dataset.current = DECLARED;
    openAs("workspace_viewer");
    expect(screen.getByLabelText("Declared schema")).toBeDisabled();
    expect(screen.getByLabelText("Declared schema").value).toContain(
      "question",
    );
    expect(screen.getByRole("button", { name: "Off" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Preview mismatches" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Export JSON Schema" }),
    ).toBeEnabled();
  });

  // Undefined: the role has not loaded yet.
  it.each(["workspace_member", "Member", undefined])(
    "lets %s declare a schema",
    async (role) => {
      openAs(role);
      expect(screen.queryByLabelText(REASON)).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Declare" }));
      await waitFor(() => expect(putSchema).toHaveBeenCalledTimes(1));
      expect(putSchema.mock.calls[0][0]).toBe("/model-hub/datasets/d1/schema/");
    },
  );
});
