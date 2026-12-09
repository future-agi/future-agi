// Edit image uses the product's standard dialog chrome (the Save version
// dialog's): a sentence-case title, a plain Close button, Cancel and a
// primary Save with no icon. A chosen file that decodes shows a preview with
// Save enabled; a file that cannot be shown as an image, or of a type that
// can't be saved, gets an inline error saying which, Save stays disabled and
// the dropzone stays.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { useEditCellStore } from "../../../states";
import DoubleClickEditCell from "../DoubleClickEditCell";

vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));

const OriginalImage = window.Image;

const mountDialog = (value = "") => {
  useEditCellStore.setState({
    editCell: { value, colDef: { dataType: "image" }, data: {} },
  });
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <DoubleClickEditCell dataset="d1" />
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

const UNREADABLE =
  "This file can't be shown as an image. Choose a PNG, JPEG, GIF, WebP or BMP.";
const TYPE_REFUSED =
  "This file type can't be saved. Choose a PNG, JPEG, GIF, WebP or BMP.";

const pick = (name = "cat.png", type = "image/png") => {
  const input = document.querySelector('input[type="file"]');
  const file = new File(["abc"], name, { type });
  fireEvent.change(input, { target: { files: [file] } });
};

afterEach(() => {
  cleanup();
  window.Image = OriginalImage;
  useEditCellStore.setState({ editCell: null });
});

describe("Edit image dialog chrome", () => {
  it("has a sentence-case title", async () => {
    mountDialog();
    expect(await screen.findByText("Edit image")).toBeVisible();
    expect(screen.queryByText("Edit Image")).toBeNull();
  });

  it("closes with the same Close button as the Save version dialog", async () => {
    mountDialog();
    await screen.findByRole("dialog");
    expect(screen.getByRole("button", { name: "Close" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "close-image" })).toBeNull();
  });

  it("puts Cancel and a primary Save in the footer", async () => {
    mountDialog();
    await screen.findByRole("dialog");
    expect(screen.getByRole("button", { name: "Cancel" })).toBeVisible();
    const save = screen.getByRole("button", { name: "Save image" });
    expect(save.className).toContain("MuiButton-contained");
    expect(save.className).toContain("MuiButton-colorPrimary");
  });

  it("shows no icon on Save", async () => {
    mountDialog();
    const save = await screen.findByRole("button", { name: "Save image" });
    expect(save.querySelector(".svg-color")).toBeNull();
    expect(save.querySelector("svg")).toBeNull();
  });

  it("keeps Save disabled with its hint until an image is chosen", async () => {
    mountDialog();
    const save = await screen.findByRole("button", { name: "Save image" });
    expect(save).toBeDisabled();
    expect(screen.getByTestId("edit-image-save-hint")).toHaveTextContent(
      "Choose an image to save",
    );
  });

  it("Cancel closes the dialog", async () => {
    mountDialog();
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(useEditCellStore.getState().editCell).toBeNull(),
    );
  });
});

describe("Edit image after choosing a file", () => {
  it("shows the preview with Save enabled when the image decodes", async () => {
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 10;
        this.naturalHeight = 10;
        setTimeout(() => this.onload?.(), 0);
      }
    };
    mountDialog();
    await screen.findByTestId("edit-image-dropzone");
    pick();
    expect(await screen.findByAltText("Editable")).toBeVisible();
    expect(screen.queryByTestId("edit-image-dropzone")).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeEnabled();
  });

  it("keeps Save disabled and says why when the file cannot be shown as an image", async () => {
    window.Image = class {
      set src(_v) {
        setTimeout(() => this.onerror?.(), 0);
      }
    };
    mountDialog();
    await screen.findByTestId("edit-image-dropzone");
    pick("damaged.png");
    expect(await screen.findByText(UNREADABLE)).toBeVisible();
    expect(screen.queryByText(TYPE_REFUSED)).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
    expect(screen.queryByText("damaged.png")).toBeNull();
    expect(screen.queryByText(/Preview isn.t available/)).toBeNull();
  });

  it("refuses a TIFF as a file type it can't save, with Save disabled", async () => {
    window.Image = class {
      set src(_v) {
        setTimeout(() => this.onerror?.(), 0);
      }
    };
    mountDialog();
    await screen.findByTestId("edit-image-dropzone");
    pick("scan.tiff", "image/tiff");
    expect(await screen.findByText(TYPE_REFUSED)).toBeVisible();
    expect(screen.queryByText(UNREADABLE)).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
    expect(screen.queryByText("scan.tiff")).toBeNull();
  });
});
