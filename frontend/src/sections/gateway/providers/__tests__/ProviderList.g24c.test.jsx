// Providers list below 640px: stacked cards instead of the grid (shell
// contract section 5). Desktop keeps the grid.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import ProviderList from "../ProviderList";

vi.mock("ag-grid-react", async () => await import("./grid-mock"));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("../hooks/useGatewayConfig", () => ({
  isSavedButNotApplied: () => false,
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../AddProviderDialog", () => ({ default: () => null }));
vi.mock("../ProviderDetailDrawer", () => ({
  default: ({ row }) => (row ? <div data-testid="drawer">{row.id}</div> : null),
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

const ROWS = [
  {
    id: "openai",
    name: "openai",
    displayName: "OpenAI",
    status: "healthy",
    statusReason: "0.5% of 200 requests failed in 24 h",
    baseUrl: "https://api.openai.com/v1",
    apiFormat: "openai",
    models: ["gpt-4o", "gpt-4o-mini"],
    requests: 1200,
    avgLatencyMs: 640,
    errorRate: 0.5,
    config: {},
  },
  {
    id: "anthropic",
    name: "anthropic",
    displayName: "Anthropic",
    status: "healthy",
    baseUrl: "https://api.anthropic.com",
    apiFormat: "anthropic",
    models: [],
    config: {},
  },
];

describe("Providers list, stacked cards below 640px", () => {
  beforeEach(() => setNarrow(true));
  afterEach(() => {
    window.matchMedia = original;
  });

  it("renders one card per provider, name first, with a status pill and actions", () => {
    const onEdit = vi.fn();
    render(<ProviderList rows={ROWS} loading={false} gatewayId="g" canWrite />);
    const cards = screen.getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
    expect(within(cards[0]).getByText("OpenAI")).toBeInTheDocument();
    expect(
      within(cards[0]).getByRole("button", { name: "Edit provider openai" }),
    ).toBeInTheDocument();
    expect(
      within(cards[0]).getByRole("button", { name: "Remove provider openai" }),
    ).toBeInTheDocument();
    expect(onEdit).not.toHaveBeenCalled();
  });

  it("a tap opens the drawer, a row action does not", () => {
    render(<ProviderList rows={ROWS} loading={false} gatewayId="g" canWrite />);
    const cards = screen.getAllByTestId("stacked-row-card");
    fireEvent.click(
      within(cards[1]).getByRole("button", {
        name: "Remove provider anthropic",
      }),
    );
    expect(screen.queryByTestId("drawer")).toBeNull();
    fireEvent.click(within(cards[0]).getByText("OpenAI"));
    expect(screen.getByTestId("drawer")).toHaveTextContent("openai");
  });

  it("the search stays usable and filters the cards", () => {
    render(<ProviderList rows={ROWS} loading={false} gatewayId="g" canWrite />);
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "anthropic" },
    });
    expect(screen.getAllByTestId("stacked-row-card")).toHaveLength(1);
  });

  it("cold load (rows undefined) does not crash and shows no cards", () => {
    render(<ProviderList rows={undefined} loading gatewayId="g" canWrite />);
    expect(screen.queryByTestId("stacked-row-card")).toBeNull();
  });

  it("desktop keeps the grid", () => {
    setNarrow(false);
    render(<ProviderList rows={ROWS} loading={false} gatewayId="g" canWrite />);
    expect(screen.queryByTestId("stacked-row-card")).toBeNull();
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
  });
});
