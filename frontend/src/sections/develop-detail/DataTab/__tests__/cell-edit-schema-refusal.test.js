// A dataset set to reject (services/dataset_schema.py) answers an edit that
// breaks its schema with the row, the column and the reason.
import { enqueueSnackbar } from "notistack";
import { afterEach, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, post: http.post } };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import { onCellValueChangedWrapper } from "../common";

afterEach(() => vi.clearAllMocks());

const edit = async (refusal) => {
  http.post.mockRejectedValue(refusal);
  const node = { data: { row_id: "r1", c1: { cell_value: "" } } };
  onCellValueChangedWrapper(
    { invalidateQueries: vi.fn() },
    "ds-1",
  )({
    type: "cellValueChanged",
    source: "edit",
    api: { getRowNode: () => node, refreshCells: vi.fn() },
    column: { colId: "c1", colDef: { dataType: "text" } },
    data: node.data,
    oldValue: "Where is it?",
    newValue: "",
  });
  await vi.waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
  return [enqueueSnackbar.mock.calls[0][0], node.data.c1.cell_value];
};

it("says why the schema refused the edit and puts the value back", async () => {
  expect(
    await edit({
      status: false,
      code: "schema_mismatch",
      result: "Row 2: question is required.",
      statusCode: 400,
    }),
  ).toEqual([
    "Row 2: question is required. Reverting to previous value.",
    "Where is it?",
  ]);
});

it("keeps the general sentence for any other failure", async () => {
  expect(await edit(new Error("Network Error"))).toEqual([
    "Failed to update cell value. Reverting to previous value.",
    "Where is it?",
  ]);
});
