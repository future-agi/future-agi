import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { SingleImageViewContext } from "src/sections/develop-detail/Common/SingleImageViewer/SingleImageContext";
import { extractPartImageSrc, normalizeImageSrc } from "../extractMediaSrc";
import ImageCard from "../ImageCard";

// Exact 32x32 solid blue PNG payload captured in TH-16792 (traceAI-google-genai==0.1.5).
const RAW_BLUE_PNG =
  "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAJklEQVR42u3NsQkAAAjAsP7/tF7hIASyp5pjAoFAIBAIBAKB4EmwOkv8Lom8x/sAAAAASUVORK5CYII=";
const DATA_BLUE_PNG = `data:image/png;base64,${RAW_BLUE_PNG}`;
const RAW_JPEG = "/9j/4AAQSkZJRgAB";
const RAW_GIF89 = "R0lGODlhAQABAAAA";
const RAW_GIF87 = "R0lGODdhAQABAAAA";
const RAW_WEBP = "UklGRigAAABXRUJQAAAAAAAA";
const RAW_WAV = "UklGRigAAABXQVZFZm10IA==";
const RAW_SVG = "PHN2ZyB4bWxucz0ieCI+PC9zdmc+";

describe("unit: normalizeImageSrc (TH-16792)", () => {
  it("normalizes raw base64 PNG, JPEG, GIF, and WebP payloads into data URIs", () => {
    expect(normalizeImageSrc(RAW_BLUE_PNG)).toBe(DATA_BLUE_PNG);
    expect(normalizeImageSrc(RAW_JPEG)).toBe(
      `data:image/jpeg;base64,${RAW_JPEG}`,
    );
    expect(normalizeImageSrc(RAW_GIF89)).toBe(
      `data:image/gif;base64,${RAW_GIF89}`,
    );
    expect(normalizeImageSrc(RAW_GIF87)).toBe(
      `data:image/gif;base64,${RAW_GIF87}`,
    );
    expect(normalizeImageSrc(RAW_WEBP)).toBe(
      `data:image/webp;base64,${RAW_WEBP}`,
    );
  });

  it("strips line wrapping whitespace from raw base64 payloads", () => {
    const wrapped = `  ${RAW_BLUE_PNG.slice(0, 40)}\n${RAW_BLUE_PNG.slice(40)}  `;
    expect(normalizeImageSrc(wrapped)).toBe(DATA_BLUE_PNG);
  });

  it("keeps safe raster data URIs and absolute http(s)/blob URLs", () => {
    expect(normalizeImageSrc(DATA_BLUE_PNG)).toBe(DATA_BLUE_PNG);
    expect(normalizeImageSrc("https://cdn.example.com/pic.png")).toBe(
      "https://cdn.example.com/pic.png",
    );
    expect(normalizeImageSrc("http://minio.local:9000/bucket/pic.png")).toBe(
      "http://minio.local:9000/bucket/pic.png",
    );
    expect(normalizeImageSrc("blob:https://dev.futureagi.com/abc-123")).toBe(
      "blob:https://dev.futureagi.com/abc-123",
    );
  });

  it("rejects relative paths, unsafe schemes, SVG, audio, attachments, and malformed values", () => {
    for (const candidate of [
      "",
      "   ",
      null,
      undefined,
      42,
      {},
      "relative/image.png",
      "/images/logo",
      "../secret.png",
      "//cdn.example.com/pic.png",
      `${"javascript"}:alert(1)`,
      "data:text/html,<script>alert(1)</script>",
      `data:image/svg+xml;base64,${RAW_SVG}`,
      "data:image/png;base64,",
      RAW_SVG,
      RAW_WAV,
      "fi-attachment:5f3f1b6d-d148-4cc6-bce5-1221374ca520",
      "[image: masked]",
      "iVBORw0KGgo", // invalid base64 length (not divisible by 4)
    ]) {
      expect(normalizeImageSrc(candidate)).toBe("");
    }
  });

  it("rejects raw base64 when an explicit unsafe or non-image mimeType hint is supplied", () => {
    expect(normalizeImageSrc(RAW_BLUE_PNG, "image/svg+xml")).toBe("");
    expect(normalizeImageSrc(RAW_BLUE_PNG, "audio/wav")).toBe("");
    expect(normalizeImageSrc("/images/logo", "image/png")).toBe("");
    expect(normalizeImageSrc(RAW_SVG, "image/png")).toBe("");
    expect(normalizeImageSrc(RAW_BLUE_PNG, "image/png")).toBe(DATA_BLUE_PNG);
  });
});

