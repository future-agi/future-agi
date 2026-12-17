import React from "react";
import { render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// A keyless install: AG Grid Community only, like a default self-hosted UI.
vi.hoisted(() => {
  globalThis.__FUTURE_AGI_AG_GRID_MODE__ = "community";
});

import { AgGridReact } from "src/components/ag-grid/AgGridReact";
import {
  fromGridColDef,
  getColumnConfig,
  getTypeDefinitions,
  toGridColumnDefs,
} from "../common";

const Stub = () => null;

const column = (id, dataType, originType = "dataset") => ({
  id,
  name: id,
  data_type: dataType,
  origin_type: originType,
  is_frozen: false,
  is_visible: true,
  source_id: originType.startsWith("evaluation") ? "eval-1" : undefined,
});

const config = (eachCol, children) =>
  getColumnConfig({
    eachCol,
    children,
    dataset: "dataset-1",
    queryClient: {},
    getWaveSurferInstance: vi.fn(),
    storeWaveSurferInstance: vi.fn(),
    removeWaveSurferInstance: vi.fn(),
    updateWaveSurferInstance: vi.fn(),
  });

// The dataset grid's columns as DevelopDataV2 builds them: one per data type,
// and an evaluation group with its reason column.
const datasetColumns = () => {
  const plain = ["integer", "float", "json", "boolean", "text", "datetime"].map(
    (type) => config(column(`col-${type}`, type)),
  );
  const evaluation = column("col-eval", "text", "evaluation");
  const reason = column("col-eval-reason", "text", "evaluation_reason");
  const group = config(evaluation, [config(evaluation), config(reason)]);
  // Headers need the dataset page around them; they are not what AG Grid
  // validates here.
  const stubHeaders = (def) => ({
    ...def,
    headerComponent: Stub,
    headerGroupComponent: Stub,
    ...(def.children ? { children: def.children.map(stubHeaders) } : {}),
  });
  return [...plain, group].map(stubHeaders);
};

const emptyDatasource = {
  getRows: (params) => params.success({ rowData: [], rowCount: 0 }),
};

const gridMessages = (spy) =>
  spy.mock.calls
    .map((args) => args.map(String).join(" "))
    .filter((text) => /AG Grid/.test(text));

const renderGrid = (columnDefs) =>
  render(
    <div style={{ height: 300, width: 800 }}>
      <AgGridReact
        rowModelType="serverSide"
        serverSideDatasource={emptyDatasource}
        getRowId={({ data }) => String(data.row_id)}
        dataTypeDefinitions={getTypeDefinitions()}
        columnDefs={columnDefs}
      />
    </div>,
  );

describe("dataset grid column definitions on AG Grid Community", () => {
  let warnSpy;
  let errorSpy;

  beforeEach(() => {
    warnSpy = vi.spyOn(console, "warn");
    errorSpy = vi.spyOn(console, "error");
  });

  afterEach(() => {
    warnSpy.mockRestore();
    errorSpy.mockRestore();
  });

  it("log no invalid-colDef, #45 or #47 warning", async () => {
    const { container } = renderGrid(toGridColumnDefs(datasetColumns()));
    await waitFor(() =>
      expect(
        container.querySelector('.ag-header-cell[col-id="col-integer"]'),
      ).toBeTruthy(),
    );
    expect(gridMessages(warnSpy)).toEqual([]);
    expect(gridMessages(errorSpy)).toEqual([]);
  });

  it("would warn with the app's fields left on the column definitions", async () => {
    const { container } = renderGrid(datasetColumns());
    await waitFor(() =>
      expect(
        container.querySelector('.ag-header-cell[col-id="col-integer"]'),
      ).toBeTruthy(),
    );
    expect(gridMessages(warnSpy).join("\n")).toMatch(/col|dataType|originType/);
  });

  it("keeps the app's fields under context, and gives them back outside the grid", () => {
    const original = config(column("col-eval", "text", "evaluation"));
    const [gridColDef] = toGridColumnDefs([original]);
    expect(gridColDef).not.toHaveProperty("col");
    expect(gridColDef).not.toHaveProperty("dataType");
    expect(gridColDef).not.toHaveProperty("originType");
    expect(gridColDef.context.col).toBe(original.col);
    expect(gridColDef.context.dataType).toBe("text");
    expect(gridColDef.context.originType).toBe("evaluation");
    const restored = fromGridColDef(gridColDef);
    expect(restored.col).toBe(original.col);
    expect(restored.originType).toBe("evaluation");
    expect(restored.field).toBe(original.field);
  });

  it("gives integer columns the text type and float columns no AG Grid data type", () => {
    // Integer edits stay text so AG Grid's numeric parser cannot round them.
    expect(config(column("a", "integer")).cellDataType).toBe("text");
    expect(config(column("b", "float")).cellDataType).toBe(false);
    expect(config(column("c", "text")).cellDataType).toBe("text");
    expect(getTypeDefinitions().json.extendsDataType).toBe("object");
  });
});
