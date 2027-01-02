import { createElement } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { renderHook } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { useFalconContext } from "../useFalconContext";

const PROJECT = "3b9f0c52-6a1d-4b7e-9c33-0d5a7e21f4a8";
const TRACE = "7f3c2a90-1e44-4d0b-8a77-52b6c1de9f03";
const ID = "c1d2e3f4-aaaa-4bbb-8ccc-1234567890ab";

function contextAt(address) {
  const wrapper = ({ children }) =>
    createElement(MemoryRouter, { initialEntries: [address] }, children);
  return renderHook(() => useFalconContext(), { wrapper }).result.current;
}

// What the socket sends: the getter becomes a value, an empty view is left out.
const sentAt = (address) => JSON.parse(JSON.stringify(contextAt(address)));

const query = (params) =>
  new URLSearchParams(
    Object.entries(params).map(([key, value]) => [
      key,
      typeof value === "string" ? value : JSON.stringify(value),
    ]),
  ).toString();

// Every page that is mapped, with the fields it had before `view` existed.
const LEGACY = [
  [`/dashboard/data/${ID}`, "datasets", "dataset", ID],
  ["/dashboard/data", "datasets"],
  [`/dashboard/develop/experiment/${ID}/data`, "experiments", "experiment", ID],
  [`/dashboard/develop/${ID}/compare`, "experiments", "dataset", ID],
  [`/dashboard/develop/${ID}`, "datasets", "dataset", ID],
  ["/dashboard/develop", "datasets"],
  [`/dashboard/workbench/${ID}`, "prompts", "prompt", ID],
  [`/dashboard/workbench/create/${ID}`, "prompts"],
  ["/dashboard/workbench", "prompts"],
  [`/dashboard/evaluations/${ID}`, "evaluations", "evaluation", ID],
  ["/dashboard/evaluations/create", "evaluations"],
  ["/dashboard/evaluations", "evaluations"],
  [`/dashboard/observe/${PROJECT}`, "tracing", "trace", PROJECT],
  [`/dashboard/observe/${PROJECT}/trace/${TRACE}`, "tracing", "trace", PROJECT],
  ["/dashboard/observe", "tracing"],
  [`/dashboard/experiments/${ID}`, "experiments", "experiment", ID],
  ["/dashboard/experiments", "experiments"],
  [`/dashboard/simulate/agent-definitions/${ID}`, "agents", "agent", ID],
  [`/dashboard/simulate/scenarios/${ID}`, "agents", "scenario", ID],
  [`/dashboard/simulate/test/${ID}/${TRACE}`, "agents", "test_run", ID],
  [`/dashboard/simulate/runs/${ID}/${TRACE}`, "agents"],
  [`/dashboard/knowledge/${ID}`, "datasets", "knowledge_base", ID],
  ["/dashboard/knowledge", "datasets"],
  [
    `/dashboard/annotations/queues/${ID}`,
    "annotation_queues",
    "annotation_queue",
    ID,
  ],
  ["/dashboard/annotations/queues", "annotation_queues"],
  ["/dashboard/annotations/labels", "annotation_labels"],
  ["/dashboard/annotations", "annotations"],
  ["/dashboard/alerts", "tracing"],
  ["/dashboard/users", "admin"],
  ["/dashboard/keys", "admin"],
  ["/dashboard/settings/workspace", "settings"],
  ["/dashboard/gateway/logs", "gateway"],
  [`/dashboard/error-feed/${ID}`, "tracing"],
  [`/dashboard/tasks/${ID}`, "tracing"],
  ["/dashboard/query", "general"],
];

describe("useFalconContext", () => {
  it.each(LEGACY)(
    "keeps the older fields on %s",
    (path, page, entityType, entityId) => {
      const address = `${path}?${query({ tab: "spans", primarySpanFilter: [] })}`;
      const { view, ...older } = sentAt(address);
      expect(older).toEqual({
        page,
        path,
        ...(entityType && { entity_type: entityType, entity_id: entityId }),
      });
      expect(view.tab).toBe("spans");
    },
  );

  it("sends no view where the address says nothing more", () => {
    expect(sentAt("/dashboard/develop")).toEqual({
      page: "datasets",
      path: "/dashboard/develop",
    });
  });

  it("names the project, the trace and the session of an Observe page", () => {
    expect(contextAt(`/dashboard/observe/${PROJECT}`).view).toEqual({
      project_id: PROJECT,
    });
    expect(
      contextAt(`/dashboard/observe/${PROJECT}/trace/${TRACE}`).view,
    ).toEqual({ project_id: PROJECT, trace_id: TRACE });
    expect(
      contextAt(`/dashboard/observe/${PROJECT}/session/${ID}`).view,
    ).toEqual({ project_id: PROJECT, session_id: ID });
  });

  it("reads the open drawer, the tab, the filters and the time range", () => {
    const search = query({
      tab: "traces",
      selectedTab: "trace",
      traceDetailDrawerOpen: { traceId: TRACE, filters: [] },
      primaryTraceFilter: [
        { column_id: "" },
        {
          column_id: "status",
          filter_config: { filter_op: "equals", filter_value: "ERROR" },
        },
      ],
      primarySpanFilter: [
        {
          column_id: "model",
          filter_config: { filter_op: "equals", filter_value: "other list" },
        },
      ],
      primaryTraceDateFilter: {
        dateFilter: ["2026-12-24T00:00:00Z", "2026-12-31T00:00:00Z"],
        dateOption: "7D",
      },
    });
    expect(
      contextAt(`/dashboard/observe/${PROJECT}/llm-tracing?${search}`).view,
    ).toEqual({
      project_id: PROJECT,
      trace_id: TRACE,
      tab: "traces",
      filters: [{ column: "status", operator: "equals", value: "ERROR" }],
      time_range: {
        start: "2026-12-24T00:00:00.000Z",
        end: "2026-12-31T00:00:00.000Z",
      },
    });
  });

  it("uses the shown list of a saved view instead of its ID", () => {
    expect(
      contextAt(
        `/dashboard/observe/${PROJECT}/llm-tracing?tab=view-${ID}&selectedTab=spans`,
      ).view.tab,
    ).toBe("spans");
  });

  it("ignores parameters that are not what the pages write", () => {
    const search = query({
      traceDetailDrawerOpen: "{broken",
      primaryTraceFilter: { column_id: "status" },
      primaryTraceDateFilter: { dateFilter: ["soon", null] },
      observeLinkFilter: [null, 3, "x"],
    });
    expect(contextAt(`/dashboard/observe/${PROJECT}?${search}`).view).toEqual({
      project_id: PROJECT,
      // One filter that is not in a list is still one filter.
      filters: [{ column: "status" }],
    });
  });

  describe("when the address changes without the router", () => {
    const before = window.location.href;
    afterEach(() => window.history.replaceState(null, "", before));

    it("sends the trace that is open when the message is sent", () => {
      const path = `/dashboard/observe/${PROJECT}/llm-tracing`;
      window.history.replaceState(null, "", path);
      const context = contextAt(path);
      expect(context.view).toEqual({ project_id: PROJECT });

      window.history.replaceState(
        null,
        "",
        `${path}?${query({ traceDetailDrawerOpen: { traceId: TRACE } })}`,
      );
      expect({ ...context, page: "datasets" }.view).toEqual({
        project_id: PROJECT,
        trace_id: TRACE,
      });
    });
  });
});
