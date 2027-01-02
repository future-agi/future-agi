// An image the app stored is kept under a generated key (a UUID). The image
// dialog names it by its original file name when there is one, else by its
// column ("screenshot image"), and gives its size when the browser or the
// storage reports it, leaving the size out otherwise. The key is not shown
// anywhere, Remove's confirmation included. On a phone, Cancel and Save
// image share one row.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { formatBytes as fData } from "../../Versions/changeLabels";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { useEditCellStore } from "../../../states";
import DoubleClickEditCell from "../DoubleClickEditCell";
import {
  imageDisplayName,
  imageMetaOf,
  isStorageKeyName,
  loadedImageBytes,
} from "../mediaEditorRoute";

vi.mock("src/components/custom-audio/AudioPlayerModal", () => ({
  default: () => null,
}));

const OBJECT_NAME = "3f2a9c1e-7b4d-4e8a-9f0b-1c2d3e4f5a6b";
const STORED = `https://storage.example.com/images/d1/${OBJECT_NAME}`;
const STORED_PNG = `${STORED}.png`;
const OTHER_OBJECT_NAME = "8c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f";
const STORED_OTHER = `https://storage.example.com/images/d1/${OTHER_OBJECT_NAME}`;
const DATA_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==";

const OriginalImage = window.Image;
const originalMatchMedia = window.matchMedia;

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

// What the browser's resource timing reports for loaded images (set on
// the same object the dialog reads, and put back after each test).
const perf = globalThis.performance;
const ownEntries = Object.prototype.hasOwnProperty.call(
  perf,
  "getEntriesByName",
);
const originalEntries = perf.getEntriesByName;
const loadedSizes = (sizes) => {
  perf.getEntriesByName = (name) => (name in sizes ? [sizes[name]] : []);
};

// What the storage answers to the dialog's size check: a content length
// for the links in `sizes`, none for any other.
const storageSizes = (sizes = {}) =>
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url) => ({
      ok: true,
      headers: {
        get: (name) =>
          name.toLowerCase() === "content-length" && url in sizes
            ? String(sizes[url])
            : null,
      },
    })),
  );

beforeEach(() => storageSizes());

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  if (ownEntries) perf.getEntriesByName = originalEntries;
  else delete perf.getEntriesByName;
  window.Image = OriginalImage;
  window.matchMedia = originalMatchMedia;
  useEditCellStore.setState({ editCell: null });
});

const keyShown = () =>
  document.body.textContent.includes(OBJECT_NAME) ||
  document.querySelector(`[title*="${OBJECT_NAME}"]`) !== null;

describe("Image dialog for a stored image", () => {
  it("names it by its column, not by the storage key, with its size", async () => {
    loadedSizes({ [STORED]: { decodedBodySize: 2048, encodedBodySize: 2048 } });
    decodes();
    imageCell(STORED);
    await screen.findByAltText("Editable");
    expect(screen.getByTestId("edit-image-file-status")).toHaveTextContent(
      "screenshot image",
    );
    await waitFor(() =>
      expect(screen.getByTestId("edit-image-meta").textContent).toBe(
        `Image · 300 × 200 px · ${fData(2048)}`,
      ),
    );
    expect(keyShown()).toBe(false);
  });

  it("keeps the type from the extension and leaves out a size it does not know", async () => {
    loadedSizes({ [STORED_PNG]: { decodedBodySize: 0, encodedBodySize: 0 } });
    decodes();
    imageCell(STORED_PNG);
    await screen.findByAltText("Editable");
    expect(screen.getByTestId("edit-image-file-status")).toHaveTextContent(
      "screenshot image",
    );
    await waitFor(() =>
      expect(screen.getByTestId("edit-image-meta").textContent).toBe(
        "PNG image · 300 × 200 px",
      ),
    );
    expect(document.body.textContent).not.toMatch(/unknown/i);
    expect(keyShown()).toBe(false);
  });

  it("names it by its column in Remove's confirmation too", async () => {
    loadedSizes({});
    decodes();
    imageCell(STORED_PNG);
    await screen.findByAltText("Editable");
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(
      await screen.findByText(
        "Are you sure you want to delete screenshot image?",
      ),
    ).toBeVisible();
    expect(keyShown()).toBe(false);
  });

  it("gives the size the storage reports when the browser does not share it", async () => {
    loadedSizes({ [STORED_OTHER]: { decodedBodySize: 0, encodedBodySize: 0 } });
    storageSizes({ [STORED_OTHER]: 3072 });
    decodes();
    imageCell(STORED_OTHER);
    await screen.findByAltText("Editable");
    await waitFor(() =>
      expect(screen.getByTestId("edit-image-meta").textContent).toBe(
        `Image · 300 × 200 px · ${fData(3072)}`,
      ),
    );
    expect(document.body.textContent).not.toContain(OTHER_OBJECT_NAME);
  });

  it("names it by its column in dark mode", async () => {
    loadedSizes({});
    decodes();
    imageCell(STORED, "dark");
    await screen.findByAltText("Editable");
    expect(screen.getByTestId("edit-image-file-status")).toHaveTextContent(
      "screenshot image",
    );
    expect(keyShown()).toBe(false);
  });
});

describe("Image dialog footer at 390 px", () => {
  it("keeps Cancel and Save image on one row", async () => {
    installViewport(390);
    decodes();
    imageCell(DATA_URL);
    await screen.findByAltText("Editable");
    const cancel = screen.getByRole("button", { name: "Cancel" });
    const save = screen.getByRole("button", { name: "Save image" });
    const row = cancel.parentElement;
    expect(save.parentElement).toBe(row);
    expect(getComputedStyle(row).flexWrap).toBe("nowrap");
    expect(screen.getByTestId("edit-image-save-hint")).toHaveTextContent(
      "Choose a different image to save",
    );
  });
});

describe("stored image names", () => {
  it("treats a UUID or a digest as a storage key, not a name", () => {
    expect(isStorageKeyName(OBJECT_NAME)).toBe(true);
    expect(isStorageKeyName(`${OBJECT_NAME}.png`)).toBe(true);
    expect(isStorageKeyName("9e107d9d372bb6826bd81d3542a419d6")).toBe(true);
    expect(isStorageKeyName("home-page.png")).toBe(false);
    expect(isStorageKeyName("cafe.png")).toBe(false);
  });

  it("gives no name for a stored link, but keeps its type", () => {
    expect(imageMetaOf(STORED)).toEqual({ name: "", type: "", bytes: null });
    expect(imageMetaOf(STORED_PNG)).toEqual({
      name: "",
      type: "PNG",
      bytes: null,
    });
  });

  it("shows the original name, else the column's image, else Image", () => {
    expect(imageDisplayName({ name: "cat.png" }, "screenshot")).toBe("cat.png");
    expect(imageDisplayName({ name: "" }, "screenshot")).toBe(
      "screenshot image",
    );
    expect(imageDisplayName({ name: "" }, "")).toBe("Image");
    expect(imageDisplayName({ name: "" }, "image")).toBe("image");
    expect(imageDisplayName({ name: "" }, "Product images")).toBe(
      "Product images",
    );
  });

  it("reads the loaded size of a link and nothing for a data URL", () => {
    const view = {
      location: { href: "https://app.example.com/d/d1" },
      performance: {
        getEntriesByName: (name) =>
          name === STORED_PNG ? [{ decodedBodySize: 4096 }] : [],
      },
    };
    expect(loadedImageBytes(STORED_PNG, view)).toBe(4096);
    expect(loadedImageBytes(STORED, view)).toBeNull();
    expect(loadedImageBytes(DATA_URL, view)).toBeNull();
  });
});
