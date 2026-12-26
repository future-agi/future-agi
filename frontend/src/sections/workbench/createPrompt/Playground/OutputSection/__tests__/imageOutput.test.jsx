import { describe, expect, it } from "vitest";
import {
  getValidImageSrc,
  isImageContent,
  shouldRenderAsImage,
} from "src/utils/utils";

describe("Prompt Playground image output helpers", () => {
  it("accepts safe raster base64 data URLs and trims surrounding whitespace", () => {
    const dataUrl = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAUA";
    expect(getValidImageSrc(`  ${dataUrl}\n`)).toBe(dataUrl);
    expect(isImageContent(`  ${dataUrl}\n`)).toBe(true);
    expect(shouldRenderAsImage("text", dataUrl)).toBe(true);
  });

  it("accepts http and https image URLs", () => {
    const httpsUrl = "https://cdn.example.com/images/generated.png";
    expect(getValidImageSrc(` ${httpsUrl} `)).toBe(httpsUrl);
    expect(isImageContent(httpsUrl)).toBe(true);
  });

  it("rejects unsafe data URLs, non-http schemes, empty strings, and error text", () => {
    expect(
      getValidImageSrc("data:image/svg+xml;base64,PHN2Zy8+"),
    ).toBeNull();
    expect(isImageContent("data:image/svg+xml;base64,PHN2Zy8+")).toBe(false);
    expect(getValidImageSrc("javascript:alert(1)")).toBeNull();
    expect(getValidImageSrc("")).toBeNull();
    expect(getValidImageSrc("   ")).toBeNull();
    expect(getValidImageSrc(null)).toBeNull();
    expect(getValidImageSrc("Image generation failed: timeout")).toBeNull();
  });
});
