import { afterEach, describe, expect, it, vi } from "vitest";
import {
  SKILL_BREAKDOWN_OPTIONS,
  isSkillLoadAttributeBreakdown,
  withDashboardSkillOptions,
} from "../WidgetEditorView";

import {
  buildDashboardSkillFilter,
  dashboardSkillOperators,
  resolveDashboardSkillProject,
  resolveDashboardSkillWindow,
  restoreDashboardSkillFilter,
  skillFilterEditorOperators,
} from "../dashboardSkillFilters";

vi.mock("react-apexcharts", () => ({ default: () => null }));

const PROJECT_A = "11111111-1111-4111-8111-111111111111";
const PROJECT_B = "22222222-2222-4222-8222-222222222222";
const SKILL_A = "33333333-3333-4333-8333-333333333333";
const SKILL_B = "44444444-4444-4444-8444-444444444444";
const TRACE_METRIC = Object.freeze({ source: "traces", type: "system" });

describe("skill filter scope, operators and lookup window", () => {
  // The dashboard loaded for this route, in the current workspace.
  const loadedHere = {
    dashboard: { id: "dash", workspace: "team" },
    dashboardId: "dash",
    workspaceId: "team",
    projectIds: [],
    filters: [],
  };
  const projectFilter = (patch = {}) => ({
    type: "system",
    id: "project",
    source: "traces",
    operator: "contains",
    value: [PROJECT_A],
    ...patch,
  });

  // [what bounds the lookup, scope patch, expected project]
  const projectCases = [
    ["no project bound at all", {}, null],
    ["two linked projects", { projectIds: [PROJECT_A, PROJECT_B] }, null],
    ["a linked id that is not a UUID", { projectIds: [PROJECT_A, "bad"] }, null],
    ["a project filter outside the linked project", { projectIds: [PROJECT_B], filters: [projectFilter()] }, null],
    ["a custom attribute named Project", { filters: [projectFilter({ type: "custom_attribute", name: "Project" })] }, null],
    ["a negated project filter", { projectIds: [PROJECT_A], filters: [projectFilter({ operator: "not_contains" })] }, null],
    ["a project filter with another registry id", { projectIds: [PROJECT_A], filters: [projectFilter({ registryId: "other" })] }, null],
    [
      "a custom attribute carrying the project registry id",
      { projectIds: [PROJECT_A], filters: [projectFilter({ type: "custom_attribute", registryId: "system_attribute:traces:project" })] },
      null,
    ],
    [
      "a saved project filter of another column type",
      { projectIds: [PROJECT_A], filters: [projectFilter({ savedItem: { filter_config: { col_type: "NORMAL", filter_type: "text" } } })] },
      null,
    ],
    ["another workspace", { workspaceId: "elsewhere", filters: [projectFilter()] }, null],
    ["another dashboard route", { dashboardId: "elsewhere", filters: [projectFilter()] }, null],
    ["a metric filter narrowing two linked projects", { projectIds: [PROJECT_A, PROJECT_B], metricFilters: [projectFilter()] }, PROJECT_A],
    ["one global project filter", { filters: [projectFilter()] }, PROJECT_A],
  ];
  it.each(projectCases)("resolves the lookup project for %s", (_scope, patch, expected) => {
    expect(resolveDashboardSkillProject({ ...loadedHere, ...patch })).toBe(expected);
  });

  const operatorCases = [
    { id: "skill", labels: ["Is", "Is not"] },
    { id: "skill_version", labels: ["Is", "Is not"] },
    { id: "skill_agent", labels: ["Is"] },
  ];
  it.each(operatorCases)("gives $id only the membership operators it supports", ({ id, labels }) => {
    const offered = dashboardSkillOperators(id);
    expect(offered.map((operator) => operator.label)).toEqual(labels);
    expect(offered.every((operator) => operator.multi === true)).toBe(true);
  });

  it("writes an edited membership back under its saved correlation group", () => {
    const saved = {
      group: 0,
      source: "traces",
      column_id: "skill.id",
      filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: SKILL_A },
    };
    const edited = { ...restoreDashboardSkillFilter(saved), operator: "not_contains", value: [SKILL_B] };
    expect(buildDashboardSkillFilter(edited)).toEqual({
      column_id: "skill.id",
      source: "traces",
      group: 0,
      filter_config: { col_type: "SKILL", filter_type: "text", filter_op: "not_in", filter_value: [SKILL_B] },
    });
  });

  it("drops Is not from a skill id that a same-group version pin needs as its only positive identity", () => {
    const savedSkillFilter = (column, op, operand, group) =>
      restoreDashboardSkillFilter({
        column_id: column,
        group,
        filter_config: {
          col_type: "SKILL",
          filter_type: column === "skill.version" ? "number" : "text",
          filter_op: op,
          filter_value: operand,
        },
      });
    const skillId = savedSkillFilter("skill.id", "equals", SKILL_A, 0);
    const pinnedVersion = savedSkillFilter("skill.version", "equals", 3);
    const negatedId = savedSkillFilter("skill.id", "not_in", [SKILL_B]);
    const otherGroupName = savedSkillFilter("skill.name", "equals", "Other", 1);
    const sameGroupName = savedSkillFilter("skill.name", "equals", "Another");
    const labelsBeside = (siblings) =>
      skillFilterEditorOperators(skillId, siblings).map((operator) => operator.label);

    const pinned = [skillId, pinnedVersion, negatedId, otherGroupName];
    expect(labelsBeside(pinned)).toEqual(["Is"]);
    expect(labelsBeside([...pinned, sameGroupName])).toEqual(["Is", "Is not"]);
    expect(labelsBeside([skillId])).toEqual(["Is", "Is not"]);
  });

  it("holds a legacy alias on its saved condition until new values are chosen", () => {
    const legacy = restoreDashboardSkillFilter(
      { column_id: "skill_agent", filter_config: { col_type: "SYSTEM_METRIC", filter_type: "text", filter_op: "equals", filter_value: "saved" } },
      { id: "skill_agent", name: "Skill agent" },
    );
    expect(legacy).toMatchObject({ id: "skill_agent", name: "Skill agent", requiresReselection: true });
    expect(skillFilterEditorOperators(legacy, [legacy])).toEqual([{ label: "Saved condition", value: "contains", multi: true }]);
    expect(buildDashboardSkillFilter(legacy)).toBe(legacy.savedSkillItem);
  });

  const NOW = Date.parse("2026-02-03T04:05:06Z");

  // A missing start, a range that starts after the safe end (the clock less
  // its skew margin), a span over 30 days, and a preset longer than that.
  const windowlessCases = [
    { preset: "custom", range: [null, NOW] },
    { preset: "custom", range: [NOW + 1, NOW + 2] },
    { preset: "custom", range: [0, NOW] },
    { preset: "3M", range: null },
  ];
  it.each(windowlessCases)("gives no lookup window, and no default, for $preset $range", ({ preset, range }) => {
    expect(resolveDashboardSkillWindow(preset, range, NOW)).toBeNull();
  });

  const clippedCases = [
    { preset: "7D", range: null, from: "2026-01-27T04:05:06.000Z" },
    { preset: "today", range: null, from: "2026-02-02T08:00:00.000Z" },
    { preset: "custom", range: [NOW - 3_600_000, NOW + 1000], from: "2026-02-03T03:05:06.000Z" },
  ];
  afterEach(() => vi.unstubAllEnvs());

  it.each(clippedCases)("ends the $preset lookup window a minute before the browser clock", ({ preset, range, from }) => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    const lookupWindow = resolveDashboardSkillWindow(preset, range, NOW);
    expect(lookupWindow.from).toBe(from);
    expect(Date.parse(lookupWindow.to)).toBe(NOW - 60_000);
    expect(Date.parse(lookupWindow.to)).toBeLessThan(NOW);
  });

  it("keeps local day bounds when the clock-skew margin reaches back into yesterday", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    const tenSecondsPastMidnight = Date.parse("2026-02-03T08:00:10Z");
    const yesterday = { from: "2026-02-02T08:00:00.000Z", to: "2026-02-03T07:59:10.000Z" };
    expect(resolveDashboardSkillWindow("today", null, tenSecondsPastMidnight)).toBeNull();
    expect(resolveDashboardSkillWindow("yesterday", null, tenSecondsPastMidnight)).toEqual(yesterday);
  });

  it("ends a complete yesterday where the widget query's window ends", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    expect(resolveDashboardSkillWindow("yesterday", null, NOW)).toEqual({
      from: "2026-02-01T08:00:00.000Z",
      to: "2026-02-02T07:59:59.999999Z",
    });
  });
});

