import React from "react";
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import WidgetScreenshot from "../WidgetScreenshot";

const theme = createTheme();

function renderWidget(config) {
  return render(
    <ThemeProvider theme={theme}>
      <WidgetScreenshot config={config} />
    </ThemeProvider>,
  );
}

describe("WidgetScreenshot", () => {
  const OriginalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    globalThis.ResizeObserver = class {
      observe() {}
      disconnect() {}
    };
  });

  afterEach(() => {
    globalThis.ResizeObserver = OriginalResizeObserver;
  });

  it("loads inline raster data URLs without requiring a click", () => {
    const dataUrl = "data:image/png;base64,iVBORw0KGgo=";
    const { container } = renderWidget({ screenshotUrl: dataUrl });
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img.getAttribute("src")).toBe(dataUrl);
  });

  it("loads same-origin screenshots without requiring a click", () => {
    const sameOriginUrl = `${window.location.origin}/uploads/screenshot.png`;
    const { container } = renderWidget({ screenshotUrl: sameOriginUrl });
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img.getAttribute("src")).toBe(sameOriginUrl);
  });

  it("does not load a screenshot from another host until the user clicks", () => {
    const externalUrl = "https://other.example/screenshots/step-1.png";
    const { container } = renderWidget({ screenshotUrl: externalUrl });

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText(/other\.example/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /load screenshot/i }));

    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img.getAttribute("src")).toBe(externalUrl);
    expect(img.getAttribute("referrerpolicy")).toBe("no-referrer");
  });

  it("resets click-to-load consent when screenshotUrl changes to a new external URL", () => {
    const firstUrl = "https://first.example/shot-1.png";
    const secondUrl = "https://second.example/shot-2.png";
    const { container, rerender } = renderWidget({ screenshotUrl: firstUrl });

    fireEvent.click(screen.getByRole("button", { name: /load screenshot/i }));
    expect(container.querySelector("img")?.getAttribute("src")).toBe(firstUrl);

    rerender(
      <ThemeProvider theme={theme}>
        <WidgetScreenshot config={{ screenshotUrl: secondUrl }} />
      </ThemeProvider>,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText(/second\.example/i)).toBeTruthy();
  });

  it("refuses unsafe schemes and SVG data URLs with no click-to-load override", () => {
    const scriptUrl = ["java", "script:alert(1)"].join("");
    for (const badUrl of [
      scriptUrl,
      "data:image/svg+xml;base64,PHN2Zz4=",
      "file:///etc/passwd",
    ]) {
      const { container, unmount } = renderWidget({ screenshotUrl: badUrl });
      expect(container.querySelector("img")).toBeNull();
      expect(
        screen.queryByRole("button", { name: /load screenshot/i }),
      ).toBeNull();
      unmount();
    }
  });

  it("requires a click for protocol-relative URLs pointing to another host", () => {
    const { container } = renderWidget({
      screenshotUrl: "//cdn.other.example/shot.png",
    });

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText(/cdn\.other\.example/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /load screenshot/i }));
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img.getAttribute("src")).toContain("//cdn.other.example/shot.png");
    expect(img.getAttribute("referrerpolicy")).toBe("no-referrer");
  });
});
