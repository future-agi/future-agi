// Five Datasets drawers put two panes side by side: Improve prompt (a 400px
// prompt pane beside a 400px suggestion pane) and the Classification,
// Extract entities and Conditional node add-column drawers (a 450px preview
// beside a 550px form). SideDrawer's fixed sizes (sm 480px, md 640px) would
// squeeze or cut off the second pane, so each of these drawers has to let its
// content set the paper width, still clamped to the viewport.
//
// Each drawer is rendered with SideDrawer swapped for a recorder, so only the
// drawer's own code runs and its heavy form is never mounted. The recorded
// props are then given to the real SideDrawer and the paper's computed width
// is read back.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import RealSideDrawer, {
  SIDE_DRAWER_WIDTHS,
} from "src/components/side-drawer/SideDrawer";
import ImprovePrompt from "../DataTab/ImprovePrompt/ImprovePrompt";
import Classification from "../AddColumn/Classification/Classification";
import ExtractEntities from "../AddColumn/ExtractEntities/ExtractEntities";
import ConditionalNode from "../AddColumn/ConditionalNode/ConditionalNode";
import ConditionalNodeV2 from "../AddColumn/ConditionalNode/ConditionalNodeV2";

const recorded = vi.hoisted(() => []);

vi.mock("src/components/side-drawer", async (importOriginal) => ({
  ...(await importOriginal()),
  default: function RecordSideDrawerProps(props) {
    recorded.push(props);
    return null;
  },
}));

const DUAL_PANE_DRAWERS = [
  ["Improve prompt", ImprovePrompt, "sm"],
  ["Classification", Classification, "md"],
  ["Extract entities", ExtractEntities, "md"],
  ["Conditional node", ConditionalNode, "md"],
  ["Conditional node (v2)", ConditionalNodeV2, "md"],
];

describe("Datasets drawers with side-by-side panes", () => {
  it.each(DUAL_PANE_DRAWERS)(
    "%s lets its panes set the drawer width instead of the fixed DS size",
    (_, Drawer, size) => {
      recorded.length = 0;
      render(<Drawer />);
      expect(recorded).toHaveLength(1);
      const { children: _children, open: _open, ...props } = recorded[0];
      expect(props.size).toBe(size);

      render(
        <RealSideDrawer {...props} open>
          <div style={{ display: "flex" }}>
            <div style={{ width: 450 }}>Left pane</div>
            <div style={{ width: 550 }}>Right pane</div>
          </div>
        </RealSideDrawer>,
      );

      const paper = document.querySelector(".MuiDrawer-paper");
      expect(paper).toBeTruthy();
      const styles = window.getComputedStyle(paper);
      expect(styles.width).not.toBe(`${SIDE_DRAWER_WIDTHS[size]}px`);
      expect(styles.width).toBe("auto");
      expect(styles.maxWidth).toBe("100vw");
    },
  );
});
