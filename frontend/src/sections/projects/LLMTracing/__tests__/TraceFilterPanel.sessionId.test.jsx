import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { panelRowsToApiFilters } from "src/sections/projects/observeFilterConfig";
import TraceFilterPanel from "../TraceFilterPanel";

const mockState = vi.hoisted(() => ({
  filterValues: {
    data: [],
    isLoading: false,
  },
}));

vi.mock("src/hooks/useDashboards", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useDashboardMetrics: () => ({
      data: [],
      isLoading: false,
    }),
    usePropertyCatalog: () => ({
      data: [],
      metrics: [],
      isLoading: false,
      isError: false,
      error: null,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
    }),
    useDashboardFilterValues: () => ({
      data: mockState.filterValues.data,
      isLoading: mockState.filterValues.isLoading,
      isError: false,
      queryReadState: "complete",
      browseStatus: "exhausted",
      browseLimitReached: false,
      fetchNextPage: vi.fn(),
      hasNextPage: false,
      isFetchingNextPage: false,
      isFetchNextPageError: false,
      continuationKey: "",
      retryFreshPage: vi.fn(),
      isRetryingFreshPage: false,
      refetch: vi.fn(),
    }),
  };
});

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: null }),
}));

const SESSION_UUID = "08cf98ec-fee1-5a21-bd18-fd4bc300cf39";
const SESSION_LABEL = "sess-custom-rag-1";

const SESSION_ID_PROPERTY = {
  id: "session_id",
  name: "Session ID",
  category: "system",
  type: "string",
  apiColType: "SYSTEM_METRIC",
  operators: ["in", "not_in"],
};

const SESSION_ID_ROW = {
  field: "session_id",
  fieldName: "Session ID",
  fieldCategory: "system",
  fieldType: "string",
  apiColType: "SYSTEM_METRIC",
  operator: "in",
  value: [],
};

