import { describe, it, expect } from "vitest";
import { sanitizeSrc, isImageValue, isAudioValue } from "../media-utils";

describe("custom-json-viewer media-utils", () => {
  describe("sanitizeSrc", () => {
    it("allows safe http(s), blob, and raster image / audio data URIs", () => {
      expect(sanitizeSrc("https://cdn.example.com/photo.png")).toBe(
        "https://cdn.example.com/photo.png",
      );
      expect(sanitizeSrc("http://cdn.example.com/clip.mp3?token=1#t=2")).toBe(
        "http://cdn.example.com/clip.mp3?token=1#t=2",
      );
      expect(sanitizeSrc("data:image/png;base64,AAAA")).toBe(
        "data:image/png;base64,AAAA",
      );
      expect(sanitizeSrc("data:audio/mpeg;base64,BBBB")).toBe(
        "data:audio/mpeg;base64,BBBB",
      );
      expect(sanitizeSrc("blob:https://app.example.com/1234-5678")).toBe(
        "blob:https://app.example.com/1234-5678",
      );
    });

    it("rejects unsafe protocols, SVG/HTML data URIs, and non-URLs", () => {
      expect(sanitizeSrc("javascript:alert(1)")).toBe("");
      expect(sanitizeSrc("  JAVASCRIPT:alert(1)  ")).toBe("");
      expect(sanitizeSrc("data:text/html,<script>alert(1)</script>")).toBe("");
      expect(sanitizeSrc("data:image/svg+xml;base64,PHN2Zz4=")).toBe("");
      expect(sanitizeSrc("//evil.example.com/image.png")).toBe("");
      expect(sanitizeSrc("/relative/path.png")).toBe("");
      expect(sanitizeSrc("")).toBe("");
      expect(sanitizeSrc(null)).toBe("");
    });
  });

  describe("isImageValue", () => {
    it("detects raster data:image URIs and http(s) image URLs with query/fragment", () => {
      expect(isImageValue("data:image/webp;base64,AAA")).toBe(true);
      expect(isImageValue("https://cdn.example.com/img.jpeg?w=200#top")).toBe(
        true,
      );
      expect(isImageValue("https://cdn.example.com/img.png")).toBe(true);
    });

    it("rejects SVG data URIs, unsafe schemes, and non-image strings", () => {
      expect(isImageValue("data:image/svg+xml;base64,PHN2Zz4=")).toBe(false);
      expect(isImageValue("javascript:alert('a.png')")).toBe(false);
      expect(isImageValue("notes.png")).toBe(false);
      expect(isImageValue("https://cdn.example.com/doc.pdf")).toBe(false);
    });
  });

  describe("isAudioValue", () => {
    it("detects audio data URIs and http(s) audio URLs with query and fragment", () => {
      expect(isAudioValue("data:audio/wav;base64,UklGR")).toBe(true);
      expect(isAudioValue("https://cdn.example.com/call.mp3?sig=1#t=5")).toBe(
        true,
      );
      expect(isAudioValue("https://cdn.example.com/call.ogg#section")).toBe(
        true,
      );
    });

    it("rejects unsafe schemes and non-audio URLs", () => {
      expect(isAudioValue("javascript:alert('a.mp3')")).toBe(false);
      expect(isAudioValue("https://cdn.example.com/photo.png")).toBe(false);
      expect(isAudioValue("data:audio")).toBe(false);
    });
  });
});
