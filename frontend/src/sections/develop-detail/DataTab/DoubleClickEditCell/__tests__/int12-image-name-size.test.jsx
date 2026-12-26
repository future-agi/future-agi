// The image dialog for an image already in the dataset: it shows the file
// name the cell's data stores with the image (not "Uploaded image") and
// gives sizes in the same KB as the Save version dialog (1 KB = 1024 bytes),
// so one image reads the same size on both screens.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { useEditCellStore } from "../../../states";
import DoubleClickEditCell from "../DoubleClickEditCell";
import { mediaValueInfo } from "../../Versions/changeLabels";

vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));

const STORAGE_ID = "3f2a9c1e-7b4d-4e8a-9f0b-1c2d3e4f5a6b";
const STORED = `https://storage.example.com/images/d1/${STORAGE_ID}`;
// 30,312 bytes of PNG data: 30.3 kB in thousands, 29.6 KB in 1024s.
const BIG_DATA_URL = `data:image/png;base64,${"A".repeat(40416)}`;

const OriginalImage = window.Image;

const decodes = () => {
  window.Image = class {
    set src(_v) {
      this.naturalWidth = 320;
      this.naturalHeight = 200;
      setTimeout(() => this.onload?.(), 0);
    }
  };
};

const imageCell = (value, cell = {}) => {
  useEditCellStore.setState({
    editCell: {
      value,
      column: { colId: "c-shot" },
      colDef: {
        field: "c-shot",
        dataType: "image",
        headerName: "screenshot",
        cellEditor: "TextCellEditor",
        editable: false,
      },
      data: {
        order: 0,
        row_id: "r1",
        "c-shot": { cell_value: value, ...cell },
      },
    },
  });
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <DoubleClickEditCell dataset="d1" />
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.Image = OriginalImage;
  useEditCellStore.setState({ editCell: null });
});

describe("image dialog for an image already saved", () => {
  it.each([
    [{ metadata: { file_name: "image-seed.png" } }],
    [{ metadata: { original_name: "image-seed.png" } }],
    [{ value_infos: { name: "image-seed.png" } }],
  ])("shows the stored file name (%j)", async (cell) => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({ ok: true, headers: { get: () => null } })),
    );
    decodes();
    imageCell(STORED, cell);
    await screen.findByAltText("Editable");
    expect(screen.getByTestId("edit-image-file-status")).toHaveTextContent(
      "image-seed.png",
    );
    expect(screen.queryByText("Uploaded image")).toBeNull();
    // The stored name also tells the type.
    await waitFor(() =>
      expect(screen.getByTestId("edit-image-meta")).toHaveTextContent(
        /^PNG image · 320 × 200 px/,
      ),
    );
  });

  it("gives the size in the same KB as the Save version dialog", async () => {
    decodes();
    imageCell(BIG_DATA_URL);
    await screen.findByAltText("Editable");
    await waitFor(() =>
      expect(screen.getByTestId("edit-image-meta")).toHaveTextContent(
        "PNG image · 320 × 200 px · 29.6 KB",
      ),
    );
    expect(mediaValueInfo(BIG_DATA_URL).size).toBe("29.6 KB");
  });
});
