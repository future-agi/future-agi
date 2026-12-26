// "Set role" in a data column's menu: EditDatasetBehaviorView.put
// (futureagi/model_hub/views/develop_dataset.py) stores the role of the one
// column it is sent, and get-dataset-table returns it as `role`.
import { QueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { afterEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ put: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, put: http.put } };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import { columnActionMenuItems } from "../common";
import { dataHelpText } from "../DataGrid/dataHelp";

const DATASET = "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11";
const COLUMN = "6d1b1f7e-3c55-4a2b-8e4b-1f6a9c2d7e01";
const TABLE_KEY = ["dataset-detail", DATASET, 0, [], [], ""];

const column = (over = {}) => ({
  id: COLUMN,
  name: "expected_reply",
  originType: "OTHERS",
  dataType: "text",
  role: null,
  ...over,
});
const menuOf = (col, queryClient = new QueryClient(), viewer = false) =>
  columnActionMenuItems(col, viewer, { queryClient, datasetId: DATASET });
const roleMenu = (col, queryClient) =>
  menuOf(col, queryClient).find((item) => item?.name === "Set role");
const pick = (menu, name) =>
  menu.subMenu.find((item) => item.name === name).action();

afterEach(() => {
  vi.clearAllMocks();
});

describe("Set role in a column's menu", () => {
  it("offers the roles with the stored one checked", () => {
    const checked = (col) =>
      roleMenu(col).subMenu.map((item) => [item.name, item.checked]);
    expect(checked(column())).toEqual([
      ["Input", false],
      ["Expected output", false],
      ["Metadata", false],
      ["None", true],
    ]);
    expect(checked(column({ role: "expected" }))).toEqual([
      ["Input", false],
      ["Expected output", true],
      ["Metadata", false],
      ["None", false],
    ]);
  });

  it("is offered on data columns only, and never to a viewer", () => {
    expect(roleMenu(column({ originType: "run_prompt" }))).toBeUndefined();
    expect(roleMenu(column({ originType: "evaluation" }))).toBeUndefined();
    expect(
      menuOf(column(), new QueryClient(), true).some(
        (item) => item?.name === "Set role",
      ),
    ).toBe(false);
  });

  it("saves the picked role on that column and shows it at once", async () => {
    http.put.mockResolvedValue({
      data: { status: true, result: "Dataset behavior updated successfully" },
    });
    const client = new QueryClient();
    client.setQueryData(TABLE_KEY, {
      data: { result: { column_config: [{ id: COLUMN, role: null }] } },
    });
    const saving = pick(roleMenu(column(), client), "Expected output");
    expect(
      client.getQueryData(TABLE_KEY).data.result.column_config[0].role,
    ).toBe("expected");
    await saving;
    expect(http.put).toHaveBeenCalledExactlyOnceWith(
      `/model-hub/develops/${DATASET}/edit_dataset_behavior/`,
      { column_config: { [COLUMN]: { role: "expected" } } },
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "expected_reply is now Expected output",
      { variant: "success" },
    );
    // The stored role is read again from the server.
    expect(client.getQueryState(TABLE_KEY).isInvalidated).toBe(true);
  });

  it("clears a role with the server's word for no role", async () => {
    http.put.mockResolvedValue({ data: { status: true } });
    await pick(roleMenu(column({ role: "input" })), "None");
    expect(http.put.mock.calls[0][1]).toEqual({
      column_config: { [COLUMN]: { role: "none" } },
    });
  });

  it("says when the role was not saved and reads the stored one again", async () => {
    http.put.mockRejectedValue({
      status: false,
      result: "Only data columns have a role, not generated ones.",
      statusCode: 400,
    });
    const client = new QueryClient();
    client.setQueryData(TABLE_KEY, {
      data: { result: { column_config: [{ id: COLUMN, role: null }] } },
    });
    await pick(roleMenu(column(), client), "Input");
    expect(enqueueSnackbar).toHaveBeenCalledExactlyOnceWith(
      "Only data columns have a role, not generated ones.",
      { variant: "error" },
    );
    expect(client.getQueryState(TABLE_KEY).isInvalidated).toBe(true);
  });
});

describe("grid footer", () => {
  const help = (columns) =>
    dataHelpText({
      kind: "rows",
      total: 1,
      rowsTotal: 1,
      rows: [
        {
          row_id: "r1",
          c1: { cell_value: "Where is it?" },
          c2: { cell_value: "On its way" },
        },
      ],
      columns,
    }).each;

  it("asks for roles until columns carry them, then says what each row has", () => {
    expect(
      help([
        { id: "c1", name: "question", role: null },
        { id: "c2", name: "answer", role: null },
      ]),
    ).toBe("mark an input and an expected column to run experiments");
    expect(
      help([
        { id: "c1", name: "question", role: "input" },
        { id: "c2", name: "answer", role: "expected" },
      ]),
    ).toBe("each has an input and an expected result");
  });
});
