import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";
import { apiFilterToPanelRow } from "src/sections/projects/observeFilterConfig";
import TraceFilterPanel, {
  getSkillFilterFields,
  mergeTraceFilterProperties,
  selectedSkillId,
  skillValueOptions,
} from "../TraceFilterPanel";
import {
  SKILL_COLUMNS,
  reconcileSkillItems,
  skillItemError,
  validateSkillGroups,
} from "../skillFilters";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";

// Reads the panel makes once it renders. Each answer below is one object, so
// it keeps its identity between renders.
const panelReads = vi.hoisted(() => {
  const noop = () => {};
  return {
    noop,
    propertyCatalog: vi.fn(),
    exactAttributes: {
      data: [],
      isFetching: false,
      fetchNextPage: noop,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextExactPage: noop,
      hasNextExactPage: false,
      isFetchingExactSearch: false,
      isFetchingNextExactPage: false,
      isFetchNextPageError: false,
      queryReadState: "complete",
      browseStatus: "exhausted",
      totalCount: 0,
      pageCount: 1,
      exactSearchMatched: false,
      cursorRetryExhausted: false,
      continuationKey: null,
      debouncedSearch: "",
      refetch: noop,
    },
    dashboardValues: {
      data: [],
      isLoading: false,
      isError: false,
      queryReadState: "complete",
      fetchNextPage: noop,
      hasNextPage: false,
      isFetchingNextPage: false,
      isFetchNextPageError: false,
      continuationKey: null,
      refetch: noop,
    },
    aiFilter: { parseQuery: noop, loading: false, error: null },
  };
});

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  usePropertyCatalog: panelReads.propertyCatalog,
  useDashboardFilterValues: () => panelReads.dashboardValues,
}));

vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => panelReads.aiFilter,
}));

vi.mock("../useExactTraceAttributeProperties", () => ({
  useExactTraceAttributeProperties: () => panelReads.exactAttributes,
}));

const SKILL = "11111111-1111-4111-8111-111111111111";
const V3 = "33333333-3333-4333-8333-333333333333";

