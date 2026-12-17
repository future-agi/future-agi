// An image cell opened from the grid edits in the image dialog, titled with
// the row and column it belongs to: a preview with its type, size and
// dimensions, Replace and Remove, and "Save image". The stored data: URL or
// link is not shown as text, and a phone gets the same dialog inside the
// screen.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { formatBytes as fData } from "../../Versions/changeLabels";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { useEditCellStore } from "../../../states";
import DoubleClickEditCell from "../DoubleClickEditCell";
import { imageMetaOf } from "../mediaEditorRoute";

vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));

const DATA_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==";
const LINK = "https://cdn.example.com/shots/home-page.png?sig=abc123";

const OriginalImage = window.Image;
const originalMatchMedia = window.matchMedia;

// The grid's own column for an image: its editor falls back to the text one.
const imageCell = (value, mode = "light") => {
  useEditCellStore.setState({
    editCell: {
      value,
      colDef: {
        dataType: "image",
        headerName: "screenshot",
        cellEditor: "TextCellEditor",
        editable: false,
      },
      data: { order: 2, row_id: "r3" },
    },
  });
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette(mode) })}>
        <DoubleClickEditCell dataset="d1" />
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

const decodes = () => {
  window.Image = class {
    set src(_v) {
      this.naturalWidth = 300;
      this.naturalHeight = 200;
      setTimeout(() => this.onload?.(), 0);
    }
  };
};

afterEach(() => {
  cleanup();
  window.Image = OriginalImage;
  window.matchMedia = originalMatchMedia;
  useEditCellStore.setState({ editCell: null });
});

describe("Image cell with an image", () => {
  it("opens the image dialog titled with the row and column", async () => {
    decodes();
    imageCell(DATA_URL);
    expect(await screen.findByRole("dialog")).toBeVisible();
    expect(screen.getByTestId("edit-cell-dialog-title")).toHaveTextContent(
      "Row 3 · screenshot",
    );
  });

  it("shows a preview, not the data URL in a text field", async () => {
    decodes();
    imageCell(DATA_URL);
    expect(await screen.findByAltText("Editable")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(document.body.textContent).not.toContain("base64");
    expect(document.body.textContent).not.toContain("data:image");
  });

  it("gives the type, dimensions and size of the cell's image", async () => {
    decodes();
    imageCell(DATA_URL);
    await screen.findByAltText("Editable");
    await waitFor(() =>
      expect(screen.getByTestId("edit-image-meta")).toHaveTextContent(
        `PNG image · 300 × 200 px · ${fData(16)}`,
      ),
    );
    expect(screen.getByTestId("edit-image-file-status")).toHaveTextContent(
      "screenshot image",
    );
  });

  it("offers Replace, Remove and a Save image primary", async () => {
    decodes();
    imageCell(DATA_URL);
    await screen.findByAltText("Editable");
    expect(screen.getByRole("button", { name: "Replace" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Remove" })).toBeVisible();
    const save = screen.getByRole("button", { name: "Save image" });
    expect(save.className).toContain("MuiButton-contained");
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  });

  it("names a linked image by its file, without the link's query", async () => {
    decodes();
    imageCell(LINK);
    await screen.findByAltText("Editable");
    expect(screen.getByTestId("edit-image-file-status")).toHaveTextContent(
      "home-page.png",
    );
    await waitFor(() =>
      expect(screen.getByTestId("edit-image-meta")).toHaveTextContent(
        "PNG image · 300 × 200 px",
      ),
    );
    expect(document.body.textContent).not.toContain("sig=abc123");
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("keeps the same dialog in dark mode", async () => {
    decodes();
    imageCell(DATA_URL, "dark");
    expect(await screen.findByRole("dialog")).toBeVisible();
    expect(await screen.findByAltText("Editable")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeVisible();
  });
});

describe("Image cell with no image", () => {
  it("shows the dropzone and a disabled Save image, not an empty text field", async () => {
    imageCell("");
    expect(await screen.findByRole("dialog")).toBeVisible();
    expect(screen.getByTestId("edit-cell-dialog-title")).toHaveTextContent(
      "Row 3 · screenshot",
    );
    const zone = screen.getByTestId("edit-image-dropzone");
    expect(zone).toHaveTextContent("Drop an image or click to upload");
    expect(zone.querySelector('input[type="file"]')).not.toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByTestId("edit-image-save-hint")).toHaveTextContent(
      "Choose an image to save",
    );
  });
});

describe("Image cell at 390 px", () => {
  it("opens the image dialog, not the text sheet", async () => {
    installViewport(390);
    decodes();
    imageCell(DATA_URL);
    expect(await screen.findByRole("dialog")).toBeVisible();
    expect(screen.getByTestId("edit-cell-dialog-title")).toHaveTextContent(
      "Row 3 · screenshot",
    );
    expect(await screen.findByAltText("Editable")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeVisible();
  });
});

describe("imageMetaOf", () => {
  it("reads the name, type and size of a data URL", () => {
    expect(
      imageMetaOf("data:image/jpeg;name=cat%20photo.jpg;base64,AAAA"),
    ).toEqual({ name: "cat photo.jpg", type: "JPEG", bytes: 3 });
  });

  it("gives no name for a data URL without one", () => {
    expect(imageMetaOf(DATA_URL)).toEqual({
      name: "",
      type: "PNG",
      bytes: 16,
    });
  });

  it("reads a link's file name and type", () => {
    expect(imageMetaOf(LINK)).toEqual({
      name: "home-page.png",
      type: "PNG",
      bytes: null,
    });
  });

  it("is empty for an empty cell", () => {
    expect(imageMetaOf("")).toEqual({ name: "", type: "", bytes: null });
  });
});
