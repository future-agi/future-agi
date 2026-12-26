import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import { mediaCellKind } from "src/sections/common/Media/mediaModel";
import CustomCellRender from "../CustomCellRender";

// Document cells keep FileCellRenderer, whose preview opens PdfPreviewDrawer
// (same-origin PDF.js); other media values keep the MediaValue chips. The
// routing rule (mediaCellKind) stays real; only the two renderers are stubbed.
/* eslint-disable react/prop-types */
vi.mock("../CellRenderers/FileCellRenderer", () => ({
  default: ({ value }) => <div data-testid="file-cell">{value}</div>,
}));
vi.mock("../CellRenderers/MediaCellRenderer", async () => {
  const { mediaCellKind: realMediaCellKind } = await vi.importActual(
    "src/sections/common/Media/mediaModel",
  );
  return {
    default: ({ value }) => <div data-testid="media-cell">{value}</div>,
    mediaCellKind: realMediaCellKind,
  };
});
/* eslint-enable react/prop-types */

// A stored dataset document: the upload key has no file extension.
const STORED_DOCUMENT = "http://localhost:9000/bucket/documents/ds-1/3f0c9a";

const cellProps = (dataType, value) => {
  const col = { id: "col-1", name: "Column 1", dataType, originType: "others" };
  const colDef = { dataType, originType: "others", col };
  return {
    value,
    colDef,
    column: { colId: "col-1", colDef },
    data: {
      row_id: "row-1",
      "col-1": { cell_value: value, status: "pass", value_infos: {} },
    },
    node: {},
    editable: true,
  };
};

const renderCell = (props) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <CustomCellRender {...props} />
    </QueryClientProvider>,
  );
};

describe("CustomCellRender document columns", () => {
  it.each([
    ["a stored document without an extension", STORED_DOCUMENT],
    ["a PDF link", "https://example.com/files/contract.pdf"],
  ])("renders %s with FileCellRenderer, not a media chip", (_name, value) => {
    // The value is media for a document column, so only the column type
    // keeps it out of the MediaValue chip.
    expect(mediaCellKind(value, "document")).toBe("media");
    renderCell(cellProps("document", value));
    expect(screen.getByTestId("file-cell")).toHaveTextContent(value);
    expect(screen.queryByTestId("media-cell")).not.toBeInTheDocument();
  });

  it("renders an empty document cell with FileCellRenderer", () => {
    renderCell(cellProps("document", null));
    expect(screen.getByTestId("file-cell")).toBeInTheDocument();
    expect(screen.queryByTestId("media-cell")).not.toBeInTheDocument();
  });

  it("keeps the media chip for image columns", () => {
    const value = "https://example.com/images/photo.png";
    renderCell(cellProps("image", value));
    expect(screen.getByTestId("media-cell")).toHaveTextContent(value);
    expect(screen.queryByTestId("file-cell")).not.toBeInTheDocument();
  });
});
