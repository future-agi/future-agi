// Settings > API keys: one name for the action ("Create API key") on the
// page, the key name column gets the room its content needs instead of an
// equal share, a Status column says whether each key works, and each row's
// Actions button carries a visible label.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ApiKeysLandingPage from "../ApiKeysLandingPage";

const grid = vi.hoisted(() => ({ props: null }));

vi.mock("ag-grid-react", () => ({
  AgGridReact: (props) => {
    grid.props = props;
    return <div data-testid="keys-grid" />;
  },
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/theme/ag-theme", () => ({
  AG_THEME_OVERRIDES: { withColumnBorder: {} },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(() => new Promise(() => {})) },
  endpoints: { keys: { getKeys: "/keys/" } },
}));
vi.mock("../CreateApiKey", () => ({ default: () => null }));
vi.mock("../CellRenderer", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const col = (name) =>
  grid.props.columnDefs.find((c) => c.headerName === name) ?? null;

describe("Settings > API keys list", () => {
  it("names the page action Create API key", () => {
    render(<ApiKeysLandingPage />);
    expect(
      screen.getByRole("button", { name: "Create API key" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add API key" })).toBeNull();
  });

  it("starts the measured Key name column at a readable width", () => {
    render(<ApiKeysLandingPage />);
    const name = col("Key name");
    expect(name.flex).toBeUndefined();
    expect(name.width).toBe(name.minWidth);
    expect(name.minWidth).toBeGreaterThanOrEqual(220);
    // Status and Actions hold short, fixed content: they take a fixed width
    // and leave the rest to the names.
    expect(col("Status").width).toBeGreaterThan(0);
    expect(col("Actions").width).toBeGreaterThan(0);
    expect(col("Actions").flex).toBeUndefined();
  });

  it("labels each row's Actions button", () => {
    render(<ApiKeysLandingPage />);
    expect(col("Actions").cellRendererParams).toEqual(
      expect.objectContaining({ showLabel: true }),
    );
  });

  it("has a Status column reading Active, Disabled or Expired", () => {
    render(<ApiKeysLandingPage />);
    const status = col("Status");
    expect(status).not.toBeNull();
    const text = (data) => {
      const { container, unmount } = render(
        status.cellRenderer({ data, value: data.enabled }),
      );
      const out = container.textContent;
      unmount();
      return out;
    };
    expect(text({ enabled: true, expires_at: null })).toBe("Active");
    expect(text({ enabled: false, expires_at: null })).toBe("Disabled");
    expect(text({ enabled: true, expires_at: "2001-01-01T00:00:00Z" })).toBe(
      "Expired",
    );
  });
});
