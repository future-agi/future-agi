import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import DrawerCatalog from "../DrawerCatalog";

vi.mock("../readyEnvironments", () => ({
  useReadyEnvironments: () => ({
    worlds: [
      { id: "w1", name: "Order Desk", typeLabel: "Chat", tagline: "Refunds", scenarioCount: 8 },
      { id: "w2", name: "Voice Line", typeLabel: "Voice", tagline: "Bookings", scenarioCount: 6 },
      { id: "w3", name: "Support Hub", typeLabel: "Chat", tagline: "Triage", scenarioCount: 5 },
    ],
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
  }),
}));

vi.mock("../ConnectSection", () => ({ default: () => null }));
vi.mock("../forms/DrawerUploadZone", () => ({ default: () => null }));
vi.mock("src/sections/agent-playground/connected/detail/BuildEnvironmentDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("DrawerCatalog responsive ready-environment grid", () => {
  it("collapses featured ready environments to 1 column at xs and uses 3 columns at sm+", () => {
    render(<DrawerCatalog onPick={vi.fn()} onBrowse={vi.fn()} onBrowseWorlds={vi.fn()} />);

    const cardItem = screen.getByRole("listitem", { name: "Order Desk" });
    const gridList = cardItem.parentElement;
    expect(gridList).not.toBeNull();

    const allCss = Array.from(document.styleSheets)
      .flatMap((sheet) => {
        try {
          return Array.from(sheet.cssRules || []).map((rule) => rule.cssText);
        } catch {
          return [];
        }
      })
      .join("\n");
    const elementRules = Array.from(gridList.classList)
      .flatMap((cls) => allCss.split("\n").filter((line) => line.includes(`.${cls}`)))
      .join("\n");

    expect(elementRules).toContain("display: grid");
    expect(elementRules).toContain("grid-template-columns: 1fr");
    expect(elementRules).toContain("repeat(3, minmax(0, 1fr))");
  });
});
