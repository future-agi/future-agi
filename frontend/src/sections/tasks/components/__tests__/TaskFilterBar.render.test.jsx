import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

const testState = vi.hoisted(() => ({ formFilters: [] }));
const traceFilterPanelPropsMock = vi.hoisted(() => vi.fn());
const useTraceFilterPropertiesMock = vi.hoisted(() => vi.fn());
const useDashboardFilterValuesMock = vi.hoisted(() => vi.fn());

vi.mock("react-hook-form", () => ({
  useWatch: () => testState.formFilters,
}));

vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: (props) => {
    traceFilterPanelPropsMock(props);
    return <div data-testid="task-trace-filter-panel" />;
  },
  findTraceFilterProperty: (properties, filter) =>
    properties.find(
      (property) =>
        property.registryId === filter.registryId ||
        property.id === filter.field,
    ),
  parseMapFilterValue: (value) => value,
  useTraceFilterProperties: (...args) => useTraceFilterPropertiesMock(...args),
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardFilterValues: (...args) => useDashboardFilterValuesMock(...args),
}));

import TaskFilterBar from "../TaskFilterBar";
import { FILTER_VALUE_PAGE_SIZE } from "src/config/runtime_limits";
import { SESSION_RULE_FILTER_FIELDS } from "src/sections/annotations/queues/constants";

