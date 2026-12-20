import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import IntegrationsGrid from "../IntegrationsGrid";

// The comparison table fills the desktop space without cancelling the
// frame's clearance. At narrow widths a semantic list uses page scroll.
const media = vi.hoisted(() => ({ narrow: false }));
const gridCalls = vi.hoisted(() => []);
vi.mock("@mui/material/useMediaQuery", () => ({ default: () => media.narrow }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: (props) => {
    gridCalls.push(props);
    return null;
  },
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));

const ruleText = (sheet) =>
  Array.from(sheet.cssRules || [], (rule) => rule.cssText);

const allCss = () => {
  const tags = Array.from(document.querySelectorAll("style"));
  const sheets = Array.from(document.styleSheets);
  return [
    ...tags.map((tag) => tag.textContent),
    ...sheets.flatMap(ruleText),
  ].join("\n");
};

function declarations(el) {
  const css = allCss().replace(/\s+/g, " ");
  return Array.from(el.classList)
    .filter((name) => name.startsWith("css-"))
    .flatMap((name) =>
      Array.from(
        css.matchAll(new RegExp(`\\.${name} ?\\{([^}]*)\\}`, "g")),
        (match) => match[1],
      ),
    )
    .join(";")
    .replace(/ /g, "");
}

const APPS = [{ id: "a", name: "A", status: "available" }];

describe("the catalog grid fills the page", () => {
  it("fills the desktop space without running into the frame clearance", () => {
    media.narrow = false;
    render(<IntegrationsGrid apps={APPS} onOpen={() => {}} />);
    const box = screen.getByTestId("integrations-grid");
    expect(declarations(box)).toMatch(/flex:110(px|%|\b)/);
    expect(declarations(box)).toContain("position:relative");
    expect(declarations(box)).not.toContain("margin-bottom:-");
  });

  it("sizes the featured apps grid to its auto-height rows without clipping", () => {
    media.narrow = false;
    gridCalls.length = 0;
    const apps = [
      {
        id: "slack",
        name: "Slack",
        status: "available",
        servers: [],
        providers: [{ id: "slack", connect: { configured: false } }],
      },
      { id: "acme", name: "Acme", status: "available" },
    ];
    render(<IntegrationsGrid apps={apps} featured onOpen={() => {}} />);
    const grids = screen.getAllByTestId("gateway-grid");
    expect(grids).toHaveLength(2);
    expect(declarations(grids[0])).toContain("height:auto");
    expect(gridCalls[0].rowData.map((row) => row.id)).toEqual(["slack"]);
    expect(gridCalls[0].domLayout).toBe("autoHeight");
  });

  it("keeps the compact list in page flow with a reachable final row", () => {
    media.narrow = true;
    render(<IntegrationsGrid apps={APPS} onOpen={() => {}} />);
    const list = screen.getByRole("list", { name: "Apps" });
    expect(screen.getByRole("listitem")).toBeInTheDocument();
    expect(declarations(list)).not.toMatch(
      /(min-height|margin-bottom|overflow-x):/,
    );
  });
});
