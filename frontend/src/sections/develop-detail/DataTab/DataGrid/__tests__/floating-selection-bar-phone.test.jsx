import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Box, Button, Divider, Typography } from "@mui/material";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import SelectionBar from "src/components/selection-bar";
import FloatingSelectionBar, { GRID_SHELL_ID } from "../FloatingSelectionBar";

// Answer media queries for a given window width (min-/max-width only).
function mediaAt(width) {
  return (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!max || width <= Number(max[1])) && (!min || width >= Number(min[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  };
}

const originalMatchMedia = window.matchMedia;
function useWidth(width) {
  window.matchMedia = vi.fn().mockImplementation(mediaAt(width));
}

// Same DOM shape DevelopDataRightSection renders: the grid shell holds the
// grid, and the bar > one flex row > "Download all rows…" + the action group.
function renderBar({ withDownloadAll = true, onQueue = () => {} } = {}) {
  render(
    <div
      id={GRID_SHELL_ID}
      style={{ position: "relative", display: "flex", flexDirection: "column" }}
    >
      <div data-testid="grid" style={{ flex: "1 1 0", minHeight: 0 }}>
        <input type="checkbox" aria-label="Select row 3" />
      </div>
      <FloatingSelectionBar>
        <Box sx={{ display: "flex", alignItems: "center" }}>
          {withDownloadAll && (
            <span>
              <Button size="small">Download all rows…</Button>
            </span>
          )}
          <SelectionBar
            count={2}
            onCancel={() => {}}
            actions={[
              {
                label: "Selected row actions",
                node: (
                  <>
                    <Button size="small">Assign split</Button>
                    <span>
                      <Button size="small" onClick={onQueue}>
                        Add to queue
                      </Button>
                    </span>
                    <Button size="small" disabled>
                      New experiment
                    </Button>
                    <Button size="small">Download (2)</Button>
                    <Button size="small">Generate more like these (2)</Button>
                    <Box>
                      <Button size="small">Add to dataset</Button>
                    </Box>
                  </>
                ),
              },
            ]}
          />
        </Box>
      </FloatingSelectionBar>
    </div>,
  );
  return screen.getByRole("region", { name: "Selected rows actions" });
}

describe("Row selection bar on a phone-width screen", () => {
  beforeEach(() => useWidth(390));
  afterEach(() => {
    window.matchMedia = originalMatchMedia;
  });

  it("sits in the grid shell's flow below the grid instead of floating over its rows", () => {
    const bar = renderBar();
    const shell = document.getElementById(GRID_SHELL_ID);
    expect(bar.parentElement).toBe(shell);
    // In flow, the shell gives the grid less height and every row stays
    // reachable; absolute or fixed would cover the last rows.
    const { position } = getComputedStyle(bar);
    expect(["absolute", "fixed"]).not.toContain(position);
    expect(getComputedStyle(bar).flexShrink).toBe("0");
  });

  it("keeps the count, an actions menu and Cancel on one line", async () => {
    const bar = renderBar();
    await waitFor(() =>
      expect(
        within(bar).queryByRole("button", { name: "More selection actions" }),
      ).not.toBeNull(),
    );
    const style = getComputedStyle(bar);
    expect(style.display).toBe("flex");
    expect(style.flexWrap).toBe("nowrap");
    expect(within(bar).getByText("2 selected")).toBeVisible();
    const shown = within(bar)
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") || b.textContent.trim());
    expect(shown).toEqual(["More selection actions", "Cancel"]);
    // The actions moved to the menu are not visible and not tab stops.
    for (const name of ["Assign split", "Add to queue", "Download all rows…"]) {
      const hidden = within(bar).getByText(name).closest("button");
      expect(hidden).not.toBeVisible();
    }
  });

  it("lists every action in the menu, keeps disabled ones disabled, and runs the chosen one", async () => {
    const onQueue = vi.fn();
    const bar = renderBar({ onQueue });
    const more = await within(bar).findByRole("button", {
      name: "More selection actions",
    });
    fireEvent.click(more);
    const menu = await screen.findByRole("menu");
    const labels = within(menu)
      .getAllByRole("menuitem")
      .map((m) => m.textContent.trim());
    expect(labels).toEqual([
      "Download all rows…",
      "Assign split",
      "Add to queue",
      "New experiment",
      "Download (2)",
      "Generate more like these (2)",
      "Add to dataset",
    ]);
    expect(
      within(menu).getByRole("menuitem", { name: "New experiment" }),
    ).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Add to queue" }),
    );
    await waitFor(() => expect(onQueue).toHaveBeenCalledTimes(1));
  });

  it("works when Download all rows is not offered", async () => {
    const bar = renderBar({ withDownloadAll: false });
    fireEvent.click(
      await within(bar).findByRole("button", {
        name: "More selection actions",
      }),
    );
    const menu = await screen.findByRole("menu");
    const labels = within(menu)
      .getAllByRole("menuitem")
      .map((m) => m.textContent.trim());
    expect(labels).not.toContain("Download all rows…");
    expect(labels[0]).toBe("Assign split");
  });

  it("keeps the count and Clear visible when viewing an older dataset version", () => {
    const onClear = vi.fn();
    render(
      <div id={GRID_SHELL_ID}>
        <FloatingSelectionBar>
          <Box>
            {/* The older-version bar uses a nested count, not a SelectionBar stack. */}
            <Box data-testid="selection-bar-as-of">
              <Box>
                <Typography>2 selected</Typography>
              </Box>
              <Divider orientation="vertical" />
              <Button>Download (2)</Button>
              <Button>Restore 1 deleted row…</Button>
              <Divider orientation="vertical" />
              <Button aria-label="Clear selection" onClick={onClear}>
                Clear
              </Button>
            </Box>
          </Box>
        </FloatingSelectionBar>
      </div>,
    );
    const bar = screen.getByRole("region", { name: "Selected rows actions" });
    expect(within(bar).getByText("2 selected")).toBeVisible();
    const clear = within(bar).getByRole("button", { name: "Clear selection" });
    fireEvent.click(clear);
    expect(onClear).toHaveBeenCalledOnce();

    fireEvent.click(
      within(bar).getByRole("button", { name: "More selection actions" }),
    );
    const menu = screen.getByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Download (2)", "Restore 1 deleted row…"]);
  });
});

describe("Row selection bar on a wide screen", () => {
  beforeEach(() => useWidth(1440));
  afterEach(() => {
    window.matchMedia = originalMatchMedia;
  });

  it("still floats over the grid with every action inline and no actions menu", () => {
    const bar = renderBar();
    expect(getComputedStyle(bar).position).toBe("absolute");
    expect(
      within(bar).queryByRole("button", { name: "More selection actions" }),
    ).toBeNull();
    expect(
      within(bar).getByRole("button", { name: "Assign split" }),
    ).toBeVisible();
  });
});