describe("unit: extractPartImageSrc (TH-16792)", () => {
  it("extracts normalized image srcs across FI, OpenAI, Anthropic, Gemini, and native OTel shapes", () => {
    expect(extractPartImageSrc({ type: "image", image: RAW_BLUE_PNG })).toBe(
      DATA_BLUE_PNG,
    );
    expect(
      extractPartImageSrc({ type: "image", "image.url": DATA_BLUE_PNG }),
    ).toBe(DATA_BLUE_PNG);
    expect(
      extractPartImageSrc({
        type: "image",
        "image_url.url": "https://cdn.example.com/pic.png",
      }),
    ).toBe("https://cdn.example.com/pic.png");
    expect(extractPartImageSrc({ "image.url": DATA_BLUE_PNG })).toBe(
      DATA_BLUE_PNG,
    );
    expect(
      extractPartImageSrc({
        type: "image_url",
        image_url: { url: DATA_BLUE_PNG },
      }),
    ).toBe(DATA_BLUE_PNG);
    expect(
      extractPartImageSrc({
        type: "input_image",
        image_url: "https://cdn.example.com/in.png",
      }),
    ).toBe("https://cdn.example.com/in.png");
    expect(
      extractPartImageSrc({
        type: "image",
        source: { type: "base64", media_type: "image/png", data: RAW_BLUE_PNG },
      }),
    ).toBe(DATA_BLUE_PNG);
    expect(
      extractPartImageSrc({
        inlineData: { mimeType: "image/png", data: RAW_BLUE_PNG },
      }),
    ).toBe(DATA_BLUE_PNG);
    expect(
      extractPartImageSrc({
        inline_data: { mime_type: "image/png", data: RAW_BLUE_PNG },
      }),
    ).toBe(DATA_BLUE_PNG);
    expect(
      extractPartImageSrc({
        type: "blob",
        modality: "image",
        mime_type: "image/png",
        content: RAW_BLUE_PNG,
      }),
    ).toBe(DATA_BLUE_PNG);
    expect(
      extractPartImageSrc({
        type: "uri",
        modality: "image",
        uri: "https://cdn.example.com/native.png",
      }),
    ).toBe("https://cdn.example.com/native.png");
  });

  it("returns empty string for attachment refs, non-image parts, arbitrary records, and throwing getters", () => {
    const throwingPart = Object.defineProperty({ type: "image" }, "image", {
      enumerable: true,
      get() {
        throw new Error("getter must not run");
      },
    });

    for (const part of [
      null,
      "plain text",
      [],
      { type: "text", text: "hello" },
      {
        type: "image",
        image: "fi-attachment:5f3f1b6d-d148-4cc6-bce5-1221374ca520",
      },
      { type: "blob", modality: "image", content: "" },
      { inlineData: { mimeType: "audio/wav", data: RAW_WAV } },
      { name: "Widget", image: "https://cdn.example.com/product.png" },
      { type: "image", image: "relative/broken.png" },
      { type: "image", image: `data:image/svg+xml;base64,${RAW_SVG}` },
      throwingPart,
    ]) {
      expect(extractPartImageSrc(part)).toBe("");
    }
  });
});

