import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { MD_UP, cssPx, rulesOf } from "src/utils/__tests__/styleRules";

const SM_UP = "@media(min-width:600px)";

vi.mock("src/components/iconify", () => ({ default: () => null }));
// `open` is the store value: true for a new column, { editId } to edit one
// (its saved config is read first, behind a skeleton).
const store = vi.hoisted(() => ({ open: true }));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(() => new Promise(() => {})), post: vi.fn() },
  endpoints: {
    develop: { addColumns: { getColumnConfig: (id) => `/config/${id}` } },
  },
}));
vi.mock("../../states", () => ({
  useExtractJsonKeyStore: () => ({
    openExtractJsonKey: store.open,
    setOpenExtractJsonKey: () => {},
  }),
  // The drawer offers to rerun dependent columns after an edit (#10628).
  useRerunDependentColumnsStore: (selector) =>
    selector({ setRerunDependentColumns: () => {} }),
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: () => {} }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDatasetColumnConfig: () => [],
  useGetJsonColumnSchema: () => ({ data: {} }),
}));
vi.mock("../PreviewAddColumn", () => ({ default: () => null }));
vi.mock("../RerunScopeField", () => ({ default: () => null }));
vi.mock("../DynamicColumnSkeleton", () => ({
  default: () => <div data-testid="column-skeleton" />,
}));
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: () => null,
}));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: () => null,
}));

const { default: ExtractJsonKey } = await import(
  "../ExtractJsonKey/ExtractJsonKey"
);

afterEach(() => {
  cleanup();
  store.open = true;
});

// The emotion declarations the drawer's root sets on its paper
// (`.<root class> .MuiDrawer-paper`), by media query ("base" covers xs).
function paperRulesFromRoot(root) {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const out = {};
  [...(root?.classList ?? [])]
    .filter((c) => c.startsWith("css-"))
    .forEach((cls) => {
      const re = new RegExp(
        `(@media[^{]*\\{)?\\.${cls} \\.MuiDrawer-paper\\{([^}]*)\\}`,
        "g",
      );
      for (const m of css.matchAll(re)) {
        let media = m[1] ? m[1].slice(0, -1).replace(/\s+/g, "") : "base";
        if (media === "@media(min-width:0px)") media = "base";
        out[media] = out[media] ?? {};
        m[2].split(";").forEach((decl) => {
          const i = decl.indexOf(":");
          if (i > 0)
            out[media][decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
        });
      }
    });
  return out;
}

// Where the right-anchored paper sits on a phone of `viewport` px: it sizes
// to `content` (a CSS length) plus its left border, up to its max width.
function phonePaper(rules, content, viewport) {
  const contentPx = cssPx(content, viewport);
  // MUI's docked paper has a 1px left border unless the drawer drops it.
  const border = parseFloat(rules.base?.["border-left-width"] ?? "1");
  const max = cssPx(rules.base?.["max-width"] ?? `${Infinity}px`, viewport);
  const width = Math.min(contentPx + border, max);
  return { left: viewport - width, overflow: contentPx + border - width };
}

function openDrawer() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ExtractJsonKey />
    </QueryClientProvider>,
  );
  const paper = document.querySelector(".MuiDrawer-paper");
  return { paper, rules: paperRulesFromRoot(paper.closest(".MuiDrawer-root")) };
}

describe("extract JSON key drawer width on a phone", () => {
  // The paper sizes to its form plus its 1px left border (border-box). A
  // 390px form on a 390px phone made the paper 391px wide, starting at x=-1.
  it("is no wider than a 390 px phone with its form, starts at its left edge and is unchanged from sm up", () => {
    const { paper, rules } = openDrawer();
    const form = rulesOf(paper.querySelector("form"));
    const at390 = phonePaper(rules, form.base.width, 390);
    expect(at390.left).toBeGreaterThanOrEqual(0);
    expect(at390.overflow).toBeLessThanOrEqual(0);

    // From sm up: no max width and the 1px border, as before.
    expect(rules[SM_UP]?.["max-width"]).toBe("none");
    expect(rules[SM_UP]?.["border-left-width"]).toBe("1px");
    expect(rules[MD_UP]).toBeUndefined();
  });

  it("keeps the loading skeleton within a 390 px phone while the column's config is read", () => {
    store.open = { editId: "col-1" };
    const { rules } = openDrawer();
    const skeleton = document.querySelector('[data-testid="column-skeleton"]');
    expect(skeleton).not.toBeNull();
    const box = rulesOf(skeleton.parentElement);
    const at390 = phonePaper(rules, box.base["min-width"], 390);
    expect(at390.left).toBeGreaterThanOrEqual(0);
    expect(at390.overflow).toBeLessThanOrEqual(0);
  });
});