describe("TaskFilterBar rendered catalog adapters", () => {
  beforeEach(() => {
    testState.formFilters = [];
    traceFilterPanelPropsMock.mockClear();
    useTraceFilterPropertiesMock.mockReset();
    useTraceFilterPropertiesMock.mockReturnValue({ data: [] });
    useDashboardFilterValuesMock.mockReset();
    useDashboardFilterValuesMock.mockReturnValue({ data: [] });
  });

  it("does not eagerly read labels and keeps voice panel identities aligned", () => {
    render(
      <TaskFilterBar
        control={{}}
        setValue={vi.fn()}
        projectId="voice-project"
        rowType="voiceCalls"
        isSimulator
      />,
    );

    expect(useTraceFilterPropertiesMock).toHaveBeenCalledWith(
      "voice-project",
      expect.objectContaining({
        enabled: false,
        isSimulator: true,
        sourceScope: "voice_calls",
      }),
    );
    expect(traceFilterPanelPropsMock).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: "voice-project",
        source: "traces",
        tab: "voiceCalls",
        attributeSource: "spans",
        isSimulator: true,
      }),
    );
  });

  it("resolves persisted session labels with the panel catalog and value scopes", () => {
    testState.formFilters = [
      {
        property: "annotator",
        propertyId: "annotator",
        fieldCategory: "annotation",
        apiColType: "ANNOTATION",
        filterConfig: {
          filterType: "annotator",
          filterOp: "in",
          filterValue: ["user-1"],
          colType: "ANNOTATION",
        },
      },
    ];

    render(
      <TaskFilterBar
        control={{}}
        setValue={vi.fn()}
        projectId="session-project"
        rowType="sessions"
      />,
    );

    expect(useTraceFilterPropertiesMock).toHaveBeenCalledWith(
      "session-project",
      expect.objectContaining({
        enabled: true,
        isSimulator: false,
        sourceScope: "spans",
      }),
    );
    expect(useDashboardFilterValuesMock).toHaveBeenCalledWith(
      expect.objectContaining({
        metricName: "annotator",
        metricType: "annotation_metric",
        projectIds: ["session-project"],
        source: "sessions",
        enabled: true,
      }),
    );
    expect(traceFilterPanelPropsMock).toHaveBeenCalledWith(
      expect.objectContaining({
        projectId: "session-project",
        source: "sessions",
        tab: null,
        attributeSource: "spans",
        filterFields: SESSION_RULE_FILTER_FIELDS,
      }),
    );
  });

  // Renders the task filter bar for one row type and returns the props its
  // panel was last given.
  const lastPanelProps = (rowType) => {
    const projectId = `skills-${rowType}`;
    const view = render(
      <TaskFilterBar
        control={{}}
        setValue={vi.fn()}
        projectId={projectId}
        rowType={rowType}
      />,
    );
    try {
      const panelCalls = traceFilterPanelPropsMock.mock.calls.filter(
        ([props]) => props.projectId === projectId,
      );
      expect(panelCalls.length).toBeGreaterThan(0);
      return panelCalls.at(-1)[0];
    } finally {
      view.unmount();
    }
  };

  it.each(["traces", "spans"])(
    "asks the %s task panel to leave out File read only",
    (rowType) => {
      // What the panel then offers is covered by TraceFilterPanel.skills.test.jsx.
      expect(lastPanelProps(rowType).excludeFieldIds).toEqual(["skill.file"]);
    },
  );

  // A field filter would make the panel's picker show its Evals,
  // Annotations and Attributes counts as unavailable.
  it.each(["traces", "spans", "sessions", "voiceCalls"])(
    "gives the %s task panel no field filter",
    (rowType) => {
      expect(lastPanelProps(rowType).propertyFilter).toBeUndefined();
    },
  );

  it("pages annotator filter values with FILTER_VALUE_PAGE_SIZE until selected UUIDs resolve", () => {
    const selectedUuid = "11111111-1111-4111-8111-111111111112";
    const tryStartNextPage = vi.fn(() => Promise.resolve());
    testState.formFilters = [
      {
        property: "annotator",
        propertyId: "annotator",
        fieldCategory: "annotation",
        apiColType: "ANNOTATION",
        filterConfig: {
          filterType: "annotator",
          filterOp: "in",
          filterValue: [selectedUuid],
          colType: "ANNOTATION",
        },
      },
    ];

    useDashboardFilterValuesMock.mockReturnValue({
      data: [
        {
          value: "00000000-0000-4000-8000-000000000001",
          label: "First Annotator",
          email: "first@example.com",
        },
      ],
      hasNextPage: true,
      continuationKey: "cursor-page-2",
      pageCount: 1,
      queryIdentity: "annotator-q1",
      tryStartNextPage,
    });

    const view = render(
      <TaskFilterBar
        control={{}}
        setValue={vi.fn()}
        projectId="proj-1"
        rowType="traces"
      />,
    );

    expect(useDashboardFilterValuesMock).toHaveBeenCalledWith(
      expect.objectContaining({
        metricName: "annotator",
        metricType: "annotation_metric",
        projectIds: ["proj-1"],
        source: "traces",
        pageSize: FILTER_VALUE_PAGE_SIZE,
        enabled: true,
      }),
    );
    expect(tryStartNextPage).toHaveBeenCalledTimes(1);

    // Once the next page lands with the selected annotator, the chip displays
    // "Name (email)" and stops requesting further pages.
    useDashboardFilterValuesMock.mockReturnValue({
      data: [
        {
          value: "00000000-0000-4000-8000-000000000001",
          label: "First Annotator",
          email: "first@example.com",
        },
        {
          value: selectedUuid,
          label: "Twelfth Annotator",
          email: "twelfth@example.com",
        },
      ],
      hasNextPage: true,
      continuationKey: "cursor-page-3",
      pageCount: 2,
      queryIdentity: "annotator-q1",
      tryStartNextPage,
    });

    view.rerender(
      <TaskFilterBar
        control={{}}
        setValue={vi.fn()}
        projectId="proj-1"
        rowType="traces"
      />,
    );

    expect(
      view.getByText(/Twelfth Annotator \(twelfth@example\.com\)/),
    ).toBeTruthy();
    expect(tryStartNextPage).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it("does not page further when cursor chain stopped or next-page errored", () => {
    const selectedUuid = "22222222-2222-4222-8222-222222222222";
    const tryStartNextPage = vi.fn(() => Promise.resolve());
    testState.formFilters = [
      {
        property: "annotator",
        propertyId: "annotator",
        fieldCategory: "annotation",
        apiColType: "ANNOTATION",
        filterConfig: {
          filterType: "annotator",
          filterOp: "in",
          filterValue: [selectedUuid],
          colType: "ANNOTATION",
        },
      },
    ];

    useDashboardFilterValuesMock.mockReturnValue({
      data: [],
      hasNextPage: true,
      continuationKey: "cursor-err",
      cursorChainStopped: false,
      isFetchNextPageError: true,
      pageCount: 1,
      queryIdentity: "annotator-q2",
      tryStartNextPage,
    });

    const view = render(
      <TaskFilterBar
        control={{}}
        setValue={vi.fn()}
        projectId="proj-2"
        rowType="traces"
      />,
    );

    expect(tryStartNextPage).not.toHaveBeenCalled();
    view.unmount();
  });
});
