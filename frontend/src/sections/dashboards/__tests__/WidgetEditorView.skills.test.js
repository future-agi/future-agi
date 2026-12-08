import { describe, expect, it, vi } from "vitest";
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

describe("dashboard skill scope", () => {
  const p1 = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa";
  const p2 = "bbbbbbbb-bbbb-4bbb-bbbb-bbbbbbbbbbbb";
  const scope = { dashboard: { id: "d", workspace: "ws" }, dashboardId: "d", workspaceId: "ws", projectIds: [], filters: [] };
  const project = { type: "system", id: "project", source: "traces", operator: "contains", value: [p1] };
  it.each([
    [{}, null], [{ projectIds: [p1, p2] }, null], [{ projectIds: [p1, "bad"] }, null],
    [{ projectIds: [p2], filters: [project] }, null],
    [{ filters: [{ ...project, type: "custom_attribute", name: "Project" }] }, null],
    [{ filters: [{ ...project, operator: "not_contains" }], projectIds: [p1] }, null],
    [{ filters: [{ ...project, registryId: "other" }], projectIds: [p1] }, null],
    [{ filters: [{ ...project, type: "custom_attribute", registryId: "system_attribute:traces:project" }], projectIds: [p1] }, null],
    [{ filters: [{ ...project, savedItem: { filter_config: { col_type: "NORMAL", filter_type: "text" } } }], projectIds: [p1] }, null],
    [{ filters: [project], workspaceId: "other" }, null], [{ filters: [project], dashboardId: "other" }, null],
    [{ projectIds: [p1, p2], metricFilters: [project] }, p1], [{ filters: [project] }, p1],
  ])("resolves only an exact single project (%j)", (override, expected) => {
    expect(resolveDashboardSkillProject({ ...scope, ...override })).toBe(expected);
  });

  it.each([["skill", ["Is", "Is not"]], ["skill_version", ["Is", "Is not"]], ["skill_agent", ["Is"]]])(
    "offers only supported membership operators for %s", (id, labels) => {
      expect(dashboardSkillOperators(id).map((op) => op.label)).toEqual(labels);
      expect(dashboardSkillOperators(id).every((op) => op.multi)).toBe(true);
    },
  );
  it("keeps the correlation group when editing membership", () => {
    const saved = { group: 0, source: "traces", column_id: "skill.id", filter_config: {
      col_type: "SKILL", filter_type: "text", filter_op: "equals", filter_value: p1,
    } };
    const filter = { ...restoreDashboardSkillFilter(saved), value: [p2], operator: "not_contains" };
    expect(buildDashboardSkillFilter(filter)).toEqual({ ...saved, filter_config: {
      ...saved.filter_config, filter_op: "not_in", filter_value: [p2],
    } });
  });

  it("only offers ID negation when a numbered version retains a positive identity in the same list and group", () => {
    const member = (column_id, filter_op, filter_value, group) => restoreDashboardSkillFilter({
      column_id, group, filter_config: { col_type: "SKILL", filter_type: column_id === "skill.version" ? "number" : "text", filter_op, filter_value },
    });
    const id = member("skill.id", "equals", p1, 0);
    const version = member("skill.version", "equals", 3);
    const group = [id, version, member("skill.id", "not_in", [p2]), member("skill.name", "equals", "Other", 1)];
    const ops = (list) => skillFilterEditorOperators(id, list).map((op) => op.label);
    expect(ops(group)).toEqual(["Is"]);
    expect(ops([...group, member("skill.name", "equals", "Another")])).toEqual(["Is", "Is not"]);
    expect(ops([id])).toEqual(["Is", "Is not"]);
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

  const now = Date.parse("2026-02-03T04:05:06Z");
  it.each([
    ["custom", [null, now]],
    ["custom", [now + 1, now + 2]],
    ["custom", [0, now]],
    ["3M", null],
  ])("does not substitute a default for %s %j", (preset, range) => {
    expect(resolveDashboardSkillWindow(preset, range, now)).toBeNull();
  });
  it.each([
    ["7D", null, "2026-01-27T04:05:06.000Z"],
    ["today", null, "2026-02-03T00:00:00.000Z"],
    ["custom", [now - 3_600_000, now + 1000], "2026-02-03T03:05:06.000Z"],
  ])(
    "ends the %s picker window strictly before the browser clock",
    (preset, range, expectedFrom) => {
      const { from, to } = resolveDashboardSkillWindow(preset, range, now);
      expect(from).toBe(expectedFrom);
      expect(Date.parse(to)).toBeLessThan(now);
      expect(Date.parse(to)).toBe(now - 60_000);
    },
  );

  it("keeps UTC day boundaries when the safe end is yesterday", () => {
    const justAfterMidnight = Date.parse("2026-02-03T00:00:10Z");
    expect(
      resolveDashboardSkillWindow("today", null, justAfterMidnight),
    ).toBeNull();
    expect(
      resolveDashboardSkillWindow("yesterday", null, justAfterMidnight),
    ).toEqual({
      from: "2026-02-02T00:00:00.000Z",
      to: "2026-02-02T23:59:10.000Z",
    });
  });
});

describe("skill breakdowns in the widget editor (SKILL-TRACES §6.6)", () => {
  const catalog = [{ id: "model", name: "Model", type: "system" }];

  it("adds Skill, Skill version and Skill agent to the breakdown picker while the flag is on", () => {
    const options = withDashboardSkillOptions(catalog, { pickerMode: "breakdown", enabled: true });
    expect(options.map((option) => option.id)).toEqual(["model", "skill", "skill_version", "skill_agent"]);
    expect(SKILL_BREAKDOWN_OPTIONS.every((option) => option.type === "system" && option.source === "traces")).toBe(true);
  });

  it("leaves metrics, filters, other categories and the flag-off picker alone", () => {
    expect(withDashboardSkillOptions(catalog, { pickerMode: "metric", enabled: true })).toBe(catalog);
    expect(withDashboardSkillOptions(catalog, { pickerMode: "breakdown", enabled: false })).toBe(catalog);
    expect(withDashboardSkillOptions(catalog, { pickerMode: "breakdown", enabled: true, pickerCategory: "eval_metric" })).toBe(catalog);
  });

  it("filters by the picker search and never duplicates a catalog option", () => {
    expect(withDashboardSkillOptions(catalog, { pickerMode: "breakdown", enabled: true, search: "agent" }).map((option) => option.id))
      .toEqual(["model", "skill_agent"]);
    const served = [...catalog, { id: "skill_version", name: "Skill version", type: "system" }];
    expect(withDashboardSkillOptions(served, { pickerMode: "breakdown", enabled: true }).filter((option) => option.id === "skill_version")).toHaveLength(1);
  });

  it.each([
    ["datasets", "system"], ["simulation", "system"], ["derived_metrics", "derived_metric"],
    ["traces", "eval_metric"], ["traces", "annotation"],
  ])("limits skill filters to compatible target metrics alongside %s/%s", (source, type) => {
    const metrics = [{ source: "traces", type: "system" }, { source, type }];
    const attribute = { id: "skill", type: "custom_attribute" };
    const options = (mode, index, enabled = true) => withDashboardSkillOptions([attribute], {
      pickerMode: mode, metricIndex: index, metrics, enabled,
    });
    expect(options("filter")).toEqual([attribute]);
    expect(options("metric_filter", 1)).toEqual([attribute]);
    expect(options("metric_filter", 0, false)).toEqual([attribute]);
    expect(options("metric_filter", 0).map((o) => o.type)).toEqual(["custom_attribute", "skill", "skill", "skill"]);
  });

  it("does not treat failed-load names as catalog ids or infer a common result across different targets", () => {
    const failed = { id: "skill.load_result", type: "skill", value: ["failed"] };
    const metric = { source: "traces", type: "system" };
    const metrics = [{ ...metric, filters: [failed] }, metric];
    const options = (pickerMode, metricIndex) => withDashboardSkillOptions([], { metrics, pickerMode, metricIndex, enabled: true });
    expect(options("filter")).toEqual([]);
    expect(options("metric_filter", 0).map((o) => o.column)).toEqual(["skill.name", "skill.agent"]);
    expect(options("metric_filter", 1).map((o) => o.column)).toEqual(["skill.id", "skill.version_id", "skill.agent"]);
  });

  it("checks global skill filters on metric addition and retained local filters on replacement", () => {
    const compatible = { source: "traces", type: "system" };
    const options = [compatible, { source: "traces", type: "annotation" }, { source: "both", type: "eval_metric" }];
    const filters = [{ type: "skill", id: "skill_agent", value: ["selected"] }];
    const pick = (context) => withDashboardSkillOptions(options, { pickerMode: "metric", ...context });
    expect(pick({ metrics: [compatible], filters })).toEqual([compatible]);
    const metrics = [{ ...compatible, filters }, compatible];
    expect(pick({ metrics, targetIndex: 0 })).toEqual([compatible]);
    expect(pick({ metrics, targetIndex: 1 })).toEqual(options);
    expect(pick({ metrics })).toEqual(options);
  });

  it("warns only for the scalar fi.skill.version_id attribute breakdown", () => {
    expect(isSkillLoadAttributeBreakdown({ id: "fi.skill.version_id", type: "custom_attribute" })).toBe(true);
    expect(isSkillLoadAttributeBreakdown({ id: "skill_version", type: "system" })).toBe(false);
  });
});
