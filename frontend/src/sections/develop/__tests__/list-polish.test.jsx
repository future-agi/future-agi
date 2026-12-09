// Datasets list polish: a loading skeleton shaped like the loaded page and
// visible in dark, cards with one time word and no dangling dash, times no
// finer than "just now", and a code block that wraps instead of clipping.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import DatasetCardList from "../DatasetCardList";
import { TimeCell } from "../DatasetListCells";
import DatasetListSkeleton from "../DatasetListSkeleton";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

const themed = (ui, mode = "light") =>
  render(
    <ThemeProvider theme={createTheme({ palette: palette(mode), typography })}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>{ui}</MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );

const ago = (seconds) => new Date(Date.now() - seconds * 1000).toISOString();
const card = (over = {}) => ({
  id: "d1",
  name: "support-qa",
  numberOfDatapoints: 3,
  createdAt: ago(40),
  updated_at: ago(40),
  latest_version: null,
  ...over,
});

afterEach(cleanup);

describe("times on the list", () => {
  it("says just now under a minute, never a count of seconds", () => {
    themed(<TimeCell value={ago(40)} />);
    expect(screen.getByText("just now")).toBeVisible();
    expect(screen.queryByText(/\ds ago/)).toBeNull();
  });

  it("keeps minutes as they are", () => {
    themed(<TimeCell value={ago(150)} />);
    expect(screen.getByText("2m ago")).toBeVisible();
  });
});

describe("dataset cards on a phone", () => {
  const mountCards = (items) =>
    themed(
      <DatasetCardList
        items={items}
        selectedIds={[]}
        onToggle={vi.fn()}
        onOpen={vi.fn()}
        onContextMenu={vi.fn()}
        rowActions={{}}
        canEdit
        canDelete
      />,
    );

  it("uses the word the table uses, Created", () => {
    mountCards([card()]);
    const item = screen.getByRole("listitem");
    expect(within(item).getByText("Created")).toBeVisible();
    expect(within(item).queryByText("Updated")).toBeNull();
  });

  it("shows no lone dash for a dataset without a saved version", () => {
    mountCards([card()]);
    expect(screen.getByRole("listitem").textContent).not.toContain("—");
  });
});

describe("loading skeleton", () => {
  it("has a folder rail placeholder with no counts beside the rows on a wide screen", () => {
    themed(<DatasetListSkeleton phone={false} bars={2} rail />);
    const rail = screen.getByTestId("folder-rail-skeleton");
    expect(rail).toBeInTheDocument();
    expect(rail.textContent).toBe("");
  });

  it("is card-shaped on a phone, without a rail", () => {
    themed(<DatasetListSkeleton phone bars={2} rail={false} />);
    expect(screen.queryByTestId("folder-rail-skeleton")).toBeNull();
    expect(screen.getAllByTestId("card-skeleton").length).toBeGreaterThan(1);
  });

  it("is drawn in a colour that shows against the page in dark", () => {
    themed(<DatasetListSkeleton phone={false} bars={2} rail />, "dark");
    const bar = document.querySelector(".MuiSkeleton-root");
    const toHex = (rgb) => rgb.match(/\d+/g).slice(0, 3).map(Number);
    const lum = (rgb) => {
      const [r, g, b] = rgb.map((v) => {
        const c = v / 255;
        return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const a = lum(toHex(getComputedStyle(bar).backgroundColor));
    const paper = lum(
      toHex(
        createTheme({ palette: palette("dark"), typography })
          .palette.background.paper.replace("#", "rgb(")
          .replace(
            /^rgb\(([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i,
            (_, r, g, b) =>
              `rgb(${parseInt(r, 16)}, ${parseInt(g, 16)}, ${parseInt(b, 16)})`,
          ),
      ),
    );
    expect(
      (Math.max(a, paper) + 0.05) / (Math.min(a, paper) + 0.05),
    ).toBeGreaterThan(1.25);
  });
});

describe("first-run code block", () => {
  it("keeps long lines whole and scrolls inside its own box", () => {
    render(
      <EmptyLayout
        title="Add your first dataset"
        quickstart={{
          title: "Or create it from code",
          snippets: [{ label: "Python", code: "x".repeat(200) }],
        }}
      />,
    );
    const pre = document.querySelector("pre");
    const style = getComputedStyle(pre);
    expect(style.whiteSpace).toBe("pre");
    expect(style.overflowX).toBe("auto");
    expect(style.maxHeight).not.toBe("none");
    expect(style.overflowY).toBe("auto");
  });
});
