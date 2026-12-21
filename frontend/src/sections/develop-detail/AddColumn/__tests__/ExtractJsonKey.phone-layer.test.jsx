import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { MD_UP, cssPx, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: { develop: { addColumns: {} } },
}));
vi.mock("../../states", () => ({
  useExtractJsonKeyStore: () => ({
    openExtractJsonKey: true,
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
vi.mock("../DynamicColumnSkeleton", () => ({ default: () => null }));
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: () => null,
}));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: () => null,
}));

const { default: ExtractJsonKey } = await import(
  "../ExtractJsonKey/ExtractJsonKey"
);

describe("extract JSON key drawer on a phone", () => {
  // It opens docked (persistent), in the page rather than in a modal layer,
  // so its own layer must clear the 48px top bar (theme appBar, 1100).
  it("opens above the app top bar below md and keeps its layer from md up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ExtractJsonKey />
      </QueryClientProvider>,
    );
    const rules = rulesOf(document.querySelector(".MuiDrawer-paper"));
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("2");
  });

  it("fits a 390 px phone with its title in view and keeps 550 px from md up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ExtractJsonKey />
      </QueryClientProvider>,
    );
    // The right-anchored paper is as wide as the form; wider than the
    // screen pushes its left edge, with the title, off the screen.
    const paper = document.querySelector(".MuiDrawer-paper");
    expect(paper).toHaveTextContent("Extract JSON Key");
    const form = rulesOf(paper.querySelector("form"));
    const width = form[MD_UP]?.width ?? form.base.width;
    expect(cssPx(form.base.width, 390)).toBeLessThanOrEqual(390);
    expect(cssPx(width, 900)).toBe(550);
    expect(cssPx(width, 1440)).toBe(550);
    expect(cssPx(rulesOf(paper).base["max-width"], 390)).toBeLessThanOrEqual(
      390,
    );
  });
});
