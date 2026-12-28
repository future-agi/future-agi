import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { QUERY_FAILED_RETRY_MESSAGE } from "src/utils/queryReadState";
import { ATTRIBUTE_KEY_BUDGET_MESSAGE } from "../traceAttributeRequest";

const h = vi.hoisted(() => ({
  readQuery: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  readQuery: (...args) => h.readQuery(...args),
}));
vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Member" }),
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: () => ["day", vi.fn(), vi.fn()],
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);

import TraceGrid from "../TraceGrid";

describe("TraceGrid attribute-key budget recovery", () => {
  beforeEach(() => {
    h.readQuery.mockReset();
  });

  it("shows Edit custom columns without Retry on a budget 400 when onEditCustomColumns is provided", async () => {
    const onEditCustomColumns = vi.fn();
    h.readQuery.mockRejectedValue({
      response: {
        status: 400,
        data: { code: "attribute_keys_over_budget" },
      },
    });

    render(
      <TraceGrid
        projectId="proj-1"
        columns={[
          { id: "trace_name", name: "Name", isVisible: true },
          {
            id: "custom.attr",
            name: "custom.attr",
            groupBy: "Custom Columns",
            isVisible: true,
          },
        ]}
        setColumns={vi.fn()}
        filters={[]}
        setLoading={vi.fn()}
        onEditCustomColumns={onEditCustomColumns}
        hideDetailDrawer
      />,
    );

    expect(
      await screen.findByText(ATTRIBUTE_KEY_BUDGET_MESSAGE),
    ).toBeInTheDocument();
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();

    const editBtn = screen.getByRole("button", {
      name: "Edit custom columns",
    });
    fireEvent.click(editBtn);
    expect(onEditCustomColumns).toHaveBeenCalledTimes(1);
  });

  it("shows the budget message with no Retry and no Edit button when onEditCustomColumns is omitted", async () => {
    h.readQuery.mockRejectedValue({
      response: {
        status: 400,
        data: { code: "attribute_keys_over_budget" },
      },
    });

    render(
      <TraceGrid
        projectId="proj-1"
        columns={[{ id: "trace_name", name: "Name", isVisible: true }]}
        setColumns={vi.fn()}
        filters={[]}
        setLoading={vi.fn()}
        hideDetailDrawer
      />,
    );

    expect(
      await screen.findByText(ATTRIBUTE_KEY_BUDGET_MESSAGE),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Edit custom columns" }),
    ).toBeNull();
  });

  it("keeps the generic retry error state on non-budget 400 errors", async () => {
    h.readQuery.mockRejectedValue({
      response: {
        status: 400,
        data: { code: "invalid" },
      },
    });

    render(
      <TraceGrid
        projectId="proj-1"
        columns={[{ id: "trace_name", name: "Name", isVisible: true }]}
        setColumns={vi.fn()}
        filters={[]}
        setLoading={vi.fn()}
        onEditCustomColumns={vi.fn()}
        hideDetailDrawer
      />,
    );

    expect(
      await screen.findByText(QUERY_FAILED_RETRY_MESSAGE),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /retry/i }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Edit custom columns" }),
    ).toBeNull();
  });
});