describe("Skills fields in the filter panel (SKILL-TRACES §7.1)", () => {
  it("offers the §7.1 fields on traces, plus Ran after loading on spans", () => {
    expect(getSkillFilterFields("trace").map((field) => field.value)).toEqual([
      "skill.id",
      "skill.version_id",
      "skill.requested_label",
      "skill.agent",
      "skill.service",
      "skill.evidence",
      "skill.load_result",
      "skill.digest",
      "skill.file",
    ]);
    expect(getSkillFilterFields("spans").map((field) => field.value)).toContain("skill.in_scope");
    expect(getSkillFilterFields("users")).toEqual([]);
    expect(getSkillFilterFields("trace").map((field) => field.label)).toEqual([
      "Skill",
      "Version",
      "Asked for",
      "Agent",
      "Service",
      "Evidence",
      "Load result",
      "Contents",
      "File read",
    ]);
  });

  it("lets File read hold only files the server listed, never typed text", () => {
    const fileRead = getSkillFilterFields("spans").find((field) => field.value === "skill.file");
    expect(fileRead).toMatchObject({
      label: "File read",
      apiColType: "SKILL",
      operators: ["in"],
      runtimeValues: "skill.file",
      allowCustomValue: false,
    });
  });

  it("turns a File read row into a SKILL item, and drops a typed path", () => {
    const fileRow = (value) => ({
      field: "skill.file",
      fieldName: "File read",
      fieldCategory: "skills",
      fieldType: "string",
      apiColType: "SKILL",
      operator: "in",
      value,
    });
    const [item] = reconcileSkillItems([], [buildApiFilterFromPanelRow(fileRow([`${V3}:4`]))]);
    expect(skillItemError(item)).toBeNull();
    expect(item).toMatchObject({
      column_id: "skill.file",
      filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "in", filter_value: [`${V3}:4`] },
    });
    expect(reconcileSkillItems([], [buildApiFilterFromPanelRow(fileRow(["SKILL.md"]))])).toEqual([]);
  });

  it("scopes File read to the one skill the panel's Skill rows select", () => {
    const skillRow = (operator, value) => ({ field: "skill.id", operator, value });
    const emptyFileRow = { field: "skill.file", operator: "in", value: [] };
    expect(selectedSkillId([skillRow("in", [SKILL]), emptyFileRow])).toBe(SKILL);
    expect(selectedSkillId([skillRow("equals", SKILL)])).toBe(SKILL);
    expect(selectedSkillId([skillRow("in", [SKILL]), skillRow("in", [SKILL])])).toBe(SKILL);
    expect(selectedSkillId([skillRow("in", [SKILL, V3])])).toBeNull();
    expect(selectedSkillId([skillRow("not_in", [SKILL])])).toBeNull();
    expect(selectedSkillId([skillRow("in", ["refund-policy"])])).toBeNull();
    expect(selectedSkillId([{ field: "skill.version_id", operator: "in", value: [V3] }])).toBeNull();
    expect(selectedSkillId([])).toBeNull();
    expect(selectedSkillId(undefined)).toBeNull();
  });

  it("leaves out only the panel's own fields a caller names, never a catalog attribute", () => {
    // A span attribute that happens to share File read's id.
    const fileAttribute = { id: "skill.file", name: "skill.file", category: "attribute", apiColType: "SPAN_ATTRIBUTE", type: "string" };
    const offered = (excludeFieldIds) =>
      mergeTraceFilterProperties({ tab: "spans", source: "traces", skillTraces: true, dynamicProperties: [fileAttribute], excludeFieldIds })
        .filter((property) => property.id.startsWith("skill."))
        .map(({ category, id }) => `${category}:${id}`);
    expect(offered(["skill.file"])).toEqual([
      "skills:skill.id",
      "skills:skill.version_id",
      "skills:skill.requested_label",
      "skills:skill.agent",
      "skills:skill.service",
      "skills:skill.evidence",
      "skills:skill.load_result",
      "skills:skill.digest",
      "skills:skill.in_scope",
      "attribute:skill.file",
    ]);
    expect(offered(undefined)).toContain("skills:skill.file");
    expect(offered([])).toContain("skills:skill.file");
  });

  it("only narrows to operators the server accepts for each column", () => {
    const panelToServer = { in: ["in", "equals"], not_in: ["not_in", "not_equals"] };
    getSkillFilterFields("spans").forEach((field) => {
      field.operators.forEach((op) => {
        expect(panelToServer[op].some((serverOp) => SKILL_COLUMNS[field.value].ops.includes(serverOp))).toBe(true);
      });
    });
  });

  it("marks equals-only skill columns as singleValue and forwards it through merged properties", () => {
    const fields = getSkillFilterFields("spans");
    fields.forEach((field) => {
      const expectsSingle = !SKILL_COLUMNS[field.value].ops.includes("in");
      expect(Boolean(field.singleValue)).toBe(expectsSingle);
    });

    const props = mergeTraceFilterProperties({
      tab: "trace",
      source: "traces",
      skillTraces: true,
    });
    const byId = new Map(props.map((property) => [property.id, property]));
    expect(byId.get("skill.load_result")?.singleValue).toBe(true);
    expect(byId.get("skill.digest")?.singleValue).toBe(true);
    expect(byId.get("skill.id")?.singleValue).toBeUndefined();
    expect(byId.get("skill.evidence")?.singleValue).toBeUndefined();
  });

  it("round-trips single-value load_result and digest rows into valid equals SKILL items", () => {
    const loadResultRow = {
      field: "skill.load_result",
      fieldName: "Load result",
      fieldCategory: "skills",
      fieldType: "string",
      apiColType: "SKILL",
      operator: "in",
      value: ["loaded"],
    };
    const digestRow = {
      field: "skill.digest",
      fieldName: "Contents digest",
      fieldCategory: "skills",
      fieldType: "string",
      apiColType: "SKILL",
      operator: "in",
      value: ["sha256:abc123"],
    };
    const out = reconcileSkillItems(
      [],
      [buildApiFilterFromPanelRow(loadResultRow), buildApiFilterFromPanelRow(digestRow)],
    );
    expect(out).toHaveLength(2);
    out.forEach((item) => expect(skillItemError(item)).toBeNull());
    expect(out[0].filter_config).toEqual({
      col_type: "SKILL",
      filter_type: "text",
      filter_op: "equals",
      filter_value: "loaded",
    });
    expect(out[1].filter_config).toEqual({
      col_type: "SKILL",
      filter_type: "text",
      filter_op: "equals",
      filter_value: "sha256:abc123",
    });
  });

  it("adds them to the trace catalog only while the flag is on", () => {
    const ids = (skillTraces) =>
      mergeTraceFilterProperties({ tab: "trace", source: "traces", skillTraces }).map((property) => property.id);
    expect(ids(false)).not.toContain("skill.id");
    expect(ids(true)).toContain("skill.id");
    const skill = mergeTraceFilterProperties({ tab: "trace", source: "traces", skillTraces: true }).find((property) => property.id === "skill.version_id");
    expect(skill).toMatchObject({ category: "skills", apiColType: "SKILL", operators: ["in", "not_in"], runtimeValues: "skill.version_id", allowCustomValue: false });
    expect(mergeTraceFilterProperties({ tab: "trace", source: "sessions", skillTraces: true }).some((property) => property.id === "skill.id")).toBe(false);
  });

  it("round-trips a panel row into a valid SKILL item", () => {
    const row = {
      field: "skill.version_id",
      fieldName: "Version",
      fieldCategory: "skills",
      fieldType: "string",
      apiColType: "SKILL",
      operator: "in",
      value: [V3],
    };
    const fromPanel = buildApiFilterFromPanelRow(row);
    const [item] = reconcileSkillItems([], [fromPanel]);
    expect(skillItemError(item)).toBeNull();
    expect(item.filter_config).toEqual({ col_type: "SKILL", filter_type: "text", filter_op: "in", filter_value: [V3] });
  });

  it("keeps a linked group through the panel's row round trip", () => {
    const linked = [
      { column_id: "skill.id", group: 1, filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: SKILL } },
      { column_id: "skill.root_status", group: 1, filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: "error" } },
    ];
    const roundTrip = linked.map(apiFilterToPanelRow).map(buildApiFilterFromPanelRow);
    const out = reconcileSkillItems(linked, roundTrip);
    expect(out).toEqual(linked);
    expect(validateSkillGroups(out).ok).toBe(true);
  });
});

