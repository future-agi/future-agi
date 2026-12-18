import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import EditImageZoom, { validateImageUrl } from "../EditImageZoom";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/common/Values/MediaViewers", () => ({
  useFileSize: () => null,
}));

const OriginalImage = window.Image;
let imageMode = "load";

class MockImage {
  constructor() {
    this.naturalWidth = 640;
    this.naturalHeight = 480;
    this._src = "";
  }
  set src(val) {
    this._src = val;
    queueMicrotask(() => {
      if (imageMode === "fail" && val.includes("broken")) {
        this.onerror?.();
      } else {
        this.onload?.();
      }
    });
  }
  get src() {
    return this._src;
  }
}

describe("EditImageZoom URL replacement", () => {
  beforeEach(() => {
    imageMode = "load";
    window.Image = MockImage;
  });

  afterEach(() => {
    window.Image = OriginalImage;
  });

  it("validates http/https URLs and rejects invalid or unsafe protocols", () => {
    expect(validateImageUrl("https://cdn.example.com/cat.png").valid).toBe(true);
    expect(validateImageUrl("http://cdn.example.com/dog.jpg").valid).toBe(true);
    expect(validateImageUrl("not-a-url").valid).toBe(false);
    expect(validateImageUrl(["javascript", "alert(1)"].join(":")).valid).toBe(false);
    expect(validateImageUrl("").valid).toBe(false);
  });

  it("replaces an existing image with a valid URL, updates preview, and saves it", async () => {
    const onCellValueChanged = vi.fn();
    const onClose = vi.fn();
    render(
      <EditImageZoom
        setImageZoomModal={vi.fn()}
        onClose={onClose}
        onCellValueChanged={onCellValueChanged}
        params={{ value: "https://cdn.example.com/old.png" }}
      />,
    );

    await screen.findByAltText("Editable");
    fireEvent.click(screen.getByRole("button", { name: "Replace by URL" }));

    const input = screen.getByTestId("edit-image-url-input");
    fireEvent.change(input, {
      target: { value: "https://cdn.example.com/new-photo.webp" },
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("edit-image-url-apply"));
    });

    const img = await screen.findByAltText("Editable");
    expect(img).toHaveAttribute(
      "src",
      "https://cdn.example.com/new-photo.webp",
    );

    const saveBtn = screen.getByRole("button", { name: "Save image" });
    expect(saveBtn).toBeEnabled();
    fireEvent.click(saveBtn);

    expect(onCellValueChanged).toHaveBeenCalledWith(
      expect.objectContaining({
        newValue: "https://cdn.example.com/new-photo.webp",
      }),
    );
  });

  it("rejects invalid URLs without overwriting the existing image", async () => {
    render(
      <EditImageZoom
        setImageZoomModal={vi.fn()}
        onClose={vi.fn()}
        onCellValueChanged={vi.fn()}
        params={{ value: "https://cdn.example.com/old.png" }}
      />,
    );

    await screen.findByAltText("Editable");
    fireEvent.click(screen.getByRole("button", { name: "Replace by URL" }));
    fireEvent.change(screen.getByTestId("edit-image-url-input"), {
      target: { value: "ftp://invalid.example.com/img.png" },
    });
    fireEvent.click(screen.getByTestId("edit-image-url-apply"));

    expect(
      await screen.findByText(/Enter a valid http:\/\/ or https:\/\/ image URL/i),
    ).toBeInTheDocument();
    expect(screen.getByAltText("Editable")).toHaveAttribute(
      "src",
      "https://cdn.example.com/old.png",
    );
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
  });

  it("shows an error and restores the previous image when a URL is inaccessible", async () => {
    imageMode = "fail";
    render(
      <EditImageZoom
        setImageZoomModal={vi.fn()}
        onClose={vi.fn()}
        onCellValueChanged={vi.fn()}
        params={{ value: "https://cdn.example.com/old.png" }}
      />,
    );

    await screen.findByAltText("Editable");
    fireEvent.click(screen.getByRole("button", { name: "Replace by URL" }));
    fireEvent.change(screen.getByTestId("edit-image-url-input"), {
      target: { value: "https://cdn.example.com/broken-404.png" },
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("edit-image-url-apply"));
    });

    expect(
      await screen.findByText(/Couldn't load an image from this URL/i),
    ).toBeInTheDocument();
    expect(screen.getByAltText("Editable")).toHaveAttribute(
      "src",
      "https://cdn.example.com/old.png",
    );
    expect(screen.getByRole("button", { name: "Save image" })).toBeDisabled();
  });

  it("keeps an empty image cell free of a text field until Use image URL is clicked", async () => {
    const onCellValueChanged = vi.fn();
    render(
      <EditImageZoom
        setImageZoomModal={vi.fn()}
        onClose={vi.fn()}
        onCellValueChanged={onCellValueChanged}
        params={{ value: "" }}
      />,
    );

    expect(screen.getByTestId("edit-image-dropzone")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Use image URL" }));
    fireEvent.change(screen.getByTestId("edit-image-url-input"), {
      target: { value: "https://cdn.example.com/from-empty.png" },
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId("edit-image-url-apply"));
    });

    const img = await screen.findByAltText("Editable");
    expect(img).toHaveAttribute(
      "src",
      "https://cdn.example.com/from-empty.png",
    );

    const saveBtn = screen.getByRole("button", { name: "Save image" });
    expect(saveBtn).toBeEnabled();
    fireEvent.click(saveBtn);

    expect(onCellValueChanged).toHaveBeenCalledWith(
      expect.objectContaining({
        newValue: "https://cdn.example.com/from-empty.png",
      }),
    );
  });
});
