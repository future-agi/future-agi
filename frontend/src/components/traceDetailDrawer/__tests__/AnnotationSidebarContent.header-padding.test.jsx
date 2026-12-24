// The Annotate header has even, compact padding: py 1 (6px) top and
// bottom (was 16px / 10px); px 2.5 sides line up with the content.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AnnotationSidebarContent from "../AnnotationSidebarContent";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useQueueItemsForSource: vi.fn(() => ({
    data: [],
    isLoading: false,
    isFetching: false,
    refetch: vi.fn(),
  })),
}));
vi.mock("src/api/scores/scores", () => ({
  useBulkCreateScores: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
}));

describe("Annotate header", () => {
  it("has the same padding above and below", () => {
    render(
      <AnnotationSidebarContent
        sources={[{ sourceType: "trace", sourceId: "trace-1" }]}
      />,
    );
    const header = screen.getByText("Annotate").parentElement;
    const css = window.getComputedStyle(header);
    // The test theme's spacing differs from the app's; compare steps.
    expect(css.paddingTop).toBe(css.paddingBottom);
    expect(css.paddingLeft).toBe(css.paddingRight);
    expect(parseFloat(css.paddingTop)).toBeLessThan(
      parseFloat(css.paddingLeft),
    );
  });
});