describe("skillValueOptions", () => {
  it("maps skill names to ids with the production version", () => {
    expect(skillValueOptions({ values: [{ skillId: SKILL, name: "refund-policy", productionVersion: 3 }] }, "skill.name")).toEqual([
      { value: SKILL, label: "refund-policy · production now: v3" },
    ]);
  });

  it("labels versions with the labels they hold today", () => {
    expect(skillValueOptions([{ value: V3, version: 3, labelsNow: ["production"] }], "skill.version_id")).toEqual([
      { value: V3, label: "v3 (production now)" },
    ]);
  });

  it("labels a file read with its skill, version and published path", () => {
    const values = [
      { value: `${V3}:2`, label: "references/api.md", versionId: V3, version: 3, skillName: "refund-policy" },
      { value: "references/api.md", label: "references/api.md", version: 3, skillName: "refund-policy" },
    ];
    expect(skillValueOptions({ values }, "skill.file")).toEqual([
      { value: `${V3}:2`, label: "refund-policy v3 · references/api.md" },
    ]);
  });

  it("keeps plain values and drops unusable entries", () => {
    expect(skillValueOptions({ values: [{ value: "refund-agent" }, null, {}] }, "skill.agent")).toEqual([
      { value: "refund-agent", label: "refund-agent" },
    ]);
    expect(skillValueOptions({ values: [{ name: "no id" }] }, "skill.name")).toEqual([]);
  });
});

