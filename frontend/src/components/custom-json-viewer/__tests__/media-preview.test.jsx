import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import {
  isAudioValue,
  isImageValue,
  isRemoteMediaUrl,
  sanitizeMediaSrc,
} from "../media-utils";
import { JsonAudioPreview, JsonImagePreview } from "../jsonMediaValueTypes";
import JsonCellEditor from "src/sections/develop-detail/DataTab/DoubleClickEditCell/JsonCellEditor";

const renderWithTheme = (ui) =>
  render(<ThemeProvider theme={createTheme()}>{ui}</ThemeProvider>);

describe("JSON viewer media detection and src sanitization", () => {
  afterEach(() => {
    cleanup();
  });

  it("allows safe raster data URIs and absolute http(s) URLs while rejecting unsafe schemes", () => {
    expect(sanitizeMediaSrc("data:image/png;base64,AAAA", "image")).toBe(
      "data:image/png;base64,AAAA",
    );
    expect(sanitizeMediaSrc("data:audio/mpeg;base64,BBBB", "audio")).toBe(
      "data:audio/mpeg;base64,BBBB",
    );
    expect(sanitizeMediaSrc("https://cdn.example.com/pic.png", "image")).toBe(
      "https://cdn.example.com/pic.png",
    );

    expect(sanitizeMediaSrc(`${"javascript"}:alert(1)`, "image")).toBe("");
    expect(sanitizeMediaSrc("data:text/html,<script>alert(1)</script>")).toBe(
      "",
    );
    expect(sanitizeMediaSrc("data:image/svg+xml;base64,PHN2Zz4=", "image")).toBe(
      "",
    );
    expect(sanitizeMediaSrc("relative/image.png", "image")).toBe("");
    expect(sanitizeMediaSrc("//cdn.example.com/pic.png", "image")).toBe("");
  });

  it("detects raster images and audio URLs with query strings or fragments", () => {
    expect(isImageValue("data:image/webp;base64,AAAA")).toBe(true);
    expect(isImageValue("https://cdn.example.com/chart.png?w=400#top")).toBe(
      true,
    );
    expect(isImageValue("https://cdn.example.com/vector.svg")).toBe(false);
    expect(isImageValue("data:image/svg+xml;base64,PHN2Zz4=")).toBe(false);
    expect(isImageValue("plain text")).toBe(false);

    expect(isAudioValue("data:audio/wav;base64,AAAA")).toBe(true);
    expect(isAudioValue("https://cdn.example.com/call.mp3?token=1#t=2")).toBe(
      true,
    );
    expect(isAudioValue(`${"javascript"}:alert(1)//.mp3`)).toBe(false);
    expect(isRemoteMediaUrl("https://cdn.example.com/chart.png")).toBe(true);
    expect(isRemoteMediaUrl("data:image/png;base64,AAAA")).toBe(false);
  });

  it("keeps remote image URLs collapsed until clicked to preview", () => {
    const url = "https://cdn.example.com/chart.png";
    renderWithTheme(<JsonImagePreview value={url} />);

    expect(document.querySelector("img")).toBeNull();
    fireEvent.click(screen.getByText("Preview image"));

    const img = document.querySelector("img");
    expect(img).not.toBeNull();
    expect(img.getAttribute("src")).toBe(url);
    expect(img.getAttribute("referrerpolicy")).toBe("no-referrer");
  });

  it("renders inline raster data:image thumbnails directly and falls back for unsafe src", () => {
    const dataUri = "data:image/png;base64,AAAA";
    renderWithTheme(<JsonImagePreview value={dataUri} />);
    expect(document.querySelector("img")?.getAttribute("src")).toBe(dataUri);

    cleanup();
    renderWithTheme(<JsonImagePreview value="data:image/svg+xml;base64,PHN2Zz4=" />);
    expect(document.querySelector("img")).toBeNull();
    expect(
      screen.getByText("data:image/svg+xml;base64,PHN2Zz4="),
    ).toBeTruthy();
  });

  it("keeps audio previews collapsed until clicked", () => {
    const url = "https://cdn.example.com/recording.mp3?sig=1#t=5";
    renderWithTheme(<JsonAudioPreview value={url} />);

    expect(document.querySelector("audio")).toBeNull();
    fireEvent.click(screen.getByText("Preview audio"));

    const audio = document.querySelector("audio");
    expect(audio).not.toBeNull();
    expect(audio.getAttribute("src")).toBe(url);
  });

  it("keeps image and audio URL strings editable inside JsonCellEditor", () => {
    const imageUrl = "https://cdn.example.com/chart.png";
    const audioUrl = "https://cdn.example.com/call.mp3";
    const initial = JSON.stringify({
      image_url: imageUrl,
      audio_url: audioUrl,
    });

    renderWithTheme(
      <JsonCellEditor
        value={initial}
        api={{ stopEditing: () => {} }}
      />,
    );

    expect(screen.getByText("Preview image")).toBeTruthy();
    expect(screen.getByText("Preview audio")).toBeTruthy();

    for (const [key, expectedUrl] of [
      ["image_url", imageUrl],
      ["audio_url", audioUrl],
    ]) {
      const row = screen.getByTestId(`data-key-pair${key}`);
      fireEvent.mouseOver(row);
      const editPath = row.querySelector('path[d^="M3 17.25V21h3.75"]');
      expect(editPath).not.toBeNull();
      fireEvent.click(editPath.closest("svg"));
      const input = row.querySelector("input, textarea");
      expect(input).not.toBeNull();
      expect(input.value).toContain(expectedUrl);
    }
  });
});
