import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("ag-grid-react", () => ({ AgGridReact: () => null }));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: vi.fn(),
  endpoints: { settings: { workspaceUsage: "/usage" } },
}));

const { default: BreakDownDrawer } = await import("../BreakDownDrawer");

afterEach(cleanup);

describe("usage breakdown drawer on a phone", () => {
  it("sits above the app top bar below md and keeps 1099 from md up", () => {
    render(
      <BreakDownDrawer
        open
        onClose={() => {}}
        selectedWorkspace={{ id: "ws-1", name: "Workspace" }}
        currentTab="evals"
        selectedMonth="2026-11"
      />,
    );
    const root = document.querySelector(".MuiDrawer-root");
    const rules = rulesOf(root);
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("1099");
  });

  it("fits the phone width below md and keeps 640px from md up", () => {
    render(
      <BreakDownDrawer
        open
        onClose={() => {}}
        selectedWorkspace={{ id: "ws-1", name: "Workspace" }}
        currentTab="evals"
        selectedMonth="2026-11"
      />,
    );
    const paper = document.querySelector(".MuiDrawer-paper");
    const rules = rulesOf(paper);
    expect(rules.base["min-width"]).toBe("0");
    expect(rules.base.width).toBe("100%");
    expect(rules[MD_UP]?.["min-width"]).toBe("640px");
  });
});