describe("leaving File read out of a panel's property picker", () => {
  // A current catalog whose category counts are exact: one eval, one
  // annotation label and one attribute. Only such a catalog gives the picker
  // exact Evals, Annotations and Attributes counts to show.
  const CATALOG_METRICS = [
    { name: "quality", property_id: "eval_metric:quality", category: "eval_metric", source: "traces", type: "string" },
    { name: "review-label", display_name: "Review label", property_id: "annotation:review-label", category: "annotation_metric", source: "traces", type: "string" },
    { name: "customer.plan", property_id: "custom_attribute:customer.plan", category: "custom_attribute", source: "traces", type: "string" },
  ];
  const CATALOG_COUNTS = { all: 3, system_metric: 0, eval_metric: 1, annotation_metric: 1, custom_attribute: 1, custom_column: 0 };
  const currentCatalog = (metrics) => ({
    metrics,
    categoryCounts: CATALOG_COUNTS,
    categoryCountsExact: true,
    queryProvenance: "current_property_catalog",
    legacyFallbackRequired: false,
    error: null,
    isLoading: false,
    isFetching: false,
    isRemoteCatalogSearchPending: false,
    isRemoteCatalogNextPagePending: false,
    isError: false,
    isSuccess: true,
    hasNextPage: false,
    isFetchingNextPage: false,
    isFetchNextPageError: false,
    cursorChainStopped: false,
    fetchNextPage: panelReads.noop,
    data: { pages: [] },
  });
  // What the eval task panel passes.
  const TASK_EXCLUDED_FIELD_IDS = Object.freeze(["skill.file"]);
  // Dropping File read with a field filter instead, to show what that costs.
  const dropFileRead = (property) => !(property.category === "skills" && property.id === "skill.file");
  const COUNTED_CATEGORIES = ["Evals", "Annotations", "Attributes"];

  beforeEach(() => {
    setSkillTracesOverride(true);
    panelReads.propertyCatalog.mockImplementation(({ category = "" }) =>
      currentCatalog(category === "system_metric" ? [] : CATALOG_METRICS),
    );
  });
  afterEach(() => {
    setSkillTracesOverride(null);
    panelReads.propertyCatalog.mockReset();
  });

  const skillsOption = (id) =>
    document.querySelector(`[data-filter-property-category="skills"][data-filter-property-option="${id}"]`);

  // Renders a trace-tab panel on that catalog, opens its property picker,
  // hands `check` the page, then unmounts the panel.
  function withPropertyPicker(narrowing, check) {
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(
      <QueryClientProvider client={queryClient}>
        <TraceFilterPanel
          anchorEl={anchorEl}
          open
          onClose={panelReads.noop}
          onApply={panelReads.noop}
          currentFilters={[]}
          projectId="task-panel-project"
          source="traces"
          tab="trace"
          showQueryTab={false}
          {...narrowing}
        />
      </QueryClientProvider>,
    );
    try {
      fireEvent.click(screen.getByRole("button", { name: "Property" }));
      check();
    } finally {
      view.unmount();
      document.body.removeChild(anchorEl);
    }
  }

  it("offers File read, with exact counts, when nothing is left out", () => {
    withPropertyPicker({}, () => {
      expect(skillsOption("skill.file")).toBeInTheDocument();
      COUNTED_CATEGORIES.forEach((label) => {
        expect(screen.getByLabelText(`${label} property count`)).toHaveTextContent(/^\d+$/);
      });
    });
  });

  it("leaves File read out with excludeFieldIds and keeps the Evals, Annotations and Attributes counts exact", () => {
    withPropertyPicker({ excludeFieldIds: TASK_EXCLUDED_FIELD_IDS }, () => {
      expect(skillsOption("skill.file")).toBeNull();
      expect(skillsOption("skill.id")).toBeInTheDocument();
      expect(screen.getByLabelText("Evals property count")).toHaveTextContent(/^1$/);
      expect(screen.getByLabelText("Annotations property count")).toHaveTextContent(/^\d+$/);
      expect(screen.getByLabelText("Attributes property count")).toHaveTextContent(/^1$/);
      expect(screen.queryAllByTitle("Exact count unavailable")).toHaveLength(0);
    });
  });

  it("would show those counts as unavailable had a propertyFilter left File read out", () => {
    withPropertyPicker({ propertyFilter: dropFileRead }, () => {
      expect(skillsOption("skill.file")).toBeNull();
      expect(skillsOption("skill.id")).toBeInTheDocument();
      COUNTED_CATEGORIES.forEach((label) => {
        expect(screen.getByLabelText(`${label} property count unavailable`)).toHaveTextContent("—");
      });
    });
  });
});