describe("skill breakdowns in the widget editor (SKILL-TRACES §6.6)", () => {
  const catalog = [{ id: "model", name: "Model", type: "system" }];

  it("adds Skill, Skill version, Skill agent and Skill file read to the breakdown picker while the flag is on", () => {
    const breakdowns = withDashboardSkillOptions(catalog, { enabled: true, pickerMode: "breakdown" });
    expect(breakdowns.map(({ id, name }) => [id, name])).toEqual([
      ["model", "Model"],
      ["skill", "Skill"],
      ["skill_version", "Skill version"],
      ["skill_agent", "Skill agent"],
      ["skill_file", "Skill file read"],
    ]);
    expect(SKILL_BREAKDOWN_OPTIONS.every((option) => option.type === "system" && option.source === "traces")).toBe(true);
  });

  it("leaves metrics, filters, other categories and the flag-off picker alone", () => {
    const pickerFor = (context) => withDashboardSkillOptions(catalog, context);
    expect(pickerFor({ enabled: true, pickerMode: "metric" })).toBe(catalog);
    expect(pickerFor({ enabled: false, pickerMode: "breakdown" })).toBe(catalog);
    expect(pickerFor({ enabled: true, pickerMode: "breakdown", pickerCategory: "eval_metric" })).toBe(catalog);
  });

  it("filters by the picker search and never duplicates a catalog option", () => {
    const agentSearch = withDashboardSkillOptions(catalog, { enabled: true, pickerMode: "breakdown", search: "agent" });
    expect(agentSearch.map(({ id }) => id)).toEqual(["model", "skill_agent"]);
    const fileSearch = withDashboardSkillOptions(catalog, { enabled: true, pickerMode: "breakdown", search: "file" });
    expect(fileSearch.map(({ id }) => id)).toEqual(["model", "skill_file"]);
    const served = [...catalog, { id: "skill_version", name: "Skill version", type: "system" }];
    const withServed = withDashboardSkillOptions(served, { enabled: true, pickerMode: "breakdown" });
    expect(withServed.filter(({ id }) => id === "skill_version")).toHaveLength(1);
  });

  // Metrics a skill predicate cannot apply to.
  const nonTraceMetrics = [
    { source: "datasets", type: "system" },
    { source: "simulation", type: "system" },
    { source: "derived_metrics", type: "derived_metric" },
    { source: "traces", type: "eval_metric" },
    { source: "traces", type: "annotation" },
  ];
  it.each(nonTraceMetrics)("offers skill filter fields only for trace targets, beside a $source $type metric", ({ source, type }) => {
    const metrics = [TRACE_METRIC, { source, type }];
    const sameNamedAttribute = { id: "skill", type: "custom_attribute" };
    const fieldsFor = (pickerMode, metricIndex, enabled = true) =>
      withDashboardSkillOptions([sameNamedAttribute], { enabled, metrics, pickerMode, metricIndex });

    // A global filter also applies to the incompatible metric.
    expect(fieldsFor("filter")).toEqual([sameNamedAttribute]);
    expect(fieldsFor("metric_filter", 1)).toEqual([sameNamedAttribute]);
    expect(fieldsFor("metric_filter", 0, false)).toEqual([sameNamedAttribute]);
    expect(fieldsFor("metric_filter", 0).map((option) => option.type)).toEqual([
      "custom_attribute",
      "skill",
      "skill",
      "skill",
    ]);
  });

  it("offers failed-load columns per target, and no skill field when global targets disagree on the load result", () => {
    const failedLoads = { id: "skill.load_result", type: "skill", value: ["failed"] };
    const metrics = [{ ...TRACE_METRIC, filters: [failedLoads] }, TRACE_METRIC];
    const columnsFor = (pickerMode, metricIndex) =>
      withDashboardSkillOptions([], { enabled: true, metrics, pickerMode, metricIndex }).map(({ column }) => column);

    expect(columnsFor("filter")).toEqual([]);
    // A failed load records the requested name, never a catalog id or version.
    expect(columnsFor("metric_filter", 0)).toEqual(["skill.name", "skill.agent"]);
    expect(columnsFor("metric_filter", 1)).toEqual(["skill.id", "skill.version_id", "skill.agent"]);
  });

  it("narrows the metric picker to trace metrics only where a skill filter would apply", () => {
    const choices = [TRACE_METRIC, { source: "traces", type: "annotation" }, { source: "both", type: "eval_metric" }];
    const skillFilters = [{ type: "skill", id: "skill_agent", value: ["selected"] }];
    const metricChoices = (context) => withDashboardSkillOptions(choices, { pickerMode: "metric", ...context });

    // A new metric gets every global skill filter.
    expect(metricChoices({ metrics: [TRACE_METRIC], filters: skillFilters })).toEqual([TRACE_METRIC]);
    // A replaced metric keeps its own skill filters; the others are unaffected.
    const withLocalFilter = [{ ...TRACE_METRIC, filters: skillFilters }, TRACE_METRIC];
    expect(metricChoices({ metrics: withLocalFilter, targetIndex: 0 })).toEqual([TRACE_METRIC]);
    expect(metricChoices({ metrics: withLocalFilter, targetIndex: 1 })).toEqual(choices);
    expect(metricChoices({ metrics: withLocalFilter })).toEqual(choices);
  });

  it("warns only for the scalar fi.skill.version_id attribute breakdown", () => {
    expect(isSkillLoadAttributeBreakdown({ id: "fi.skill.version_id", type: "custom_attribute" })).toBe(true);
    expect(isSkillLoadAttributeBreakdown({ id: "skill_version", type: "system" })).toBe(false);
  });
});