describe("Session ID filter value selection in TraceFilterPanel", () => {
  beforeEach(() => {
    mockState.filterValues = { data: [], isLoading: false };
  });

  it("suppresses + Specify for non-UUID labels while loading or unmatched and applies the UUID when selected", async () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    const onApply = vi.fn();
    const onClose = vi.fn();

    mockState.filterValues = { data: [], isLoading: true };
    const panelElement = () => (
      <TraceFilterPanel
        anchorEl={anchor}
        open
        onClose={onClose}
        onApply={onApply}
        currentFilters={[SESSION_ID_ROW]}
        properties={[SESSION_ID_PROPERTY]}
        source="sessions"
        projectId="project-1"
      />
    );

    try {
      const { rerender } = render(panelElement());

      fireEvent.click(
        document.querySelector('[data-filter-value-trigger="session_id"]'),
      );
      fireEvent.change(screen.getByPlaceholderText("Search values..."), {
        target: { value: SESSION_LABEL },
      });

      expect(
        document.querySelector(`[data-filter-value-option="${SESSION_LABEL}"]`),
      ).toBeNull();
      expect(screen.queryByText(/\+ Specify:/i)).toBeNull();

      mockState.filterValues = { data: [], isLoading: false };
      rerender(panelElement());

      expect(
        document.querySelector(`[data-filter-value-option="${SESSION_LABEL}"]`),
      ).toBeNull();
      expect(screen.queryByText(/\+ Specify:/i)).toBeNull();

      mockState.filterValues = {
        data: [{ value: SESSION_UUID, label: SESSION_LABEL }],
        isLoading: false,
      };
      rerender(panelElement());

      const uuidOption = document.querySelector(
        `[data-filter-value-option="${SESSION_UUID}"]`,
      );
      expect(uuidOption).toBeInTheDocument();
      expect(uuidOption).toHaveTextContent(SESSION_LABEL);
      fireEvent.click(uuidOption);

      await waitFor(() => expect(onApply).toHaveBeenCalled());
      const wireFilters = panelRowsToApiFilters(onApply.mock.calls.at(-1)[0]);
      expect(wireFilters).toEqual([
        expect.objectContaining({
          column_id: "session_id",
          filter_config: expect.objectContaining({
            col_type: "SYSTEM_METRIC",
            filter_op: "in",
            filter_value: [SESSION_UUID],
          }),
        }),
      ]);
    } finally {
      document.body.removeChild(anchor);
    }
  });

  it("still allows + Specify when the user enters a valid UUID after loading finishes", async () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    const onApply = vi.fn();

    try {
      render(
        <TraceFilterPanel
          anchorEl={anchor}
          open
          onClose={vi.fn()}
          onApply={onApply}
          currentFilters={[SESSION_ID_ROW]}
          properties={[SESSION_ID_PROPERTY]}
          source="sessions"
          projectId="project-1"
        />,
      );

      fireEvent.click(
        document.querySelector('[data-filter-value-trigger="session_id"]'),
      );
      fireEvent.change(screen.getByPlaceholderText("Search values..."), {
        target: { value: SESSION_UUID },
      });

      const specifyOption = document.querySelector(
        `[data-filter-value-option="${SESSION_UUID}"]`,
      );
      expect(specifyOption).toBeInTheDocument();
      expect(specifyOption).toHaveTextContent(`+ Specify: ${SESSION_UUID}`);
      fireEvent.click(specifyOption);

      await waitFor(() => expect(onApply).toHaveBeenCalled());
      const wireFilters = panelRowsToApiFilters(onApply.mock.calls.at(-1)[0]);
      expect(wireFilters[0].filter_config.filter_value).toEqual([SESSION_UUID]);
    } finally {
      document.body.removeChild(anchor);
    }
  });

  it("suppresses + Specify for a non-UUID label on the Traces Session field", () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);

    try {
      render(
        <TraceFilterPanel
          anchorEl={anchor}
          open
          onClose={vi.fn()}
          onApply={vi.fn()}
          currentFilters={[
            {
              field: "session",
              fieldName: "Session",
              fieldCategory: "system",
              fieldType: "string",
              apiColType: "SYSTEM_METRIC",
              operator: "in",
              value: [],
            },
          ]}
          properties={[
            {
              id: "session",
              name: "Session",
              category: "system",
              type: "string",
              apiColType: "SYSTEM_METRIC",
              operators: ["in", "not_in"],
            },
          ]}
          source="traces"
          tab="trace"
          projectId="project-1"
        />,
      );

      fireEvent.click(
        document.querySelector('[data-filter-value-trigger="session"]'),
      );
      fireEvent.change(screen.getByPlaceholderText("Search values..."), {
        target: { value: SESSION_LABEL },
      });

      expect(
        document.querySelector(`[data-filter-value-option="${SESSION_LABEL}"]`),
      ).toBeNull();
      expect(screen.queryByText(/\+ Specify:/i)).toBeNull();
    } finally {
      document.body.removeChild(anchor);
    }
  });

  it("suppresses + Specify while loading on a raw SPAN_ATTRIBUTE named session_id and allows it once loaded", () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    mockState.filterValues = { data: [], isLoading: true };

    const panelElement = () => (
      <TraceFilterPanel
        anchorEl={anchor}
        open
        onClose={vi.fn()}
        onApply={vi.fn()}
        currentFilters={[
          {
            field: "session_id",
            fieldName: "session_id",
            registryId: "custom_attribute:session_id",
            fieldCategory: "attribute",
            fieldType: "string",
            apiColType: "SPAN_ATTRIBUTE",
            operator: "in",
            value: [],
          },
        ]}
        properties={[
          {
            id: "session_id",
            name: "session_id",
            registryId: "custom_attribute:session_id",
            category: "attribute",
            type: "string",
            apiColType: "SPAN_ATTRIBUTE",
          },
        ]}
        source="traces"
        projectId="project-1"
      />
    );

    try {
      const { rerender } = render(panelElement());

      fireEvent.click(
        document.querySelector('[data-filter-value-trigger="session_id"]'),
      );
      fireEvent.change(screen.getByPlaceholderText("Search values..."), {
        target: { value: SESSION_LABEL },
      });

      expect(
        document.querySelector(`[data-filter-value-option="${SESSION_LABEL}"]`),
      ).toBeNull();

      mockState.filterValues = { data: [], isLoading: false };
      rerender(panelElement());

      const specifyOption = document.querySelector(
        `[data-filter-value-option="${SESSION_LABEL}"]`,
      );
      expect(specifyOption).toBeInTheDocument();
      expect(specifyOption).toHaveTextContent(`+ Specify: ${SESSION_LABEL}`);
    } finally {
      document.body.removeChild(anchor);
    }
  });
});
