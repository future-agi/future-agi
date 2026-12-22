import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AuditDrawer from "../AuditDrawer";

vi.mock("@tanstack/react-query", async (orig) => ({
  ...(await orig()),
  useQuery: () => ({ data: undefined, isLoading: false }),
  useInfiniteQuery: () => ({
    data: undefined,
    isLoading: false,
    fetchNextPage: vi.fn(),
  }),
}));

describe("AuditDrawer", () => {
  it("leaves the page behind it visible, like the dataset drawers", () => {
    render(
      <AuditDrawer
        open
        onClose={vi.fn()}
        scope="dataset:1"
        title="Audit log"
      />,
    );
    const backdrop = screen.getByTestId("audit-drawer-backdrop");
    expect(backdrop.style.backgroundColor).toBe("transparent");
  });
});
