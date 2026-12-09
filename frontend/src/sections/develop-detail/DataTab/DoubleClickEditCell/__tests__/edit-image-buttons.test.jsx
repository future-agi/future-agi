import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import EditImageZoom from "../EditImageZoom";

const mount = (value) =>
  render(
    <EditImageZoom
      params={{ value }}
      setImageZoomModal={vi.fn()}
      onClose={vi.fn()}
      onCellValueChanged={vi.fn()}
    />,
  );

describe("Edit image actions", () => {
  it("offers no action buttons when the cell has no image, only the dropzone", async () => {
    mount("");
    expect(await screen.findByTestId("edit-image-dropzone")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Upload" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Replace" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
  });

  it("offers Replace and Remove, not Upload, when an image exists", () => {
    mount("data:image/png;base64,AAAA");
    expect(screen.getByRole("button", { name: "Replace" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Remove" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Upload" })).toBeNull();
  });
});

describe("Edit image empty dropzone", () => {
  it("shows a dashed dropzone with upload copy and accepted types", async () => {
    mount("");
    const zone = await screen.findByTestId("edit-image-dropzone");
    expect(zone).toHaveTextContent("Drop an image or click to upload");
    expect(zone).toHaveTextContent("PNG, JPEG, GIF, WebP or BMP");
    expect(zone).not.toHaveTextContent("TIFF");
    expect(zone).toHaveTextContent("No size limit");
    expect(getComputedStyle(zone).borderStyle).toBe("dashed");
  });

  it("keeps a clickable file input inside the zone and drops the old slab", async () => {
    mount("");
    const zone = await screen.findByTestId("edit-image-dropzone");
    const input = zone.querySelector('input[type="file"]');
    expect(input).not.toBeNull();
    expect(input.getAttribute("accept")).toContain("image/png");
    expect(input.getAttribute("accept")).toContain("image/gif");
    expect(input.getAttribute("accept")).not.toContain("image/tiff");
    expect(screen.queryByText("No image added")).toBeNull();
    expect(screen.queryByAltText("No image placeholder")).toBeNull();
  });

  it("does not render the dropzone when an image exists", () => {
    mount("data:image/png;base64,AAAA");
    expect(screen.queryByTestId("edit-image-dropzone")).toBeNull();
  });
});

describe("Edit image save state", () => {
  const OriginalImage = window.Image;
  const UNREADABLE =
    "This file can't be shown as an image. Choose a PNG, JPEG, GIF, WebP or BMP.";
  const TYPE_REFUSED =
    "This file type can't be saved. Choose a PNG, JPEG, GIF, WebP or BMP.";
  const READ_FAILED = "Couldn't read this file. Choose another image.";
  const pick = (
    container,
    name = "cat.png",
    type = "image/png",
    content = "abc",
  ) => {
    const input = container.querySelector('input[type="file"]');
    const file = new File([content], name, { type });
    fireEvent.change(input, { target: { files: [file] } });
  };
  // Images that settle only when the test says so, found by their src.
  const deferredImages = () => {
    const images = [];
    window.Image = class {
      set src(v) {
        this.source = v;
        images.push(this);
      }
      get src() {
        return this.source;
      }
    };
    return images;
  };
  const imageOf = (images, content) =>
    images.find((img) => String(img.src).includes(btoa(content)));
  const previewBox = () =>
    screen.getByAltText("Editable").parentElement.parentElement;
  const decodes = () => {
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 10;
        this.naturalHeight = 10;
        setTimeout(() => this.onload?.(), 0);
      }
    };
  };
  const failsToDecode = () => {
    window.Image = class {
      set src(_v) {
        setTimeout(() => this.onerror?.(), 0);
      }
    };
  };

  afterEach(() => {
    window.Image = OriginalImage;
    vi.unstubAllGlobals();
  });

  it("disables Save until an image is chosen", async () => {
    const { container } = mount("");
    const save = await screen.findByRole("button", { name: "Save image" });
    expect(save).toBeDisabled();
    expect(container.querySelector("form")).not.toBeNull();
  });

  it("disables Save for an image that has not been changed", () => {
    mount("data:image/png;base64,AAAA");
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
  });

  it("shows progress while a chosen image is being read", async () => {
    window.Image = class {
      set src(_v) {}
    };
    const { container } = mount("");
    await screen.findByTestId("edit-image-dropzone");
    pick(container);
    expect(await screen.findByText("Reading image…")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
  });

  it("enables Save and says the image was replaced once it is read", async () => {
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 10;
        this.naturalHeight = 10;
        setTimeout(() => this.onload?.(), 0);
      }
    };
    const { container } = mount("data:image/png;base64,AAAA");
    pick(container);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Save image" })).toBeEnabled(),
    );
    expect(screen.getByText("Replaced · cat.png")).toBeVisible();
  });

  it("keeps a tiny image in a preview box that is still big enough to see", async () => {
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 1;
        this.naturalHeight = 1;
        setTimeout(() => this.onload?.(), 0);
      }
    };
    mount("data:image/png;base64,AAAA");
    const img = await screen.findByAltText("Editable");
    await waitFor(() => {
      const box = img.parentElement.parentElement;
      expect(getComputedStyle(box).minHeight).toBe("120px");
      expect(getComputedStyle(box).minWidth).toBe("160px");
    });
  });

  it("sits the preview on a neutral surface, without a dark overlay", async () => {
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 40;
        this.naturalHeight = 20;
        setTimeout(() => this.onload?.(), 0);
      }
    };
    mount("data:image/png;base64,AAAA");
    const img = await screen.findByAltText("Editable");
    expect(getComputedStyle(img.parentElement).backgroundColor).not.toBe(
      "rgba(0, 0, 0, 0.5)",
    );
  });

  it("keeps the cell's image and disables Save when a new file cannot be shown", async () => {
    decodes();
    const { container } = mount("data:image/png;base64,AAAA");
    await screen.findByAltText("Editable");
    failsToDecode();
    pick(container, "damaged.png");
    expect(await screen.findByText(UNREADABLE)).toBeVisible();
    expect(screen.queryByText(TYPE_REFUSED)).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByAltText("Editable")).toHaveAttribute(
      "src",
      "data:image/png;base64,AAAA",
    );
    expect(screen.queryByText(/Replaced ·/)).toBeNull();
  });

  it("refuses a file the server cannot store even when the browser draws it", async () => {
    decodes();
    const { container } = mount("");
    await screen.findByTestId("edit-image-dropzone");
    pick(container, "logo.svg", "image/svg+xml");
    expect(await screen.findByText(TYPE_REFUSED)).toBeVisible();
    expect(screen.queryByText(UNREADABLE)).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
  });

  it("says the file type can't be saved for a file that is not an image", async () => {
    decodes();
    const { container } = mount("");
    await screen.findByTestId("edit-image-dropzone");
    pick(container, "notes.txt", "text/plain");
    expect(await screen.findByText(TYPE_REFUSED)).toBeVisible();
    expect(screen.queryByText(UNREADABLE)).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
  });

  it("keeps the read-failure text when the browser cannot read the file", async () => {
    // Decodes a data: URL; anything else (a null read result) fails.
    window.Image = class {
      set src(v) {
        if (typeof v === "string" && v.startsWith("data:")) {
          this.naturalWidth = 10;
          this.naturalHeight = 10;
          setTimeout(() => this.onload?.(), 0);
        } else {
          setTimeout(() => this.onerror?.(), 0);
        }
      }
    };
    // A failed read fires error, then loadend, with no result.
    vi.stubGlobal(
      "FileReader",
      class {
        readAsDataURL() {
          this.result = null;
          setTimeout(() => {
            this.onerror?.();
            this.onloadend?.();
          }, 0);
        }
      },
    );
    const { container } = mount("");
    await screen.findByTestId("edit-image-dropzone");
    pick(container, "locked.png");
    expect(await screen.findByText(READ_FAILED)).toBeVisible();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 30));
    });
    expect(screen.getByText(READ_FAILED)).toBeVisible();
    expect(screen.queryByText(UNREADABLE)).toBeNull();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
  });

  it("shows the newer file when an earlier unreadable file fails late", async () => {
    const images = deferredImages();
    const { container } = mount("");
    await screen.findByTestId("edit-image-dropzone");
    pick(container, "broken.png", "image/png", "broken");
    await waitFor(() => expect(imageOf(images, "broken")).toBeDefined());
    pick(container, "cat.png", "image/png", "cat");
    await waitFor(() => expect(imageOf(images, "cat")).toBeDefined());
    const broken = imageOf(images, "broken");
    const cat = imageOf(images, "cat");
    await act(async () => {
      cat.naturalWidth = 300;
      cat.naturalHeight = 200;
      cat.onload?.();
    });
    await act(async () => {
      broken.onerror?.();
    });
    expect(screen.getByAltText("Editable")).toHaveAttribute("src", cat.src);
    expect(screen.getByText("cat.png")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save image" })).toBeEnabled();
    expect(screen.queryByText(UNREADABLE)).toBeNull();
  });

  it("keeps a refused file's error when an earlier image finishes loading", async () => {
    const images = deferredImages();
    const { container } = mount("");
    await screen.findByTestId("edit-image-dropzone");
    pick(container, "cat.png", "image/png", "cat");
    await waitFor(() => expect(imageOf(images, "cat")).toBeDefined());
    pick(container, "logo.svg", "image/svg+xml", "<svg/>");
    expect(await screen.findByText(TYPE_REFUSED)).toBeVisible();
    const cat = imageOf(images, "cat");
    await act(async () => {
      cat.naturalWidth = 300;
      cat.naturalHeight = 200;
      cat.onload?.();
    });
    expect(screen.queryByAltText("Editable")).toBeNull();
    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
    expect(screen.getByText(TYPE_REFUSED)).toBeVisible();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
  });

  it("puts the cell's image back at its own size after a file that cannot be shown", async () => {
    window.Image = class {
      set src(_v) {
        this.naturalWidth = 300;
        this.naturalHeight = 200;
        setTimeout(() => this.onload?.(), 0);
      }
    };
    const { container } = mount("data:image/png;base64,AAAA");
    await screen.findByAltText("Editable");
    await waitFor(() =>
      expect(getComputedStyle(previewBox()).width).toBe("300px"),
    );
    failsToDecode();
    pick(container, "damaged.png");
    expect(await screen.findByText(UNREADABLE)).toBeVisible();
    expect(screen.getByAltText("Editable")).toHaveAttribute(
      "src",
      "data:image/png;base64,AAAA",
    );
    expect(getComputedStyle(previewBox()).width).toBe("300px");
    expect(getComputedStyle(previewBox()).height).toBe("200px");
  });

  it("clears the error and enables Save when a good image follows a bad one", async () => {
    failsToDecode();
    const { container } = mount("");
    await screen.findByTestId("edit-image-dropzone");
    pick(container, "broken.png");
    expect(await screen.findByText(UNREADABLE)).toBeVisible();
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
    decodes();
    pick(container, "cat.png");
    expect(await screen.findByAltText("Editable")).toBeVisible();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Save image" })).toBeEnabled(),
    );
    expect(screen.queryByText(UNREADABLE)).toBeNull();
  });
});