describe("unit: ImageCard (TH-16792)", () => {
  it("normalizes raw base64 PNG to a data URI and passes the normalized URI to the lightbox", () => {
    const setImageUrl = vi.fn();
    render(
      <SingleImageViewContext.Provider value={{ imageUrl: null, setImageUrl }}>
        <ImageCard image={RAW_BLUE_PNG} />
      </SingleImageViewContext.Provider>,
    );

    const img = screen.getByRole("img");
    expect(img).toHaveAttribute("src", DATA_BLUE_PNG);
    expect(img).toHaveAttribute("referrerpolicy", "no-referrer");

    fireEvent.click(
      screen.getByRole("button", { name: "Open full-size preview" }),
    );
    expect(setImageUrl).toHaveBeenCalledWith(DATA_BLUE_PNG);
  });

  it("auto-loads same-origin image URLs without requiring a click", () => {
    const setImageUrl = vi.fn();
    const sameOriginUrl = `${window.location.origin}/uploads/chart.png`;
    render(
      <SingleImageViewContext.Provider value={{ imageUrl: null, setImageUrl }}>
        <ImageCard image={sameOriginUrl} />
      </SingleImageViewContext.Provider>,
    );

    const img = screen.getByRole("img");
    expect(img).toHaveAttribute("src", sameOriginUrl);
    expect(img).toHaveAttribute("referrerpolicy", "no-referrer");

    fireEvent.click(
      screen.getByRole("button", { name: "Open full-size preview" }),
    );
    expect(setImageUrl).toHaveBeenCalledWith(sameOriginUrl);
  });

  it("does not auto-load remote http(s) URLs until clicked, strips userinfo, and resets consent on URL change", () => {
    const setImageUrl = vi.fn();
    const firstRemoteUrl = "https://alice:secret@tracker.example/x.png";
    const secondRemoteUrl = "https://other.example/y.png";
    const { container, rerender } = render(
      <SingleImageViewContext.Provider value={{ imageUrl: null, setImageUrl }}>
        <ImageCard image={firstRemoteUrl} />
      </SingleImageViewContext.Provider>,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("External image (tracker.example)")).toBeVisible();
    expect(container.textContent).not.toContain("alice");
    expect(container.textContent).not.toContain("secret");

    const loadButton = screen.getByRole("button", {
      name: "Load image from tracker.example",
    });
    expect(loadButton.parentElement).toHaveAttribute("data-sentry-block", "");
    expect(loadButton.parentElement).toHaveClass("ph-no-capture");

    fireEvent.click(loadButton);

    const img = screen.getByRole("img");
    expect(img).toHaveAttribute("src", "https://tracker.example/x.png");
    expect(img).toHaveAttribute("referrerpolicy", "no-referrer");

    fireEvent.click(
      screen.getByRole("button", { name: "Open full-size preview" }),
    );
    expect(setImageUrl).toHaveBeenCalledWith("https://tracker.example/x.png");

    rerender(
      <SingleImageViewContext.Provider value={{ imageUrl: null, setImageUrl }}>
        <ImageCard image={secondRemoteUrl} />
      </SingleImageViewContext.Provider>,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("External image (other.example)")).toBeVisible();
  });

  it("falls back to Unavailable when a loaded image fails", () => {
    const { container } = render(<ImageCard image={RAW_BLUE_PNG} />);

    fireEvent.error(screen.getByRole("img"));

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Unavailable");
  });

  it("renders nothing instead of a broken <img> for relative, unsafe, or attachment values", () => {
    for (const bad of [
      "relative/broken.png",
      `${"javascript"}:alert(1)`,
      `data:image/svg+xml;base64,${RAW_SVG}`,
      "fi-attachment:5f3f1b6d-d148-4cc6-bce5-1221374ca520",
      "[image: masked]",
    ]) {
      const { container, unmount } = render(<ImageCard image={bad} />);
      expect(container.querySelector("img")).toBeNull();
      expect(
        screen.queryByRole("button", { name: /load image/i }),
      ).toBeNull();
      unmount();
    }
  });
});
