import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(() => new Promise(() => {})) },
  endpoints: { develop: {} },
}));
vi.mock("../Common/CompareDrawerSkeleton", () => ({ default: () => null }));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));
vi.mock("../DatasetSummaryTab/CompareDatasetSummaryIcon", () => ({
  default: () => null,
}));

const { default: BaseColumnDrawer } = await import("../BaseColumnsDrawer");

describe("compare datasets base column drawer on a phone", () => {
  // It opens docked (persistent), in the page rather than in a modal layer,
  // so its own layer must clear the 48px top bar (theme appBar, 1100).
  it("opens above the app top bar below md and keeps its layer from md up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <BaseColumnDrawer
          baseColumnDrawerVisible
          onBaseColumnDrawerClose={() => {}}
          selectedDatasets={[]}
        />
      </QueryClientProvider>,
    );
    const rules = rulesOf(document.querySelector(".MuiDrawer-paper"));
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("20");
  });
});
