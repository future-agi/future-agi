import React from "react";
import { cleanup } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }) => <div>{text}</div>,
}));

const { default: PreviewAddColumn } = await import("../PreviewAddColumn");

// MUI's `theme.breakpoints.down("sm")`: phones only (below 600px).
const XS_ONLY = "@media(max-width:599.95px)";

const previewData = {
  data: {
    result: {
      preview_results: [
        { row_id: "r1", output: "first" },
        { row_id: "r2", output: "second" },
      ],
    },
  },
};

afterEach(cleanup);

function css() {
  return [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n")
    .replace(/\s+/g, "");
}

// Declarations of `.<el class> <child selector>{...}` rules, by media query
// ("base" outside any media query).
function nestedRules(el, child) {
  const blocks = { base: css() };
  const mediaRe = /@media([^{]*)\{((?:[^{}]*\{[^}]*\})*)\}/g;
  for (const m of blocks.base.matchAll(mediaRe)) {
    const media = `@media${m[1]}`;
    blocks[media] = (blocks[media] ?? "") + m[2];
  }
  blocks.base = blocks.base.replace(mediaRe, "");
  const out = {};
  const classes = [...(el?.classList ?? [])].filter((c) =>
    c.startsWith("css-"),
  );
  Object.entries(blocks).forEach(([media, text]) => {
    classes.forEach((cls) => {
      const re = new RegExp(
        `(?:^|\\})[^{}]*\\.${cls}${child.replace(/\./g, "\\.")}(?:,[^{]*)?\\{([^}]*)\\}`,
        "g",
      );
      for (const m of text.matchAll(re)) {
        out[media] = out[media] ?? {};
        m[1].split(";").forEach((decl) => {
          const i = decl.indexOf(":");
          if (i > 0) out[media][decl.slice(0, i)] = decl.slice(i + 1);
        });
      }
    });
  });
  return out;
}

function openPane() {
  const host = document.createElement("div");
  // The drawers' row: the pane first, then the form.
  host.style.display = "flex";
  document.body.appendChild(host);
  const form = document.createElement("form");
  render(<PreviewAddColumn open previewData={previewData} />, {
    container: host,
  });
  host.appendChild(form);
  const root = host.querySelector(".MuiCollapse-root");
  const pane = root?.querySelector(".MuiCollapse-wrapperInner")?.firstChild;
  return { host, root, pane };
}

describe("test output pane on a phone", () => {
  it("renders the test output with each preview row", () => {
    const { pane } = openPane();
    expect(pane?.textContent).toContain("Test output");
    expect(pane?.textContent).toContain("first");
    expect(pane?.textContent).toContain("second");
  });

  it("goes under the form at full width on xs", () => {
    const { root } = openPane();
    expect(root.hasAttribute("data-preview-add-column")).toBe(true);
    const xs = rulesOf(root)[XS_ONLY];
    expect(xs?.order).toBe("1");
    expect(xs?.["flex-basis"]).toBe("100%");
    // Beats the inline width the horizontal Collapse sets while it animates.
    expect(xs?.width).toMatch(/^100%\s*!important$/);
    const wrappers = nestedRules(root, ".MuiCollapse-wrapper");
    const inner = nestedRules(root, ".MuiCollapse-wrapperInner");
    expect(wrappers[XS_ONLY]?.width).toBe("100%");
    expect(inner[XS_ONLY]?.width).toBe("100%");
  });

  it("is full width with no right border and a top border on xs", () => {
    const { pane } = openPane();
    const xs = rulesOf(pane)[XS_ONLY];
    expect(xs?.width).toBe("100%");
    expect(xs?.height).toBe("auto");
    expect(xs?.["box-sizing"]).toBe("border-box");
    expect(xs?.["border-right-width"]).toBe("0");
    expect(xs?.["border-top-width"]).toBe("1px");
    expect(xs?.["border-top-style"]).toBe("solid");
  });

  it("makes only its own row wrap on xs", () => {
    openPane();
    const all = css();
    const rule = new RegExp(
      `${XS_ONLY.replace(/[()]/g, "\\$&")}\\{\\*:has\\(>\\[data-preview-add-column\\]\\)\\{([^}]*;)?flex-wrap:wrap;?\\}`,
    );
    expect(all).toMatch(rule);
  });

  it("keeps the 450 px pane, right border, full height and horizontal Collapse from sm up", () => {
    const { root, pane } = openPane();
    expect(root.classList.contains("MuiCollapse-horizontal")).toBe(true);
    const paneRules = rulesOf(pane);
    expect(paneRules.base).toMatchObject({
      "border-right": "1px solid",
      padding: "20px",
      width: "450px",
      height: "100vh",
    });
    // Nothing but the xs rule besides the base: sm and up get the base.
    expect(Object.keys(paneRules).sort()).toEqual(
      expect.arrayContaining(["base"]),
    );
    Object.keys(paneRules)
      .filter((m) => m !== "base")
      .forEach((m) => expect(m).toBe(XS_ONLY));
    const rootRules = rulesOf(root);
    expect(rootRules.base?.order).toBeUndefined();
    expect(rootRules.base?.["flex-basis"]).toBeUndefined();
    expect(rootRules.base?.width).not.toMatch(/100%/);
    Object.keys(rootRules)
      .filter((m) => m !== "base")
      .forEach((m) => expect(m).toBe(XS_ONLY));
    // The Collapse's own wrappers keep MUI's horizontal sizes from sm up.
    expect(nestedRules(root, ".MuiCollapse-wrapper").base).toBeUndefined();
    expect(nestedRules(root, ".MuiCollapse-wrapperInner").base).toBeUndefined();
    // No global rule outside the xs media query targets the pane's row.
    const outsideXs = css().replace(
      /@media\(max-width:599\.95px\)\{[^{}]*\{[^}]*\}\}/g,
      "",
    );
    expect(outsideXs).not.toContain("data-preview-add-column");
  });
});
