import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";
import TraceFilterPanel from "../TraceFilterPanel";

const { parseQueryMock, aiFilterSchemaRef } = vi.hoisted(() => ({
  parseQueryMock: vi.fn(),
  aiFilterSchemaRef: { current: undefined },
}));

vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: (schema) => {
    aiFilterSchemaRef.current = schema;
    return {
      parseQuery: parseQueryMock,
      loading: false,
      error: null,
    };
  },
}));

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  PROPERTY_CATALOG_REQUEST_TIMEOUT_MS: 9_000,
  isPropertyCatalogNotReadyError: () => false,
  usePropertyCatalog: () => ({
    metrics: [],
    isLoading: false,
    error: null,
    legacyFallbackRequired: false,
  }),
  useDashboardFilterValues: () => ({
    data: [],
    isLoading: false,
  }),
}));

describe("TraceFilterPanel smart AI datetime schema", () => {
  beforeEach(() => {
    parseQueryMock.mockReset();
    aiFilterSchemaRef.current = undefined;
  });

  it("sends datetime fields with type datetime and applies date range answers", async () => {
    const onApply = vi.fn();
    parseQueryMock.mockResolvedValue([
      {
        field: "start_time",
        property_id: "system_attribute:traces:start_time",
        operator: "greater_than",
        value: "2026-12-01",
      },
    ]);

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    try {
      render(
        <QueryClientProvider client={queryClient}>
          <TraceFilterPanel
            open
            anchorEl={anchorEl}
            onClose={vi.fn()}
            onApply={onApply}
            currentFilters={[]}
            source="traces"
            properties={[
              {
                id: "start_time",
                registryId: "system_attribute:traces:start_time",
                name: "Timestamp",
                category: "system",
                type: "datetime",
              },
            ]}
          />
        </QueryClientProvider>,
      );

      const timestampEntry = aiFilterSchemaRef.current?.find(
        (entry) => entry.field === "start_time",
      );
      expect(timestampEntry).toEqual(
        expect.objectContaining({
          field: "start_time",
          property_id: "system_attribute:traces:start_time",
          type: "datetime",
        }),
      );

      const input = screen.getByLabelText("Ask AI");
      fireEvent.change(input, { target: { value: "traces after 2026-12-01" } });
      fireEvent.keyDown(input, { key: "Enter", code: "Enter" });

      await waitFor(() => expect(onApply).toHaveBeenCalledTimes(1));
      expect(onApply.mock.calls[0][0]).toEqual(
        expect.arrayContaining([
          expect.objectContaining({
            field: "start_time",
            registryId: "system_attribute:traces:start_time",
            operator: "greater_than",
            value: ["2026-12-01"],
          }),
        ]),
      );
    } finally {
      document.body.removeChild(anchorEl);
    }
  });
});
