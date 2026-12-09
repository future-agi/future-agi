// Settings > Org config: the header buttons are 32 px page buttons, and below
// 640 px the Sections list is stacked cards instead of a sideways-scrolling
// grid (shell contract section 5).
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";
import OrgConfigSection from "./OrgConfigSection";

const { state, cards } = vi.hoisted(() => ({
  state: { orgConfig: null, editorTab: null },
  cards: { on: false },
}));

vi.mock("../components/useCardLayout", () => ({
  default: () => cards.on,
}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({
    data: state.orgConfig,
    isLoading: false,
    error: null,
  }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({ data: { providers: [] } }),
  useGatewayConfig: () => ({
    data: { org_sections_enforced: ["cache"] },
    isLoading: false,
  }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gateway-1" }),
}));
vi.mock("./OrgConfigEditor", () => ({
  default: ({ open, defaultTab }) =>
    open ? <div data-testid="editor">{defaultTab}</div> : null,
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));
vi.mock("./ConfigHistoryDrawer", () => ({ default: () => null }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: () => <div data-testid="ag-grid" />,
}));

beforeEach(() => {
  cards.on = false;
  state.orgConfig = {
    version: 3,
    cache: { enabled: true, default_ttl: 300 },
    guardrails: { checks: { "pii-detection": { enabled: true } } },
  };
});

describe("Org config header buttons", () => {
  it("are 32 px page buttons, not compact table buttons", () => {
    render(<OrgConfigSection />);
    for (const name of ["View history", "Edit config"]) {
      const button = screen.getByRole("button", { name });
      expect(button).toHaveClass("MuiButton-sizeMedium");
      expect(button).not.toHaveClass("MuiButton-sizeSmall");
    }
  });
});

describe("Org config Sections below 640 px", () => {
  it("lists each section as a stacked card instead of the grid", () => {
    cards.on = true;
    render(<OrgConfigSection />);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    const list = screen.getByRole("list", { name: "Sections" });
    const items = within(list).getAllByTestId("stacked-row-card");
    expect(items.length).toBeGreaterThan(3);
    const guardrails = items.find((card) =>
      card.textContent.startsWith("Guardrails"),
    );
    expect(guardrails).toBeTruthy();
  });

  it("opens the editor at a section's tab from its card", () => {
    cards.on = true;
    render(<OrgConfigSection />);
    const list = screen.getByRole("list", { name: "Sections" });
    const cache = within(list)
      .getAllByTestId("stacked-row-card")
      .find((card) => card.textContent.startsWith("Cache"));
    fireEvent.click(within(cache).getAllByRole("button")[0]);
    expect(screen.getByTestId("editor")).toHaveTextContent("cache");
  });

  it("keeps the grid from 640 px up", () => {
    render(<OrgConfigSection />);
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Sections" })).toBeNull();
  });
});
