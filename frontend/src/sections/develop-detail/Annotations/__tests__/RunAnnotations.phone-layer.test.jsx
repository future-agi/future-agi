import React from "react";
import { cleanup, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, cssPx, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../AnnotationsMainForm", () => ({ default: () => null }));
vi.mock("../../Common/Skeletons/AnnotationsModalSkeleton", () => ({
  default: () => null,
}));
vi.mock("react-router", () => ({ useParams: () => ({ dataset: "ds-1" }) }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: () => new Promise(() => {}), post: vi.fn() },
  endpoints: new Proxy(
    {},
    { get: () => new Proxy({}, { get: () => () => "" }) },
  ),
}));
vi.mock("../../states", () => ({
  useRunAnnotationsStore: () => ({
    openRunAnnotations: true,
    setOpenRunAnnotations: () => {},
  }),
}));

const { default: RunAnnotations } = await import("../RunAnnotations");

afterEach(cleanup);

describe("run annotations drawer on a phone", () => {
  // It opens docked (persistent), in the page rather than in a modal layer,
  // so its own layer must clear the 48px top bar (theme appBar, 1100).
  it("opens above the app top bar below md and keeps its layer from md up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RunAnnotations setRenderAnnotationTable={() => {}} />
      </QueryClientProvider>,
    );
    const rules = rulesOf(document.querySelector(".MuiDrawer-paper"));
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("2");
  });

  it("fits a 390 px phone with its title in view and keeps 640 px from md up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RunAnnotations setRenderAnnotationTable={() => {}} />
      </QueryClientProvider>,
    );
    // The right-anchored paper is fixed to the right edge; wider than the
    // screen pushes its left edge, with the title, off the screen.
    const rules = rulesOf(document.querySelector(".MuiDrawer-paper"));
    const width = rules[MD_UP]?.width ?? rules.base.width;
    expect(cssPx(rules.base.width, 390)).toBeLessThanOrEqual(390);
    expect(cssPx(width, 900)).toBe(640);
    expect(cssPx(width, 1440)).toBe(640);
    expect(rules.base["min-width"]).toBeUndefined();
  });
});
