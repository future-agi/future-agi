// At 390 px the MCP client tab strip was cut mid-glyph at its right edge.
// The strip snaps to whole tabs as it scrolls, and while more tabs wait past
// the right edge the tab there fades out instead of being sliced.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import ClientSetupGuide from "../ClientSetupGuide";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const styleText = () =>
  Array.from(document.querySelectorAll("style"))
    .map((s) => s.textContent)
    .join("\n")
    .replace(/\s+/g, "");

describe("MCP client tabs on a phone", () => {
  it("snap to whole tabs while the strip scrolls", () => {
    render(
      <ClientSetupGuide config={{ mcp_url: "http://192.0.2.10:8000/mcp" }} />,
    );
    const css = styleText();
    expect(css).toContain("scroll-snap-type:xmandatory");
    expect(css).toContain("scroll-snap-align:start");
  });

  it("fade the tab at the cut edge instead of slicing its label", () => {
    render(
      <ClientSetupGuide config={{ mcp_url: "http://192.0.2.10:8000/mcp" }} />,
    );
    const css = styleText();
    expect(css).toMatch(/mask-image:linear-gradient\(/);
    // Only while the end chevron can still scroll: at the end nothing fades.
    expect(css).toMatch(
      /:has\(>\.MuiTabs-scrollButtons:last-child:not\(\.Mui-disabled\)\)\.MuiTabs-scroller\{[^}]*mask-image/,
    );
  });
});
