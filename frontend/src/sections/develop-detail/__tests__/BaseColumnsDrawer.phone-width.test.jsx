import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";

const SM_UP = "@media(min-width:600px)";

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

describe("compare datasets base column drawer width on a phone", () => {
  // 35% of a 390px phone is a 137px sliver: the title wraps to three lines
  // and the dataset and column names are clipped.
  it("fills a phone screen and keeps 35% from sm up", () => {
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
    expect(rules.base?.width).toBe("100vw");
    expect(rules[SM_UP]?.width).toBe("35%");
    expect(rules[MD_UP]?.width).toBeUndefined();
  });
});
