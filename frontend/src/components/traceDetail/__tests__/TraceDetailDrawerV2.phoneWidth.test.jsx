import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";
import { cssAtWidth } from "./phoneWidth.helpers";

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined, isLoading: true }),
}));
vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn().mockResolvedValue({ data: { result: [] } }),
    },
  };
});

const renderDrawer = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <TraceDetailDrawerV2
        open
        traceId="trace-1"
        projectId="project-1"
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
  return screen
    .getAllByRole("button", { name: /^Close/ })[0]
    .closest(".MuiDrawer-paper");
};

describe("trace drawer width", () => {
  beforeEach(() =>
    vi.stubGlobal("localStorage", {
      getItem: vi.fn().mockReturnValue(null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
    }),
  );
  afterEach(() => vi.unstubAllGlobals());

  it("covers the whole window on a phone", () => {
    const paper = renderDrawer();
    expect(cssAtWidth(paper, "width", 390)).toBe("100vw");
  });

  it("keeps 60% of the window on desktop", () => {
    const paper = renderDrawer();
    expect(cssAtWidth(paper, "width", 1440)).toBe("60vw");
  });
});
