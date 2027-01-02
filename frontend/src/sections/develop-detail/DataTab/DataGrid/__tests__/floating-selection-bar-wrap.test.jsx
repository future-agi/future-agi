import { describe, expect, it } from "vitest";
import { Box, Button } from "@mui/material";
import { render, screen } from "src/utils/test-utils";
import SelectionBar from "src/components/selection-bar";
import FloatingSelectionBar, { GRID_SHELL_ID } from "../FloatingSelectionBar";

// Same DOM shape DevelopDataRightSection renders: the bar > one flex row >
// "Download all rows…" + the SelectionBar action group.
function renderBar() {
  render(
    <div id={GRID_SHELL_ID} style={{ position: "relative" }}>
      <FloatingSelectionBar>
        <Box sx={{ display: "flex", alignItems: "center" }}>
          <span>
            <Button size="small">Download all rows…</Button>
          </span>
          <SelectionBar
            count={1}
            onCancel={() => {}}
            actions={[
              {
                label: "Selected row actions",
                node: (
                  <>
                    <Button size="small">Assign split</Button>
                    <Button size="small">Add to queue</Button>
                    <Button size="small">Generate more like these (1)</Button>
                    <Button size="small">Add to dataset</Button>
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

describe("Floating selection bar keeps every action whole", () => {
  it("does not scroll sideways", () => {
    const bar = renderBar();
    const { overflowX, overflow } = getComputedStyle(bar);
    expect(["auto", "scroll"]).not.toContain(overflowX);
    expect(["auto", "scroll"]).not.toContain(overflow);
  });

  it("is not laid out from the shell's middle (left 50% halves its room)", () => {
    const bar = renderBar();
    const style = getComputedStyle(bar);
    expect(style.left).not.toBe("50%");
    expect(style.left).toBe("0px");
    expect(style.right).toBe("0px");
  });

  it("wraps its action row and the action group onto more lines", () => {
    const bar = renderBar();
    const row = bar.firstElementChild;
    expect(getComputedStyle(row).display).toBe("flex");
    expect(getComputedStyle(row).flexWrap).toBe("wrap");
    const group = row.querySelector(":scope > .MuiStack-root");
    expect(getComputedStyle(group).flexWrap).toBe("wrap");
    expect(getComputedStyle(group).flexShrink).not.toBe("0");
  });
});
