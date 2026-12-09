import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import ClientSetupGuide from "../ClientSetupGuide";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const renderGuide = () =>
  render(
    <ClientSetupGuide config={{ mcp_url: "http://192.0.2.10:8000/mcp" }} />,
  );

describe("MCP server client tabs on a narrow screen", () => {
  it("lists every client as a tab", () => {
    renderGuide();
    const names = screen.getAllByRole("tab").map((t) => t.textContent);
    expect(names).toEqual([
      "Cursor",
      "Claude Code",
      "Omega CLI / SDK",
      "OpenCode",
      "VS Code",
      "Claude Desktop",
      "Windsurf",
    ]);
  });

  it("scrolls the tab strip sideways instead of clipping it", () => {
    renderGuide();
    expect(
      document.querySelector(".MuiTabs-scroller.MuiTabs-scrollableX"),
    ).not.toBeNull();
  });

  it("lets the strip shrink beside the OAuth chip", () => {
    renderGuide();
    const strip = document.querySelector(".MuiTabs-root");
    expect(parseFloat(getComputedStyle(strip).minWidth)).toBe(0);
  });
});
