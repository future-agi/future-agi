import { describe, expect, it } from "vitest";
import {
  columnLabel,
  gridApiOf,
  mediaValueInfo,
  rowLabelFor,
} from "../changeLabels";

const gridWith = ({ rows = {}, cols = {} } = {}) => ({
  getRowNode: (id) => (rows[id] ? { data: rows[id] } : undefined),
  getColumn: (id) =>
    cols[id] ? { getColDef: () => ({ headerName: cols[id] }) } : null,
});

describe("rowLabelFor", () => {
  it("uses the number the grid shows for the row", () => {
    const api = gridWith({ rows: { r1: { order: 1 } } });
    expect(rowLabelFor("r1", { gridApi: api })).toBe("Row 2");
  });
  it("falls back to the saved version's row order", () => {
    const rowsById = new Map([["r1", { order: 6 }]]);
    expect(rowLabelFor("r1", { gridApi: gridWith(), rowsById })).toBe("Row 7");
  });
  it("numbers pending new rows", () => {
    expect(rowLabelFor("tmp", { newRowNumber: () => 3 })).toBe("New row 3");
  });
  it("never answers a bare 'Row'", () => {
    expect(rowLabelFor("zzz", {})).toBe("A row");
  });
});

describe("columnLabel", () => {
  it("prefers the grid's current header over the saved version's name", () => {
    const api = gridWith({ cols: { c1: "notes2" } });
    const columnsById = new Map([["c1", { name: "notes" }]]);
    expect(columnLabel("c1", { gridApi: api, columnsById })).toBe("notes2");
  });
  it("uses columns added in this session", () => {
    expect(
      columnLabel("c9", { createdCols: [{ id: "c9", name: "urgency" }] }),
    ).toBe("urgency");
  });
  it("never shows an internal column key or a bare 'column'", () => {
    expect(columnLabel("column_3", {})).toBe("A column");
    expect(columnLabel("0d1f6c2e-aaaa-bbbb-cccc-1234567890ab", {})).toBe(
      "A column",
    );
  });
});

describe("mediaValueInfo", () => {
  const png = "data:image/png;name=photo.png;base64," + "A".repeat(2048) + "==";
  it("describes an image data URL as a thumbnail with name and size", () => {
    const info = mediaValueInfo(png);
    expect(info).toMatchObject({
      kind: "image",
      name: "photo.png",
      src: png,
    });
    expect(info.size).toBe("1.5 KB");
  });
  it("describes other media as a file chip", () => {
    const pdf = "data:application/pdf;name=spec%20v2.pdf;base64,AAAA";
    expect(mediaValueInfo(pdf)).toMatchObject({
      kind: "file",
      name: "spec v2.pdf",
    });
  });
  it("reads the first image of an images list", () => {
    expect(mediaValueInfo(JSON.stringify([png]))).toMatchObject({
      kind: "image",
      name: "photo.png",
    });
  });
  it("names a remote image by its file", () => {
    expect(
      mediaValueInfo("https://cdn.example.com/a/cat.jpg?x=1"),
    ).toMatchObject({ kind: "image", name: "cat.jpg" });
  });
  it("gives a default name when the data URL carries none", () => {
    expect(mediaValueInfo("data:image/png;base64,AAAA").name).toBe("Image");
  });
  it("leaves text alone", () => {
    expect(mediaValueInfo("hello")).toBeNull();
    expect(mediaValueInfo(null)).toBeNull();
    expect(mediaValueInfo("https://example.com/page")).toBeNull();
  });
});

describe("gridApiOf", () => {
  it("reads the api behind a ref, a grid component or an api", () => {
    const api = gridWith();
    expect(gridApiOf({ current: api })).toBe(api);
    expect(gridApiOf({ current: { api } })).toBe(api);
    expect(gridApiOf(api)).toBe(api);
  });
  it("is null for an empty ref", () => {
    expect(gridApiOf({ current: null })).toBeNull();
    expect(gridApiOf(null)).toBeNull();
  });
});
